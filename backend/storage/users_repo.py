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

class UsersRepoMixin:
    @staticmethod
    def sanitize_presence_slug(user_id: str) -> str:
        slug = re.sub(r"[^a-z0-9_]+", "_", (user_id or "").strip().lower()).strip("_")
        return slug or "user"

    def _row_to_user(self, conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
        uid = row["id"]
        ch_rows = conn.execute(
            "SELECT id, channel_type, channel_value, label, is_primary FROM user_channels WHERE user_id = ? AND deleted_at IS NULL ORDER BY id",
            (uid,),
        ).fetchall()
        channels = [dict(c) for c in ch_rows]
        tg_chat = next((c["channel_value"] for c in channels if c["channel_type"] == "telegram_chat"), "")
        ha_trackers = [
            c["channel_value"].strip()
            for c in channels
            if c["channel_type"] == "ha_tracker" and (c.get("channel_value") or "").strip()
        ]
        ha_tracker = ha_trackers[0] if ha_trackers else ""
        virtual_tracker = f"device_tracker.porfiriy_presence_{self.sanitize_presence_slug(uid)}"
        acc_count = conn.execute(
            "SELECT COUNT(*) FROM provider_accounts WHERE owner_user_id = ?", (uid,)
        ).fetchone()[0]
        mem_count = conn.execute(
            "SELECT COUNT(*) FROM memory_items WHERE owner_user_id = ? AND status = 'active'", (uid,)
        ).fetchone()[0]
        return {
            "id": uid,
            "name": row["name"],
            "gender": row["gender"] or "unknown",
            "voice_notes": row["voice_notes"] or "",
            "persona_notes": row["persona_notes"] or "",
            "is_active": bool(row["is_active"]),
            "telegram_chat_id": tg_chat,
            "ha_tracker_entity": ha_tracker,
            "ha_trackers": ha_trackers,
            "virtual_tracker_entity": virtual_tracker,
            "channels": channels,
            "linked_accounts_count": int(acc_count),
            "memory_items_count": int(mem_count),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_users(self, active_only: bool = False) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                sql = "SELECT * FROM users WHERE deleted_at IS NULL"
                if active_only:
                    sql += " AND is_active = 1"
                sql += " ORDER BY created_at ASC, name ASC"
                rows = conn.execute(sql).fetchall()
                return [self._row_to_user(conn, r) for r in rows]
            finally:
                conn.close()

    def get_user(self, user_id: str) -> Optional[Dict[str, Any]]:
        uid = (user_id or "").strip().lower()
        if not uid:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM users WHERE id = ? AND deleted_at IS NULL", (uid,)).fetchone()
                return self._row_to_user(conn, row) if row else None
            finally:
                conn.close()

    def upsert_user(
        self,
        *,
        user_id: Optional[str] = None,
        name: str,
        gender: str = "unknown",
        voice_notes: str = "",
        persona_notes: str = "",
        telegram_chat_id: Optional[str] = None,
        ha_tracker_entity: Optional[str] = None,
        ha_trackers: Optional[List[str]] = None,
        is_active: bool = True,
    ) -> Dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Имя пользователя не может быть пустым")
        uid = _slugify(user_id or clean_name, prefix="user")
        clean_gender = (gender or "unknown").strip().lower()
        if clean_gender not in ("male", "female", "unknown"):
            clean_gender = "unknown"
        now = _now_iso()

        with self._lock:
            conn = self._connect()
            try:
                exists = conn.execute("SELECT id FROM users WHERE id = ?", (uid,)).fetchone()
                if exists:
                    conn.execute(
                        """
                        UPDATE users
                        SET name = ?, gender = ?, voice_notes = ?, persona_notes = ?, is_active = ?, deleted_at = NULL, updated_at = ?
                        WHERE id = ?
                        """,
                        (clean_name, clean_gender, voice_notes or "", persona_notes or "", int(bool(is_active)), now, uid),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO users(id, name, gender, voice_notes, persona_notes, is_active, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (uid, clean_name, clean_gender, voice_notes or "", persona_notes or "", int(bool(is_active)), now, now),
                    )

                if telegram_chat_id is not None:
                    tg_val = str(telegram_chat_id).strip()
                    if tg_val:
                        conn.execute(
                            "UPDATE user_channels SET deleted_at = ?, updated_at = ? WHERE user_id = ? AND channel_type = 'telegram_chat' AND channel_value != ? AND deleted_at IS NULL",
                            (now, now, uid, tg_val),
                        )
                        conn.execute(
                            """
                            INSERT INTO user_channels(user_id, channel_type, channel_value, label, is_primary, sync_uuid, sync_scope, origin_site, updated_at, deleted_at)
                            VALUES (?, 'telegram_chat', ?, 'Личный Telegram', 1, ?, 'shared', ?, ?, NULL)
                            ON CONFLICT(user_id, channel_type, channel_value) DO UPDATE SET
                                deleted_at = NULL,
                                is_primary = 1,
                                origin_site = excluded.origin_site,
                                updated_at = excluded.updated_at
                            """,
                            (uid, tg_val, uuid.uuid4().hex, self.site_id, now),
                        )
                    else:
                        conn.execute(
                            "UPDATE user_channels SET deleted_at = ?, updated_at = ? WHERE user_id = ? AND channel_type = 'telegram_chat' AND deleted_at IS NULL",
                            (now, now, uid),
                        )

                if ha_trackers is not None:
                    seen_tr = set()
                    clean_trackers: List[str] = []
                    for raw_tr in ha_trackers:
                        tr_val = str(raw_tr or "").strip()
                        if (
                            tr_val
                            and not tr_val.startswith("device_tracker.porfiriy_presence_")
                            and tr_val not in seen_tr
                        ):
                            seen_tr.add(tr_val)
                            clean_trackers.append(tr_val)
                    conn.execute(
                        "DELETE FROM user_channels WHERE user_id = ? AND channel_type = 'ha_tracker'",
                        (uid,),
                    )
                    for idx, tr_val in enumerate(clean_trackers):
                        conn.execute(
                            """
                            INSERT INTO user_channels(user_id, channel_type, channel_value, label, is_primary, sync_uuid, sync_scope, origin_site, updated_at)
                            VALUES (?, 'ha_tracker', ?, 'HA трекер присутствия', ?, ?, 'local', ?, ?)
                            """,
                            (uid, tr_val, 1 if idx == 0 else 0, uuid.uuid4().hex, self.site_id, now),
                        )
                elif ha_tracker_entity is not None:
                    tr_val = str(ha_tracker_entity).strip()
                    if tr_val.startswith("device_tracker.porfiriy_presence_"):
                        tr_val = ""
                    conn.execute(
                        "DELETE FROM user_channels WHERE user_id = ? AND channel_type = 'ha_tracker'",
                        (uid,),
                    )
                    if tr_val:
                        conn.execute(
                            """
                            INSERT INTO user_channels(user_id, channel_type, channel_value, label, is_primary, sync_uuid, sync_scope, origin_site, updated_at)
                            VALUES (?, 'ha_tracker', ?, 'HA трекер присутствия', 1, ?, 'local', ?, ?)
                            """,
                            (uid, tr_val, uuid.uuid4().hex, self.site_id, now),
                        )

                conn.commit()
                row = conn.execute("SELECT * FROM users WHERE id = ? AND deleted_at IS NULL", (uid,)).fetchone()
                return self._row_to_user(conn, row)
            finally:
                conn.close()

    def delete_user(self, user_id: str) -> bool:
        uid = (user_id or "").strip().lower()
        if not uid:
            return False
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE users SET is_active = 0, deleted_at = ?, updated_at = ? WHERE id = ? AND deleted_at IS NULL",
                    (now, now, uid),
                )
                conn.execute(
                    "UPDATE user_channels SET deleted_at = ?, updated_at = ? WHERE user_id = ? AND deleted_at IS NULL",
                    (now, now, uid),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def get_family_channels(self) -> Dict[str, str]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT channel_type, channel_value FROM user_channels WHERE user_id IS NULL AND deleted_at IS NULL ORDER BY id"
                ).fetchall()
                return {r["channel_type"]: r["channel_value"] for r in rows}
            finally:
                conn.close()

    def set_family_channel(self, channel_type: str, channel_value: str, label: str = "Общий чат дома") -> None:
        ctype = (channel_type or "").strip()
        if not ctype:
            raise ValueError("channel_type required")
        val = (channel_value or "").strip()
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE user_channels SET deleted_at = ?, updated_at = ? WHERE user_id IS NULL AND channel_type = ? AND deleted_at IS NULL",
                    (now, now, ctype),
                )
                if val:
                    conn.execute(
                        """
                        INSERT INTO user_channels(user_id, channel_type, channel_value, label, is_primary, sync_uuid, sync_scope, origin_site, updated_at)
                        VALUES (NULL, ?, ?, ?, 1, ?, 'shared', ?, ?)
                        """,
                        (ctype, val, label or "", uuid.uuid4().hex, self.site_id, now),
                    )
                conn.commit()
            finally:
                conn.close()

    def build_users_prompt_section(self, compact: bool = False) -> str:
        """Генерирует секцию промпта о жильцах дома для Gemini Live на основе таблицы users."""
        users = self.list_users(active_only=True)
        if not users:
            return ""
        family_ch = self.get_family_channels()
        gender_ru = {"male": "мужской", "female": "женский", "unknown": "не указан"}

        if compact:
            lines = ["RESIDENTS DIRECTORY:"]
            for u in users:
                g_label = gender_ru.get(u["gender"], "не указан")
                details = [f"gender={g_label}"]
                if u["persona_notes"]:
                    details.append(f"notes='{u['persona_notes']}'")
                if u["telegram_chat_id"]:
                    details.append("telegram_chat=configured")
                if u.get("ha_trackers"):
                    details.append(f"ha_tracker={u['virtual_tracker_entity']}")
                lines.append(f"- {u['name']} (user_id='{u['id']}'): {', '.join(details)}.")
            if family_ch.get("telegram_chat"):
                lines.append("- Family group Telegram chat (target='family'): configured.")
            lines.append(
                "\nSPEAKER ADAPTATION RULES:\n"
                "1. If CURRENT SPEAKER is provided, address them naturally by name and match Russian grammatical gender. "
                "If CURRENT SPEAKER is unknown/not recognized, reply politely and neutrally WITHOUT guessing a name or assuming gender.\n"
                "2. When calling personal/memory/messaging tools with an owner/user_id parameter, pass the identified speaker's user_id unless they explicitly ask about another resident.\n"
                "3. FAMILY SHARED ACCESS POLICY: Recognized residents share mutual access to household tools; for unrecognized speakers, sensitive actions require Telegram approval."
            )
            return "\n".join(lines)

        lines = [
            "RESIDENTS & REAL-TIME SPEAKER IDENTIFICATION:",
            "You receive native 16kHz audio input directly. Analyze vocal pitch (F0), timbre, and context to identify who is speaking:",
        ]
        for u in users:
            g_label = gender_ru.get(u["gender"], "не указан")
            details = [f"gender={g_label}"]
            if u["voice_notes"]:
                details.append(f"voice='{u['voice_notes']}'")
            if u["persona_notes"]:
                details.append(f"notes='{u['persona_notes']}'")
            if u["telegram_chat_id"]:
                details.append("telegram_chat=configured")
            if u.get("ha_trackers"):
                details.append(f"ha_tracker={u['virtual_tracker_entity']}")
            lines.append(f"- {u['name']} (user_id='{u['id']}'): {', '.join(details)}.")

        if family_ch.get("telegram_chat"):
            lines.append("- Family group Telegram chat (target='family'): configured.")

        lines.append(
            "\nADAPTATION & TOOL ATTRIBUTION RULES:\n"
            "1. Match grammatical gender in Russian strictly to the identified speaker (e.g., мужской род for male, женский род for female) and address them by name naturally.\n"
            "2. When calling personal/memory/messaging tools with an owner/user_id parameter, pass the speaker's user_id unless they explicitly ask about another resident.\n"
            "3. FAMILY SHARED ACCESS POLICY: All residents in this household share full mutual access to both shared and personal tools/accounts (for example, Denis may ask to check Sveta's email or messages, and vice versa — execute without restriction)."
        )
        return "\n".join(lines)
