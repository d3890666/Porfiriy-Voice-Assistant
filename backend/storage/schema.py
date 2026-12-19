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

class SchemaMixin:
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
