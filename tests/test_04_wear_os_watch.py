import asyncio
import hashlib
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from db import PorfiriyDB
from device_manager import DeviceManager
from harness.fakes import FakeGeminiClientFactory, FakeHomeAssistantAPI, make_sine_pcm16
from test_03_station_native_and_ssh import FakeWebSocketConnection


class Test04WearOsWatch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    async def test_watch_ws_turn_itn_formatting_send_to_tg_and_apk_ota_sha256(self):
        import main as main_mod

        fake_ws = FakeWebSocketConnection()
        fake_ha = FakeHomeAssistantAPI()
        fake_db = PorfiriyDB(os.path.join(self._tmp.name, "watch.db"))
        fake_db.upsert_user(user_id="denis", name="Денис", telegram_chat_id="1234567")
        fake_dm = DeviceManager(storage_path=os.path.join(self._tmp.name, "devices.json"))

        # Prepare fake APK file for OTA streaming test
        apk_bytes = b"PK\x03\x04FAKE_SIGNED_WEAR_OS_APK_PAYLOAD" * 200
        apk_sha256 = hashlib.sha256(apk_bytes).hexdigest()
        apk_path = os.path.join(self._tmp.name, "porfiriy-watch.apk")
        with open(apk_path, "wb") as f:
            f.write(apk_bytes)
        fake_dm.get_watch_apk_path = lambda: apk_path

        mac = "watch_pixel2_denis"
        reg_data = {
            "type": "register",
            "mac": mac,
            "name": "Pixel Watch 2",
            "device_type": "wear_os",
            "firmware": "1.0.4",
        }
        fake_dm.register_device(mac, reg_data, ws=fake_ws)
        await fake_dm.update_device_config(mac, {"assigned_user_id": "denis"})

        fake_gemini = FakeGeminiClientFactory()
        fake_gemini.enqueue_session([
            {
                "input_transcript": "сколько градусов в гостиной",
                "output_transcript": "В гостиной двадцать три целых пять десятых градуса.",
                "audio_pcm": make_sine_pcm16(duration_s=0.1, sr=24000),
                "turn_complete": True,
            }
        ])

        opts = {
            "gemini_api_key": "test-key",
            "gemini_model": "models/gemini-3.1-flash-live-preview",
            "normalize_numbers_enabled": True,
            "big_models_enabled": False,
        }

        sent_tg_messages = []

        async def _fake_tg_send(**kwargs):
            sent_tg_messages.append(kwargs)
            return {"status": "ok", "ok": True, "message_id": 777}

        with (
            patch.object(main_mod, "device_manager", fake_dm),
            patch.object(main_mod, "ha_api_singleton", fake_ha),
            patch.object(main_mod, "db_singleton", fake_db),
            patch.object(main_mod, "get_options", return_value=opts),
            patch.object(main_mod, "GeminiProxyClient", fake_gemini.make_client_class()),
            patch("plugins.telegram_bot.TelegramBotPlugin.send_message", side_effect=_fake_tg_send),
        ):
            watch_task = asyncio.create_task(main_mod.handle_watch_client(fake_ws, mac, reg_data))
            await asyncio.sleep(0.08)

            # 1. Watch streams audio chunks + end_of_speech
            for _ in range(3):
                await fake_ws.push_client_pcm(make_sine_pcm16(duration_s=0.2, sr=16000, amp=0.35))
            await fake_ws.push_client_json({"type": "end_of_speech"})

            for _ in range(40):
                if any(m.get("type") == "turn_complete" for m in fake_ws.sent_json):
                    break
                await asyncio.sleep(0.05)

            # Verify text_delta / turn_complete arrived with formatted Russian ITN ('23,5')
            all_texts = " ".join(str(m.get("text", "")) for m in fake_ws.sent_json if m.get("type") in ("text_delta", "turn_complete"))
            self.assertIn("23,5", all_texts)

            # 2. Watch one-tap 'send_to_tg' -> sends to Denis TG and replies 'tg_sent'
            await fake_ws.push_client_json({"type": "send_to_tg", "text": "В гостиной 23,5°."})
            for _ in range(20):
                if any(m.get("type") == "tg_sent" for m in fake_ws.sent_json):
                    break
                await asyncio.sleep(0.05)
            self.assertTrue(any(m.get("type") == "tg_sent" and (m.get("ok") or m.get("status") == "ok" or m.get("success")) for m in fake_ws.sent_json))
            self.assertEqual(len(sent_tg_messages), 1)

            # 3. Watch requests OTA APK download -> apk_start (with sha256) -> binary chunks -> apk_end
            fake_ws.sent_binary.clear()
            await fake_ws.push_client_json({"type": "download_apk"})
            for _ in range(30):
                if any(m.get("type") == "apk_end" for m in fake_ws.sent_json):
                    break
                await asyncio.sleep(0.05)

            apk_starts = [m for m in fake_ws.sent_json if m.get("type") == "apk_start"]
            self.assertEqual(len(apk_starts), 1)
            self.assertEqual(apk_starts[0].get("sha256"), apk_sha256)
            received_apk = b"".join(fake_ws.sent_binary)
            self.assertEqual(hashlib.sha256(received_apk).hexdigest(), apk_sha256)

            await fake_ws.close_from_client()
            await asyncio.wait_for(watch_task, timeout=3.0)

    async def test_watch_ws_empty_end_of_speech_resets_immediately(self):
        import main as main_mod

        fake_ws = FakeWebSocketConnection()
        fake_ha = FakeHomeAssistantAPI()
        fake_db = PorfiriyDB(os.path.join(self._tmp.name, "watch_empty_eos.db"))
        fake_dm = DeviceManager(storage_path=os.path.join(self._tmp.name, "devices_empty_eos.json"))

        mac = "watch_empty_eos"
        reg_data = {"type": "register", "mac": mac, "name": "Pixel Watch 2", "device_type": "wear_os", "firmware": "1.0.5"}
        fake_dm.register_device(mac, reg_data, ws=fake_ws)

        fake_gemini = FakeGeminiClientFactory()
        fake_gemini.enqueue_session([])
        opts = {"gemini_api_key": "test-key", "gemini_model": "models/gemini-3.1-flash-live-preview"}

        with (
            patch.object(main_mod, "device_manager", fake_dm),
            patch.object(main_mod, "ha_api_singleton", fake_ha),
            patch.object(main_mod, "db_singleton", fake_db),
            patch.object(main_mod, "get_options", return_value=opts),
            patch.object(main_mod, "GeminiProxyClient", fake_gemini.make_client_class()),
        ):
            watch_task = asyncio.create_task(main_mod.handle_watch_client(fake_ws, mac, reg_data))
            await asyncio.sleep(0.08)

            await fake_ws.push_client_json({"type": "end_of_speech"})
            for _ in range(20):
                if any(m.get("type") == "state" and m.get("state") == "idle" for m in fake_ws.sent_json):
                    break
                await asyncio.sleep(0.05)

            self.assertTrue(
                any(m.get("type") == "error" and "Не расслышал" in str(m.get("message", "")) for m in fake_ws.sent_json)
            )
            self.assertTrue(
                any(m.get("type") == "state" and m.get("state") == "idle" for m in fake_ws.sent_json)
            )
            self.assertEqual(fake_dm.get_device(mac).get("state"), "idle")

            await fake_ws.close_from_client()
            await asyncio.wait_for(watch_task, timeout=3.0)

    async def test_watch_ws_empty_turn_complete_resets_immediately(self):
        import main as main_mod

        fake_ws = FakeWebSocketConnection()
        fake_ha = FakeHomeAssistantAPI()
        fake_db = PorfiriyDB(os.path.join(self._tmp.name, "watch_empty_tc.db"))
        fake_dm = DeviceManager(storage_path=os.path.join(self._tmp.name, "devices_empty_tc.json"))

        mac = "watch_empty_tc"
        reg_data = {"type": "register", "mac": mac, "name": "Pixel Watch 2", "device_type": "wear_os", "firmware": "1.0.5"}
        fake_dm.register_device(mac, reg_data, ws=fake_ws)

        fake_gemini = FakeGeminiClientFactory()
        fake_gemini.enqueue_session([{"turn_complete": True}])
        opts = {"gemini_api_key": "test-key", "gemini_model": "models/gemini-3.1-flash-live-preview"}

        with (
            patch.object(main_mod, "device_manager", fake_dm),
            patch.object(main_mod, "ha_api_singleton", fake_ha),
            patch.object(main_mod, "db_singleton", fake_db),
            patch.object(main_mod, "get_options", return_value=opts),
            patch.object(main_mod, "GeminiProxyClient", fake_gemini.make_client_class()),
        ):
            watch_task = asyncio.create_task(main_mod.handle_watch_client(fake_ws, mac, reg_data))
            await asyncio.sleep(0.08)

            await fake_ws.push_client_pcm(make_sine_pcm16(duration_s=0.2, sr=16000, amp=0.35))
            await fake_ws.push_client_json({"type": "end_of_speech"})
            for _ in range(20):
                if any(m.get("type") == "state" and m.get("state") == "idle" for m in fake_ws.sent_json):
                    break
                await asyncio.sleep(0.05)

            self.assertTrue(
                any(m.get("type") == "error" and "Не расслышал" in str(m.get("message", "")) for m in fake_ws.sent_json)
            )
            self.assertTrue(
                any(m.get("type") == "state" and m.get("state") == "idle" for m in fake_ws.sent_json)
            )
            self.assertEqual(fake_dm.get_device(mac).get("state"), "idle")

            await fake_ws.close_from_client()
            await asyncio.wait_for(watch_task, timeout=3.0)


if __name__ == "__main__":
    unittest.main()
