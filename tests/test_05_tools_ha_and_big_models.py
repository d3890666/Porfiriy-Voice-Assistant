import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from big_models import BigModelPool
from db import PorfiriyDB
from device_manager import DeviceManager
from harness.fakes import FakeHomeAssistantAPI, MINIMAL_JPEG
from text_formatter import format_reply_text, normalize_ru_numbers_python
from tg_approvals import TelegramApprovalManager
from tool_executor import ToolExecutor


class Test05NativeToolsHaAndBigModels(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = PorfiriyDB(os.path.join(self._tmp.name, "test.db"))
        self.ha = FakeHomeAssistantAPI()
        self.dm = DeviceManager(storage_path=os.path.join(self._tmp.name, "devices.json"))
        self.dm.register_device("b8:87:6e:59:fb:38", {"name": "Станция", "device_type": "yandex_station", "ip": "192.168.110.39"})
        self.te = ToolExecutor(self.ha, device_manager=self.dm)

    def tearDown(self):
        self._tmp.cleanup()

    async def test_ha_target_guard_volume_step_ma_pre_post_check_and_ptz_antihallucination(self):
        opts = {"default_music_player": "media_player.station_living"}
        dev = self.dm.get_device("b8:87:6e:59:fb:38")
        ts = {}

        # 1. Target guard blocks empty entity_id on light.turn_on
        bad_res = await self.te.execute("call_ha_service", {"domain": "light", "service": "turn_on"}, opts, dev=dev, turn_state=ts)
        self.assertEqual(bad_res["status"], "error")
        self.assertIn("requires a target", bad_res["error"])

        # 2. External media_player volume_up converts to volume_set +0.12 (0.50 -> 0.62)
        vol_res = await self.te.execute(
            "call_ha_service",
            {"domain": "media_player", "service": "volume_up", "entity_id": "media_player.tv_bedroom"},
            opts,
            dev=dev,
            turn_state=ts,
        )
        self.assertIn(vol_res["status"], ("ok", "success"))
        self.assertAlmostEqual(self.ha.states["media_player.tv_bedroom"]["attributes"]["volume_level"], 0.62, places=2)

        # 3. PTZ preset change MUST warn model that no image was captured yet (anti-hallucination!)
        ptz_res = await self.te.execute(
            "call_ha_service",
            {"domain": "select", "service": "select_option", "entity_id": "select.cam_living_ptz", "parameters": {"option": "Окно"}},
            opts,
            dev=dev,
            turn_state=ts,
        )
        self.assertIn(ptz_res["status"], ("ok", "success"))
        self.assertFalse(ptz_res.get("camera_image_received", True))
        self.assertEqual(ptz_res.get("previous_preset"), "Диван")
        self.assertIn("Окно", ptz_res.get("available_presets", []))

        # 4. inspect_camera captures frames and delivers them via on_media callback for FunctionResponse.parts
        captured_media = []

        async def _on_media(frames, refs):
            captured_media.extend(frames)
            return True

        cam_res = await self.te.execute(
            "inspect_camera",
            {"entity_id": "camera.living_room", "frames": 2, "delay_seconds": 0},
            opts,
            dev=dev,
            turn_state=ts,
            on_media=_on_media,
        )
        self.assertIn(cam_res["status"], ("ok", "success"))
        self.assertEqual(len(captured_media), 2)
        self.assertTrue(captured_media[0].startswith(b"\xff\xd8") and captured_media[0].endswith(b"\xff\xd9"))

        # 5. Music Assistant pre/post check: unavailable player rejected immediately
        self.ha.states["media_player.station_living"]["state"] = "unavailable"
        ma_fail = await self.te.execute(
            "play_music_assistant",
            {"uri": "library://track/42", "media_type": "track", "player": "media_player.station_living"},
            opts,
            dev=dev,
            turn_state=ts,
        )
        self.assertEqual(ma_fail["status"], "error")

        # Available player transitions to playing and passes post-check
        self.ha.states["media_player.station_living"]["state"] = "idle"
        with patch("asyncio.sleep", new=AsyncMock()):
            ma_ok = await self.te.execute(
                "play_music_assistant",
                {"uri": "library://track/42", "media_type": "track", "player": "media_player.station_living"},
                opts,
                dev=dev,
                turn_state=ts,
            )
        self.assertTrue(ma_ok.get("success") or ma_ok.get("status") in ("ok", "success"))
        self.assertEqual(ma_ok["player_state"], "playing")

        # 6. set_assistant_audio adjusts Porfiriy voice / earcons independently of HA media_player
        aud_res = await self.te.execute(
            "set_assistant_audio",
            {"target": "voice", "action": "set", "level": 45},
            opts,
            dev=dev,
            turn_state=ts,
        )
        self.assertIn(aud_res["status"], ("ok", "success"))
        self.assertAlmostEqual(self.dm.get_device_config("b8:87:6e:59:fb:38")["speaker_volume"], 0.45, places=2)

    async def test_sensitive_tool_voiceprint_guard_triggers_tg_approval(self):
        dev = self.dm.get_device("b8:87:6e:59:fb:38")
        # Speaker NOT verified by voiceprint on shared speaker -> sensitive tool (lock / keenetic / mail) blocked & routed to TG approval!
        ts_unverified = {"speaker_verified": False, "speaker_user_id": ""}
        with patch("voiceprint.voiceprint_singleton") as mock_vp, patch("tg_approvals.approval_manager") as mock_appr:
            mock_vp.has_enrolled_users.return_value = True
            mock_vp.is_model_ready.return_value = True
            mock_appr.request_approval = AsyncMock(return_value={"sent": True, "approval_id": "ap1"})
            res = await self.te.execute(
                "call_ha_service",
                {"domain": "lock", "service": "unlock", "entity_id": "lock.front_door"},
                {},
                dev=dev,
                turn_state=ts_unverified,
            )
        self.assertEqual(res["status"], "approval_required")
        mock_appr.request_approval.assert_awaited_once()

    async def test_russian_itn_and_big_model_pool_ban_persistence(self):
        # Pure Python Russian number ITN -> 'Температура 23,5°, цена 2 тыс. 500 ₽'
        txt = normalize_ru_numbers_python("Температура двадцать три целых пять десятых градуса, цена две тысячи пятьсот рублей")
        self.assertIn("23,5", txt)
        self.assertTrue("2500" in txt or "2 тыс. 500" in txt)
        formatted = await format_reply_text("Встреча в пятнадцать тридцать", {"normalize_numbers_enabled": True, "big_models_enabled": False})
        self.assertTrue("15" in formatted and "30" in formatted)

        # BigModelPool persistent 4h ban on fatal model error & key fallback on quota error
        pool = BigModelPool()
        pool.configure_db(self.db)
        calls = []

        async def _fake_single(model_id, api_key, prompt, **kw):
            calls.append((model_id, api_key))
            if model_id == "models/dead-model":
                raise RuntimeError("404 Model not found")
            if api_key == "key1":
                raise RuntimeError("429 Resource has been exhausted (quota)")
            return "Сжатый ответ от BigModel"

        pool._call_single_model = _fake_single
        ans = await pool.run_text_task(
            "Сделай выжимку",
            {
                "gemini_api_key": "key1,key2",
                "big_models_enabled": True,
                "big_models_pool": [
                    {"model": "models/dead-model", "priority": 1, "enabled": True},
                    {"model": "models/gemini-2.5-pro", "priority": 2, "enabled": True},
                ],
            },
        )
        self.assertTrue(ans["success"])
        self.assertEqual(ans["text"], "Сжатый ответ от BigModel")
        self.assertEqual(calls, [("models/dead-model", "key1"), ("models/gemini-2.5-pro", "key1"), ("models/gemini-2.5-pro", "key2")])
        # Verify dead-model ban persisted to kv_store["big_models_health_v1"]
        saved_health = self.db.get_kv("big_models_health_v1")
        self.assertIsNotNone(saved_health)


if __name__ == "__main__":
    unittest.main()
