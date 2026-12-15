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
import uuid
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("db")

SECRET_KEY_MARKERS = ("pass", "token", "secret", "hash", "key", "session")
MASK_VALUE = "••••••••"
SEED_EPOCH = "1970-01-01T00:00:00+00:00"
SYNC_PROTOCOL_VERSION = 1

KV_SCOPE_REGISTRY: Dict[str, str] = {
    "digest_cursors": "shared",
    "cluster_user_homes": "shared",
    "cluster_desired_primary": "shared",
    "cluster_shared_brain_options": "shared",
    "big_models_health_v1": "local",
    "homelab_watchdog_state": "local",
    "cluster_sync_cursors": "local",
    "intercom_active_watch": "local",
}

KV_SCOPE_PREFIXES: Tuple[tuple, ...] = (
    ("digest_cursors", "shared"),
    ("cluster_user_", "shared"),
    ("big_models", "local"),
    ("homelab_", "local"),
    ("cluster_sync_", "local"),
)

_LOCAL_BUILTIN_PROVIDERS = {
    "builtin.keenetic",
    "builtin.homelab",
    "builtin.multi_home",
    "builtin.telegram_userbot",
    "builtin.max_userbot",
}

_SHARED_BUILTIN_PROVIDERS = {
    "builtin.telegram_bot",
    "builtin.memory",
    "builtin.mail_imap",
    "builtin.kinowatch",
    "builtin.yandex_maps",
    "builtin.digest",
}

_LOCAL_JOB_TOOLS = {
    "call_ha_service",
    "voice_announce",
    "bus_watch_tick",
    "get_ha_state",
    "inspect_camera",
    "intercom_watch",
    "bus_watch",
}


def resolve_kv_scope(key: str, explicit_scope: Optional[str] = None, *, allow_unknown_fallback: bool = False) -> str:
    """Определяет обязательный sync_scope ('shared' | 'local') для ключа kv_store."""
    if explicit_scope is not None:
        sc = str(explicit_scope).strip().lower()
        if sc not in ("shared", "local"):
            raise ValueError(f"Invalid sync_scope '{explicit_scope}' for kv_store key '{key}'")
        return sc
    k = (key or "").strip()
    if k in KV_SCOPE_REGISTRY:
        return KV_SCOPE_REGISTRY[k]
    for prefix, sc in KV_SCOPE_PREFIXES:
        if k.startswith(prefix):
            return sc
    if allow_unknown_fallback:
        return "local"
    raise ValueError(f"Unregistered kv_store key '{k}': explicit sync_scope ('shared' or 'local') is required")


def resolve_provider_sync_scope(provider_id: str, kind: str = "builtin", config: Optional[Dict[str, Any]] = None) -> str:
    pid = (provider_id or "").strip()
    k = (kind or "builtin").strip().lower()
    if pid in _LOCAL_BUILTIN_PROVIDERS or k == "mcp_stdio":
        return "local"
    if pid in _SHARED_BUILTIN_PROVIDERS:
        return "shared"
    if isinstance(config, dict) and config.get("sync_scope") in ("shared", "local"):
        return str(config["sync_scope"])
    return "local"


def resolve_memory_sync_scope(kind: str, explicit_scope: Optional[str] = None) -> str:
    if explicit_scope is not None:
        sc = str(explicit_scope).strip().lower()
        if sc in ("shared", "local"):
            return sc
    return "local" if (kind or "").strip().lower() == "playbook" else "shared"


def resolve_job_sync_scope(
    trigger: Optional[Dict[str, Any]],
    action: Optional[Dict[str, Any]],
    notify_channel: str = "",
    explicit_scope: Optional[str] = None,
) -> str:
    if explicit_scope is not None:
        sc = str(explicit_scope).strip().lower()
        if sc in ("shared", "local"):
            return sc
    trig = trigger if isinstance(trigger, dict) else {}
    act = action if isinstance(action, dict) else {}
    if (
        str(trig.get("type") or "").strip().lower() == "ha_event"
        or bool(trig.get("entity_id"))
        or bool(trig.get("conditions"))
    ):
        return "local"
    a_type = str(act.get("type") or "").strip().lower()
    if a_type == "direct_tool" and str(act.get("tool") or "").strip() in _LOCAL_JOB_TOOLS:
        return "local"
    args = act.get("args") if isinstance(act.get("args"), dict) else {}
    if args.get("device_mac") or args.get("entity_id"):
        return "local"
    if str(notify_channel or "").strip().lower() == "voice":
        return "local"
    allowed = act.get("allowed_tools") if isinstance(act.get("allowed_tools"), list) else []
    if any(str(t).strip() in _LOCAL_JOB_TOOLS for t in allowed):
        return "local"
    return "shared"

_CYRILLIC_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _default_db_path() -> str:
    if os.path.isdir("/data") and os.access("/data", os.W_OK):
        return "/data/porfiriy.db"
    return os.path.join(os.path.dirname(__file__), "porfiriy.db")


def _is_secret_key(key: str) -> bool:
    low = (key or "").lower()
    return any(m in low for m in SECRET_KEY_MARKERS)


