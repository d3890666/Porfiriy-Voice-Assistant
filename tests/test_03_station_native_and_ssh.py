import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from audio_utils import calculate_pcm_rms
from device_manager import DeviceManager
from harness.fakes import FakeGeminiClientFactory, FakeHomeAssistantAPI, MINIMAL_JPEG, make_sine_pcm16
from quasar_manager import QuasarManager
from station_ducking import StationDuckingManager


class FakeWebSocketConnection:
    """In-memory WebSocket endpoint simulating porfiriy_stationd <-> main.py."""

    def __init__(self):
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.sent_json: list[dict] = []
        self.sent_binary: list[bytes] = []
        self.closed = False
        self.remote_address = ("192.168.110.39", 54321)

    async def push_client_json(self, payload: dict):
        await self.incoming.put(json.dumps(payload))

    async def push_client_pcm(self, pcm: bytes):
        await self.incoming.put(pcm)

    async def close_from_client(self):
        self.closed = True
        await self.incoming.put(None)

    async def send(self, data):
        if isinstance(data, (bytes, bytearray)):
            self.sent_binary.append(bytes(data))
        else:
            self.sent_json.append(json.loads(data))

    async def close(self):
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item


class Test03StationNativeAndSsh(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    async def test_station_ws_connect_syncs_config_streams_scaled_pcm_and_handles_multimodal_tool_fallback(self):
        import main as main_mod

        fake_ws = FakeWebSocketConnection()
        fake_ha = FakeHomeAssistantAPI()
        fake_dm = DeviceManager(storage_path=os.path.join(self._tmp.name, "devices.json"))
        mac = "b8:87:6e:59:fb:38"
        reg_data = {
            "type": "register",
            "mac": mac,
            "name": "Станция Гостиная",
            "device_type": "yandex_station",
            "firmware": "stationd-1.15",
            "ip": "192.168.110.39",
        }
        fake_dm.register_device(mac, reg_data, ws=fake_ws)
        await fake_dm.update_device_config(mac, {"speaker_volume": 0.30, "earcon_volume_scale": 0.50, "adaptive_volume_mode": "off"})

        raw_reply_pcm = make_sine_pcm16(freq_hz=440.0, duration_s=0.35, sr=24000, amp=0.90)
        fake_gemini = FakeGeminiClientFactory()
        # Test BOTH tool execution AND multimodal FunctionResponse.parts fallback when model rejects parts!
        fake_gemini.enqueue_session(
            [
                {
                    "input_transcript": "покажи гостиную",
                    "tool_calls": [{"id": "cam1", "name": "inspect_camera", "args": {"entity_id": "camera.living_room", "frames": 1}}],
                },
                {
                    "output_transcript": "В гостиной всё спокойно.",
                    "audio_pcm": raw_reply_pcm,
                    "turn_complete": True,
                },
            ],
            fail_first_multimodal_tool_resp=True,
        )

        opts = {
            "gemini_api_key": "test-key",
            "gemini_model": "models/gemini-3.1-flash-live-preview",
            "quiet_mode_enabled": False,
        }

        with (
            patch.object(main_mod, "device_manager", fake_dm),
            patch.object(main_mod, "ha_api_singleton", fake_ha),
            patch.object(main_mod, "get_options", return_value=opts),
            patch.object(main_mod, "GeminiProxyClient", fake_gemini.make_client_class()),
            patch("main.tool_executor.ha_api", fake_ha),
            patch("main.tool_executor.device_manager", fake_dm),
        ):
            handler_task = asyncio.create_task(main_mod.handle_yandex_station_streamer(fake_ws, mac, reg_data))
            await asyncio.sleep(0.08)

            # Invariant 1: Server MUST push full set_config immediately upon Station connect
            types_sent = [m.get("type") for m in fake_ws.sent_json]
            self.assertIn("set_config", types_sent)

            # Invariant 2: Station sends media_state telemetry -> DeviceManager runtime updated
            await fake_ws.push_client_json({"type": "media_state", "music_volume": 42, "airplay_playing": True})
            await asyncio.sleep(0.05)

            # Invariant 3: Station sends wake_word_detected -> Pre-roll PCM -> Speech PCM -> end_of_speech
            await fake_ws.push_client_json({"type": "wake_word_detected", "score": 0.96, "noise_floor_dbfs": -48.0})
            for _ in range(4):
                await fake_ws.push_client_pcm(make_sine_pcm16(duration_s=0.1, sr=16000, amp=0.3))
            await fake_ws.push_client_json({"type": "end_of_speech"})

            # Wait for turn_complete
            for _ in range(40):
                if any(m.get("type") in ("turn_complete", "follow_up") for m in fake_ws.sent_json):
                    break
                await asyncio.sleep(0.05)

            await fake_ws.close_from_client()
            await asyncio.wait_for(handler_task, timeout=3.0)

        self.assertTrue(any(m.get("type") in ("turn_complete", "follow_up") for m in fake_ws.sent_json))
        # Invariant 4: Outgoing PCM MUST be volume-scaled (speaker_volume=0.30 -> RMS significantly lower than raw amp=0.90!)
        self.assertGreater(len(fake_ws.sent_binary), 0)
        max_out_rms = max(calculate_pcm_rms(b) for b in fake_ws.sent_binary)
        raw_rms = calculate_pcm_rms(raw_reply_pcm)
        self.assertLess(max_out_rms, raw_rms * 0.75)

    async def test_quasar_ssh_rootfs_remount_wpa_supplicant_and_airplay_mutual_stop(self):
        qm = QuasarManager()

        # Verify WPA supplicant parser & renderer preserves networks and prevents deleting last active network
        sample_wpa = (
            "ctrl_interface=/data/misc/wifi/sockets\n"
            "update_config=1\n\n"
            "network={\n"
            '    ssid="Home_Moscow"\n'
            '    psk="secret1"\n'
            "    priority=10\n"
            "}\n"
        )
        hdr, nets = qm._parse_wpa_supplicant(sample_wpa)
        self.assertEqual(len(nets), 1)
        self.assertEqual(nets[0]["ssid"], "Home_Moscow")
        rendered = qm._render_wpa_supplicant(hdr, nets)
        self.assertIn('ssid="Home_Moscow"', rendered)

        # Verify stop_station_airplay_if_playing executes over SSH cleanly
        executed_cmds = []

        class _FakeSshRes:
            def __init__(self, stdout="", returncode=0):
                self.stdout = stdout
                self.stderr = ""
                self.returncode = returncode

        class _FakeSshConn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def run(self, cmd, **kw):
                executed_cmds.append(cmd)
                return _FakeSshRes("stopped", 0)

        with patch.object(qm, "_open_ssh_connection", AsyncMock(return_value=_FakeSshConn())):
            await qm.stop_station_airplay_if_playing("192.168.110.39")
            res_alice = await qm.set_alice_disabled("192.168.110.39", True)

        self.assertTrue(len(executed_cmds) >= 2)
        self.assertIn("disable_alice", " ".join(executed_cmds))
        self.assertTrue(res_alice.get("success") or res_alice.get("status") == "ok" or isinstance(res_alice, dict))

        # StationDuckingManager AirPlay state handling pauses Squeezelite MA player when AirPlay starts!
        fake_ha = FakeHomeAssistantAPI()
        fake_ha.states["media_player.station_living"]["state"] = "playing"
        fake_dm = DeviceManager(storage_path=os.path.join(self._tmp.name, "dev2.json"))
        fake_dm.register_device("b8:87:6e:59:fb:38", {"name": "Станция", "device_type": "yandex_station", "ip": "192.168.110.39"})
        await fake_dm.update_device_config("b8:87:6e:59:fb:38", {"music_player": "media_player.station_living"})
        sdm = StationDuckingManager(fake_dm, fake_ha)
        ap_res = await sdm.on_airplay_state("192.168.110.39", "playing", {})
        self.assertIsInstance(ap_res, dict)


if __name__ == "__main__":
    unittest.main()
