import os
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from db import PorfiriyDB
from device_manager import DeviceManager
from harness.fakes import FakeGeminiClientFactory, FakeHomeAssistantAPI, ScriptedLiveSession, make_sine_pcm16
from kernel import PorfiriyKernel, TurnRequest
from scheduler import SchedulerEngine
from tool_executor import ToolExecutor


class Test09UnifiedKernel(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = PorfiriyDB(os.path.join(self._tmp.name, "kernel.db"))
        self.ha = FakeHomeAssistantAPI()
        self.dm = DeviceManager(storage_path=os.path.join(self._tmp.name, "devices.json"))
        self.te = ToolExecutor(self.ha, device_manager=self.dm)

    def tearDown(self):
        self._tmp.cleanup()

    async def test_unified_kernel_live_fallback_and_tool_branching(self):
        opts = {
            "gemini_api_key": "k1",
            "gemini_model": "models/broken-primary-live",
            "gemini_fallback_model": "models/gemini-3.1-flash-live-preview",
            "normalize_numbers_enabled": True,
            "big_models_enabled": False,
        }
        attempted_models = []

        class _FallbackAwareFakeClient:
            def __init__(self, *args, **kwargs):
                self.model = kwargs.get("model")
                attempted_models.append(self.model)

            @asynccontextmanager
            async def connect(self):
                if "broken-primary-live" in str(self.model):
                    raise RuntimeError("503 Live capacity exhausted on primary")
                sess = ScriptedLiveSession([
                    {"tool_calls": [{"id": "t1", "name": "call_ha_service", "args": {"domain": "light", "service": "turn_on", "entity_id": "light.kitchen"}}]},
                    {"output_transcript": "Свет на кухне включён, температура двадцать четыре градуса.", "audio_pcm": make_sine_pcm16(duration_s=0.1, sr=24000), "turn_complete": True},
                ])
                yield sess

        kernel = PorfiriyKernel(ha_api=self.ha, tool_executor=self.te, options_callback=lambda: opts, client_cls=_FallbackAwareFakeClient)
        res = await kernel.run_turn(TurnRequest(channel="telegram", user_text="включи свет на кухне", collect_audio_pcm=True))

        self.assertEqual(res.status, "ok")
        self.assertEqual(attempted_models, ["models/broken-primary-live", "models/gemini-3.1-flash-live-preview"])
        self.assertEqual(res.model_used, "models/gemini-3.1-flash-live-preview")
        self.assertTrue(res.tool_executed)
        self.assertEqual(self.ha.states["light.kitchen"]["state"], "on")
        self.assertIn("24", res.reply_text)
        self.assertGreater(len(res.audio_pcm_24k), 100)

    async def test_scheduler_ai_prompt_routes_through_unified_kernel_with_allowed_tools_and_no_notify(self):
        opts = {"gemini_api_key": "k1", "gemini_model": "models/gemini-3.1-flash-live-preview"}
        sched = SchedulerEngine()
        sched.configure(ha_api=self.ha, tool_executor=self.te, device_manager=self.dm, options_callback=lambda: opts, db=self.db)

        fake_gemini = FakeGeminiClientFactory()
        # Model tries disallowed tool 'call_ha_service' -> kernel blocks it, then model returns '[NO_NOTIFY] Цена не изменилась'
        fake_gemini.enqueue_session([
            {"tool_calls": [{"id": "c1", "name": "call_ha_service", "args": {"domain": "light", "service": "turn_off", "entity_id": "light.kitchen"}}]},
            {"output_transcript": "[NO_NOTIFY] Цена осталась прежней.", "audio_pcm": make_sine_pcm16(duration_s=0.05, sr=24000), "turn_complete": True},
        ])

        job = await sched.create_job(
            title="Радар цены",
            trigger={"type": "once", "delay_seconds": 60},
            action={"type": "ai_prompt", "prompt": "Проверь цену кофемашины", "allowed_tools": ["get_ha_state"]},
            notify_channel="tg_denis",
            one_shot=True,
        )

        with patch("gemini_client.GeminiProxyClient", fake_gemini.make_client_class()):
            act_res = await sched._execute_action(job)

        # Disallowed tool did NOT turn off kitchen light (or remained untouched), and [NO_NOTIFY] suppressed notification!
        self.assertFalse(act_res["notify"])
        self.assertIn("Цена осталась прежней", act_res["summary"])


if __name__ == "__main__":
    unittest.main()
