import ast
import importlib
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from channels.telegram.content_hooks import TelegramContentHookRegistry, TelegramHookContext  # noqa: E402
from device_manager import DeviceManager  # noqa: E402
from harness.fakes import FakeHomeAssistantAPI  # noqa: E402
from kernel import TurnResult  # noqa: E402
from web_server import WebServer  # noqa: E402

SKIP_DIRS = {"static", "station_dist", "__pycache__", "models", "firmware"}


def _backend_py_files():
    for p in pathlib.Path(BACKEND_DIR).rglob("*.py"):
        if not SKIP_DIRS.intersection(p.parts):
            yield p


class Test10ArchitectureGates(unittest.IsolatedAsyncioTestCase):
    def test_all_backend_files_parse_and_no_duplicate_methods(self):
        dups = []
        for p in _backend_py_files():
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    seen = set()
                    for m in node.body:
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            if m.name in seen and not m.decorator_list:
                                dups.append(f"{p.name}:{node.name}.{m.name}")
                            seen.add(m.name)
        self.assertEqual(dups, [], f"Duplicate methods: {dups}")

    def test_core_modules_import_without_cycles(self):
        for mod in (
            "kernel", "capabilities", "storage", "channels.telegram", "api",
            "telegram_gateway", "web_server", "tool_executor", "db", "scheduler", "cluster_manager",
        ):
            importlib.import_module(mod)

    def test_retired_modules_and_audioop_are_gone(self):
        for name in ("openai_service.py", "fast_commands.py", "dlna_player.py"):
            self.assertFalse(os.path.exists(os.path.join(BACKEND_DIR, name)), name)
        for p in _backend_py_files():
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotEqual(alias.name, "audioop", f"Deprecated audioop in {p}")
                elif isinstance(node, ast.ImportFrom):
                    self.assertNotEqual(node.module, "audioop", f"Deprecated audioop in {p}")

    async def test_v0_0_352_prompt_builder_none_audio_state_and_watcher_base(self):
        from db import PorfiriyDB
        from prompt_builder import build_system_prompt
        from watchers_base import PersistentWatcherBase

        dev = {
            "mac": "aa:bb:cc:dd:ee:ff",
            "device_type": "yandex_station",
            "name": "Станция",
            "config": {"speaker_volume": None, "earcon_volume_scale": None},
        }
        prompt = await build_system_prompt(
            {"earcon_volume_scale": 0.55},
            FakeHomeAssistantAPI(),
            dev=dev,
            mode="satellite",
        )
        self.assertIn("Porfiriy voice=15%, earcons=55%", prompt)

        tmp = tempfile.TemporaryDirectory()
        try:
            db = PorfiriyDB(os.path.join(tmp.name, "w.db"))
            class _TestWatcher(PersistentWatcherBase):
                kv_key = "intercom_active_watch"
            w = _TestWatcher(db=db)
            w.save_persisted_state({"active": True, "expires_at": 9999999999.0})
            st = w.load_persisted_state()
            self.assertEqual(st["active"], True)
            self.assertFalse(w.is_expired(st))
            w.clear_persisted_state()
            self.assertIsNone(w.load_persisted_state())
        finally:
            tmp.cleanup()

    async def test_social_video_downloader_hook_matching_and_execution(self):
        from channels.telegram.video_downloader_hook import extract_supported_video_url, is_video_download_request

        self.assertEqual(
            extract_supported_video_url("глянь https://www.instagram.com/reel/Cx12345/!"),
            "https://www.instagram.com/reel/Cx12345/",
        )
        self.assertIsNone(extract_supported_video_url("просто включи свет"))

        reg = TelegramContentHookRegistry(register_defaults=True)
        names = [h.name for h in reg.list_hooks()]
        self.assertIn("social_video_downloader", names)

        class _FakeGw:
            def __init__(self):
                self.sent = []
            async def _send_chat_action(self, *a, **kw):
                pass
            async def _send_tg_text(self, _s, _t, _c, txt, **kw):
                self.sent.append(txt)
                return 1
            async def _delete_tg_msg(self, *a, **kw):
                pass

        gw = _FakeGw()
        ctx = TelegramHookContext(
            gateway=gw, http_sess=None, bot_token="tok", chat_id="1", msg={},
            chat_meta={}, speaker_id="denis", speaker_name="Денис",
            text_in="https://www.instagram.com/reel/Cx12345/", options={"tg_video_downloader_enabled": True},
        )
        self.assertTrue(is_video_download_request(ctx))
        with (
            patch("channels.telegram.video_downloader_hook.download_video_via_ytdlp", new=AsyncMock(return_value=("/tmp/v.mp4", {}, ""))),
            patch("channels.telegram.video_downloader_hook._send_tg_video", new=AsyncMock(return_value=77)) as mock_send,
        ):
            handled = await reg.try_handle(ctx)
        self.assertTrue(handled)
        mock_send.assert_awaited_once()

    async def test_content_hook_registry_default_and_custom_hook(self):
        reg = TelegramContentHookRegistry(register_defaults=True)
        self.assertIn("forwarded_voice_transcription", [h.name for h in reg.list_hooks()])
        called = []

        async def _dl(ctx):
            called.append(ctx.text_in)
            return True

        reg.register_hook("custom_dl", lambda c: "example.com/clip/" in c.text_in, _dl, priority=5)
        ctx = TelegramHookContext(gateway=None, http_sess=None, bot_token="t", chat_id="1", msg={},
                                  chat_meta={}, speaker_id=None, speaker_name="x",
                                  text_in="https://example.com/clip/abc")
        self.assertTrue(await reg.try_handle(ctx))
        self.assertEqual(called, ["https://example.com/clip/abc"])
        ctx.text_in = "привет"
        self.assertFalse(await reg.try_handle(ctx))

    async def test_debug_turn_endpoint_hits_kernel(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            dm = DeviceManager(storage_path=os.path.join(tmp.name, "d.json"))
            ws = WebServer(dm, FakeHomeAssistantAPI(), lambda: {"gemini_api_key": "k"}, port=0)
            fake = AsyncMock(return_value=TurnResult(status="ok", reply_text="Сделано", model_used="m"))
            with patch("kernel.porfiriy_kernel.PorfiriyKernel.run_turn", new=fake):
                async with TestClient(TestServer(ws.app)) as client:
                    r = await client.post("/api/debug/turn", json={"text": "включи свет"})
                    self.assertEqual(r.status, 200)
                    self.assertEqual((await r.json())["reply_text"], "Сделано")
                    r_bad = await client.post("/api/debug/turn", json={})
                    self.assertEqual(r_bad.status, 400)
            self.assertEqual(fake.await_args.args[0].user_text, "включи свет")
        finally:
            tmp.cleanup()

    async def test_shared_http_pool_reuses_session_and_intercom_inherits_watcher_base(self):
        from app_context import borrow_http_session, get_app_context
        from intercom_watcher import IntercomWatcher
        from watchers_base import PersistentWatcherBase

        self.assertTrue(issubclass(IntercomWatcher, PersistentWatcherBase))
        async with borrow_http_session() as s1:
            async with borrow_http_session() as s2:
                self.assertIs(s1, s2)
                self.assertFalse(s1.closed)
        await get_app_context().http_pool.close()
        self.assertTrue(s1.closed)

    async def test_new_web_ui_endpoints_self_check_big_models_restore_and_assets(self):
        from db import PorfiriyDB
        from big_models import BigModelPool
        from quiet_mode import QuietModeManager

        tmp = tempfile.TemporaryDirectory()
        try:
            db = PorfiriyDB(os.path.join(tmp.name, "ui.db"))
            db.upsert_user(user_id="denis", name="Денис")
            dm = DeviceManager(storage_path=os.path.join(tmp.name, "d.json"))
            pool = BigModelPool()
            pool.configure_db(db)
            pool._record_health("models/gemini-2.5-pro", False, 100, "429 quota")
            qm = QuietModeManager()
            ws = WebServer(dm, FakeHomeAssistantAPI(), lambda: {"gemini_api_key": "k1"}, port=0)

            with (
                patch("web_server.db_singleton", db),
                patch("db.db_singleton", db),
                patch("web_server.big_model_pool_singleton", pool),
                patch("web_server.quiet_mode_singleton", qm),
            ):
                async with TestClient(TestServer(ws.app)) as client:
                    # 1. Built index.html & Vite asset served cleanly
                    r_idx = await client.get("/")
                    self.assertEqual(r_idx.status, 200)
                    html = await r_idx.text()
                    self.assertIn("./assets/app-", html)

                    # 2. Self-check & Activity feed
                    r_sc = await client.get("/api/system/self_check")
                    self.assertEqual(r_sc.status, 200)
                    self.assertTrue((await r_sc.json())["success"])
                    r_feed = await client.get("/api/activity/feed")
                    self.assertEqual(r_feed.status, 200)

                    # 3. BigModels status & manual unban
                    r_bm = await client.get("/api/big_models/status")
                    self.assertEqual(r_bm.status, 200)
                    self.assertTrue((await r_bm.json())["health"]["models/gemini-2.5-pro"]["banned"])
                    r_unban = await client.post("/api/big_models/unban", json={"model": "models/gemini-2.5-pro"})
                    self.assertEqual(r_unban.status, 200)
                    self.assertFalse((await r_unban.json())["health"]["models/gemini-2.5-pro"]["banned"])

                    # 4. Hot backup download -> restore round-trip
                    r_dl = await client.get("/api/backup/download")
                    self.assertEqual(r_dl.status, 200)
                    gz_bytes = await r_dl.read()
                    r_res = await client.post("/api/backup/restore", data=gz_bytes)
                    self.assertEqual(r_res.status, 200)
                    self.assertTrue((await r_res.json())["success"])
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
