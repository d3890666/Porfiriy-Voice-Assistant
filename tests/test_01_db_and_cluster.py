import gzip
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from cluster_manager import ClusterManager
from db import KV_SCOPE_REGISTRY, SEED_EPOCH, SYNC_PROTOCOL_VERSION, PorfiriyDB
from harness.fakes import FakeGeminiClientFactory, FakeHomeAssistantAPI, make_sine_pcm16
from plugins.multi_home import MultiHomePlugin
from tool_executor import ToolExecutor


class Test01DbAndClusterInvariants(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_msk = PorfiriyDB(os.path.join(self._tmp.name, "msk.db"), site_id="moscow")
        self.db_dch = PorfiriyDB(os.path.join(self._tmp.name, "dch.db"), site_id="dacha")

    def tearDown(self):
        self._tmp.cleanup()

    def test_all_15_tables_fts5_yo_normalization_and_playbook_protection(self):
        # Verify all 15 tables exist
        conn = sqlite3.connect(self.db_msk.db_path)
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        conn.close()
        for expected in (
            "schema_migrations", "users", "user_channels", "tool_providers", "provider_accounts",
            "memory_items", "memory_fts", "memory_cleanup_log", "scheduled_jobs", "job_runs",
            "tool_audit_log", "rich_results", "tg_card_actions", "dialogue_messages", "kv_store",
        ):
            self.assertIn(expected, tables)

        # Verify Russian ё/е normalization & stemming in search_memory
        self.db_msk.add_memory_item(kind="fact", title="Котёл", content="Тёплый пол на кухне включён на 26 градусов")
        hits_e = self.db_msk.search_memory(query="котел теплый")
        self.assertEqual(len(hits_e), 1)
        self.assertIn("Котёл", hits_e[0]["title"])

        # Playbook cannot be pinned and must NEVER be evicted by cap cleanup (min cap floor is 50)
        pb = self.db_msk.add_memory_item(kind="playbook", title="Пресеты камеры", content="Окно, Диван", is_pinned=True)
        self.assertFalse(pb["is_pinned"])
        for i in range(60):
            self.db_msk.add_memory_item(kind="fact", content=f"Уникальный факт номер {i} про систему")
        cleanup_res = self.db_msk.run_memory_cleanup(max_active_items=50)
        self.assertGreaterEqual(cleanup_res["capped_count"], 5)
        # Playbook is still active!
        pbs_after = self.db_msk.search_memory(kind="playbook")
        self.assertEqual(len(pbs_after), 1)
        self.assertEqual(pbs_after[0]["title"], "Пресеты камеры")

    def test_kv_scope_registry_seed_epoch_voiceprint_coalesce_and_hot_backup(self):
        # Unregistered KV key without explicit sync_scope MUST raise ValueError
        with self.assertRaises(ValueError):
            self.db_msk.set_kv("unregistered_mystery_key", {"a": 1})

        # Registered shared vs local KV keys
        self.db_msk.set_kv("digest_cursors", {"ch1": 100})
        self.db_msk.set_kv("intercom_active_watch", {"expires_at": "2099-01-01T00:00:00+00:00"})

        # Enroll voice embedding on Moscow directly in SQLite; Dacha has NULL voice_embedding with newer timestamp -> COALESCE must preserve Moscow's embedding!
        from contextlib import closing
        self.db_msk.upsert_user(user_id="denis", name="Денис")
        with closing(self.db_msk._connect()) as conn:
            conn.execute("UPDATE users SET voice_embedding = ? WHERE id = 'denis'", (b"\x01\x02\x03\x04_EMB",))
            conn.commit()
        self.db_dch.upsert_user(user_id="denis", name="Денис Дача")

        delta_dch = self.db_dch.export_sync_delta("", exclude_origin="moscow")
        self.assertEqual(delta_dch["protocol_version"], SYNC_PROTOCOL_VERSION)
        self.db_msk.apply_sync_delta(delta_dch)

        with closing(self.db_msk._connect()) as conn:
            emb_row = conn.execute("SELECT voice_embedding FROM users WHERE id = 'denis'").fetchone()
        self.assertEqual(bytes(emb_row[0]), b"\x01\x02\x03\x04_EMB")

        # Sync Moscow -> Dacha: shared digest_cursors arrives, local intercom_active_watch stays strictly local
        delta_msk = self.db_msk.export_sync_delta("", exclude_origin="dacha")
        self.db_dch.apply_sync_delta(delta_msk)
        self.assertEqual(self.db_dch.get_kv("digest_cursors"), {"ch1": 100})
        self.assertIsNone(self.db_dch.get_kv("intercom_active_watch"))

        # Protocol version mismatch MUST raise ValueError
        bad_delta = dict(delta_msk, protocol_version=SYNC_PROTOCOL_VERSION + 99)
        with self.assertRaises(ValueError):
            self.db_dch.apply_sync_delta(bad_delta)

        # Hot backup creation and integrity check
        bdir = os.path.join(self._tmp.name, "backups")
        bpath = self.db_msk.create_backup(backup_dir=bdir, keep_last=3)
        self.assertTrue(os.path.exists(bpath))
        if bpath.endswith(".gz"):
            raw_db = os.path.join(self._tmp.name, "restored.db")
            with gzip.open(bpath, "rb") as f_in, open(raw_db, "wb") as f_out:
                f_out.write(f_in.read())
        else:
            raw_db = bpath
        chk_conn = sqlite3.connect(raw_db)
        self.assertEqual(chk_conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        chk_conn.close()

    def test_reply_thread_cycle_protection_and_rich_results_lookup(self):
        # Save reply chain 10 -> 11 -> 12 and artificial self-cycle
        self.db_msk.save_dialogue_message(channel="tg", scope_id="chat1", external_msg_id=10, reply_to_msg_id=12, role="user", text="Старт")
        self.db_msk.save_dialogue_message(channel="tg", scope_id="chat1", external_msg_id=11, reply_to_msg_id=10, role="assistant", text="Ответ 1")
        self.db_msk.save_dialogue_message(channel="tg", scope_id="chat1", external_msg_id=12, reply_to_msg_id=11, role="user", text="Уточнение")
        thread = self.db_msk.get_reply_thread(channel="tg", scope_id="chat1", start_msg_id=12, max_depth=8)
        self.assertEqual(len(thread), 3)

        # Rich results save & lookup by topic/device
        rid = self.db_msk.save_rich_result(
            kind="web_search",
            topic="Рецепт борща",
            query="рецепт борща классический",
            html_text="<b>Борщ</b>: 500 г говядины",
            plain_text="Борщ: 500 г говядины",
            device_mac="aa:bb:cc:dd:ee:ff",
        )
        self.assertGreater(rid, 0)
        found = self.db_msk.find_rich_result(query="борщ", device_mac="aa:bb:cc:dd:ee:ff")
        self.assertIsNotNone(found)
        self.assertIn("500 г говядины", found["html_text"])

    async def test_execute_local_delegated_request_uses_live_api_with_no_recursion(self):
        ha = FakeHomeAssistantAPI()
        te = ToolExecutor(ha)
        cm = ClusterManager(db=self.db_dch)
        opts = {"gemini_api_key": "test-key", "gemini_model": "models/gemini-3.1-flash-live-preview"}
        cm.configure(
            db=self.db_dch,
            ha_api=ha,
            tool_executor=te,
            options_callback=lambda: opts,
            options_save_callback=lambda o: None,
        )

        fake_gemini = FakeGeminiClientFactory()
        fake_gemini.enqueue_session([
            {"tool_calls": [{"id": "c1", "name": "call_ha_service", "args": {"domain": "light", "service": "turn_on", "entity_id": "light.kitchen"}}]},
            {"output_transcript": "Включил свет на кухне на даче.", "audio_pcm": make_sine_pcm16(duration_s=0.1, sr=24000), "turn_complete": True},
        ])

        with patch("gemini_client.GeminiProxyClient", fake_gemini.make_client_class()):
            res = await cm.execute_local_delegated_request("включи свет на кухне")

        self.assertEqual(res["status"], "ok")
        self.assertIn("Включил свет", res["reply"])
        self.assertEqual(ha.states["light.kitchen"]["state"], "on")
        # Verify Live API invariants in GeminiProxyClient constructor
        self.assertEqual(len(fake_gemini.created_clients), 1)
        kw = fake_gemini.created_clients[0]["kwargs"]
        self.assertEqual(kw["response_modalities"], ["AUDIO"])
        self.assertTrue(kw["manual_vad"])

        # MultiHomePlugin recursion guard when turn_state['allow_cluster_delegate'] is False
        plugin = MultiHomePlugin()
        rec_res = await plugin.execute_tool(
            "delegate_to_home",
            {"home": "dacha", "request": "тест"},
            {"db": self.db_msk, "turn_state": {"allow_cluster_delegate": False}},
        )
        self.assertEqual(rec_res["status"], "error")


if __name__ == "__main__":
    unittest.main()
