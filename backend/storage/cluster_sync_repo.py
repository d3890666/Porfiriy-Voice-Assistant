from __future__ import annotations
import base64
import datetime
import glob
import gzip
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from .scopes import (
    KV_SCOPE_PREFIXES, KV_SCOPE_REGISTRY, MASK_VALUE, SECRET_KEY_MARKERS, SEED_EPOCH, SYNC_PROTOCOL_VERSION,
    _CYRILLIC_MAP, _LOCAL_BUILTIN_PROVIDERS, _LOCAL_JOB_TOOLS, _SHARED_BUILTIN_PROVIDERS,
    _default_db_path, _is_secret_key, _mask_dict, _merge_preserving_secrets, _now_iso, _slugify,
    logger, resolve_job_sync_scope, resolve_kv_scope, resolve_memory_sync_scope, resolve_provider_sync_scope,
)

class ClusterSyncRepoMixin:
    def export_sync_delta(self, since_iso: str = "", exclude_origin: str = "") -> Dict[str, Any]:
        """Экспортирует все shared-записи (включая tombstones), обновлённые после since_iso."""
        since = (since_iso or "").strip()
        excl = (exclude_origin or "").strip().lower()
        now = _now_iso()

        def _origin_ok(row_origin: Optional[str]) -> bool:
            if not excl:
                return True
            return (row_origin or "").strip().lower() != excl

        with self._lock:
            conn = self._connect()
            try:
                # 1. users
                u_rows = conn.execute(
                    "SELECT * FROM users WHERE updated_at > ? AND updated_at > '1970-01-02' ORDER BY updated_at ASC", (since,)
                ).fetchall()
                users_out = []
                for r in u_rows:
                    emb = r["voice_embedding"]
                    users_out.append({
                        "id": r["id"],
                        "name": r["name"],
                        "gender": r["gender"],
                        "voice_notes": r["voice_notes"],
                        "persona_notes": r["persona_notes"],
                        "voice_embedding_b64": base64.b64encode(emb).decode("ascii") if emb else None,
                        "is_active": int(r["is_active"]),
                        "created_at": r["created_at"],
                        "updated_at": r["updated_at"],
                        "deleted_at": r["deleted_at"],
                    })

                # 2. user_channels (только shared, ha_tracker исключён)
                uc_rows = conn.execute(
                    "SELECT * FROM user_channels WHERE sync_scope = 'shared' AND COALESCE(updated_at, '') > ? ORDER BY updated_at ASC",
                    (since,),
                ).fetchall()
                uc_out = [dict(r) for r in uc_rows if _origin_ok(r["origin_site"])]

                # 3. tool_providers (только shared)
                tp_rows = conn.execute(
                    "SELECT * FROM tool_providers WHERE sync_scope = 'shared' AND updated_at > ? AND updated_at > '1970-01-02' ORDER BY updated_at ASC",
                    (since,),
                ).fetchall()
                tp_out = [dict(r) for r in tp_rows]

                # 4. provider_accounts (только shared)
                pa_rows = conn.execute(
                    "SELECT * FROM provider_accounts WHERE sync_scope = 'shared' AND updated_at > ? ORDER BY updated_at ASC",
                    (since,),
                ).fetchall()
                pa_out = [dict(r) for r in pa_rows]

                # 5. memory_items (только shared)
                mem_rows = conn.execute(
                    "SELECT * FROM memory_items WHERE sync_scope = 'shared' AND updated_at > ? ORDER BY updated_at ASC",
                    (since,),
                ).fetchall()
                mem_out = [dict(r) for r in mem_rows if _origin_ok(r["origin_site"])]

                # 6. scheduled_jobs (только shared)
                job_rows = conn.execute(
                    "SELECT * FROM scheduled_jobs WHERE sync_scope = 'shared' AND COALESCE(updated_at, '') > ? ORDER BY updated_at ASC",
                    (since,),
                ).fetchall()
                job_out = [dict(r) for r in job_rows if _origin_ok(r["origin_site"])]

                # 7. rich_results
                rr_rows = conn.execute(
                    "SELECT * FROM rich_results WHERE COALESCE(updated_at, created_at) > ? ORDER BY COALESCE(updated_at, created_at) ASC",
                    (since,),
                ).fetchall()
                rr_out = [dict(r) for r in rr_rows if _origin_ok(r["origin_site"])]

                # 8. tg_card_actions
                tca_rows = conn.execute(
                    "SELECT * FROM tg_card_actions WHERE COALESCE(updated_at, created_at) > ? ORDER BY COALESCE(updated_at, created_at) ASC",
                    (since,),
                ).fetchall()
                tca_out = [dict(r) for r in tca_rows if _origin_ok(r["origin_site"])]

                # 9. dialogue_messages
                dm_rows = conn.execute(
                    "SELECT * FROM dialogue_messages WHERE COALESCE(updated_at, created_at) > ? ORDER BY COALESCE(updated_at, created_at) ASC",
                    (since,),
                ).fetchall()
                dm_out = [dict(r) for r in dm_rows if _origin_ok(r["origin_site"])]

                # 10. kv_store (только shared)
                kv_rows = conn.execute(
                    "SELECT * FROM kv_store WHERE sync_scope = 'shared' AND updated_at > ? ORDER BY updated_at ASC",
                    (since,),
                ).fetchall()
                kv_out = [dict(r) for r in kv_rows if _origin_ok(r["origin_site"])]

                return {
                    "protocol_version": SYNC_PROTOCOL_VERSION,
                    "server_now": now,
                    "site_id": self.site_id,
                    "tables": {
                        "users": users_out,
                        "user_channels": uc_out,
                        "tool_providers": tp_out,
                        "provider_accounts": pa_out,
                        "memory_items": mem_out,
                        "scheduled_jobs": job_out,
                        "rich_results": rr_out,
                        "tg_card_actions": tca_out,
                        "dialogue_messages": dm_out,
                        "kv_store": kv_out,
                    },
                }
            finally:
                conn.close()

    def apply_sync_delta(self, payload: Dict[str, Any]) -> Dict[str, int]:
        """Идемпотентно применяет входящую дельту shared-данных по Last-Write-Wins (updated_at)."""
        pv = (payload or {}).get("protocol_version")
        if pv is not None and int(pv) != SYNC_PROTOCOL_VERSION:
            raise ValueError(f"Sync protocol version mismatch: local={SYNC_PROTOCOL_VERSION}, peer={pv}")
        tables = (payload or {}).get("tables") or {}
        counts: Dict[str, int] = {k: 0 for k in (
            "users", "user_channels", "tool_providers", "provider_accounts",
            "memory_items", "scheduled_jobs", "rich_results", "tg_card_actions",
            "dialogue_messages", "kv_store",
        )}
        with self._lock:
            conn = self._connect()
            try:
                # 1. users
                for u in tables.get("users") or []:
                    uid = u.get("id")
                    upd = u.get("updated_at") or ""
                    if not uid or not upd or upd <= "1970-01-02":
                        continue
                    cur_row = conn.execute("SELECT updated_at FROM users WHERE id = ?", (uid,)).fetchone()
                    if cur_row and (cur_row["updated_at"] or "") >= upd:
                        continue
                    emb_b64 = u.get("voice_embedding_b64")
                    emb_bytes = base64.b64decode(emb_b64) if emb_b64 else None
                    conn.execute(
                        """
                        INSERT INTO users(id, name, gender, voice_notes, persona_notes, voice_embedding, is_active, created_at, updated_at, deleted_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            name=excluded.name, gender=excluded.gender, voice_notes=excluded.voice_notes,
                            persona_notes=excluded.persona_notes, voice_embedding=COALESCE(excluded.voice_embedding, users.voice_embedding),
                            is_active=excluded.is_active, updated_at=excluded.updated_at, deleted_at=excluded.deleted_at
                        """,
                        (uid, u.get("name", ""), u.get("gender", "unknown"), u.get("voice_notes", ""), u.get("persona_notes", ""), emb_bytes, int(u.get("is_active", 1)), u.get("created_at") or upd, upd, u.get("deleted_at")),
                    )
                    counts["users"] += 1

                # 2. user_channels (только shared)
                for uc in tables.get("user_channels") or []:
                    if uc.get("sync_scope") != "shared" or uc.get("channel_type") == "ha_tracker":
                        continue
                    suid = uc.get("sync_uuid")
                    upd = uc.get("updated_at") or ""
                    if not suid or not upd:
                        continue
                    cur_row = conn.execute("SELECT updated_at FROM user_channels WHERE sync_uuid = ?", (suid,)).fetchone()
                    if cur_row:
                        if (cur_row["updated_at"] or "") >= upd:
                            continue
                        conn.execute(
                            """
                            UPDATE user_channels
                            SET user_id=?, channel_type=?, channel_value=?, label=?, is_primary=?, origin_site=?, updated_at=?, deleted_at=?
                            WHERE sync_uuid=?
                            """,
                            (uc.get("user_id"), uc.get("channel_type"), uc.get("channel_value"), uc.get("label", ""), int(uc.get("is_primary", 1)), uc.get("origin_site", "moscow"), upd, uc.get("deleted_at"), suid),
                        )
                    else:
                        conn.execute(
                            """
                            INSERT INTO user_channels(user_id, channel_type, channel_value, label, is_primary, sync_uuid, sync_scope, origin_site, updated_at, deleted_at)
                            VALUES (?, ?, ?, ?, ?, ?, 'shared', ?, ?, ?)
                            """,
                            (uc.get("user_id"), uc.get("channel_type"), uc.get("channel_value"), uc.get("label", ""), int(uc.get("is_primary", 1)), suid, uc.get("origin_site", "moscow"), upd, uc.get("deleted_at")),
                        )
                    counts["user_channels"] += 1

                # 3. tool_providers (только shared)
                for tp in tables.get("tool_providers") or []:
                    pid = tp.get("id")
                    upd = tp.get("updated_at") or ""
                    if not pid or not upd or upd <= "1970-01-02" or resolve_provider_sync_scope(pid, tp.get("kind", "builtin")) != "shared":
                        continue
                    cur_row = conn.execute("SELECT updated_at FROM tool_providers WHERE id = ?", (pid,)).fetchone()
                    if cur_row and (cur_row["updated_at"] or "") >= upd:
                        continue
                    conn.execute(
                        """
                        INSERT INTO tool_providers(id, kind, title, description, enabled, config_json, cached_tools_json, last_sync_at, status, last_error, sync_scope, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'shared', ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            title=excluded.title, description=excluded.description, enabled=excluded.enabled,
                            config_json=excluded.config_json, cached_tools_json=excluded.cached_tools_json,
                            updated_at=excluded.updated_at
                        """,
                        (pid, tp.get("kind", "builtin"), tp.get("title", pid), tp.get("description", ""), int(tp.get("enabled", 0)), tp.get("config_json", "{}"), tp.get("cached_tools_json", "[]"), tp.get("last_sync_at"), tp.get("status", "idle"), tp.get("last_error", ""), tp.get("created_at") or upd, upd),
                    )
                    counts["tool_providers"] += 1

                # 4. provider_accounts (только shared)
                for pa in tables.get("provider_accounts") or []:
                    aid = pa.get("id")
                    pid = pa.get("provider_id")
                    upd = pa.get("updated_at") or ""
                    if not aid or not pid or not upd or resolve_provider_sync_scope(pid) != "shared":
                        continue
                    cur_row = conn.execute("SELECT updated_at FROM provider_accounts WHERE id = ?", (aid,)).fetchone()
                    if cur_row and (cur_row["updated_at"] or "") >= upd:
                        continue
                    conn.execute(
                        """
                        INSERT INTO provider_accounts(id, provider_id, owner_user_id, label, credentials_json, settings_json, enabled, status, last_error, sync_scope, created_at, updated_at, deleted_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'shared', ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            owner_user_id=excluded.owner_user_id, label=excluded.label, credentials_json=excluded.credentials_json,
                            settings_json=excluded.settings_json, enabled=excluded.enabled, updated_at=excluded.updated_at, deleted_at=excluded.deleted_at
                        """,
                        (aid, pid, pa.get("owner_user_id"), pa.get("label", ""), pa.get("credentials_json", "{}"), pa.get("settings_json", "{}"), int(pa.get("enabled", 1)), pa.get("status", "idle"), pa.get("last_error", ""), pa.get("created_at") or upd, upd, pa.get("deleted_at")),
                    )
                    counts["provider_accounts"] += 1

                # 5. memory_items (только shared, без перезаписи локального id!)
                for m in tables.get("memory_items") or []:
                    if m.get("sync_scope") != "shared" or m.get("kind") == "playbook":
                        continue
                    suid = m.get("sync_uuid")
                    upd = m.get("updated_at") or ""
                    if not suid or not upd:
                        continue
                    cur_row = conn.execute("SELECT id, updated_at, deleted_at FROM memory_items WHERE sync_uuid = ?", (suid,)).fetchone()
                    if cur_row:
                        cur_upd = cur_row["updated_at"] or ""
                        if cur_upd > upd or (cur_upd == upd and (cur_row["deleted_at"] or not m.get("deleted_at"))):
                            continue
                        conn.execute(
                            """
                            UPDATE memory_items
                            SET owner_user_id=?, kind=?, list_name=?, title=?, content=?, tags=?, priority=?, is_pinned=?,
                                status=?, expires_at=?, updated_at=?, deleted_at=?, origin_site=?
                            WHERE id=?
                            """,
                            (m.get("owner_user_id"), m.get("kind", "fact"), m.get("list_name", ""), m.get("title", ""), m.get("content", ""), m.get("tags", ""), int(m.get("priority", 1)), int(m.get("is_pinned", 0)), m.get("status", "active"), m.get("expires_at"), upd, m.get("deleted_at"), m.get("origin_site", "moscow"), cur_row["id"]),
                        )
                    else:
                        conn.execute(
                            """
                            INSERT INTO memory_items(
                                owner_user_id, kind, list_name, title, content, tags, priority, is_pinned, status,
                                expires_at, created_at, updated_at, last_accessed_at, access_count,
                                sync_uuid, sync_scope, origin_site, deleted_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'shared', ?, ?)
                            """,
                            (m.get("owner_user_id"), m.get("kind", "fact"), m.get("list_name", ""), m.get("title", ""), m.get("content", ""), m.get("tags", ""), int(m.get("priority", 1)), int(m.get("is_pinned", 0)), m.get("status", "active"), m.get("expires_at"), m.get("created_at") or upd, upd, m.get("last_accessed_at") or upd, int(m.get("access_count", 0)), suid, m.get("origin_site", "moscow"), m.get("deleted_at")),
                        )
                    counts["memory_items"] += 1

                # 6. scheduled_jobs (только shared)
                for j in tables.get("scheduled_jobs") or []:
                    if j.get("sync_scope") != "shared":
                        continue
                    jid = j.get("id")
                    upd = j.get("updated_at") or ""
                    if not jid or not upd:
                        continue
                    cur_row = conn.execute("SELECT updated_at FROM scheduled_jobs WHERE id = ?", (jid,)).fetchone()
                    if cur_row and (cur_row["updated_at"] or "") >= upd:
                        continue
                    conn.execute(
                        """
                        INSERT INTO scheduled_jobs(
                            id, job_type, title, owner_user_id, cron_or_run_at, payload_json,
                            trigger_json, action_json, state_json, notify_channel, quiet_hours,
                            one_shot, enabled, status, last_run_at, next_run_at, last_status, last_error,
                            consecutive_errors, sync_scope, origin_site, created_at, updated_at, deleted_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'shared', ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            title=excluded.title, owner_user_id=excluded.owner_user_id, cron_or_run_at=excluded.cron_or_run_at,
                            trigger_json=excluded.trigger_json, action_json=excluded.action_json, state_json=excluded.state_json,
                            notify_channel=excluded.notify_channel, quiet_hours=excluded.quiet_hours, one_shot=excluded.one_shot,
                            enabled=excluded.enabled, status=excluded.status, last_run_at=excluded.last_run_at,
                            next_run_at=excluded.next_run_at, last_status=excluded.last_status, last_error=excluded.last_error,
                            consecutive_errors=excluded.consecutive_errors, updated_at=excluded.updated_at, deleted_at=excluded.deleted_at
                        """,
                        (jid, j.get("job_type", "once"), j.get("title", ""), j.get("owner_user_id"), j.get("cron_or_run_at", ""), j.get("payload_json", "{}"), j.get("trigger_json", "{}"), j.get("action_json", "{}"), j.get("state_json", "{}"), j.get("notify_channel", ""), j.get("quiet_hours", ""), int(j.get("one_shot", 0)), int(j.get("enabled", 1)), j.get("status", "active"), j.get("last_run_at"), j.get("next_run_at"), j.get("last_status", ""), j.get("last_error", ""), int(j.get("consecutive_errors", 0)), j.get("origin_site", "moscow"), j.get("created_at") or upd, upd, j.get("deleted_at")),
                    )
                    counts["scheduled_jobs"] += 1

                # 7. rich_results
                for rr in tables.get("rich_results") or []:
                    suid = rr.get("sync_uuid")
                    upd = rr.get("updated_at") or rr.get("created_at") or ""
                    if not suid or not upd:
                        continue
                    if conn.execute("SELECT 1 FROM rich_results WHERE sync_uuid = ?", (suid,)).fetchone():
                        continue
                    conn.execute(
                        """
                        INSERT INTO rich_results(kind, topic, query, html_text, plain_text, device_mac, sync_uuid, origin_site, created_at, updated_at, deleted_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (rr.get("kind", "web_search"), rr.get("topic", ""), rr.get("query", ""), rr.get("html_text", ""), rr.get("plain_text", ""), rr.get("device_mac", ""), suid, rr.get("origin_site", "moscow"), rr.get("created_at") or upd, upd, rr.get("deleted_at")),
                    )
                    counts["rich_results"] += 1

                # 8. tg_card_actions
                for tca in tables.get("tg_card_actions") or []:
                    aid = tca.get("id")
                    upd = tca.get("updated_at") or tca.get("created_at") or ""
                    if not aid or not upd:
                        continue
                    cur_row = conn.execute("SELECT updated_at FROM tg_card_actions WHERE id = ?", (aid,)).fetchone()
                    if cur_row and (cur_row["updated_at"] or "") >= upd:
                        continue
                    conn.execute(
                        """
                        INSERT INTO tg_card_actions(id, action_type, payload_json, owner_user_id, chat_id, status, origin_site, created_at, updated_at, expires_at, deleted_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at, deleted_at=excluded.deleted_at
                        """,
                        (aid, tca.get("action_type", ""), tca.get("payload_json", "{}"), tca.get("owner_user_id", "family"), tca.get("chat_id", ""), tca.get("status", "active"), tca.get("origin_site", "moscow"), tca.get("created_at") or upd, upd, tca.get("expires_at") or upd, tca.get("deleted_at")),
                    )
                    counts["tg_card_actions"] += 1

                # 9. dialogue_messages
                for dm in tables.get("dialogue_messages") or []:
                    suid = dm.get("sync_uuid")
                    upd = dm.get("updated_at") or dm.get("created_at") or ""
                    if not suid or not upd:
                        continue
                    if conn.execute("SELECT 1 FROM dialogue_messages WHERE sync_uuid = ?", (suid,)).fetchone():
                        continue
                    try:
                        conn.execute(
                            """
                            INSERT INTO dialogue_messages(channel, scope_id, external_msg_id, reply_to_msg_id, role, sender_name, text, is_ephemeral, sync_uuid, origin_site, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (dm.get("channel", "tg"), dm.get("scope_id", ""), dm.get("external_msg_id"), dm.get("reply_to_msg_id"), dm.get("role", "user"), dm.get("sender_name", ""), dm.get("text", ""), int(dm.get("is_ephemeral", 0)), suid, dm.get("origin_site", "moscow"), dm.get("created_at") or upd, upd),
                        )
                        counts["dialogue_messages"] += 1
                    except sqlite3.IntegrityError:
                        pass

                # 10. kv_store (только shared)
                for kv in tables.get("kv_store") or []:
                    k = kv.get("key")
                    upd = kv.get("updated_at") or ""
                    if not k or not upd or kv.get("sync_scope") != "shared":
                        continue
                    cur_row = conn.execute("SELECT updated_at FROM kv_store WHERE key = ?", (k,)).fetchone()
                    if cur_row and (cur_row["updated_at"] or "") >= upd:
                        continue
                    conn.execute(
                        """
                        INSERT INTO kv_store(key, value_json, sync_scope, origin_site, updated_at)
                        VALUES (?, ?, 'shared', ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, origin_site=excluded.origin_site, updated_at=excluded.updated_at
                        """,
                        (k, kv.get("value_json", "null"), kv.get("origin_site", "moscow"), upd),
                    )
                    counts["kv_store"] += 1

                conn.commit()
                return counts
            finally:
                conn.close()
