import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from cluster_manager import ClusterManager
from db import PorfiriyDB
from device_manager import DeviceManager
from harness.fakes import FakeHomeAssistantAPI
from phrase_manager import PhraseManager
from quiet_mode import QuietModeManager
from scheduler import SchedulerEngine
from tool_executor import ToolExecutor
from web_server import WebServer


class Test08WebApiContracts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = PorfiriyDB(os.path.join(self._tmp.name, "web.db"))
        self.ha = FakeHomeAssistantAPI()
        self.dm = DeviceManager(storage_path=os.path.join(self._tmp.name, "devices.json"))
        self.dm.register_device("b8:87:6e:59:fb:38", {"name": "Станция Гостиная", "device_type": "yandex_station", "ip": "192.168.110.39"})
        self.pm = PhraseManager(cache_dir=os.path.join(self._tmp.name, "phrases"))
        self.opts = {
            "gemini_api_key": "super_secret_api_key_12345",
            "serper_api_key": "serper_secret_999",
            "gemini_model": "models/gemini-3.1-flash-live-preview",
            "quiet_mode_enabled": False,
        }

        def _save_opts(new_o):
            self.opts.update(new_o)

        self.ws = WebServer(
            self.dm,
            self.ha,
            lambda: dict(self.opts),
            options_save_callback=_save_opts,
            phrase_manager=self.pm,
            models_callback=lambda: [{"id": "models/gemini-3.1-flash-live-preview", "is_live": True}],
            refresh_models_callback=self._noop_async,
            ww_engine_callback=lambda: None,
            ww_engine_sync_callback=lambda o: None,
            port=0,
        )

    async def _noop_async(self):
        return []

    def tearDown(self):
        self._tmp.cleanup()

    async def test_core_http_api_contracts_secret_masking_crud_and_cluster_endpoints(self):
        cm = ClusterManager(db=self.db)
        qm = QuietModeManager()
        qm.configure(ha_api=self.ha, device_manager=self.dm, options_callback=lambda: self.opts)
        sched = SchedulerEngine()
        sched.configure(ha_api=self.ha, tool_executor=ToolExecutor(self.ha, device_manager=self.dm), device_manager=self.dm, options_callback=lambda: self.opts, db=self.db)

        with (
            patch("web_server.db_singleton", self.db),
            patch("db.db_singleton", self.db),
            patch("cluster_manager.cluster_manager_singleton", cm),
            patch("web_server.quiet_mode_singleton", qm),
            patch("quiet_mode.quiet_mode_singleton", qm),
            patch("scheduler.scheduler_singleton", sched),
        ):
            async with TestClient(TestServer(self.ws.app)) as client:
                # 1. GET /api/devices
                r_dev = await client.get("/api/devices")
                self.assertEqual(r_dev.status, 200)
                devs = await r_dev.json()
                self.assertTrue(any(d.get("mac") == "b8:87:6e:59:fb:38" for d in (devs if isinstance(devs, list) else devs.get("devices", []))))

                # 2. GET /api/global MUST mask secrets (gemini_api_key / serper_api_key never leaked in plaintext if masked or has_key set)
                r_glob = await client.get("/api/global")
                self.assertEqual(r_glob.status, 200)
                g_data = await r_glob.json()
                self.assertIn("options", g_data)
                self.assertNotEqual(g_data["options"].get("gemini_api_key"), "super_secret_api_key_12345")

                # 3. POST /api/devices/{mac}/config updates device config cleanly
                r_dcfg = await client.post("/api/devices/b8:87:6e:59:fb:38/config", json={"speaker_volume": 0.65})
                self.assertEqual(r_dcfg.status, 200)
                self.assertAlmostEqual(self.dm.get_device_config("b8:87:6e:59:fb:38")["speaker_volume"], 0.65, places=2)

                # 4. Users CRUD (/api/users)
                r_u_post = await client.post("/api/users", json={"id": "denis", "name": "Денис", "gender": "male"})
                self.assertEqual(r_u_post.status, 200)
                r_u_get = await client.get("/api/users")
                self.assertEqual(r_u_get.status, 200)
                u_json = await r_u_get.json()
                self.assertTrue(any(u["id"] == "denis" for u in u_json.get("users", u_json)))

                # 5. Memory CRUD (/api/memory)
                r_m_add = await client.post("/api/memory", json={"kind": "note", "title": "Фильтр", "content": "10SL 5 мкм"})
                self.assertEqual(r_m_add.status, 200)
                r_m_get = await client.get("/api/memory?q=Фильтр")
                self.assertEqual(r_m_get.status, 200)
                m_json = await r_m_get.json()
                self.assertGreaterEqual(len(m_json.get("items", [])), 1)

                # 6. Providers & Earcons & Quiet Mode & Schedules & Camera Snapshot & Cluster Status
                for path in (
                    "/api/providers",
                    "/api/earcons/catalog",
                    "/api/quiet_mode/status",
                    "/api/schedules",
                    "/api/areas",
                    "/api/media_players",
                    "/api/phrases/status",
                    "/api/watch/apk/info",
                    "/api/intercom_watch",
                    "/api/cluster/status",
                    "/api/camera/snapshot/camera.living_room",
                    "/api/backup/download",
                ):
                    resp = await client.get(path)
                    self.assertEqual(resp.status, 200, f"Expected 200 on {path}, got {resp.status}")

                # 7. Cluster P2P endpoint MUST reject unauthenticated requests with 403
                r_p2p_unauth = await client.get("/api/cluster/health")
                self.assertEqual(r_p2p_unauth.status, 403)


if __name__ == "__main__":
    unittest.main()
