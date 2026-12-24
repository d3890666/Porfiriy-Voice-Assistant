import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from agy_agent_client import (  # noqa: E402
    AgyAgentClient,
    AgyJobWatcher,
    build_managed_mcps_for_agent,
)
from db import PorfiriyDB  # noqa: E402
from device_manager import DeviceManager  # noqa: E402
from harness.fakes import FakeHomeAssistantAPI  # noqa: E402
from plugin_registry import PluginRegistry  # noqa: E402
from storage.scopes import KV_SCOPE_REGISTRY, resolve_provider_sync_scope  # noqa: E402
from web_server import WebServer  # noqa: E402


class Test11AgyAgent(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test_agy.db")
        self.db = PorfiriyDB(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_agy_provider_crud_and_shared_sync_scope(self):
        self.assertEqual(KV_SCOPE_REGISTRY.get("agy_active_jobs"), "local")
        self.assertEqual(resolve_provider_sync_scope("agent.pc", "agy_agent", {}), "shared")
        self.assertEqual(resolve_provider_sync_scope("agent.pc", "agy_agent", {"sync_scope": "local"}), "local")

        prov = self.db.upsert_provider(
            provider_id="",
            kind="agy_agent",
            title="PC agy Агент",
            enabled=True,
            config={
                "url": "http://192.168.110.50:8790",
                "api_token": "secret-token-123",
                "mcp_ids": ["mcp.heavy"],
            },
        )
        self.assertTrue(prov["id"].startswith("agent."))
        self.assertEqual(prov["sync_scope"], "shared")
        # Secret should be masked when mask_secrets=True
        self.assertNotEqual(prov["config"]["api_token"], "secret-token-123")

        # Shared agy_agent appears in cluster export_sync_delta
        delta = self.db.export_sync_delta(since_iso="1970-01-01T00:00:00+00:00")
        tp_ids = [r["id"] for r in delta["tables"]["tool_providers"]]
        self.assertIn(prov["id"], tp_ids)

    def test_agent_only_mcp_excluded_from_live_and_included_for_agent(self):
        self.db.upsert_provider(
            provider_id="mcp.voice",
            kind="mcp_http",
            title="Voice MCP",
            enabled=True,
            config={"url": "http://127.0.0.1:9001/mcp", "prompt_hint": "VOICE_HINT"},
            cached_tools=[{"name": "voice_tool", "description": "voice", "parameters": {"type": "object"}}],
        )
        self.db.upsert_provider(
            provider_id="mcp.heavy",
            kind="mcp_http",
            title="Heavy MCP",
            enabled=True,
            config={"url": "http://127.0.0.1:9002/mcp", "api_token": "tok-h", "agent_only": True, "prompt_hint": "HEAVY_HINT"},
            cached_tools=[{"name": "heavy_tool", "description": "heavy", "parameters": {"type": "object"}}],
        )
        agent = self.db.upsert_provider(
            provider_id="agent.pc_agy",
            kind="agy_agent",
            title="PC agy",
            enabled=True,
            config={"url": "http://127.0.0.1:8790", "mcp_ids": ["mcp.voice", "mcp.heavy"]},
        )

        reg = PluginRegistry(self.db)
        specs = reg.get_active_tool_specs()
        names = {s["name"] for s in specs}
        self.assertIn("voice_tool", names)
        self.assertNotIn("heavy_tool", names)
        self.assertIn("agent_run_task", names)
        self.assertIn("agent_task_status", names)
        self.assertIn("agent_cancel_task", names)

        prompt_sec = reg.get_active_prompt_sections({})
        self.assertIn("VOICE_HINT", prompt_sec)
        self.assertNotIn("HEAVY_HINT", prompt_sec)
        self.assertIn("agent_run_task", prompt_sec)

        dom_info = reg.get_domain_instructions("mcp.heavy")
        self.assertIn("No active provider matched", dom_info)

        # Both MCPs should be exported for syncing to agy (unmasked)
        mcps = build_managed_mcps_for_agent(self.db, self.db.get_provider(agent["id"], mask_secrets=False))
        mcp_by_id = {m["id"]: m for m in mcps}
        self.assertEqual(set(mcp_by_id.keys()), {"mcp.voice", "mcp.heavy"})
        self.assertEqual(mcp_by_id["mcp.heavy"]["api_token"], "tok-h")

    async def test_agy_job_watcher_persistence_and_report(self):
        fake_cli = AsyncMock(spec=AgyAgentClient)
        fake_cli.get_job.return_value = {
            "success": True,
            "job": {"job_id": "job-1", "status": "done", "mode": "research", "result_text": "Готово!", "duration_s": 12},
        }
        self.db.upsert_provider(
            provider_id="agent.pc_agy",
            kind="agy_agent",
            title="PC agy",
            enabled=True,
            config={"url": "http://127.0.0.1:8790"},
        )
        self.db.upsert_provider(
            provider_id="builtin.telegram_bot",
            kind="builtin",
            title="Telegram Bot",
            enabled=True,
            config={"bot_token": "123:abc"},
        )

        watcher = AgyJobWatcher(db=self.db, client=fake_cli)
        watcher.register_job("job-1", provider_id="agent.pc_agy", provider_title="PC agy", prompt="Найди баг", mode="research")
        st = self.db.get_kv("agy_active_jobs")
        self.assertTrue(st["active"])
        self.assertIn("job-1", st["jobs"])

        with patch("plugins.telegram_bot.TelegramBotPlugin.send_message", new=AsyncMock(return_value={"status": "ok"})) as mock_tg:
            rem = await watcher.poll_once()
            self.assertEqual(rem, 0)
            mock_tg.assert_awaited_once()
            self.assertIn("Готово!", mock_tg.call_args.kwargs["text"])
        self.assertIsNone(self.db.get_kv("agy_active_jobs"))

    async def test_agent_run_task_research_vs_code_approval(self):
        self.db.upsert_provider(
            provider_id="agent.pc_agy",
            kind="agy_agent",
            title="PC agy",
            enabled=True,
            config={"url": "http://127.0.0.1:8790", "api_token": "tok"},
        )
        reg = PluginRegistry(self.db)
        reg.get_active_tool_specs()

        with (
            patch("agy_agent_client.agy_agent_client_singleton.submit_job", new=AsyncMock(return_value={"success": True, "job_id": "j-res", "status": "queued"})) as mock_sub,
            patch("agy_agent_client.agy_job_watcher_singleton.register_job") as mock_reg,
        ):
            r1 = await reg.execute_tool("agent_run_task", {"prompt": "Проанализируй логи", "mode": "research"}, {"dev": {"mac": "tg_denis"}})
            self.assertEqual(r1["status"], "ok")
            self.assertEqual(r1["job_id"], "j-res")
            mock_sub.assert_awaited_once()
            mock_reg.assert_called_once()

        with (
            patch("agy_agent_client.agy_agent_client_singleton.submit_job", new=AsyncMock()) as mock_sub2,
            patch("tg_approvals.approval_manager.request_approval", new=AsyncMock(return_value={"success": True, "action_id": "appr-1"})) as mock_appr,
        ):
            r2 = await reg.execute_tool("agent_run_task", {"prompt": "Почини тест", "mode": "code"}, {"dev": {"mac": "tg_denis"}})
            self.assertEqual(r2["status"], "ok")
            self.assertTrue(r2["approval_required"])
            mock_appr.assert_awaited_once()
            mock_sub2.assert_not_awaited()

    async def test_http_routes_test_sync_mcp_and_jobs(self):
        self.db.upsert_provider(
            provider_id="mcp.heavy",
            kind="mcp_http",
            title="Heavy",
            enabled=True,
            config={"url": "http://127.0.0.1:9002/mcp", "agent_only": True},
        )
        self.db.upsert_provider(
            provider_id="agent.pc_agy",
            kind="agy_agent",
            title="PC agy",
            enabled=True,
            config={"url": "http://127.0.0.1:8790", "api_token": "tok", "mcp_ids": ["mcp.heavy"]},
        )

        ws = WebServer(DeviceManager(), FakeHomeAssistantAPI(), lambda: {})
        with (
            patch("api.providers_plugins_routes.get_db", return_value=self.db),
            patch("agy_agent_client.agy_agent_client_singleton.health", new=AsyncMock(return_value={"success": True, "ok": True, "agy_version": "1.2.3", "managed_mcps": ["porfiriy_mcp_heavy"]})),
            patch("agy_agent_client.agy_agent_client_singleton.sync_mcp", new=AsyncMock(return_value={"success": True, "managed_mcps": ["porfiriy_mcp_heavy"]})),
            patch("agy_agent_client.agy_agent_client_singleton.list_jobs", new=AsyncMock(return_value={"success": True, "jobs": [{"job_id": "j1", "status": "running", "mode": "research"}]})),
            patch("agy_agent_client.agy_agent_client_singleton.cancel_job", new=AsyncMock(return_value={"success": True, "cancelled": True})),
        ):
            async with TestClient(TestServer(ws.app)) as cli:
                rt = await cli.post("/api/providers/agent.pc_agy/test", json={})
                self.assertEqual(rt.status, 200)
                dt = await rt.json()
                self.assertTrue(dt["ok"])

                rs = await cli.post("/api/providers/agent.pc_agy/sync_mcp", json={})
                self.assertEqual(rs.status, 200)
                ds = await rs.json()
                self.assertEqual(ds["managed_mcps"], ["porfiriy_mcp_heavy"])

                rj = await cli.get("/api/agent/jobs?provider_id=agent.pc_agy")
                self.assertEqual(rj.status, 200)
                dj = await rj.json()
                self.assertEqual(len(dj["jobs"]), 1)

                rc = await cli.post("/api/agent/jobs/j1/cancel", json={"provider_id": "agent.pc_agy"})
                self.assertEqual(rc.status, 200)
