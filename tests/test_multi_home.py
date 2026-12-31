import asyncio
import base64
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp import web

BACKEND_DIR = str(Path(__file__).resolve().parent.parent / "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from db import PorfiriyDB, resolve_job_sync_scope, resolve_kv_scope, resolve_memory_sync_scope
from cluster_manager import ClusterManager


class TestMultiHomeCluster(unittest.TestCase):
    def test_01_kv_scope_registry_mandatory(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = PorfiriyDB(db_path=os.path.join(tmp, "kv.db"), site_id="moscow")
            with self.assertRaises(ValueError):
                db.set_kv("unregistered_mystery_key", {"x": 1})
            db.set_kv("digest_cursors", {"tg": {"a": 1}})
            db.set_kv("homelab_watchdog_state", {"ok": True})
            db.set_kv("custom_tmp_key", {"a": 1}, sync_scope="local")
            self.assertEqual(db.get_kv("digest_cursors"), {"tg": {"a": 1}})
            self.assertEqual(db.get_kv("custom_tmp_key"), {"a": 1})

    def test_02_legacy_v1_to_v2_migration_and_fts(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "legacy_v1.db")
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
                INSERT INTO schema_migrations(version, applied_at) VALUES (1, '2026-01-01T00:00:00+00:00');
                CREATE TABLE users (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, gender TEXT DEFAULT 'unknown',
                    voice_notes TEXT DEFAULT '', persona_notes TEXT DEFAULT '',
                    voice_embedding BLOB DEFAULT NULL, is_active INTEGER DEFAULT 1,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                INSERT INTO users VALUES ('denis', 'Денис', 'male', '', '', NULL, 1, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
                CREATE TABLE user_channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, channel_type TEXT NOT NULL,
                    channel_value TEXT NOT NULL, label TEXT DEFAULT '', is_primary INTEGER DEFAULT 1
                );
                INSERT INTO user_channels(user_id, channel_type, channel_value) VALUES ('denis', 'telegram_chat', '111222');
                INSERT INTO user_channels(user_id, channel_type, channel_value) VALUES ('denis', 'ha_tracker', 'person.denis');
                CREATE TABLE tool_providers (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, description TEXT DEFAULT '',
                    enabled INTEGER DEFAULT 0, config_json TEXT DEFAULT '{}', cached_tools_json TEXT DEFAULT '[]',
                    last_sync_at TEXT, status TEXT DEFAULT 'idle', last_error TEXT DEFAULT '',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE provider_accounts (
                    id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, owner_user_id TEXT, label TEXT NOT NULL,
                    credentials_json TEXT DEFAULT '{}', settings_json TEXT DEFAULT '{}', enabled INTEGER DEFAULT 1,
                    status TEXT DEFAULT 'idle', last_error TEXT DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE memory_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_user_id TEXT, kind TEXT NOT NULL,
                    list_name TEXT DEFAULT '', title TEXT DEFAULT '', content TEXT NOT NULL,
                    tags TEXT DEFAULT '', priority INTEGER DEFAULT 1, is_pinned INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'active', expires_at TEXT, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, last_accessed_at TEXT, access_count INTEGER DEFAULT 0
                );
                CREATE VIRTUAL TABLE memory_fts USING fts5(title, content, tags, content='memory_items', content_rowid='id', tokenize='unicode61');
                CREATE TRIGGER memory_ai AFTER INSERT ON memory_items BEGIN
                    INSERT INTO memory_fts(rowid, title, content, tags) VALUES (new.id, new.title, new.content, new.tags);
                END;
                INSERT INTO memory_items(owner_user_id, kind, title, content, created_at, updated_at)
                VALUES ('denis', 'playbook', 'Камера', 'Пресет 1', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
                INSERT INTO memory_items(owner_user_id, kind, list_name, content, created_at, updated_at)
                VALUES (NULL, 'list_item', 'покупки', 'Молоко', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
                CREATE TABLE memory_cleanup_log (id INTEGER PRIMARY KEY AUTOINCREMENT, run_at TEXT NOT NULL, expired_count INTEGER DEFAULT 0, archived_count INTEGER DEFAULT 0, merged_count INTEGER DEFAULT 0, summary TEXT DEFAULT '');
                CREATE TABLE scheduled_jobs (
                    id TEXT PRIMARY KEY, job_type TEXT NOT NULL, title TEXT DEFAULT '', owner_user_id TEXT,
                    cron_or_run_at TEXT NOT NULL, payload_json TEXT DEFAULT '{}', trigger_json TEXT DEFAULT '{}',
                    action_json TEXT DEFAULT '{}', state_json TEXT DEFAULT '{}', notify_channel TEXT DEFAULT '',
                    quiet_hours TEXT DEFAULT '', one_shot INTEGER DEFAULT 0, enabled INTEGER DEFAULT 1,
                    status TEXT DEFAULT 'active', last_run_at TEXT, next_run_at TEXT, last_status TEXT DEFAULT '',
                    last_error TEXT DEFAULT '', consecutive_errors INTEGER DEFAULT 0, created_at TEXT DEFAULT '', updated_at TEXT DEFAULT ''
                );
                INSERT INTO scheduled_jobs(id, job_type, title, cron_or_run_at, trigger_json, action_json)
                VALUES ('j_ha', 'ha_event', 'Свет', '', '{"type":"ha_event","entity_id":"light.hall"}', '{"type":"direct_tool","tool":"call_ha_service"}');
                INSERT INTO scheduled_jobs(id, job_type, title, cron_or_run_at, trigger_json, action_json)
                VALUES ('j_tg', 'once', 'Купить угли', '2026-12-20T10:00:00+00:00', '{"type":"once"}', '{"type":"direct_tool","tool":"send_to_telegram"}');
                CREATE TABLE job_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, started_at TEXT NOT NULL, duration_ms INTEGER DEFAULT 0, status TEXT NOT NULL, summary TEXT DEFAULT '', error TEXT DEFAULT '');
                CREATE TABLE tool_audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, provider_id TEXT, tool_name TEXT NOT NULL, speaker_user_id TEXT, device_mac TEXT, args_preview TEXT DEFAULT '', status TEXT NOT NULL, duration_ms INTEGER DEFAULT 0, error TEXT DEFAULT '');
                CREATE TABLE rich_results (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, topic TEXT DEFAULT '', query TEXT DEFAULT '', html_text TEXT NOT NULL, plain_text TEXT DEFAULT '', device_mac TEXT DEFAULT '', created_at TEXT NOT NULL);
                CREATE TABLE tg_card_actions (id TEXT PRIMARY KEY, action_type TEXT NOT NULL, payload_json TEXT NOT NULL, owner_user_id TEXT DEFAULT 'family', chat_id TEXT DEFAULT '', status TEXT DEFAULT 'active', created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
                CREATE TABLE dialogue_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL, scope_id TEXT NOT NULL, external_msg_id INTEGER, reply_to_msg_id INTEGER, role TEXT NOT NULL, sender_name TEXT DEFAULT '', text TEXT NOT NULL, is_ephemeral INTEGER DEFAULT 0, created_at TEXT NOT NULL);
                CREATE TABLE kv_store (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
                """
            )
            conn.commit()
            conn.close()

            db = PorfiriyDB(db_path=db_path, site_id="moscow")
            mh = db.get_provider("builtin.multi_home")
            self.assertIsNotNone(mh)
            self.assertTrue(mh["enabled"])

            pb = db.search_memory(query="Пресет", kind="playbook")
            self.assertEqual(len(pb), 1)
            self.assertEqual(pb[0]["sync_scope"], "local")

            li = db.search_memory(query="Молоко", kind="list_item")
            self.assertEqual(len(li), 1)
            self.assertEqual(li[0]["sync_scope"], "shared")

            self.assertEqual(db.get_scheduled_job("j_ha")["sync_scope"], "local")
            self.assertEqual(db.get_scheduled_job("j_tg")["sync_scope"], "shared")

    def test_03_two_node_live_cluster_sync_failover_and_delegation(self):
        asyncio.run(self._async_two_node_test())

    async def _async_two_node_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_msk = PorfiriyDB(db_path=os.path.join(tmp, "moscow.db"), site_id="moscow")
            db_dch = PorfiriyDB(db_path=os.path.join(tmp, "dacha.db"), site_id="dacha")
            token = "test-wg-secret-token"

            cm_msk = ClusterManager(db=db_msk)
            cm_dch = ClusterManager(db=db_dch)
            cm_msk._heartbeat_interval_s = 0.2
            cm_dch._heartbeat_interval_s = 0.2

            forwarded_to_dacha = []

            def make_app(db_inst: PorfiriyDB, cm_inst: ClusterManager, is_dacha: bool = False):
                app = web.Application()

                async def h_health(req):
                    if not cm_inst.verify_token(req.headers.get("X-Porfiriy-Cluster-Token", "")):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    return web.json_response(cm_inst.get_status_snapshot())

                async def h_sync(req):
                    if not cm_inst.verify_token(req.headers.get("X-Porfiriy-Cluster-Token", "")):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    body = await req.json()
                    applied = db_inst.apply_sync_delta(body.get("delta") or {})
                    p_delta = db_inst.export_sync_delta(str(body.get("since") or ""), exclude_origin=cm_inst.peer_site_id)
                    return web.json_response({"server_now": p_delta["server_now"], "applied": applied, "delta": p_delta})

                async def h_delegate(req):
                    if not cm_inst.verify_token(req.headers.get("X-Porfiriy-Cluster-Token", "")):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    body = await req.json()
                    dummy_jpg = base64.b64encode(b"\xff\xd8\xff\xe0dummy").decode("ascii")
                    return web.json_response({"status": "ok", "home": cm_inst.site_title, "reply": f"Выполнено в {cm_inst.site_title}: {body.get('request')}", "images_b64": [dummy_jpg]})

                async def h_tg(req):
                    if not cm_inst.verify_token(req.headers.get("X-Porfiriy-Cluster-Token", "")):
                        return web.json_response({"error": "Forbidden"}, status=403)
                    body = await req.json()
                    if is_dacha:
                        forwarded_to_dacha.append(body.get("message"))
                    return web.json_response({"accepted": True})

                app.router.add_get("/api/cluster/health", h_health)
                app.router.add_post("/api/cluster/sync", h_sync)
                app.router.add_post("/api/cluster/delegate", h_delegate)
                app.router.add_post("/api/cluster/tg_message", h_tg)
                return app

            runner_msk = web.AppRunner(make_app(db_msk, cm_msk))
            runner_dch = web.AppRunner(make_app(db_dch, cm_dch, is_dacha=True))
            await runner_msk.setup()
            await runner_dch.setup()
            site_msk = web.TCPSite(runner_msk, "127.0.0.1", 0)
            site_dch = web.TCPSite(runner_dch, "127.0.0.1", 0)
            await site_msk.start()
            await site_dch.start()
            port_msk = site_msk._server.sockets[0].getsockname()[1]
            port_dch = site_dch._server.sockets[0].getsockname()[1]

            db_msk.upsert_provider(
                provider_id="builtin.multi_home", kind="builtin", title="Multi-Home", enabled=True,
                config={"site_id": "moscow", "site_title": "Москва", "peer_site_id": "dacha", "peer_site_title": "Дача", "peer_url": f"http://127.0.0.1:{port_dch}", "peer_token": token, "preferred_role": "primary", "failover_timeout_s": 1.0, "sync_interval_s": 20},
            )
            db_dch.upsert_provider(
                provider_id="builtin.multi_home", kind="builtin", title="Multi-Home", enabled=True,
                config={"site_id": "dacha", "site_title": "Дача", "peer_site_id": "moscow", "peer_site_title": "Москва", "peer_url": f"http://127.0.0.1:{port_msk}", "peer_token": token, "preferred_role": "standby", "failover_timeout_s": 1.0, "sync_interval_s": 20},
            )
            cm_msk.reload_config()
            cm_dch.reload_config()

            # 0. Configured provider & voiceprint on Moscow must NOT be overwritten by fresh Dacha seed
            db_msk.upsert_provider(
                provider_id="builtin.telegram_bot", kind="builtin", title="TG", enabled=True,
                config={"mode": "direct_bot", "bot_token": "123:abc"},
            )
            await cm_dch.sync_with_peer()
            self.assertTrue(db_msk.get_provider("builtin.telegram_bot")["enabled"])
            self.assertTrue(db_dch.get_provider("builtin.telegram_bot")["enabled"])

            # 1. Shared vs Local isolation
            item_milk = db_msk.add_memory_item(kind="list_item", list_name="покупки", content="Молоко")
            db_msk.add_memory_item(kind="playbook", title="Камера", content="Московский пресет")
            db_dch.add_memory_item(kind="playbook", title="Котёл", content="Дачный котёл")
            db_msk.save_dialogue_message(channel="tg", scope_id="111", role="user", text="Привет из Москвы")
            db_msk.upsert_scheduled_job(job_id="job_tg_shared", job_type="once", title="Купить угли", trigger={"type": "once"}, action={"type": "direct_tool", "tool": "send_to_telegram", "args": {"text": "угли"}})
            db_dch.upsert_scheduled_job(job_id="job_ha_dacha", job_type="ha_event", title="Дачный свет", trigger={"type": "ha_event", "entity_id": "switch.boiler"}, action={"type": "direct_tool", "tool": "call_ha_service", "args": {"domain": "switch", "service": "turn_on"}})

            res = await cm_msk.sync_with_peer()
            self.assertEqual(res["status"], "ok")

            # Дача получила Молоко, чат и TG-задачу, но НЕ получила московский playbook
            self.assertEqual(len(db_dch.search_memory(query="Молоко", kind="list_item")), 1)
            self.assertEqual(len(db_dch.search_memory(query="Московский", kind="playbook")), 0)
            self.assertIsNotNone(db_dch.get_scheduled_job("job_tg_shared"))
            self.assertIsNone(db_msk.get_scheduled_job("job_ha_dacha"))

            # 2. Offline partition & tombstone deletion
            db_dch.delete_memory_item(db_dch.search_memory(query="Молоко", kind="list_item")[0]["id"])
            db_dch.add_memory_item(kind="note", title="Дача", content="Заменить фильтр 10SL")
            await cm_dch.sync_with_peer()
            self.assertEqual(len(db_msk.search_memory(query="Молоко", kind="list_item")), 0)
            self.assertEqual(len(db_msk.search_memory(query="фильтр", kind="note")), 1)

            # 3. Active/Standby Failover
            self.assertTrue(cm_msk.should_poll_telegram())
            self.assertFalse(cm_dch.should_poll_telegram())
            await runner_msk.cleanup()  # Москва упала
            cm_dch._peer_last_seen_mono = time.monotonic() - 2.0
            await cm_dch.check_peer_health()
            cm_dch._recompute_role()
            self.assertTrue(cm_dch.should_poll_telegram())
            self.assertTrue(cm_dch._failover_active)

            # 4. Delegation & TG routing
            del_res = await cm_msk.delegate_command("dacha", "включи конвектор")
            self.assertEqual(del_res["status"], "ok")
            self.assertEqual(len(del_res.get("_images") or []), 1)

            cm_msk._peer_online = True
            ok_fwd = await cm_msk.forward_tg_message_to_peer({"text": "включи свет", "chat": {"id": 1}})
            self.assertTrue(ok_fwd)
            self.assertEqual(len(forwarded_to_dacha), 1)

            await runner_dch.cleanup()

    def test_04_standby_no_instant_failover_on_boot(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_dch = PorfiriyDB(db_path=os.path.join(tmp, "dacha.db"), site_id="dacha")
            db_dch.upsert_provider(
                provider_id="builtin.multi_home",
                kind="builtin",
                title="Multi-Home",
                enabled=True,
                config={
                    "site_id": "dacha",
                    "site_title": "Дача",
                    "peer_site_id": "moscow",
                    "peer_site_title": "Москва",
                    "peer_url": "http://127.0.0.1:1",
                    "peer_token": "tok",
                    "preferred_role": "standby",
                    "failover_timeout_s": 35.0,
                    "sync_interval_s": 20,
                },
            )
            cm = ClusterManager(db=db_dch)
            cm._started_mono = time.monotonic()
            cm._peer_last_seen_mono = 0.0
            cm._peer_online = False

            cm._recompute_role()
            self.assertFalse(cm.is_primary())
            self.assertFalse(cm.should_poll_telegram())
            self.assertFalse(cm._failover_active)

            cm._started_mono = time.monotonic() - 36.0
            cm._recompute_role()
            self.assertTrue(cm.is_primary())
            self.assertTrue(cm.should_poll_telegram())
            self.assertTrue(cm._failover_active)


if __name__ == "__main__":
    unittest.main()