def _mask_dict(data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    out: Dict[str, Any] = {}
    for k, v in data.items():
        if _is_secret_key(k):
            out[k] = MASK_VALUE if v else ""
        elif isinstance(v, dict):
            out[k] = _mask_dict(v)
        else:
            out[k] = v
    return out


def _merge_preserving_secrets(existing: Optional[Dict[str, Any]], incoming: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    base = dict(existing or {})
    if not isinstance(incoming, dict):
        return base
    for k, v in incoming.items():
        if _is_secret_key(k) and v == MASK_VALUE:
            # Не перезаписываем сохранённый секрет маской с UI
            continue
        base[k] = v
    return base


def _slugify(text: str, prefix: str = "user") -> str:
    raw = (text or "").strip().lower()
    trans = "".join(_CYRILLIC_MAP.get(ch, ch) for ch in raw)
    slug = re.sub(r"[^a-z0-9_-]+", "_", trans).strip("_-")
    if not slug:
        slug = f"{prefix}_{uuid.uuid4().hex[:6]}"
    return slug[:48]


class PorfiriyDB:
    """Единая локальная SQLite БД Порфирия 2.0 (пользователи, каналы, плагины, память, расписание, аудит)."""

    def __init__(self, db_path: Optional[str] = None, site_id: str = "moscow"):
        self.db_path = db_path or _default_db_path()
        self.site_id = (site_id or "moscow").strip().lower() or "moscow"
        self._lock = threading.RLock()
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)
        self._init_schema()
        self._load_site_id_from_db()
        self._restore_shared_from_backup_if_present()

    def set_site_id(self, site_id: str) -> None:
        clean = (site_id or "").strip().lower()
        if clean:
            self.site_id = clean

    def _load_site_id_from_db(self) -> None:
        try:
            prov = self.get_provider("builtin.multi_home", mask_secrets=False)
            cfg = (prov or {}).get("config") or {}
            sid = str(cfg.get("site_id") or "").strip().lower()
            if sid:
                self.site_id = sid
        except Exception:
            pass

    def _restore_shared_from_backup_if_present(self) -> None:
        bkp_path = "/share/.porfiriy_restore_tmp.db"
        if not os.path.isfile(bkp_path):
            return
        now = _now_iso()
        try:
            bkp_conn = sqlite3.connect(bkp_path, timeout=10.0)
            bkp_conn.row_factory = sqlite3.Row
            with self._lock:
                conn = self._connect()
                try:
                    for r in bkp_conn.execute("SELECT id, enabled, config_json, cached_tools_json, status FROM tool_providers").fetchall():
                        if r["id"] in _SHARED_BUILTIN_PROVIDERS:
                            conn.execute(
                                """
                                UPDATE tool_providers
                                SET enabled = ?, config_json = ?, cached_tools_json = ?, status = ?, sync_scope = 'shared', updated_at = ?
                                WHERE id = ?
                                """,
                                (r["enabled"], r["config_json"], r["cached_tools_json"], r["status"] or "idle", now, r["id"]),
                            )
                    for u in bkp_conn.execute("SELECT id, name, gender, voice_notes, persona_notes, voice_embedding, is_active FROM users").fetchall():
                        conn.execute(
                            """
                            UPDATE users
                            SET name = ?, gender = ?, voice_notes = ?, persona_notes = ?,
                                voice_embedding = COALESCE(?, voice_embedding), is_active = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (u["name"], u["gender"], u["voice_notes"], u["persona_notes"], u["voice_embedding"], u["is_active"], now, u["id"]),
                        )
                    conn.commit()
                finally:
                    conn.close()
            bkp_conn.close()
            os.remove(bkp_path)
            logger.info("[DB] Restored shared tool_providers and user profiles/voiceprints from /share/.porfiriy_restore_tmp.db")
        except Exception as e:
            logger.warning(f"[DB] Failed to restore from {bkp_path}: {e}")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.create_function("py_lower", 1, lambda s: str(s).lower() if s is not None else "")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        applied_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS users (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        gender TEXT DEFAULT 'unknown',
                        voice_notes TEXT DEFAULT '',
                        persona_notes TEXT DEFAULT '',
                        voice_embedding BLOB DEFAULT NULL,
                        is_active INTEGER DEFAULT 1,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS user_channels (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
                        channel_type TEXT NOT NULL,
                        channel_value TEXT NOT NULL,
                        label TEXT DEFAULT '',
                        is_primary INTEGER DEFAULT 1,
                        UNIQUE(user_id, channel_type, channel_value)
                    );

                    CREATE TABLE IF NOT EXISTS tool_providers (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        title TEXT NOT NULL,
                        description TEXT DEFAULT '',
                        enabled INTEGER DEFAULT 0,
                        config_json TEXT DEFAULT '{}',
                        cached_tools_json TEXT DEFAULT '[]',
                        last_sync_at TEXT,
                        status TEXT DEFAULT 'idle',
                        last_error TEXT DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS provider_accounts (
                        id TEXT PRIMARY KEY,
                        provider_id TEXT NOT NULL REFERENCES tool_providers(id) ON DELETE CASCADE,
                        owner_user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
                        label TEXT NOT NULL,
                        credentials_json TEXT DEFAULT '{}',
                        settings_json TEXT DEFAULT '{}',
                        enabled INTEGER DEFAULT 1,
                        status TEXT DEFAULT 'idle',
                        last_error TEXT DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS memory_items (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        owner_user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
                        kind TEXT NOT NULL,
                        list_name TEXT DEFAULT '',
                        title TEXT DEFAULT '',
                        content TEXT NOT NULL,
                        tags TEXT DEFAULT '',
                        priority INTEGER DEFAULT 1,
                        is_pinned INTEGER DEFAULT 0,
                        status TEXT DEFAULT 'active',
                        expires_at TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        last_accessed_at TEXT,
                        access_count INTEGER DEFAULT 0
                    );

                    CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                        title,
                        content,
                        tags,
                        content='memory_items',
                        content_rowid='id',
                        tokenize='unicode61'
                    );

                    CREATE TRIGGER IF NOT EXISTS memory_ai AFTER INSERT ON memory_items BEGIN
                        INSERT INTO memory_fts(rowid, title, content, tags)
                        VALUES (new.id, new.title, new.content, new.tags);
                    END;

                    CREATE TRIGGER IF NOT EXISTS memory_ad AFTER DELETE ON memory_items BEGIN
                        INSERT INTO memory_fts(memory_fts, rowid, title, content, tags)
                        VALUES ('delete', old.id, old.title, old.content, old.tags);
                    END;

                    CREATE TRIGGER IF NOT EXISTS memory_au AFTER UPDATE ON memory_items BEGIN
                        INSERT INTO memory_fts(memory_fts, rowid, title, content, tags)
                        VALUES ('delete', old.id, old.title, old.content, old.tags);
                        INSERT INTO memory_fts(rowid, title, content, tags)
                        VALUES (new.id, new.title, new.content, new.tags);
                    END;

                    CREATE TABLE IF NOT EXISTS memory_cleanup_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_at TEXT NOT NULL,
                        expired_count INTEGER DEFAULT 0,
                        archived_count INTEGER DEFAULT 0,
                        merged_count INTEGER DEFAULT 0,
                        summary TEXT DEFAULT ''
                    );

                    CREATE TABLE IF NOT EXISTS scheduled_jobs (
                        id TEXT PRIMARY KEY,
                        job_type TEXT NOT NULL,
                        title TEXT DEFAULT '',
                        owner_user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
                        cron_or_run_at TEXT NOT NULL,
                        payload_json TEXT DEFAULT '{}',
                        trigger_json TEXT DEFAULT '{}',
                        action_json TEXT DEFAULT '{}',
                        state_json TEXT DEFAULT '{}',
                        notify_channel TEXT DEFAULT '',
                        quiet_hours TEXT DEFAULT '',
                        one_shot INTEGER DEFAULT 0,
                        enabled INTEGER DEFAULT 1,
                        status TEXT DEFAULT 'active',
                        last_run_at TEXT,
                        next_run_at TEXT,
                        last_status TEXT DEFAULT '',
                        last_error TEXT DEFAULT '',
                        consecutive_errors INTEGER DEFAULT 0,
                        created_at TEXT DEFAULT '',
                        updated_at TEXT DEFAULT ''
                    );

                    CREATE TABLE IF NOT EXISTS job_runs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        job_id TEXT NOT NULL REFERENCES scheduled_jobs(id) ON DELETE CASCADE,
                        started_at TEXT NOT NULL,
                        duration_ms INTEGER DEFAULT 0,
                        status TEXT NOT NULL,
                        summary TEXT DEFAULT '',
                        error TEXT DEFAULT ''
                    );

                    CREATE TABLE IF NOT EXISTS tool_audit_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts TEXT NOT NULL,
                        provider_id TEXT,
                        tool_name TEXT NOT NULL,
                        speaker_user_id TEXT,
                        device_mac TEXT,
                        args_preview TEXT DEFAULT '',
                        status TEXT NOT NULL,
                        duration_ms INTEGER DEFAULT 0,
                        error TEXT DEFAULT ''
                    );

                    CREATE TABLE IF NOT EXISTS rich_results (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        kind TEXT NOT NULL,
                        topic TEXT DEFAULT '',
                        query TEXT DEFAULT '',
                        html_text TEXT NOT NULL,
                        plain_text TEXT DEFAULT '',
                        device_mac TEXT DEFAULT '',
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS tg_card_actions (
                        id TEXT PRIMARY KEY,
                        action_type TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        owner_user_id TEXT DEFAULT 'family',
                        chat_id TEXT DEFAULT '',
                        status TEXT DEFAULT 'active',
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_tg_card_actions_exp ON tg_card_actions(expires_at);

                    CREATE TABLE IF NOT EXISTS dialogue_messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        channel TEXT NOT NULL,
                        scope_id TEXT NOT NULL,
                        external_msg_id INTEGER,
                        reply_to_msg_id INTEGER,
                        role TEXT NOT NULL,
                        sender_name TEXT DEFAULT '',
                        text TEXT NOT NULL,
                        is_ephemeral INTEGER DEFAULT 0,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS kv_store (
                        key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_user_channels_user ON user_channels(user_id);
                    CREATE INDEX IF NOT EXISTS idx_provider_accounts_provider ON provider_accounts(provider_id);
                    CREATE INDEX IF NOT EXISTS idx_provider_accounts_owner ON provider_accounts(owner_user_id);
                    CREATE INDEX IF NOT EXISTS idx_memory_status_kind ON memory_items(status, kind);
                    CREATE INDEX IF NOT EXISTS idx_memory_owner ON memory_items(owner_user_id);
                    CREATE INDEX IF NOT EXISTS idx_memory_expires ON memory_items(expires_at);
                    CREATE INDEX IF NOT EXISTS idx_audit_ts ON tool_audit_log(ts);
                    CREATE INDEX IF NOT EXISTS idx_job_runs_job_id ON job_runs(job_id, id DESC);
                    CREATE INDEX IF NOT EXISTS idx_rich_results_created ON rich_results(created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_dialogue_scope_created ON dialogue_messages(channel, scope_id, created_at DESC);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_dialogue_ext_msg ON dialogue_messages(channel, scope_id, external_msg_id) WHERE external_msg_id IS NOT NULL;
                    """
                )
                # Миграция существующей таблицы scheduled_jobs (если БД создана в ранней версии)
                existing_cols = {
                    r["name"] for r in conn.execute("PRAGMA table_info(scheduled_jobs)").fetchall()
                }
                migrations = [
                    ("title", "TEXT DEFAULT ''"),
                    ("trigger_json", "TEXT DEFAULT '{}'"),
                    ("action_json", "TEXT DEFAULT '{}'"),
                    ("state_json", "TEXT DEFAULT '{}'"),
                    ("notify_channel", "TEXT DEFAULT ''"),
                    ("quiet_hours", "TEXT DEFAULT ''"),
                    ("one_shot", "INTEGER DEFAULT 0"),
                    ("status", "TEXT DEFAULT 'active'"),
                    ("last_error", "TEXT DEFAULT ''"),
                    ("consecutive_errors", "INTEGER DEFAULT 0"),
                    ("created_at", "TEXT DEFAULT ''"),
                    ("updated_at", "TEXT DEFAULT ''"),
                ]
                for col_name, col_def in migrations:
                    if col_name not in existing_cols:
                        conn.execute(f"ALTER TABLE scheduled_jobs ADD COLUMN {col_name} {col_def}")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_scheduled_jobs_next ON scheduled_jobs(enabled, status, next_run_at)"
                )
                now = _now_iso()
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (1, ?)",
                    (now,),
                )
                self._seed_defaults(conn, now)
                self._run_migration_v2(conn, now)
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, col_name: str, col_def: str) -> None:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col_name not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def _run_migration_v2(self, conn: sqlite3.Connection, now: str) -> None:
        """Идемпотентная миграция v2: sync_uuid, sync_scope, origin_site, updated_at, deleted_at."""
        site = self.site_id or "moscow"
        self._ensure_column(conn, "users", "deleted_at", "TEXT")
        self._ensure_column(conn, "user_channels", "sync_uuid", "TEXT")
        self._ensure_column(conn, "user_channels", "sync_scope", "TEXT NOT NULL DEFAULT 'shared'")
        self._ensure_column(conn, "user_channels", "origin_site", f"TEXT DEFAULT '{site}'")
        self._ensure_column(conn, "user_channels", "updated_at", "TEXT")
        self._ensure_column(conn, "user_channels", "deleted_at", "TEXT")

        self._ensure_column(conn, "tool_providers", "sync_scope", "TEXT NOT NULL DEFAULT 'local'")
        self._ensure_column(conn, "provider_accounts", "sync_scope", "TEXT NOT NULL DEFAULT 'local'")
        self._ensure_column(conn, "provider_accounts", "deleted_at", "TEXT")

        self._ensure_column(conn, "memory_items", "sync_uuid", "TEXT")
        self._ensure_column(conn, "memory_items", "sync_scope", "TEXT NOT NULL DEFAULT 'shared'")
        self._ensure_column(conn, "memory_items", "origin_site", f"TEXT DEFAULT '{site}'")
        self._ensure_column(conn, "memory_items", "deleted_at", "TEXT")

        self._ensure_column(conn, "scheduled_jobs", "sync_scope", "TEXT NOT NULL DEFAULT 'local'")
        self._ensure_column(conn, "scheduled_jobs", "origin_site", f"TEXT DEFAULT '{site}'")
        self._ensure_column(conn, "scheduled_jobs", "deleted_at", "TEXT")

        self._ensure_column(conn, "rich_results", "sync_uuid", "TEXT")
        self._ensure_column(conn, "rich_results", "origin_site", f"TEXT DEFAULT '{site}'")
        self._ensure_column(conn, "rich_results", "updated_at", "TEXT")
        self._ensure_column(conn, "rich_results", "deleted_at", "TEXT")

        self._ensure_column(conn, "tg_card_actions", "origin_site", f"TEXT DEFAULT '{site}'")
        self._ensure_column(conn, "tg_card_actions", "updated_at", "TEXT")
        self._ensure_column(conn, "tg_card_actions", "deleted_at", "TEXT")

        self._ensure_column(conn, "dialogue_messages", "sync_uuid", "TEXT")
        self._ensure_column(conn, "dialogue_messages", "origin_site", f"TEXT DEFAULT '{site}'")
        self._ensure_column(conn, "dialogue_messages", "updated_at", "TEXT")

        self._ensure_column(conn, "kv_store", "sync_scope", "TEXT NOT NULL DEFAULT 'local'")
        self._ensure_column(conn, "kv_store", "origin_site", f"TEXT DEFAULT '{site}'")

        # Backfill user_channels
        for r in conn.execute("SELECT id, channel_type, sync_uuid, updated_at FROM user_channels").fetchall():
            suid = r["sync_uuid"] or uuid.uuid4().hex
            sc = "local" if r["channel_type"] == "ha_tracker" else "shared"
            upd = r["updated_at"] or now
            conn.execute(
                "UPDATE user_channels SET sync_uuid = ?, sync_scope = ?, origin_site = COALESCE(NULLIF(origin_site, ''), ?), updated_at = ? WHERE id = ?",
                (suid, sc, site, upd, r["id"]),
            )
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_user_channels_sync_uuid ON user_channels(sync_uuid)")

        # Backfill tool_providers & provider_accounts
        prov_scopes: Dict[str, str] = {}
        for r in conn.execute("SELECT id, kind, config_json FROM tool_providers").fetchall():
            try:
                cfg = json.loads(r["config_json"] or "{}")
            except Exception:
                cfg = {}
            sc = resolve_provider_sync_scope(r["id"], r["kind"], cfg)
            prov_scopes[r["id"]] = sc
            conn.execute("UPDATE tool_providers SET sync_scope = ? WHERE id = ?", (sc, r["id"]))
        for r in conn.execute("SELECT id, provider_id FROM provider_accounts").fetchall():
            sc = prov_scopes.get(r["provider_id"], "local")
            conn.execute("UPDATE provider_accounts SET sync_scope = ? WHERE id = ?", (sc, r["id"]))

        # Backfill memory_items
        for r in conn.execute("SELECT id, kind, sync_uuid, origin_site FROM memory_items").fetchall():
            suid = r["sync_uuid"] or uuid.uuid4().hex
            sc = resolve_memory_sync_scope(r["kind"])
            orig = r["origin_site"] or site
            conn.execute(
                "UPDATE memory_items SET sync_uuid = ?, sync_scope = ?, origin_site = ? WHERE id = ?",
                (suid, sc, orig, r["id"]),
            )
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_sync_uuid ON memory_items(sync_uuid)")

        # Backfill scheduled_jobs
        for r in conn.execute("SELECT id, trigger_json, action_json, notify_channel, origin_site FROM scheduled_jobs").fetchall():
            try:
                trig = json.loads(r["trigger_json"] or "{}")
            except Exception:
                trig = {}
            try:
                act = json.loads(r["action_json"] or "{}")
            except Exception:
                act = {}
            sc = resolve_job_sync_scope(trig, act, r["notify_channel"] or "")
            orig = r["origin_site"] or site
            conn.execute("UPDATE scheduled_jobs SET sync_scope = ?, origin_site = ? WHERE id = ?", (sc, orig, r["id"]))

        # Backfill rich_results, tg_card_actions, dialogue_messages
        for r in conn.execute("SELECT id, sync_uuid, created_at, updated_at FROM rich_results").fetchall():
            conn.execute(
                "UPDATE rich_results SET sync_uuid = ?, origin_site = COALESCE(NULLIF(origin_site, ''), ?), updated_at = ? WHERE id = ?",
                (r["sync_uuid"] or uuid.uuid4().hex, site, r["updated_at"] or r["created_at"] or now, r["id"]),
            )
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_rich_results_sync_uuid ON rich_results(sync_uuid)")

        conn.execute(
            "UPDATE tg_card_actions SET origin_site = COALESCE(NULLIF(origin_site, ''), ?), updated_at = COALESCE(NULLIF(updated_at, ''), created_at, ?)",
            (site, now),
        )

        for r in conn.execute("SELECT id, sync_uuid, created_at, updated_at FROM dialogue_messages").fetchall():
            conn.execute(
                "UPDATE dialogue_messages SET sync_uuid = ?, origin_site = COALESCE(NULLIF(origin_site, ''), ?), updated_at = ? WHERE id = ?",
                (r["sync_uuid"] or uuid.uuid4().hex, site, r["updated_at"] or r["created_at"] or now, r["id"]),
            )
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_dialogue_sync_uuid ON dialogue_messages(sync_uuid)")

        # Backfill kv_store
        for r in conn.execute("SELECT key FROM kv_store").fetchall():
            sc = resolve_kv_scope(r["key"], allow_unknown_fallback=True)
            conn.execute(
                "UPDATE kv_store SET sync_scope = ?, origin_site = COALESCE(NULLIF(origin_site, ''), ?) WHERE key = ?",
                (sc, site, r["key"]),
            )

        conn.execute("INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (2, ?)", (now,))

    def _seed_defaults(self, conn: sqlite3.Connection, now: str) -> None:
        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if user_count == 0:
            default_users = [
                ("denis", "Денис", "male", "мужской голос, низкий тембр", "хозяин дома, IT-разработчик"),
                ("sveta", "Света", "female", "женский голос, более высокий тембр", "жена Дениса"),
            ]
            for uid, name, gender, voice_notes, persona_notes in default_users:
                conn.execute(
                    """
                    INSERT INTO users(id, name, gender, voice_notes, persona_notes, is_active, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (uid, name, gender, voice_notes, persona_notes, now, SEED_EPOCH),
                )

        builtin_providers = [
            (
                "builtin.telegram_bot",
                "builtin",
                "Telegram-бот (отправка в чаты)",
                "Отправка сообщений, рецептов, ссылок и напоминаний в личные чаты жильцов или общий чат дома. Бот и чтение личных чатов разделены.",
                json.dumps({"mode": "ha_notify", "ha_service": "notify.telegram", "bot_token": ""}, ensure_ascii=False),
            ),
            (
                "builtin.memory",
                "builtin",
                "Память и списки (SQLite + FTS5)",
                "Долгосрочная память фактов, заметки и общие/личные списки покупок и дел с авто-очисткой и TTL.",
                json.dumps({"auto_cleanup_days": 30, "archive_days": 14, "max_active_items": 500}, ensure_ascii=False),
            ),
            (
                "builtin.telegram_userbot",
                "builtin",
                "Telegram Userbot (чтение чатов)",
                "Подключение личных аккаунтов Telegram (Telethon MTProto) для чтения и поиска по перепискам и каналам.",
                json.dumps({"max_messages_per_query": 20}, ensure_ascii=False),
            ),
            (
                "builtin.mail_imap",
                "builtin",
                "Почта (IMAP)",
                "Чтение входящих писем и поиск кодов подтверждения из личных и общих почтовых ящиков по IMAP.",
                json.dumps({"default_limit": 10}, ensure_ascii=False),
            ),
            (
                "builtin.keenetic",
                "builtin",
                "Keenetic / Netcraze (маршрутизация по доменам)",
                "Управление списками доменов (object-group fqdn) на роутере через интеграцию keenetic_api в HA, резолв пулов GeoSite/GeoIP и согласование через кнопки в Telegram.",
                json.dumps(
                    {
                        "entry_id": "",
                        "default_group": "",
                        "approver_user_id": "",
                        "confirm_mode": "always",
                        "geosite_url_template": "https://raw.githubusercontent.com/v2fly/domain-list-community/master/data/{name}",
                        "geoip_url_template": "http://ip-api.com/json/{query}?fields=status,message,country,isp,org,as,query",
                    },
                    ensure_ascii=False,
                ),
            ),
            (
                "builtin.kinowatch",
                "builtin",
                "KinoWatch / KinoPub (кино, сериалы, избранное)",
                "Общий домашний аккаунт KinoWatch (бывший KinoPub): поиск фильмов и сериалов, проверка качества и озвучек, добавление в закладки и «Буду смотреть».",
                json.dumps(
                    {
                        "api_base": "https://api.service-kp.com",
                        "client_id": "",
                        "client_secret": "",
                        "access_token": "",
                        "refresh_token": "",
                        "token_expires_at": 0,
                        "auth_status": "unauthorized",
                        "default_folder_id": "",
                        "cached_folders": [],
                    },
                    ensure_ascii=False,
                ),
            ),
            (
                "builtin.yandex_maps",
                "builtin",
                "Яндекс.Карты (проверенные ссылки на места и адреса)",
                "Поиск организаций и точных адресов через API Геосаджеста и API Геокодера Яндекса с проверенной ссылкой и авто-отправкой карточки в Telegram.",
                json.dumps(
                    {
                        "geocoder_api_key": "",
                        "geosuggest_api_key": "",
                        "default_city": "Москва",
                        "default_ll": "37.6173,55.7558",
                        "auto_send_telegram": True,
                    },
                    ensure_ascii=False,
                ),
            ),
            (
                "builtin.digest",
                "builtin",
                "Дайджест (Telegram + Почта)",
                "Умная выжимка новых сообщений из выбранных Telegram-каналов и важной почты с курсорами прочитанного (анти-инфошум).",
                json.dumps(
                    {
                        "tg_channels": [],
                        "max_channels": [],
                        "tg_owner": "denis",
                        "mail_owner": "denis",
                        "mail_query": "",
                        "mail_exclude_keywords": ["реклама", "распродажа", "скидка", "отписаться", "unsubscribe"],
                        "max_items_per_source": 15,
                        "max_chars_per_source": 3500,
                        "default_hours_back": 24,
                        "auto_send_telegram": True,
                    },
                    ensure_ascii=False,
                ),
            ),
            (
                "builtin.homelab",
                "builtin",
                "Домашний сисадмин (Homelab)",
                "Диагностика сети, колонок, Home Assistant, MCP и логов через большую модель; безопасные действия строго через подтверждение в Telegram.",
                json.dumps(
                    {
                        "wol_targets": {},
                        "watchdog_check_mcp": True,
                        "watchdog_check_internet": True,
                        "watchdog_check_jobs": True,
                        "watchdog_fail_threshold": 2,
                        "allowed_restart_addons": ["self"],
                        "auto_send_telegram": True,
                    },
                    ensure_ascii=False,
                ),
            ),
            (
                "builtin.max_userbot",
                "builtin",
                "MAX (Userbot, только чтение)",
                "Read-only чтение и поиск сообщений в чатах и каналах мессенджера MAX (max.ru) с авторизацией по QR-коду через Telegram.",
                json.dumps(
                    {
                        "session_name": "denis.db",
                        "default_limit": 20,
                        "qr_target": "denis",
                    },
                    ensure_ascii=False,
                ),
            ),
            (
                "builtin.multi_home",
                "builtin",
                "Дома & Кластер (Москва / Дача)",
                "Связь двух домов по WireGuard: синхронизация общих чатов, списков и памяти, резервирование Telegram-бота, маршрутизация «где я сейчас» и поручения второму дому.",
                json.dumps(
                    {
                        "site_id": self.site_id or "moscow",
                        "site_title": "Дача" if self.site_id == "dacha" else "Москва",
                        "peer_site_id": "moscow" if self.site_id == "dacha" else "dacha",
                        "peer_site_title": "Москва" if self.site_id == "dacha" else "Дача",
                        "peer_url": "",
                        "peer_token": "",
                        "preferred_role": "standby" if self.site_id == "dacha" else "primary",
                        "failover_timeout_s": 35,
                        "sync_interval_s": 20,
                    },
                    ensure_ascii=False,
                ),
            ),
        ]
        for pid, kind, title, desc, cfg in builtin_providers:
            en_default = 1 if pid in ("builtin.digest", "builtin.homelab", "builtin.max_userbot", "builtin.multi_home") else 0
            conn.execute(
                """
                INSERT OR IGNORE INTO tool_providers(
                    id, kind, title, description, enabled, config_json, cached_tools_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, '[]', 'idle', ?, ?)
                """,
                (pid, kind, title, desc, en_default, cfg, now, SEED_EPOCH),
            )

    # ------------------------------------------------------------------
    # Users & Channels
    # ------------------------------------------------------------------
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
                    conn.execute(
                        "UPDATE user_channels SET deleted_at = ?, updated_at = ? WHERE user_id = ? AND channel_type = 'telegram_chat' AND deleted_at IS NULL",
                        (now, now, uid),
                    )
                    if tg_val:
                        conn.execute(
                            """
                            INSERT INTO user_channels(user_id, channel_type, channel_value, label, is_primary, sync_uuid, sync_scope, origin_site, updated_at)
                            VALUES (?, 'telegram_chat', ?, 'Личный Telegram', 1, ?, 'shared', ?, ?)
                            """,
                            (uid, tg_val, uuid.uuid4().hex, self.site_id, now),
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

    # ------------------------------------------------------------------
    # Tool Providers & Provider Accounts
    # ------------------------------------------------------------------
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
        if clean_kind not in ("builtin", "mcp_http", "mcp_stdio", "llm_delegate"):
            raise ValueError(f"Unsupported provider kind: {clean_kind}")
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Название провайдера не может быть пустым")
        pid = (provider_id or "").strip()
        if not pid:
            prefix = "mcp" if clean_kind.startswith("mcp") else ("llm" if clean_kind == "llm_delegate" else "custom")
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

    # ------------------------------------------------------------------
    # Tool Audit Log
    # ------------------------------------------------------------------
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

    # ------------------------------------------------------------------
    # Memory & Lists (SQLite + FTS5 + Smart Cleanup)
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_memory(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": int(row["id"]),
            "owner_user_id": row["owner_user_id"],
            "owner_user_name": row["owner_user_name"] if "owner_user_name" in row.keys() and row["owner_user_name"] else "Общий (Дом)",
            "kind": row["kind"],
            "list_name": row["list_name"] or "",
            "title": row["title"] or "",
            "content": row["content"] or "",
            "tags": row["tags"] or "",
            "priority": int(row["priority"] or 1),
            "is_pinned": bool(row["is_pinned"]),
            "status": row["status"] or "active",
            "expires_at": row["expires_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "last_accessed_at": row["last_accessed_at"],
            "access_count": int(row["access_count"] or 0),
            "sync_uuid": row["sync_uuid"] if "sync_uuid" in row.keys() else "",
            "sync_scope": row["sync_scope"] if "sync_scope" in row.keys() and row["sync_scope"] else resolve_memory_sync_scope(row["kind"]),
            "origin_site": row["origin_site"] if "origin_site" in row.keys() and row["origin_site"] else "moscow",
        }

    def add_memory_item(
        self,
        *,
        kind: str,
        content: str,
        owner_user_id: Optional[str] = None,
        list_name: str = "",
        title: str = "",
        tags: str = "",
        priority: int = 1,
        is_pinned: bool = False,
        ttl_days: Optional[int] = None,
        expires_at: Optional[str] = None,
        append: bool = False,
        sync_scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_kind = (kind or "fact").strip().lower()
        if clean_kind not in ("fact", "note", "list_item", "preference", "playbook"):
            raise ValueError(f"Unsupported memory kind: {clean_kind}")
        resolved_scope = resolve_memory_sync_scope(clean_kind, sync_scope)
        clean_content = (content or "").strip()
        if not clean_content:
            raise ValueError("Содержимое памяти не может быть пустым")

        owner = (owner_user_id or "").strip().lower() or None
        clean_list = (list_name or "").strip().lower() if clean_kind == "list_item" else (list_name or "").strip()
        if clean_kind == "list_item" and not clean_list:
            clean_list = "покупки"
        clean_title = (title or "").strip()
        clean_tags = (tags or "").strip()
        now_dt = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        now = now_dt.isoformat()

        calc_expires = expires_at
        if not calc_expires and ttl_days and int(ttl_days) > 0:
            calc_expires = (now_dt + datetime.timedelta(days=int(ttl_days))).isoformat()

        with self._lock:
            conn = self._connect()
            try:
                if owner:
                    u = conn.execute("SELECT id FROM users WHERE id = ?", (owner,)).fetchone()
                    if not u:
                        owner = None

                # Дедупликация для элементов списков
                if clean_kind == "list_item":
                    dup = conn.execute(
                        """
                        SELECT m.*, u.name AS owner_user_name
                        FROM memory_items m
                        LEFT JOIN users u ON u.id = m.owner_user_id
                        WHERE m.kind = 'list_item' AND m.status = 'active'
                          AND py_lower(m.list_name) = ? AND py_lower(trim(m.content)) = ?
                        LIMIT 1
                        """,
                        (clean_list.lower(), clean_content.lower()),
                    ).fetchone()
                    if dup:
                        conn.execute(
                            "UPDATE memory_items SET updated_at = ?, last_accessed_at = ? WHERE id = ?",
                            (now, now, dup["id"]),
                        )
                        conn.commit()
                        row = conn.execute(
                            """
                            SELECT m.*, u.name AS owner_user_name
                            FROM memory_items m LEFT JOIN users u ON u.id = m.owner_user_id
                            WHERE m.id = ?
                            """,
                            (dup["id"],),
                        ).fetchone()
                        res = self._row_to_memory(row)
                        res["deduplicated"] = True
                        return res

                # Обновление или дополнение записи с тем же title у того же владельца
                if clean_kind in ("fact", "preference", "playbook", "note") and clean_title:
                    scope_filter = "AND COALESCE(origin_site, ?) = ?" if resolved_scope == "local" else ""
                    scope_params: Tuple[Any, ...] = (self.site_id, self.site_id) if resolved_scope == "local" else ()
                    existing = conn.execute(
                        f"""
                        SELECT id, content, tags, is_pinned FROM memory_items
                        WHERE kind = ? AND status = 'active'
                          AND COALESCE(owner_user_id, '') = COALESCE(?, '')
                          AND py_lower(trim(title)) = ? {scope_filter}
                        LIMIT 1
                        """,
                        (clean_kind, owner, clean_title.lower(), *scope_params),
                    ).fetchone()
                    if existing:
                        final_content = (
                            f"{(existing['content'] or '').strip()}\n{clean_content}".strip()
                            if append
                            else clean_content
                        )
                        old_tags_list = [t.strip() for t in (existing["tags"] or "").split(",") if t.strip()]
                        new_tags_list = [t.strip() for t in clean_tags.split(",") if t.strip()]
                        if append:
                            seen_t = {t.lower() for t in old_tags_list}
                            merged_tags = list(old_tags_list) + [t for t in new_tags_list if t.lower() not in seen_t]
                            final_tags = ", ".join(merged_tags)
                        else:
                            final_tags = clean_tags if clean_tags else (existing["tags"] or "")
                        final_pinned = int(bool(is_pinned)) if clean_kind != "playbook" else 0
                        conn.execute(
                            """
                            UPDATE memory_items
                            SET content = ?, tags = ?, priority = ?, is_pinned = ?, expires_at = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                final_content,
                                final_tags,
                                int(priority or 1),
                                final_pinned,
                                calc_expires,
                                now,
                                existing["id"],
                            ),
                        )
                        conn.commit()
                        row = conn.execute(
                            """
                            SELECT m.*, u.name AS owner_user_name
                            FROM memory_items m LEFT JOIN users u ON u.id = m.owner_user_id
                            WHERE m.id = ?
                            """,
                            (existing["id"],),
                        ).fetchone()
                        res = self._row_to_memory(row)
                        res["updated"] = True
                        if append:
                            res["appended"] = True
                        return res

                final_insert_pinned = int(bool(is_pinned)) if clean_kind != "playbook" else 0
                cur = conn.execute(
                    """
                    INSERT INTO memory_items(
                        owner_user_id, kind, list_name, title, content, tags, priority, is_pinned, status,
                        expires_at, created_at, updated_at, last_accessed_at, access_count,
                        sync_uuid, sync_scope, origin_site
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        owner,
                        clean_kind,
                        clean_list,
                        clean_title,
                        clean_content,
                        clean_tags,
                        int(priority or 1),
                        final_insert_pinned,
                        calc_expires,
                        now,
                        now,
                        now,
                        uuid.uuid4().hex,
                        resolved_scope,
                        self.site_id,
                    ),
                )
                new_id = cur.lastrowid
                conn.commit()
                row = conn.execute(
                    """
                    SELECT m.*, u.name AS owner_user_name
                    FROM memory_items m LEFT JOIN users u ON u.id = m.owner_user_id
                    WHERE m.id = ?
                    """,
                    (new_id,),
                ).fetchone()
                return self._row_to_memory(row)
            finally:
                conn.close()

    @staticmethod
    def _russian_stem_prefix(word: str) -> str:
        w = (word or "").strip().lower().replace("ё", "е")
        if not w or not re.search(r"[а-я]", w):
            return w
        if len(w) >= 7:
            return w[:-2]
        if len(w) >= 5:
            return w[:-1]
        return w

    @classmethod
    def _build_fts_query(cls, raw_query: str) -> str:
        tokens = re.findall(r"[0-9A-Za-zА-Яа-яЁё_]+", raw_query or "")
        parts: List[str] = []
        seen = set()
        for tok in tokens:
            t = tok.strip().lower().replace("ё", "е")
            if len(t) < 2:
                continue
            if t not in seen:
                parts.append(f'"{t}"*')
                seen.add(t)
            stem = cls._russian_stem_prefix(t)
            if len(stem) >= 3 and stem != t and stem not in seen:
                parts.append(f'"{stem}"*')
                seen.add(stem)
        return " OR ".join(parts)

    def search_memory(
        self,
        *,
        query: str = "",
        kind: Optional[str] = None,
        list_name: Optional[str] = None,
        owner_user_id: Optional[str] = None,
        include_shared: bool = True,
        status: Optional[str] = "active",
        limit: int = 20,
        touch_access: bool = True,
    ) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(int(limit or 20), 200))
        where_clauses: List[str] = ["m.status != 'deleted'"]
        params: List[Any] = []

        if status:
            where_clauses.append("m.status = ?")
            params.append(status)
        if kind:
            where_clauses.append("m.kind = ?")
            params.append(kind.strip().lower())
        where_clauses.append("(m.sync_scope != 'local' OR COALESCE(m.origin_site, ?) = ?)")
        params.extend([self.site_id, self.site_id])
        if list_name:
            where_clauses.append("py_lower(m.list_name) = ?")
            params.append(list_name.strip().lower())
        if owner_user_id:
            if include_shared:
                where_clauses.append("(m.owner_user_id = ? OR m.owner_user_id IS NULL)")
            else:
                where_clauses.append("m.owner_user_id = ?")
            params.append(owner_user_id.strip().lower())

        where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        clean_query = (query or "").strip()

        with self._lock:
            conn = self._connect()
            try:
                rows: List[sqlite3.Row] = []
                if clean_query:
                    fts_q = self._build_fts_query(clean_query)
                    if fts_q:
                        try:
                            fts_where = (" AND " + " AND ".join(where_clauses)) if where_clauses else ""
                            sql = f"""
                                SELECT m.*, u.name AS owner_user_name
                                FROM memory_fts
                                JOIN memory_items m ON m.id = memory_fts.rowid
                                LEFT JOIN users u ON u.id = m.owner_user_id
                                WHERE memory_fts MATCH ? {fts_where}
                                ORDER BY m.is_pinned DESC, bm25(memory_fts) ASC, m.updated_at DESC
                                LIMIT ?
                            """
                            rows = conn.execute(sql, [fts_q, *params, safe_limit]).fetchall()
                        except Exception as fe:
                            logger.debug(f"FTS5 search fallback to LIKE: {fe}")
                            rows = []

                    if not rows:
                        tokens = re.findall(r"[0-9A-Za-zА-Яа-яЁё_]+", clean_query.lower().replace("ё", "е"))
                        terms: List[str] = [clean_query.lower()]
                        for tok in tokens:
                            if len(tok) >= 2:
                                stem = self._russian_stem_prefix(tok)
                                if stem not in terms:
                                    terms.append(stem)
                                if tok not in terms:
                                    terms.append(tok)
                        like_ors: List[str] = []
                        like_params: List[str] = []
                        for term in terms[:10]:
                            lv = f"%{term}%"
                            like_ors.append(
                                "(py_lower(replace(m.title, 'ё', 'е')) LIKE ? "
                                "OR py_lower(replace(m.content, 'ё', 'е')) LIKE ? "
                                "OR py_lower(replace(m.tags, 'ё', 'е')) LIKE ? "
                                "OR py_lower(replace(m.list_name, 'ё', 'е')) LIKE ?)"
                            )
                            like_params.extend([lv, lv, lv, lv])
                        like_cond = "(" + " OR ".join(like_ors) + ")"
                        all_conds = [like_cond] + where_clauses
                        sql = f"""
                            SELECT m.*, u.name AS owner_user_name
                            FROM memory_items m
                            LEFT JOIN users u ON u.id = m.owner_user_id
                            WHERE {' AND '.join(all_conds)}
                            ORDER BY m.is_pinned DESC, m.priority DESC, m.updated_at DESC
                            LIMIT ?
                        """
                        rows = conn.execute(sql, [*like_params, *params, safe_limit]).fetchall()
                else:
                    sql = f"""
                        SELECT m.*, u.name AS owner_user_name
                        FROM memory_items m
                        LEFT JOIN users u ON u.id = m.owner_user_id
                        {where_sql}
                        ORDER BY m.is_pinned DESC, m.priority DESC, m.updated_at DESC
                        LIMIT ?
                    """
                    rows = conn.execute(sql, [*params, safe_limit]).fetchall()

                items = [self._row_to_memory(r) for r in rows]
                if touch_access and items:
                    now = _now_iso()
                    ids = [it["id"] for it in items]
                    placeholders = ",".join("?" for _ in ids)
                    conn.execute(
                        f"UPDATE memory_items SET last_accessed_at = ?, access_count = access_count + 1 WHERE id IN ({placeholders})",
                        [now, *ids],
                    )
                    conn.commit()
                return items
            finally:
                conn.close()

    def list_memory_lists(self) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT
                        py_lower(list_name) AS list_key,
                        MAX(list_name) AS list_name,
                        SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active_count,
                        SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done_count
                    FROM memory_items
                    WHERE kind = 'list_item' AND trim(list_name) != ''
                    GROUP BY py_lower(list_name)
                    ORDER BY active_count DESC, list_name ASC
                    """
                ).fetchall()
                return [
                    {
                        "list_name": r["list_name"] or r["list_key"],
                        "active_count": int(r["active_count"] or 0),
                        "done_count": int(r["done_count"] or 0),
                    }
                    for r in rows
                ]
            finally:
                conn.close()

    def update_memory_item(self, item_id: int, **fields: Any) -> Optional[Dict[str, Any]]:
        allowed = {"kind", "status", "is_pinned", "content", "title", "list_name", "owner_user_id", "priority", "tags", "expires_at"}
        updates: List[str] = []
        params: List[Any] = []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "kind":
                v = str(v or "").strip().lower()
                if v not in ("fact", "note", "list_item", "preference", "playbook"):
                    continue
            elif k == "is_pinned":
                v = int(bool(v))
            elif k == "owner_user_id":
                v = (str(v).strip().lower() if v else None)
            elif k == "priority":
                v = int(v or 1)
            updates.append(f"{k} = ?")
            params.append(v)

        if not updates:
            return None
        updates.append("updated_at = ?")
        params.append(_now_iso())
        params.append(int(item_id))

        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(f"UPDATE memory_items SET {', '.join(updates)} WHERE id = ?", params)
                if cur.rowcount == 0:
                    return None
                conn.commit()
                row = conn.execute(
                    """
                    SELECT m.*, u.name AS owner_user_name
                    FROM memory_items m LEFT JOIN users u ON u.id = m.owner_user_id
                    WHERE m.id = ?
                    """,
                    (int(item_id),),
                ).fetchone()
                return self._row_to_memory(row) if row else None
            finally:
                conn.close()

    def complete_list_items(
        self,
        *,
        list_name: str = "",
        item_query: str = "",
        item_id: Optional[int] = None,
        clear_all: bool = False,
    ) -> Dict[str, Any]:
        now = _now_iso()
        clean_list = (list_name or "").strip().lower()
        clean_q = (item_query or "").strip().lower()

        with self._lock:
            conn = self._connect()
            try:
                if item_id is not None:
                    rows = conn.execute(
                        "SELECT id, content, list_name FROM memory_items WHERE id = ? AND status = 'active'",
                        (int(item_id),),
                    ).fetchall()
                elif clear_all:
                    if clean_list:
                        rows = conn.execute(
                            "SELECT id, content, list_name FROM memory_items WHERE kind = 'list_item' AND status = 'active' AND py_lower(list_name) = ?",
                            (clean_list,),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT id, content, list_name FROM memory_items WHERE kind = 'list_item' AND status = 'active'"
                        ).fetchall()
                else:
                    conds = ["kind = 'list_item'", "status = 'active'"]
                    params: List[Any] = []
                    if clean_list:
                        conds.append("py_lower(list_name) = ?")
                        params.append(clean_list)
                    if clean_q:
                        conds.append("(py_lower(content) LIKE ? OR py_lower(title) LIKE ?)")
                        params.extend([f"%{clean_q}%", f"%{clean_q}%"])
                    rows = conn.execute(
                        f"SELECT id, content, list_name FROM memory_items WHERE {' AND '.join(conds)}",
                        params,
                    ).fetchall()

                if not rows:
                    return {"updated_count": 0, "items": []}

                ids = [int(r["id"]) for r in rows]
                placeholders = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE memory_items SET status = 'done', updated_at = ? WHERE id IN ({placeholders})",
                    [now, *ids],
                )
                conn.commit()
                return {
                    "updated_count": len(ids),
                    "items": [{"id": int(r["id"]), "content": r["content"], "list_name": r["list_name"]} for r in rows],
                }
            finally:
                conn.close()

    def delete_memory_item(self, item_id: int) -> bool:
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE memory_items SET status = 'deleted', deleted_at = ?, updated_at = ?, origin_site = ? WHERE id = ? AND status != 'deleted'",
                    (now, now, self.site_id, int(item_id)),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def run_memory_cleanup(
        self,
        *,
        auto_cleanup_days: int = 30,
        archive_days: int = 14,
        max_active_items: int = 500,
    ) -> Dict[str, Any]:
        now_dt = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        now = now_dt.isoformat()
        decay_cutoff = (now_dt - datetime.timedelta(days=max(1, int(auto_cleanup_days)))).isoformat()
        done_cutoff = (now_dt - datetime.timedelta(days=max(1, int(archive_days)))).isoformat()
        purge_cutoff = (now_dt - datetime.timedelta(days=max(2, int(archive_days) * 2))).isoformat()
        max_active = max(20, int(max_active_items or 500))

        with self._lock:
            conn = self._connect()
            try:
                # 1. Просроченные по TTL
                c_exp = conn.execute(
                    """
                    UPDATE memory_items
                    SET status = 'archived', updated_at = ?
                    WHERE status = 'active' AND is_pinned = 0 AND expires_at IS NOT NULL AND expires_at <= ?
                    """,
                    (now, now),
                ).rowcount

                # 2. Выполненные старше archive_days (soft-delete tombstone)
                c_done = conn.execute(
                    "UPDATE memory_items SET status = 'deleted', deleted_at = ?, updated_at = ? WHERE status = 'done' AND is_pinned = 0 AND updated_at <= ?",
                    (now, now, done_cutoff),
                ).rowcount

                # 3. Затухание старых неиспользуемых элементов списков (заметки и инструкции бессрочны)
                c_decay = conn.execute(
                    """
                    UPDATE memory_items
                    SET status = 'archived', updated_at = ?
                    WHERE status = 'active' AND is_pinned = 0 AND priority <= 1
                      AND kind = 'list_item'
                      AND COALESCE(last_accessed_at, updated_at) <= ?
                    """,
                    (now, decay_cutoff),
                ).rowcount

                # 4. Ограничение общего количества незакреплённых активных записей (инструкции не вытесняются)
                over_rows = conn.execute(
                    """
                    SELECT id FROM memory_items
                    WHERE status = 'active' AND is_pinned = 0 AND kind != 'playbook'
                    ORDER BY priority DESC, COALESCE(last_accessed_at, updated_at) DESC
                    LIMIT -1 OFFSET ?
                    """,
                    (max_active,),
                ).fetchall()
                c_cap = 0
                if over_rows:
                    over_ids = [int(r["id"]) for r in over_rows]
                    ph = ",".join("?" for _ in over_ids)
                    c_cap = conn.execute(
                        f"UPDATE memory_items SET status = 'archived', updated_at = ? WHERE id IN ({ph})",
                        [now, *over_ids],
                    ).rowcount

                # 5. Удаление старого архива (soft-delete tombstone) + физическая очистка старых tombstones (>30 дней)
                c_purged = conn.execute(
                    "UPDATE memory_items SET status = 'deleted', deleted_at = ?, updated_at = ? WHERE status = 'archived' AND is_pinned = 0 AND updated_at <= ?",
                    (now, now, purge_cutoff),
                ).rowcount
                tomb_cutoff = (now_dt - datetime.timedelta(days=30)).isoformat()
                conn.execute(
                    "DELETE FROM memory_items WHERE status = 'deleted' AND COALESCE(deleted_at, updated_at) <= ?",
                    (tomb_cutoff,),
                )

                archived_total = int(c_decay + c_cap)
                summary = f"expired={c_exp}, archived={archived_total}, deleted_done={c_done}, purged_archive={c_purged}"
                conn.execute(
                    """
                    INSERT INTO memory_cleanup_log(run_at, expired_count, archived_count, merged_count, summary)
                    VALUES (?, ?, ?, 0, ?)
                    """,
                    (now, int(c_exp), archived_total, summary),
                )
                conn.commit()
                return {
                    "run_at": now,
                    "expired_count": int(c_exp),
                    "decayed_count": int(c_decay),
                    "capped_count": int(c_cap),
                    "archived_count": archived_total,
                    "deleted_done_count": int(c_done),
                    "purged_archive_count": int(c_purged),
                    "summary": summary,
                }
            finally:
                conn.close()

    def get_memory_stats(self) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM memory_items WHERE status != 'deleted' GROUP BY status"
                ).fetchall()
                by_status = {r["status"]: int(r["cnt"]) for r in rows}
                pinned = conn.execute(
                    "SELECT COUNT(*) FROM memory_items WHERE is_pinned = 1 AND status = 'active'"
                ).fetchone()[0]
                last_cleanup = conn.execute(
                    "SELECT * FROM memory_cleanup_log ORDER BY id DESC LIMIT 1"
                ).fetchone()
                return {
                    "active": by_status.get("active", 0),
                    "done": by_status.get("done", 0),
                    "archived": by_status.get("archived", 0),
                    "pinned": int(pinned),
                    "total": sum(by_status.values()),
                    "last_cleanup": dict(last_cleanup) if last_cleanup else None,
                }
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Persistent Scheduler Jobs & Run History
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_scheduled_job(row: sqlite3.Row) -> Dict[str, Any]:
        def _j(raw: Any, default: Any) -> Any:
            try:
                val = json.loads(raw) if raw else default
                return val if isinstance(val, type(default)) else default
            except Exception:
                return default

        return {
            "id": row["id"],
            "job_type": row["job_type"],
            "title": row["title"] or row["id"],
            "owner_user_id": row["owner_user_id"] or "family",
            "cron_or_run_at": row["cron_or_run_at"] or "",
            "trigger": _j(row["trigger_json"], {}),
            "action": _j(row["action_json"], {}),
            "state": _j(row["state_json"], {}),
            "notify_channel": row["notify_channel"] or "",
            "quiet_hours": row["quiet_hours"] or "",
            "one_shot": bool(row["one_shot"]),
            "enabled": bool(row["enabled"]),
            "status": row["status"] or "active",
            "last_run_at": row["last_run_at"],
            "next_run_at": row["next_run_at"],
            "last_status": row["last_status"] or "",
            "last_error": row["last_error"] or "",
            "consecutive_errors": int(row["consecutive_errors"] or 0),
            "sync_scope": row["sync_scope"] if "sync_scope" in row.keys() and row["sync_scope"] else "local",
            "origin_site": row["origin_site"] if "origin_site" in row.keys() and row["origin_site"] else "moscow",
            "created_at": row["created_at"] or "",
            "updated_at": row["updated_at"] or "",
        }

    def list_scheduled_jobs(
        self, *, enabled_only: bool = False, status: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                clauses: List[str] = ["status != 'deleted'"]
                params: List[Any] = []
                if enabled_only:
                    clauses.append("enabled = 1")
                if status:
                    clauses.append("status = ?")
                    params.append(status)
                sql = "SELECT * FROM scheduled_jobs WHERE " + " AND ".join(clauses) + " ORDER BY COALESCE(created_at, '') DESC, id DESC"
                rows = conn.execute(sql, params).fetchall()
                return [self._row_to_scheduled_job(r) for r in rows]
            finally:
                conn.close()

    def get_scheduled_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        jid = (job_id or "").strip()
        if not jid:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM scheduled_jobs WHERE id = ? AND status != 'deleted'", (jid,)).fetchone()
                return self._row_to_scheduled_job(row) if row else None
            finally:
                conn.close()

    def upsert_scheduled_job(
        self,
        *,
        job_id: Optional[str] = None,
        job_type: str,
        title: str,
        owner_user_id: Optional[str] = None,
        cron_or_run_at: str = "",
        trigger: Optional[Dict[str, Any]] = None,
        action: Optional[Dict[str, Any]] = None,
        state: Optional[Dict[str, Any]] = None,
        notify_channel: str = "",
        quiet_hours: str = "",
        one_shot: bool = False,
        enabled: bool = True,
        status: str = "active",
        next_run_at: Optional[str] = None,
        sync_scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = _now_iso()
        jid = (job_id or "").strip()
        if not jid:
            jid = f"job_{uuid.uuid4().hex[:8]}"
        clean_owner = (owner_user_id or "").strip().lower() or None
        if clean_owner == "family":
            clean_owner = None
        resolved_scope = resolve_job_sync_scope(trigger, action, notify_channel, sync_scope)

        with self._lock:
            conn = self._connect()
            try:
                if clean_owner:
                    u_exists = conn.execute("SELECT 1 FROM users WHERE id = ?", (clean_owner,)).fetchone()
                    if not u_exists:
                        clean_owner = None

                existing = conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (jid,)).fetchone()
                if existing:
                    state_json_str = (
                        json.dumps(state, ensure_ascii=False)
                        if state is not None
                        else (existing["state_json"] or "{}")
                    )
                    trig_json_str = (
                        json.dumps(trigger, ensure_ascii=False)
                        if trigger is not None
                        else (existing["trigger_json"] or "{}")
                    )
                    act_json_str = (
                        json.dumps(action, ensure_ascii=False)
                        if action is not None
                        else (existing["action_json"] or "{}")
                    )
                    conn.execute(
                        """
                        UPDATE scheduled_jobs
                        SET job_type = ?, title = ?, owner_user_id = ?, cron_or_run_at = ?,
                            trigger_json = ?, action_json = ?, state_json = ?,
                            notify_channel = ?, quiet_hours = ?, one_shot = ?,
                            enabled = ?, status = ?, next_run_at = ?, sync_scope = ?, deleted_at = NULL, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            job_type,
                            title,
                            clean_owner,
                            cron_or_run_at,
                            trig_json_str,
                            act_json_str,
                            state_json_str,
                            notify_channel,
                            quiet_hours,
                            int(bool(one_shot)),
                            int(bool(enabled)),
                            status,
                            next_run_at,
                            resolved_scope,
                            now,
                            jid,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO scheduled_jobs(
                            id, job_type, title, owner_user_id, cron_or_run_at, payload_json,
                            trigger_json, action_json, state_json, notify_channel, quiet_hours,
                            one_shot, enabled, status, next_run_at, last_status, last_error,
                            consecutive_errors, sync_scope, origin_site, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', 0, ?, ?, ?, ?)
                        """,
                        (
                            jid,
                            job_type,
                            title,
                            clean_owner,
                            cron_or_run_at,
                            json.dumps(trigger or {}, ensure_ascii=False),
                            json.dumps(action or {}, ensure_ascii=False),
                            json.dumps(state or {}, ensure_ascii=False),
                            notify_channel,
                            quiet_hours,
                            int(bool(one_shot)),
                            int(bool(enabled)),
                            status,
                            next_run_at,
                            resolved_scope,
                            self.site_id,
                            now,
                            now,
                        ),
                    )
                conn.commit()
                row = conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (jid,)).fetchone()
                return self._row_to_scheduled_job(row)
            finally:
                conn.close()

    def delete_scheduled_job(self, job_id: str) -> bool:
        jid = (job_id or "").strip()
        if not jid:
            return False
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE scheduled_jobs SET status = 'deleted', enabled = 0, deleted_at = ?, updated_at = ?, origin_site = ? WHERE id = ? AND status != 'deleted'",
                    (now, now, self.site_id, jid),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def record_job_run(
        self,
        job_id: str,
        *,
        status: str,
        duration_ms: int = 0,
        summary: str = "",
        error: str = "",
        next_state: Optional[Dict[str, Any]] = None,
        next_run_at: Optional[str] = "__KEEP__",
        new_status: Optional[str] = None,
        consecutive_errors: Optional[int] = None,
        enabled: Optional[bool] = None,
    ) -> None:
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (job_id,)).fetchone()
                if not row:
                    return
                conn.execute(
                    """
                    INSERT INTO job_runs(job_id, started_at, duration_ms, status, summary, error)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        now,
                        max(0, int(duration_ms)),
                        status,
                        (summary or "")[:300],
                        (error or "")[:300],
                    ),
                )
                # Ring-buffer: не более 20 последних записей на задачу
                conn.execute(
                    """
                    DELETE FROM job_runs
                    WHERE job_id = ? AND id NOT IN (
                        SELECT id FROM job_runs WHERE job_id = ? ORDER BY id DESC LIMIT 20
                    )
                    """,
                    (job_id, job_id),
                )
                upd_next_run = row["next_run_at"] if next_run_at == "__KEEP__" else next_run_at
                upd_state = (
                    json.dumps(next_state, ensure_ascii=False)
                    if next_state is not None
                    else (row["state_json"] or "{}")
                )
                upd_status = new_status if new_status is not None else (row["status"] or "active")
                upd_enabled = int(bool(enabled)) if enabled is not None else row["enabled"]
                upd_errs = int(consecutive_errors) if consecutive_errors is not None else int(row["consecutive_errors"] or 0)

                conn.execute(
                    """
                    UPDATE scheduled_jobs
                    SET last_run_at = ?, last_status = ?, last_error = ?,
                        state_json = ?, next_run_at = ?, status = ?,
                        enabled = ?, consecutive_errors = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        now,
                        status,
                        (error or "")[:300],
                        upd_state,
                        upd_next_run,
                        upd_status,
                        upd_enabled,
                        upd_errs,
                        now,
                        job_id,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def list_job_runs(self, job_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM job_runs WHERE job_id = ? ORDER BY id DESC LIMIT ?",
                    ((job_id or "").strip(), max(1, min(100, int(limit)))),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def cleanup_scheduler_data(
        self, *, completed_ttl_days: int = 14, max_runs_per_job: int = 20
    ) -> Dict[str, int]:
        now_dt = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        now_iso = now_dt.isoformat()
        cutoff = (now_dt - datetime.timedelta(days=max(1, int(completed_ttl_days)))).isoformat()
        tomb_cutoff = (now_dt - datetime.timedelta(days=30)).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                c_jobs = conn.execute(
                    """
                    UPDATE scheduled_jobs
                    SET status = 'deleted', enabled = 0, deleted_at = ?, updated_at = ?
                    WHERE one_shot = 1 AND status IN ('completed', 'missed', 'cancelled')
                      AND COALESCE(updated_at, last_run_at, created_at, '') <= ?
                    """,
                    (now_iso, now_iso, cutoff),
                ).rowcount
                conn.execute(
                    "DELETE FROM scheduled_jobs WHERE status = 'deleted' AND COALESCE(deleted_at, updated_at) <= ?",
                    (tomb_cutoff,),
                )
                c_runs = conn.execute(
                    """
                    DELETE FROM job_runs
                    WHERE started_at <= ?
                       OR id NOT IN (
                           SELECT r1.id FROM job_runs r1
                           WHERE (
                               SELECT COUNT(*) FROM job_runs r2
                               WHERE r2.job_id = r1.job_id AND r2.id >= r1.id
                           ) <= ?
                       )
                    """,
                    (cutoff, max(1, int(max_runs_per_job))),
                ).rowcount
                conn.commit()
                return {"deleted_jobs": int(c_jobs), "deleted_runs": int(c_runs)}
            finally:
                conn.close()

    def save_rich_result(
        self,
        *,
        kind: str,
        topic: str,
        query: str = "",
        html_text: str = "",
        plain_text: str = "",
        device_mac: str = "",
    ) -> Optional[int]:
        """Сохраняет оформленный результат поиска/рецепта/маркетплейсов (для повторной отправки в Telegram)."""
        clean_html = (html_text or "").strip()
        clean_plain = (plain_text or "").strip()
        if not clean_html and not clean_plain:
            return None
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO rich_results(kind, topic, query, html_text, plain_text, device_mac, sync_uuid, origin_site, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        (kind or "web_search").strip(),
                        (topic or "")[:300].strip(),
                        (query or "")[:300].strip(),
                        clean_html or clean_plain,
                        clean_plain or clean_html,
                        (device_mac or "").strip(),
                        uuid.uuid4().hex,
                        self.site_id,
                        now,
                        now,
                    ),
                )
                conn.commit()
                return int(cur.lastrowid) if cur.lastrowid is not None else None
            finally:
                conn.close()

    def create_tg_card_action(
        self,
        *,
        action_id: str,
        action_type: str,
        payload: Dict[str, Any],
        owner_user_id: str = "family",
        chat_id: str = "",
        ttl_hours: int = 72,
    ) -> Dict[str, Any]:
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        now = now_dt.replace(microsecond=0).isoformat()
        exp = (now_dt + datetime.timedelta(hours=max(1, int(ttl_hours or 72)))).replace(microsecond=0).isoformat()
        payload_str = json.dumps(payload or {}, ensure_ascii=False)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM tg_card_actions WHERE expires_at < ?", (now,))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO tg_card_actions
                    (id, action_type, payload_json, owner_user_id, chat_id, status, origin_site, created_at, updated_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
                    """,
                    (
                        str(action_id).strip(),
                        str(action_type).strip(),
                        payload_str,
                        (owner_user_id or "family").strip(),
                        str(chat_id or "").strip(),
                        self.site_id,
                        now,
                        now,
                        exp,
                    ),
                )
                conn.commit()
                return {
                    "id": str(action_id).strip(),
                    "action_type": str(action_type).strip(),
                    "payload": payload or {},
                    "owner_user_id": (owner_user_id or "family").strip(),
                    "chat_id": str(chat_id or "").strip(),
                    "status": "active",
                    "created_at": now,
                    "expires_at": exp,
                }
            finally:
                conn.close()

    def get_tg_card_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        clean_id = (action_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM tg_card_actions WHERE id = ?", (clean_id,)).fetchone()
                if not row:
                    return None
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                    if not isinstance(payload, dict):
                        payload = {}
                except Exception:
                    payload = {}
                return {
                    "id": row["id"],
                    "action_type": row["action_type"],
                    "payload": payload,
                    "owner_user_id": row["owner_user_id"],
                    "chat_id": row["chat_id"],
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "expires_at": row["expires_at"],
                }
            finally:
                conn.close()

    def mark_tg_card_action_done(self, action_id: str) -> bool:
        clean_id = (action_id or "").strip()
        if not clean_id:
            return False
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("UPDATE tg_card_actions SET status = 'done', updated_at = ? WHERE id = ?", (now, clean_id))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def cleanup_expired_tg_card_actions(self) -> int:
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM tg_card_actions WHERE expires_at < ?", (now,))
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def list_recent_rich_results(self, *, limit: int = 5, ttl_hours: int = 72) -> List[Dict[str, Any]]:
        """Возвращает последние N тем из кэша rich_results за последние ttl_hours (для системного промпта)."""
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(hours=max(1, int(ttl_hours)))
        ).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT id, kind, topic, query, created_at
                    FROM rich_results
                    WHERE created_at >= ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (cutoff, max(1, min(20, int(limit)))),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def find_rich_result(
        self,
        *,
        query: str = "",
        device_mac: str = "",
        ttl_hours: int = 72,
    ) -> Optional[Dict[str, Any]]:
        """Находит последний сохранённый результат в пределах TTL по теме/запросу или просто самый свежий."""
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(hours=max(1, int(ttl_hours)))
        ).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM rich_results WHERE created_at >= ? ORDER BY id DESC LIMIT 100",
                    (cutoff,),
                ).fetchall()
            finally:
                conn.close()

        if not rows:
            return None

        stop_words = {
            "вчера", "вчерашний", "вчерашнее", "вчерашнего", "вчерашнюю",
            "позавчера", "позавчерашний", "сегодня", "сегодняшний", "недавний", "недавнее",
            "результат", "результаты", "результату", "поиск", "поиска", "поиску",
            "про", "что", "искал", "искали", "телегу", "телеграм", "телеграмм", "телеграме", "телеграмме",
            "скинь", "отправь", "отправить", "пришли", "прислать", "пожалуйста",
            "последний", "последняя", "последнее", "последнего", "предыдущий", "предыдущее", "предыдущую",
            "ответ", "информацию", "инфу", "ссылку", "ссылки", "рецепт", "найденное",
        }
        raw_q = (query or "").strip().lower()
        tokens = [
            t for t in re.findall(r"[a-zа-яё0-9]{3,}", raw_q)
            if t not in stop_words
        ]

        if not tokens:
            if device_mac:
                for r in rows:
                    if (r["device_mac"] or "") == device_mac:
                        return dict(r)
            return dict(rows[0])

        best_row = None
        best_score = 0
        for r in rows:
            hay = f"{r['topic'] or ''} {r['query'] or ''} {(r['plain_text'] or '')[:800]}".lower()
            score = 0
            for tok in tokens:
                if tok in hay:
                    score += 2
                elif (len(tok) >= 5 and tok[:-1] in hay) or (len(tok) >= 6 and tok[:-2] in hay):
                    score += 1
            if score > best_score:
                best_score = score
                best_row = r

        return dict(best_row) if best_row is not None and best_score > 0 else None

    def cleanup_rich_results(self, *, ttl_hours: int = 72, max_items: int = 50) -> int:
        """Удаляет устаревшие сохранённые результаты старше ttl_hours и ограничивает их число."""
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(hours=max(1, int(ttl_hours)))
        ).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                res = conn.execute(
                    """
                    DELETE FROM rich_results
                    WHERE created_at < ?
                       OR id NOT IN (SELECT id FROM rich_results ORDER BY id DESC LIMIT ?)
                    """,
                    (cutoff, max(1, int(max_items))),
                )
                conn.commit()
                return int(res.rowcount or 0)
            finally:
                conn.close()

    def save_dialogue_message(
        self,
        *,
        channel: str,
        scope_id: str,
        role: str,
        text: str,
        sender_name: str = "",
        external_msg_id: Optional[int] = None,
        reply_to_msg_id: Optional[int] = None,
        is_ephemeral: bool = False,
    ) -> Optional[int]:
        """Сохраняет реплику диалога (Telegram, колонка, часы) в единую таблицу истории."""
        clean_txt = (text or "").strip()[:3000]
        if not clean_txt or not channel or not scope_id:
            return None
        ch = str(channel).strip()
        sc = str(scope_id).strip()
        rl = "model" if str(role).strip().lower() in ("model", "assistant") else "user"
        sn = (sender_name or "").strip()[:80]
        eph = 1 if is_ephemeral else 0
        now = _now_iso()
        ext_id = int(external_msg_id) if external_msg_id is not None else None
        rep_id = int(reply_to_msg_id) if reply_to_msg_id is not None else None

        with self._lock:
            conn = self._connect()
            try:
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO dialogue_messages(
                            channel, scope_id, external_msg_id, reply_to_msg_id,
                            role, sender_name, text, is_ephemeral, sync_uuid, origin_site, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (ch, sc, ext_id, rep_id, rl, sn, clean_txt, eph, uuid.uuid4().hex, self.site_id, now, now),
                    )
                    conn.commit()
                    return int(cur.lastrowid) if cur.lastrowid is not None else None
                except sqlite3.IntegrityError:
                    if ext_id is not None:
                        conn.execute(
                            """
                            UPDATE dialogue_messages
                            SET reply_to_msg_id = COALESCE(?, reply_to_msg_id),
                                role = ?,
                                sender_name = CASE WHEN ? != '' THEN ? ELSE sender_name END,
                                text = ?,
                                is_ephemeral = ?,
                                updated_at = ?
                            WHERE channel = ? AND scope_id = ? AND external_msg_id = ?
                            """,
                            (rep_id, rl, sn, sn, clean_txt, eph, now, ch, sc, ext_id),
                        )
                        conn.commit()
                        row = conn.execute(
                            "SELECT id FROM dialogue_messages WHERE channel = ? AND scope_id = ? AND external_msg_id = ?",
                            (ch, sc, ext_id),
                        ).fetchone()
                        return int(row["id"]) if row else None
                    return None
            finally:
                conn.close()

    def get_reply_thread(
        self,
        *,
        scope_id: str,
        start_msg_id: int,
        channel: str = "tg",
        max_depth: int = 16,
        ttl_days: int = 14,
    ) -> List[Dict[str, Any]]:
        """Восстанавливает ветку переписки по цепочке reply_to_msg_id в хронологическом порядке."""
        if not scope_id or start_msg_id is None:
            return []
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(days=max(1, int(ttl_days)))
        ).isoformat()
        ch = str(channel).strip()
        sc = str(scope_id).strip()
        cur_id: Optional[int] = int(start_msg_id)
        visited = set()
        chain: List[Dict[str, Any]] = []

        with self._lock:
            conn = self._connect()
            try:
                while cur_id is not None and len(chain) < max(1, int(max_depth)):
                    if cur_id in visited:
                        break
                    visited.add(cur_id)
                    row = conn.execute(
                        """
                        SELECT id, channel, scope_id, external_msg_id, reply_to_msg_id,
                               role, sender_name, text, is_ephemeral, created_at
                        FROM dialogue_messages
                        WHERE channel = ? AND scope_id = ? AND external_msg_id = ? AND created_at >= ?
                        ORDER BY id DESC LIMIT 1
                        """,
                        (ch, sc, cur_id, cutoff),
                    ).fetchone()
                    if not row:
                        break
                    chain.append(dict(row))
                    nxt = row["reply_to_msg_id"]
                    cur_id = int(nxt) if nxt is not None else None
            finally:
                conn.close()

        chain.reverse()
        return chain

    def get_recent_dialogue(
        self,
        *,
        channel: str,
        scope_id: str,
        limit: int = 6,
        ttl_seconds: int = 300,
        include_ephemeral: bool = False,
    ) -> List[Dict[str, Any]]:
        """Возвращает последние N реплик (скользящее окно с TTL) в хронологическом порядке."""
        if not channel or not scope_id:
            return []
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(seconds=max(1, int(ttl_seconds)))
        ).isoformat()
        eph_clause = "" if include_ephemeral else "AND is_ephemeral = 0"
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"""
                    SELECT id, channel, scope_id, external_msg_id, reply_to_msg_id,
                           role, sender_name, text, is_ephemeral, created_at
                    FROM dialogue_messages
                    WHERE channel = ? AND scope_id = ? AND created_at >= ? {eph_clause}
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (str(channel).strip(), str(scope_id).strip(), cutoff, max(1, min(32, int(limit)))),
                ).fetchall()
            finally:
                conn.close()
        return [dict(r) for r in reversed(rows)]

    def cleanup_dialogue_messages(self, *, ttl_days: int = 14, max_rows: int = 5000) -> int:
        """Удаляет реплики старше ttl_days и ограничивает общий объём таблицы."""
        cutoff = (
            datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
            - datetime.timedelta(days=max(1, int(ttl_days)))
        ).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                res = conn.execute(
                    """
                    DELETE FROM dialogue_messages
                    WHERE created_at < ?
                       OR id NOT IN (SELECT id FROM dialogue_messages ORDER BY id DESC LIMIT ?)
                    """,
                    (cutoff, max(100, int(max_rows))),
                )
                conn.commit()
                return int(res.rowcount or 0)
            finally:
                conn.close()

    def get_kv(self, key: str, default: Any = None) -> Any:
        k = (key or "").strip()
        if not k:
            return default
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT value_json FROM kv_store WHERE key = ?", (k,)).fetchone()
                if not row:
                    return default
                return json.loads(row["value_json"])
            except Exception:
                return default
            finally:
                conn.close()

    def set_kv(self, key: str, value: Any, *, sync_scope: Optional[str] = None) -> None:
        k = (key or "").strip()
        if not k:
            return
        resolved_scope = resolve_kv_scope(k, sync_scope)
        payload = json.dumps(value, ensure_ascii=False)
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO kv_store(key, value_json, sync_scope, origin_site, updated_at) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, sync_scope = excluded.sync_scope, origin_site = excluded.origin_site, updated_at = excluded.updated_at
                    """,
                    (k, payload, resolved_scope, self.site_id, now),
                )
                conn.commit()
            finally:
                conn.close()


    # ------------------------------------------------------------------
    # Multi-Home Delta Sync (export / apply)
    # ------------------------------------------------------------------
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


    def create_backup(self, backup_dir: Optional[str] = None, keep_last: int = 7) -> str:
        """Создаёт горячий онлайн-бэкап SQLite через sqlite3.backup() и сжимает в .db.gz с ротацией."""
        target_dir = backup_dir or ("/data/backups" if os.path.isdir("/data") and os.access("/data", os.W_OK) else os.path.join(os.path.dirname(os.path.abspath(self.db_path)), "backups"))
        os.makedirs(target_dir, exist_ok=True)
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
        tmp_db = os.path.join(target_dir, f".tmp_porfiriy_{self.site_id}_{ts}.db")
        gz_path = os.path.join(target_dir, f"porfiriy_{self.site_id}_{ts}.db.gz")
        with self._lock:
            src_conn = self._connect()
            dst_conn = sqlite3.connect(tmp_db)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()
        with open(tmp_db, "rb") as f_in, gzip.open(gz_path, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)
        try:
            os.remove(tmp_db)
        except Exception:
            pass
        files = sorted(glob.glob(os.path.join(target_dir, f"porfiriy_{self.site_id}_*.db.gz")), reverse=True)
        for old_f in files[max(1, int(keep_last)):]:
            try:
                os.remove(old_f)
            except Exception:
                pass
        return gz_path


db_singleton = PorfiriyDB()
