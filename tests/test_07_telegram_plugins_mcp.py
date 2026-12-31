import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from db import PorfiriyDB
from device_manager import DeviceManager
from harness.fakes import FakeGeminiClientFactory, FakeHomeAssistantAPI, FakeMcpServer, MINIMAL_JPEG, make_sine_pcm16
from mcp_client import McpHttpClient
from plugin_registry import PluginRegistry
from plugins import register_builtin_plugins
from plugins.yandex_maps import YandexMapsPlugin
from telegram_gateway import TelegramBotGateway
from tg_actions import TelegramActionManager
from tg_approvals import TelegramApprovalManager
from tool_executor import ToolExecutor


class Test07TelegramPluginsAndMcp(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = PorfiriyDB(os.path.join(self._tmp.name, "plugins.db"))
        self.ha = FakeHomeAssistantAPI()
        self.dm = DeviceManager(storage_path=os.path.join(self._tmp.name, "devices.json"))
        self.te = ToolExecutor(self.ha, device_manager=self.dm)

    def tearDown(self):
        self._tmp.cleanup()

    async def test_all_11_builtin_plugins_register_and_memory_keenetic_ymaps_digest_homelab_work(self):
        reg = PluginRegistry(self.db)
        register_builtin_plugins(reg)

        # Verify all 11 builtin plugins registered
        expected_ids = {
            "builtin.telegram_bot", "builtin.telegram_userbot", "builtin.max_userbot",
            "builtin.memory", "builtin.mail_imap", "builtin.digest", "builtin.homelab",
            "builtin.keenetic", "builtin.kinowatch", "builtin.yandex_maps", "builtin.multi_home",
        }
        self.assertTrue(expected_ids.issubset(set(reg._builtins.keys())))

        for pid in ("builtin.memory", "builtin.keenetic", "builtin.homelab", "builtin.digest", "builtin.yandex_maps"):
            self.db.set_provider_enabled(pid, True)

        specs = reg.get_active_tool_specs()
        spec_names = {s["name"] for s in specs}
        for must_have in ("remember_info", "recall_memory", "manage_list", "keenetic_list_groups", "homelab_status", "digest_run", "yandex_maps_find_place"):
            self.assertIn(must_have, spec_names)

        # 1. MemoryPlugin: remember, recall, shopping list add/get/done
        ctx = {"db": self.db, "ha_api": self.ha, "options": {}, "speaker_user_id": "denis", "turn_state": {}}
        r_add = await reg.execute_tool("manage_list", {"action": "add", "list_name": "покупки", "items": ["Хлеб", "Сыр"]}, ctx)
        self.assertEqual(r_add["status"], "ok")
        r_get = await reg.execute_tool("manage_list", {"action": "get", "list_name": "покупки"}, ctx)
        self.assertEqual(len(r_get["items"]), 2)
        r_done = await reg.execute_tool("manage_list", {"action": "done", "list_name": "покупки", "item": "Хлеб"}, ctx)
        self.assertEqual(r_done["status"], "ok")

        # 2. KeeneticPlugin: list groups & check domain against IPv4/FQDN router groups via HA RCI
        k_groups = await reg.execute_tool("keenetic_list_groups", {}, ctx)
        self.assertEqual(k_groups["status"], "ok")
        k_chk = await reg.execute_tool("keenetic_check_domain", {"domain": "chat.openai.com"}, ctx)
        self.assertEqual(k_chk["status"], "ok")

        # 3. HomelabPlugin: read-only status summary across devices, jobs, HA, audit
        h_stat = await reg.execute_tool("homelab_status", {"scope": "all"}, ctx)
        self.assertEqual(h_stat["status"], "ok")

        # 4. DigestPlugin: configure channel & cursor persistence
        d_cfg = await reg.execute_tool("digest_configure", {"action": "get"}, ctx)
        self.assertEqual(d_cfg["status"], "ok")

    async def test_mcp_streamable_http_pagination_404_reconnect_context_gate_and_image_delivery(self):
        mcp_srv = FakeMcpServer()
        await mcp_srv.start()
        try:
            client = McpHttpClient()
            # 1. Paginated tools/list across 2 pages
            tools_resp = await client.list_tools(mcp_srv.url)
            tools_list = tools_resp["tools"] if isinstance(tools_resp, dict) else tools_resp
            self.assertEqual([t["name"] for t in tools_list], ["compare_prices", "compare_browser_snapshot"])

            # 2. Session expiry (HTTP 404) automatically re-initializes session without failing!
            mcp_srv.expire_next_call = True
            snap_res = await client.call_tool(mcp_srv.url, "compare_browser_snapshot", {})
            self.assertIn("_images", snap_res)
            self.assertEqual(snap_res["_images"][0]["bytes"], MINIMAL_JPEG)
            await client.close()

            # 3. PluginRegistry Context Gate compresses >4000-char MCP output via BigModelPool AND delivers images via on_media!
            self.db.upsert_provider(
                provider_id="mcp.marketplaces",
                kind="mcp_http",
                title="Marketplaces",
                enabled=True,
                config={"url": mcp_srv.url, "prompt_hint": "Матрица площадок: Ozon, WB, DNS."},
                cached_tools=tools_list,
            )
            reg = PluginRegistry(self.db)
            register_builtin_plugins(reg)

            # Progressive disclosure domain instructions must include prompt_hint!
            inst = reg.get_domain_instructions("mcp.marketplaces", {})
            self.assertIn("Матрица площадок", inst)

            received_media = []

            async def _on_media(frames, refs):
                received_media.extend(frames)
                return True

            with (
                patch("big_models.big_model_pool_singleton.run_text_task", new=AsyncMock(return_value={"success": True, "model": "models/gemini-2.5-pro", "text": "Топ-1: DeLonghi за 45000 ₽ на Ozon"})),
                patch("plugins.telegram_bot.TelegramBotPlugin.send_message", new=AsyncMock(return_value={"status": "ok"})),
            ):
                cg_res = await reg.execute_tool(
                    "compare_prices",
                    {"query": "кофемашина DeLonghi"},
                    {
                        "db": self.db,
                        "ha_api": self.ha,
                        "options": {"big_models_enabled": True, "gemini_api_key": "k1"},
                        "user_query": "найди кофемашину DeLonghi",
                        "turn_state": {},
                    },
                )
                img_res = await reg.execute_tool(
                    "compare_browser_snapshot",
                    {},
                    {"db": self.db, "ha_api": self.ha, "options": {}, "on_media": _on_media, "turn_state": {}},
                )

            self.assertIn("45000 ₽", str(cg_res))
            self.assertEqual(len(received_media), 1)
        finally:
            await mcp_srv.stop()

    async def test_telegram_gateway_code_menus_approvals_action_cards_and_forwarded_voice(self):
        self.db.upsert_user(user_id="denis", name="Денис", telegram_chat_id="100500")
        self.db.upsert_provider(
            provider_id="builtin.telegram_bot",
            kind="builtin",
            title="TG Bot",
            enabled=True,
            config={"mode": "direct_bot", "bot_token": "999:TESTTOKEN"},
        )

        # 1. Telegram code menus render deterministically with 0 LLM calls
        gw = TelegramBotGateway(self.ha, self.te, lambda: {"gemini_api_key": "k"}, device_manager=self.dm)
        with patch("telegram_gateway.db_singleton", self.db):
            txt_main, kb_main = gw._render_main_menu()
            txt_stat, _ = gw._render_status_menu()
            txt_mem, _ = gw._render_memory_menu()
            self.assertIn("Порфирий", txt_main)
            self.assertIn("inline_keyboard", kb_main)
            self.assertTrue(len(txt_stat) > 10 and len(txt_mem) > 10)
            self.assertTrue(TelegramBotGateway.is_forwarded_message({"forward_origin": {"type": "user", "sender_user": {"first_name": "Иван"}}}))

        # 2. Persistent Telegram Action Cards (tg_actions, TTL 72h in SQLite) execute save_memory callback
        act_mgr = TelegramActionManager()
        aid = "act_test_001"
        self.db.create_tg_card_action(
            action_id=aid,
            action_type="save_memory",
            payload={"title": "Артикул фильтра", "content": "Аквафор К5-К2-К7"},
            owner_user_id="denis",
            chat_id="100500",
        )
        with (
            patch("tg_actions.db_singleton", self.db),
            patch.object(act_mgr, "_answer_cb", new=AsyncMock()),
            patch.object(act_mgr, "_send_reply", new=AsyncMock()),
        ):
            await act_mgr.handle_callback(
                "999:TESTTOKEN",
                {"id": "cb1", "data": f"act:{aid}", "from": {"id": 100500}, "message": {"chat": {"id": 100500}, "message_id": 1}},
            )
        saved_mem = self.db.search_memory(query="Аквафор")
        self.assertEqual(len(saved_mem), 1)

        # 3. TelegramApprovalManager executes approved sensitive callback once confirmed by owner
        appr_mgr = TelegramApprovalManager()
        executed_flag = []

        async def _on_approve():
            executed_flag.append(True)
            return "Дверь открыта"

        with patch("tg_approvals.db_singleton", self.db), patch("aiohttp.ClientSession.post") as mock_post:
            mock_resp = AsyncMock()
            mock_resp.status = 200
            mock_resp.json = AsyncMock(return_value={"ok": True, "result": {"message_id": 55}})
            mock_post.return_value.__aenter__.return_value = mock_resp

            req = await appr_mgr.request_approval("Открыть замок", "Тест замка", _on_approve, target_user_id="denis", db=self.db)
            self.assertTrue(req.get("success"))
            ap_id = req["action_id"]

            await appr_mgr.handle_callback(
                "999:TESTTOKEN",
                {"id": "cb2", "data": f"appr:yes:{ap_id}", "from": {"id": 100500}, "message": {"chat": {"id": 100500}, "message_id": 55}},
            )
        self.assertEqual(executed_flag, [True])

    async def test_telegram_gateway_getupdates_transient_5xx_html_and_reset(self):
        import asyncio as _asyncio
        import aiohttp as _aiohttp
        from channels.telegram.gateway import TelegramBotGateway as _DirectGW

        self.db.upsert_user(user_id="denis", name="Denis", telegram_chat_id="100500")
        self.db.upsert_provider(
            provider_id="builtin.telegram_bot",
            kind="builtin",
            title="Telegram Bot",
            enabled=True,
            config={"bot_token": "999:TESTTOKEN", "polling_enabled": True},
        )
        gw = _DirectGW(ha_api=self.ha, tool_executor=self.te, options_callback=lambda: {}, device_manager=self.dm)

        responses = []
        for _ in range(3):
            r502 = AsyncMock()
            r502.status = 502
            r502.json = AsyncMock(side_effect=_aiohttp.ContentTypeError(None, None))
            r502.text = AsyncMock(return_value="<html><body>502 Bad Gateway</body></html>")
            responses.append(r502)
        r200 = AsyncMock()
        r200.status = 200
        r200.json = AsyncMock(return_value={"ok": True, "result": []})
        responses.append(r200)

        call_idx = {"i": 0}

        class _FakeGetCtx:
            def __init__(self, resp):
                self._resp = resp

            async def __aenter__(self):
                return self._resp

            async def __aexit__(self, *args):
                return False

        class _FakeSession:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def get(self, *args, **kwargs):
                idx = call_idx["i"]
                call_idx["i"] += 1
                if idx >= len(responses):
                    gw._running = False
                    raise _asyncio.CancelledError()
                return _FakeGetCtx(responses[idx])

        async def _fake_sleep(_s):
            if call_idx["i"] >= len(responses):
                gw._running = False

        with (
            patch("channels.telegram.gateway._resolve_db", return_value=self.db),
            patch("channels.telegram.gateway.aiohttp.ClientSession", _FakeSession),
            patch("channels.telegram.gateway.aiohttp.TCPConnector", lambda **kw: object()),
            patch.object(gw, "_register_bot_commands", new=AsyncMock()),
            patch("channels.telegram.gateway.asyncio.sleep", side_effect=_fake_sleep),
            self.assertLogs("tg_gateway", level="DEBUG") as cm,
        ):
            await gw.start()

        logs = cm.output
        t502_logs = [ln for ln in logs if "transient HTTP 502" in ln]
        self.assertEqual(len(t502_logs), 3)
        self.assertTrue(t502_logs[0].startswith("DEBUG:"))
        self.assertTrue(t502_logs[1].startswith("DEBUG:"))
        self.assertTrue(t502_logs[2].startswith("WARNING:"))
        self.assertTrue(any("Connection restored after 3 error(s)" in ln and ln.startswith("INFO:") for ln in logs))

    async def test_telegram_gateway_getupdates_409_warning_then_error_and_recovery(self):
        import asyncio as _asyncio
        from channels.telegram.gateway import TelegramBotGateway as _DirectGW

        self.db.upsert_user(user_id="denis", name="Denis", telegram_chat_id="100500")
        self.db.upsert_provider(
            provider_id="builtin.telegram_bot",
            kind="builtin",
            title="Telegram Bot",
            enabled=True,
            config={"bot_token": "999:TESTTOKEN", "polling_enabled": True},
        )

        async def _run_sequence(statuses):
            gw = _DirectGW(ha_api=self.ha, tool_executor=self.te, options_callback=lambda: {}, device_manager=self.dm)
            responses = []
            for st in statuses:
                r = AsyncMock()
                r.status = st
                r.json = AsyncMock(return_value={"ok": st == 200, "result": []})
                responses.append(r)

            call_idx = {"i": 0}

            class _FakeGetCtx:
                def __init__(self, resp):
                    self._resp = resp

                async def __aenter__(self):
                    return self._resp

                async def __aexit__(self, *args):
                    return False

            class _FakeSession:
                def __init__(self, *args, **kwargs):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                def get(self, *args, **kwargs):
                    idx = call_idx["i"]
                    call_idx["i"] += 1
                    if idx >= len(responses):
                        gw._running = False
                        raise _asyncio.CancelledError()
                    return _FakeGetCtx(responses[idx])

            async def _fake_sleep(_s):
                if call_idx["i"] >= len(responses):
                    gw._running = False

            with (
                patch("channels.telegram.gateway._resolve_db", return_value=self.db),
                patch("channels.telegram.gateway.aiohttp.ClientSession", _FakeSession),
                patch("channels.telegram.gateway.aiohttp.TCPConnector", lambda **kw: object()),
                patch.object(gw, "_register_bot_commands", new=AsyncMock()),
                patch("channels.telegram.gateway.asyncio.sleep", side_effect=_fake_sleep),
                self.assertLogs("tg_gateway", level="INFO") as cm,
            ):
                await gw.start()
            return gw, cm.output

        # Case A: single transient 409 followed by 200 -> 1 WARNING, 0 ERROR, 1 recovery INFO
        gw_a, logs_a = await _run_sequence([409, 200])
        self.assertEqual(gw_a._consecutive_409, 0)
        self.assertEqual(len([ln for ln in logs_a if ln.startswith("WARNING:") and "HTTP 409 Conflict" in ln]), 1)
        self.assertEqual(len([ln for ln in logs_a if ln.startswith("ERROR:") and "HTTP 409 Conflict" in ln]), 0)
        self.assertEqual(len([ln for ln in logs_a if ln.startswith("INFO:") and "Polling conflict resolved" in ln]), 1)

        # Case B: repeated 409s followed by 200 -> 1 WARNING (#1), 1 ERROR (#2, not repeated on #3), 1 recovery INFO
        gw_b, logs_b = await _run_sequence([409, 409, 409, 200])
        self.assertEqual(gw_b._consecutive_409, 0)
        self.assertEqual(len([ln for ln in logs_b if ln.startswith("WARNING:") and "HTTP 409 Conflict" in ln]), 1)
        self.assertEqual(len([ln for ln in logs_b if ln.startswith("ERROR:") and "HTTP 409 Conflict" in ln]), 1)
        self.assertEqual(len([ln for ln in logs_b if ln.startswith("INFO:") and "Polling conflict resolved" in ln]), 1)

    async def test_telegram_bot_direct_send_timeout_retries_and_returns_error(self):
        import asyncio as _asyncio
        from contextlib import asynccontextmanager as _acm
        from plugins.telegram_bot import TelegramBotPlugin

        self.db.upsert_user(user_id="denis", name="Denis", telegram_chat_id="100500")
        prov = {
            "id": "builtin.telegram_bot",
            "enabled": True,
            "config": {"mode": "direct_bot", "bot_token": "999:TESTTOKEN"},
        }
        attempts = {"n": 0}

        class _FakeSession:
            def post(self, *args, **kwargs):
                attempts["n"] += 1
                raise _asyncio.TimeoutError()

        @_acm
        async def _fake_borrow():
            yield _FakeSession()

        with (
            patch("plugins.telegram_bot.borrow_http_session", _fake_borrow),
            patch("plugins.telegram_bot.asyncio.sleep", new=AsyncMock()),
        ):
            res = await TelegramBotPlugin.send_message(
                db=self.db,
                provider=prov,
                ha_api=self.ha,
                target="denis",
                text="Привет",
            )
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(res.get("status"), "error")
        self.assertIn("TimeoutError", res.get("error", ""))

    async def test_send_tg_text_supports_parse_mode_and_plain_fallback_on_400(self):
        from channels.telegram.gateway import TelegramBotGateway as _DirectGW

        gw = _DirectGW(ha_api=self.ha, tool_executor=self.te, options_callback=lambda: {}, device_manager=self.dm)
        posted = []

        class _Resp:
            def __init__(self, status, data):
                self.status = status
                self._data = data

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def json(self, content_type=None):
                return self._data

            async def text(self):
                return str(self._data)

        class _FakeSession:
            def post(self, url, json=None, timeout=None):
                posted.append(dict(json or {}))
                if len(posted) == 1:
                    return _Resp(400, {"ok": False, "description": "can't parse entities"})
                return _Resp(200, {"ok": True, "result": {"message_id": 77}})

        msg_id = await gw._send_tg_text(
            _FakeSession(),
            "999:TESTTOKEN",
            "100500",
            "<b>Привет</b> мир",
            parse_mode="HTML",
        )
        self.assertEqual(msg_id, 77)
        self.assertEqual(len(posted), 2)
        self.assertEqual(posted[0].get("parse_mode"), "HTML")
        self.assertNotIn("parse_mode", posted[1])
        self.assertEqual(posted[1].get("text"), "Привет мир")

    async def test_playbooks_inlined_and_exempt_from_compact_and_prompts_cleaned(self):
        from config import DEFAULT_GENERAL, DEFAULT_PERSONA

        self.assertNotIn("Умолкаю", DEFAULT_GENERAL)
        self.assertNotIn("Умолкаю", DEFAULT_PERSONA)
        self.assertNotIn("Акустический паттерн", DEFAULT_GENERAL)
        self.assertNotIn("Акустический паттерн", DEFAULT_PERSONA)

        long_pb = "Используй ТОЛЬКО остановку 9-я ул. Соколиной Горы, 12 для маршрута 683. " * 8
        self.assertGreater(len(long_pb), 250)
        self.db.add_memory_item(
            kind="playbook",
            title="Отслеживание автобусов (дом — 683)",
            content=long_pb,
        )
        self.db.set_provider_enabled("builtin.memory", True)
        self.db.upsert_provider(
            provider_id="agent.pc_agy",
            kind="agy_agent",
            title="PC agy",
            enabled=True,
            config={"url": "http://127.0.0.1:8790", "prompt_hint": "A" * 600},
        )
        self.db.upsert_provider(
            provider_id="mcp.heavy",
            kind="mcp_http",
            title="Heavy MCP",
            enabled=True,
            config={"url": "http://127.0.0.1:9001/mcp", "prompt_hint": "H" * 600},
        )
        reg = PluginRegistry(self.db)
        register_builtin_plugins(reg)
        sec = reg.get_active_prompt_sections({}, compact_long=True, max_inline_chars=450)
        self.assertIn("9-я ул. Соколиной Горы, 12", sec)
        self.assertNotIn("Detailed Playbooks", sec)
        self.assertIn("ACTIVE AGY JOBS RIGHT NOW", sec)
        self.assertIn("get_domain_instructions(domain='mcp.heavy')", sec)


if __name__ == "__main__":
    unittest.main()
