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

class ProvidersRepoMixin:
    def _row_to_provider(
        self, conn: sqlite3.Connection, row: sqlite3.Row, *, mask_secrets: bool = True
    ) -> Dict[str, Any]:
        pid = row["id"]
        cfg = json.loads(row["config_json"] or "{}")
        cached_tools = json.loads(row["cached_tools_json"] or "[]")
        acc_rows = conn.execute(
            """
            SELECT pa.*, u.name AS owner_user_name
            FROM provider_accounts pa
            LEFT JOIN users u ON u.id = pa.owner_user_id
            WHERE pa.provider_id = ? AND pa.deleted_at IS NULL
            ORDER BY pa.created_at ASC, pa.label ASC
            """,
            (pid,),
        ).fetchall()
        accounts: List[Dict[str, Any]] = []
        for a in acc_rows:
            creds = json.loads(a["credentials_json"] or "{}")
            settings = json.loads(a["settings_json"] or "{}")
            accounts.append(
                {
                    "id": a["id"],
                    "provider_id": a["provider_id"],
                    "owner_user_id": a["owner_user_id"],
                    "owner_user_name": a["owner_user_name"] or "Общий (Дом)",
                    "label": a["label"],
                    "credentials": _mask_dict(creds) if mask_secrets else creds,
                    "settings": settings,
                    "enabled": bool(a["enabled"]),
                    "status": a["status"] or "idle",
                    "last_error": a["last_error"] or "",
                    "created_at": a["created_at"],
                    "updated_at": a["updated_at"],
                }
            )
        return {
            "id": pid,
            "kind": row["kind"],
            "title": row["title"],
            "description": row["description"] or "",
            "enabled": bool(row["enabled"]),
            "config": _mask_dict(cfg) if mask_secrets else cfg,
            "cached_tools": cached_tools,
            "last_sync_at": row["last_sync_at"],
            "status": row["status"] or "idle",
            "last_error": row["last_error"] or "",
            "sync_scope": row["sync_scope"] if "sync_scope" in row.keys() and row["sync_scope"] else resolve_provider_sync_scope(pid, row["kind"], cfg),
            "accounts": accounts,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_providers(self, *, mask_secrets: bool = True, enabled_only: bool = False) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                sql = "SELECT * FROM tool_providers"
                if enabled_only:
                    sql += " WHERE enabled = 1"
                sql += " ORDER BY CASE kind WHEN 'builtin' THEN 0 ELSE 1 END, created_at ASC, title ASC"
                rows = conn.execute(sql).fetchall()
                return [self._row_to_provider(conn, r, mask_secrets=mask_secrets) for r in rows]
            finally:
                conn.close()

    def get_provider(self, provider_id: str, *, mask_secrets: bool = False) -> Optional[Dict[str, Any]]:
        pid = (provider_id or "").strip()
        if not pid:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM tool_providers WHERE id = ?", (pid,)).fetchone()
                return self._row_to_provider(conn, row, mask_secrets=mask_secrets) if row else None
            finally:
                conn.close()

    def upsert_provider(
        self,
        *,
        provider_id: Optional[str] = None,
        kind: str,
        title: str,
        description: str = "",
        enabled: Optional[bool] = None,
        config: Optional[Dict[str, Any]] = None,
        cached_tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        clean_kind = (kind or "").strip()
        if clean_kind not in ("builtin", "mcp_http", "mcp_stdio", "llm_delegate", "agy_agent"):
            raise ValueError(f"Unsupported provider kind: {clean_kind}")
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Название провайдера не может быть пустым")
        pid = (provider_id or "").strip()
        if not pid:
            if clean_kind.startswith("mcp"):
                prefix = "mcp"
            elif clean_kind == "llm_delegate":
                prefix = "llm"
            elif clean_kind == "agy_agent":
                prefix = "agent"
            else:
                prefix = "custom"
            pid = f"{prefix}.{_slugify(clean_title, prefix=prefix)}"
        now = _now_iso()

        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM tool_providers WHERE id = ?", (pid,)).fetchone()
                if row:
                    old_cfg = json.loads(row["config_json"] or "{}")
                    merged_cfg = _merge_preserving_secrets(old_cfg, config) if config is not None else old_cfg
                    new_enabled = int(bool(enabled)) if enabled is not None else row["enabled"]
                    tools_json = (
                        json.dumps(cached_tools, ensure_ascii=False)
                        if cached_tools is not None
                        else row["cached_tools_json"]
                    )
                    sc = resolve_provider_sync_scope(pid, clean_kind, merged_cfg)
                    conn.execute(
                        """
                        UPDATE tool_providers
                        SET title = ?, description = ?, enabled = ?, config_json = ?, cached_tools_json = ?, sync_scope = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            clean_title,
                            description if description is not None else (row["description"] or ""),
                            new_enabled,
                            json.dumps(merged_cfg, ensure_ascii=False),
                            tools_json,
                            sc,
                            now,
                            pid,
                        ),
                    )
                else:
                    clean_cfg = _merge_preserving_secrets({}, config)
                    tools_json = json.dumps(cached_tools or [], ensure_ascii=False)
                    sc = resolve_provider_sync_scope(pid, clean_kind, clean_cfg)
                    conn.execute(
                        """
                        INSERT INTO tool_providers(
                            id, kind, title, description, enabled, config_json, cached_tools_json, sync_scope, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?)
                        """,
                        (
                            pid,
                            clean_kind,
                            clean_title,
                            description or "",
                            int(bool(enabled)) if enabled is not None else 1,
                            json.dumps(clean_cfg, ensure_ascii=False),
                            tools_json,
                            sc,
                            now,
                            now,
                        ),
                    )
                conn.commit()
                updated = conn.execute("SELECT * FROM tool_providers WHERE id = ?", (pid,)).fetchone()
                return self._row_to_provider(conn, updated, mask_secrets=True)
            finally:
                conn.close()

    def set_provider_enabled(self, provider_id: str, enabled: bool) -> bool:
        pid = (provider_id or "").strip()
        if not pid:
            return False
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE tool_providers SET enabled = ?, updated_at = ? WHERE id = ?",
                    (int(bool(enabled)), now, pid),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def delete_provider(self, provider_id: str) -> bool:
        pid = (provider_id or "").strip()
        if not pid:
            return False
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT kind FROM tool_providers WHERE id = ?", (pid,)).fetchone()
                if not row:
                    return False
                if row["kind"] == "builtin":
                    raise ValueError("Встроенные плагины нельзя удалять — их можно только отключить")
                cur = conn.execute("DELETE FROM tool_providers WHERE id = ?", (pid,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def upsert_provider_account(
        self,
        *,
        provider_id: str,
        label: str,
        owner_user_id: Optional[str] = None,
        credentials: Optional[Dict[str, Any]] = None,
        settings: Optional[Dict[str, Any]] = None,
        account_id: Optional[str] = None,
        enabled: bool = True,
    ) -> Dict[str, Any]:
        pid = (provider_id or "").strip()
        clean_label = (label or "").strip()
        if not pid or not clean_label:
            raise ValueError("provider_id и label обязательны")
        owner = (owner_user_id or "").strip().lower() or None
        aid = (account_id or "").strip() or f"acc_{uuid.uuid4().hex[:10]}"
        now = _now_iso()

        with self._lock:
            conn = self._connect()
            try:
                prov = conn.execute("SELECT id, kind, config_json, sync_scope FROM tool_providers WHERE id = ?", (pid,)).fetchone()
                if not prov:
                    raise ValueError(f"Провайдер '{pid}' не найден")
                acc_scope = prov["sync_scope"] or resolve_provider_sync_scope(pid, prov["kind"])
                if owner:
                    u = conn.execute("SELECT id FROM users WHERE id = ? AND deleted_at IS NULL", (owner,)).fetchone()
                    if not u:
                        raise ValueError(f"Пользователь '{owner}' не найден")

                existing = conn.execute("SELECT * FROM provider_accounts WHERE id = ?", (aid,)).fetchone()
                if existing:
                    old_creds = json.loads(existing["credentials_json"] or "{}")
                    merged_creds = _merge_preserving_secrets(old_creds, credentials)
                    merged_settings = (
                        dict(settings) if settings is not None else json.loads(existing["settings_json"] or "{}")
                    )
                    conn.execute(
                        """
                        UPDATE provider_accounts
                        SET owner_user_id = ?, label = ?, credentials_json = ?, settings_json = ?, enabled = ?, sync_scope = ?, deleted_at = NULL, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            owner,
                            clean_label,
                            json.dumps(merged_creds, ensure_ascii=False),
                            json.dumps(merged_settings, ensure_ascii=False),
                            int(bool(enabled)),
                            acc_scope,
                            now,
                            aid,
                        ),
                    )
                else:
                    clean_creds = _merge_preserving_secrets({}, credentials)
                    clean_settings = dict(settings or {})
                    conn.execute(
                        """
                        INSERT INTO provider_accounts(
                            id, provider_id, owner_user_id, label, credentials_json, settings_json, enabled, sync_scope, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'idle', ?, ?)
                        """,
                        (
                            aid,
                            pid,
                            owner,
                            clean_label,
                            json.dumps(clean_creds, ensure_ascii=False),
                            json.dumps(clean_settings, ensure_ascii=False),
                            int(bool(enabled)),
                            acc_scope,
                            now,
                            now,
                        ),
                    )
                conn.commit()
                row = conn.execute(
                    """
                    SELECT pa.*, u.name AS owner_user_name
                    FROM provider_accounts pa
                    LEFT JOIN users u ON u.id = pa.owner_user_id
                    WHERE pa.id = ?
                    """,
                    (aid,),
                ).fetchone()
                creds = json.loads(row["credentials_json"] or "{}")
                return {
                    "id": row["id"],
                    "provider_id": row["provider_id"],
                    "owner_user_id": row["owner_user_id"],
                    "owner_user_name": row["owner_user_name"] or "Общий (Дом)",
                    "label": row["label"],
                    "credentials": _mask_dict(creds),
                    "settings": json.loads(row["settings_json"] or "{}"),
                    "enabled": bool(row["enabled"]),
                    "status": row["status"] or "idle",
                    "last_error": row["last_error"] or "",
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
            finally:
                conn.close()

    def delete_provider_account(self, account_id: str) -> bool:
        aid = (account_id or "").strip()
        if not aid:
            return False
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE provider_accounts SET enabled = 0, deleted_at = ?, updated_at = ? WHERE id = ? AND deleted_at IS NULL",
                    (now, now, aid),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def get_provider_account(self, account_id: str, *, mask_secrets: bool = False) -> Optional[Dict[str, Any]]:
        aid = (account_id or "").strip()
        if not aid:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT pa.*, u.name AS owner_user_name
                    FROM provider_accounts pa
                    LEFT JOIN users u ON u.id = pa.owner_user_id
                    WHERE pa.id = ?
                    """,
                    (aid,),
                ).fetchone()
                if not row:
                    return None
                creds = json.loads(row["credentials_json"] or "{}")
                return {
                    "id": row["id"],
                    "provider_id": row["provider_id"],
                    "owner_user_id": row["owner_user_id"],
                    "owner_user_name": row["owner_user_name"] or "Общий (Дом)",
                    "label": row["label"],
                    "credentials": _mask_dict(creds) if mask_secrets else creds,
                    "settings": json.loads(row["settings_json"] or "{}"),
                    "enabled": bool(row["enabled"]),
                    "status": row["status"] or "idle",
                    "last_error": row["last_error"] or "",
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
            finally:
                conn.close()

    def update_provider_account_status(
        self,
        account_id: str,
        status: str,
        last_error: str = "",
        extra_credentials: Optional[Dict[str, Any]] = None,
    ) -> bool:
        aid = (account_id or "").strip()
        if not aid:
            return False
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT credentials_json FROM provider_accounts WHERE id = ?", (aid,)).fetchone()
                if not row:
                    return False
                creds = json.loads(row["credentials_json"] or "{}")
                if extra_credentials:
                    creds.update(extra_credentials)
                conn.execute(
                    """
                    UPDATE provider_accounts
                    SET status = ?, last_error = ?, credentials_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status or "idle", (last_error or "")[:500], json.dumps(creds, ensure_ascii=False), now, aid),
                )
                conn.commit()
                return True
            finally:
                conn.close()

    def log_tool_call(
        self,
        *,
        tool_name: str,
        provider_id: str = "",
        speaker_user_id: str = "",
        device_mac: str = "",
        args_preview: str = "",
        status: str = "ok",
        duration_ms: int = 0,
        error: str = "",
    ) -> None:
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO tool_audit_log(
                        ts, provider_id, tool_name, speaker_user_id, device_mac, args_preview, status, duration_ms, error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        provider_id or "",
                        tool_name,
                        speaker_user_id or "",
                        device_mac or "",
                        (args_preview or "")[:240],
                        status,
                        int(duration_ms),
                        (error or "")[:300],
                    ),
                )
                # Оставляем последние 500 записей
                conn.execute(
                    """
                    DELETE FROM tool_audit_log
                    WHERE id NOT IN (
                        SELECT id FROM tool_audit_log ORDER BY id DESC LIMIT 500
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def list_audit_log(self, limit: int = 50) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(int(limit or 50), 500))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM tool_audit_log ORDER BY id DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()
