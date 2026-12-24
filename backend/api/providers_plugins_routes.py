"""Builtin Plugins, External MCP Servers, OAuth/QR Flows, BigModelPool & WebSearch Testing, and Tool Audit Routes."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiohttp
from aiohttp import web

from api._deps import (
    get_big_models,
    get_db,
    get_mcp_client,
    get_presence_proxy,
    get_quiet_mode,
    get_scheduler,
    get_serper,
    get_ww_captures,
)
from audio_utils import (
    compute_ambient_gain,
    compute_earcon_volume,
    get_earcon_pcm,
    get_earcon_wav,
    list_earcon_presets,
)
from config import CANONICAL_PROMPTS, get_addon_version
from plugins.keenetic import KeeneticPlugin
from plugins.kinowatch import KinoWatchPlugin
from plugins.mail_imap import MailImapPlugin
from plugins.telegram_bot import TelegramBotPlugin
from plugins.telegram_userbot import TelegramUserbotPlugin
from plugins.yandex_maps import YandexMapsPlugin

logger = logging.getLogger("web_server")


class ProvidersAndPluginsRoutesMixin:
    async def handle_get_providers(self, request):
        try:
            try:
                from plugins.max_userbot import MaxUserbotPlugin
            except ImportError:
                from .plugins.max_userbot import MaxUserbotPlugin
            MaxUserbotPlugin.sync_accounts_from_sessions(get_db())
        except Exception:
            pass
        return web.json_response({
            "success": True,
            "providers": get_db().list_providers(mask_secrets=True),
        })

    async def handle_save_provider(self, request):
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        try:
            prov = get_db().upsert_provider(
                provider_id=data.get("id"),
                kind=str(data.get("kind") or "mcp_http"),
                title=str(data.get("title") or ""),
                description=str(data.get("description") or ""),
                enabled=data.get("enabled"),
                config=data.get("config") if isinstance(data.get("config"), dict) else None,
                cached_tools=data.get("cached_tools") if isinstance(data.get("cached_tools"), list) else None,
            )
            if prov.get("id") == "builtin.multi_home":
                try:
                    from cluster_manager import cluster_manager_singleton
                    cluster_manager_singleton.reload_config()
                except Exception:
                    pass
            # Best-effort MCP sync for agy_agent or linked mcp_http
            if prov.get("kind") == "agy_agent":
                try:
                    from agy_agent_client import sync_agent_mcps_for_provider
                    asyncio.create_task(sync_agent_mcps_for_provider(get_db(), prov["id"]))
                except Exception:
                    pass
            elif prov.get("kind") == "mcp_http":
                try:
                    from agy_agent_client import sync_linked_agents_for_mcp
                    asyncio.create_task(sync_linked_agents_for_mcp(get_db(), prov["id"]))
                except Exception:
                    pass
            return web.json_response({"success": True, "provider": prov})
        except ValueError as e:
            return web.json_response({"success": False, "error": str(e)}, status=400)
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_toggle_provider(self, request):
        pid = request.match_info.get("provider_id", "").strip()
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        enabled = bool(data.get("enabled", False))
        ok = get_db().set_provider_enabled(pid, enabled)
        if not ok:
            return web.json_response({"success": False, "error": "Провайдер не найден"}, status=404)
        if pid == "builtin.multi_home":
            try:
                from cluster_manager import cluster_manager_singleton
                cluster_manager_singleton.reload_config()
            except Exception:
                pass
        return web.json_response({"success": True, "enabled": enabled})

    async def handle_sync_provider_tools(self, request):
        pid = request.match_info.get("provider_id", "").strip()
        prov = get_db().get_provider(pid, mask_secrets=False)
        if not prov:
            return web.json_response({"success": False, "error": "Провайдер не найден"}, status=404)
        if prov.get("kind") != "mcp_http":
            return web.json_response({"success": False, "error": "Синхронизация поддерживается только для mcp_http"}, status=400)
        cfg = prov.get("config") or {}
        url = str(cfg.get("url") or "").strip()
        api_token = str(cfg.get("api_token") or "").strip()
        extra_headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else None
        res = await get_mcp_client().list_tools(url, api_token=api_token, extra_headers=extra_headers)
        if not res.get("success"):
            return web.json_response(res, status=400)
        tools = res.get("tools") or []
        get_db().upsert_provider(
            provider_id=pid,
            kind=prov["kind"],
            title=prov["title"],
            description=prov.get("description") or "",
            enabled=prov.get("enabled"),
            config=None,
            cached_tools=tools,
        )
        return web.json_response({
            "success": True,
            "count": len(tools),
            "latency_ms": res.get("latency_ms", 0),
            "tools": [t["name"] for t in tools],
            "server_info": res.get("server_info") or {},
        })

    async def handle_delete_provider(self, request):
        pid = request.match_info.get("provider_id", "").strip()
        try:
            deleted = get_db().delete_provider(pid)
            if not deleted:
                return web.json_response({"success": False, "error": "Провайдер не найден"}, status=404)
            return web.json_response({"success": True})
        except ValueError as e:
            return web.json_response({"success": False, "error": str(e)}, status=400)
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_save_provider_account(self, request):
        pid = request.match_info.get("provider_id", "").strip()
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        try:
            owner_raw = data.get("owner_user_id")
            owner = str(owner_raw).strip() if owner_raw else None
            acc = get_db().upsert_provider_account(
                provider_id=pid,
                label=str(data.get("label") or ""),
                owner_user_id=owner,
                credentials=data.get("credentials") if isinstance(data.get("credentials"), dict) else {},
                settings=data.get("settings") if isinstance(data.get("settings"), dict) else {},
                account_id=data.get("id"),
                enabled=bool(data.get("enabled", True)),
            )
            return web.json_response({"success": True, "account": acc})
        except ValueError as e:
            return web.json_response({"success": False, "error": str(e)}, status=400)
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_delete_provider_account(self, request):
        aid = request.match_info.get("account_id", "").strip()
        try:
            acc = get_db().get_provider_account(aid, mask_secrets=False)
            deleted = get_db().delete_provider_account(aid)
            if not deleted:
                return web.json_response({"success": False, "error": "Аккаунт не найден"}, status=404)
            if acc and acc.get("provider_id") == "builtin.max_userbot":
                try:
                    try:
                        from plugins.max_userbot import MaxUserbotPlugin
                    except ImportError:
                        from .plugins.max_userbot import MaxUserbotPlugin
                    MaxUserbotPlugin.delete_account_session(acc, get_db())
                except Exception:
                    pass
            return web.json_response({"success": True})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_provider_ma_players(self, request):
        """GET /api/providers/{provider_id}/ma_players — список плееров Music Assistant MCP для выбора default_player."""
        pid = request.match_info.get("provider_id", "").strip()
        prov = get_db().get_provider(pid, mask_secrets=False)
        if not prov or prov.get("kind") != "mcp_http":
            return web.json_response({"success": False, "players": []}, status=404)
        cfg = prov.get("config") or {}
        url = str(cfg.get("url") or "").strip()
        api_token = str(cfg.get("api_token") or "").strip()
        extra_headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else None
        try:
            res = await get_mcp_client().call_tool(
                url, "get_players", {}, api_token=api_token, timeout_s=10.0, extra_headers=extra_headers
            )
            players = []
            if isinstance(res, dict):
                data = res.get("data") if isinstance(res.get("data"), dict) else res
                if isinstance(data.get("players"), list):
                    players = data["players"]
            return web.json_response({"success": True, "players": players})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e), "players": []}, status=502)

    async def handle_get_tools_audit(self, request):
        try:
            limit = int(request.query.get("limit", "50"))
        except Exception:
            limit = 50
        return web.json_response({"success": True, "items": get_db().list_audit_log(limit=limit)})

    async def handle_test_telegram_bot(self, request):
        import time as _time
        try:
            data = await request.json()
        except Exception:
            data = {}
        target = str((data or {}).get("target") or "denis").strip()
        text = str(
            (data or {}).get("text")
            or "Привет! Это тестовое сообщение от Порфирия 2.0. Канал связи работает штатно."
        ).strip()
        title = str((data or {}).get("title") or "Порфирий • Тест связи").strip()
        provider = get_db().get_provider("builtin.telegram_bot", mask_secrets=False)
        t0 = _time.monotonic()
        res = await TelegramBotPlugin.send_message(
            db=get_db(),
            provider=provider,
            ha_api=self.ha_api,
            target=target,
            text=text,
            title=title,
        )
        dur_ms = int((_time.monotonic() - t0) * 1000)
        try:
            get_db().log_tool_call(
                tool_name="send_to_telegram (test)",
                provider_id="builtin.telegram_bot",
                speaker_user_id=target,
                args_preview=f"target={target}",
                status="ok" if res.get("status") == "ok" else "error",
                duration_ms=dur_ms,
                error=str(res.get("error") or ""),
            )
        except Exception:
            pass
        ok = res.get("status") == "ok"
        return web.json_response({"success": ok, **res}, status=200 if ok else 400)

    async def handle_tg_userbot_auth_start(self, request):
        aid = request.match_info.get("account_id", "").strip()
        res = await TelegramUserbotPlugin.start_auth(get_db(), aid)
        return web.json_response(res, status=200 if res.get("success") else 400)

    async def handle_tg_userbot_auth_verify(self, request):
        aid = request.match_info.get("account_id", "").strip()
        try:
            data = await request.json()
        except Exception:
            data = {}
        res = await TelegramUserbotPlugin.verify_auth(
            get_db(),
            aid,
            code=str((data or {}).get("code") or ""),
            password=str((data or {}).get("password") or ""),
        )
        return web.json_response(res, status=200 if res.get("success") else 400)

    async def handle_mail_imap_test(self, request):
        aid = request.match_info.get("account_id", "").strip()
        res = await MailImapPlugin.test_connection(get_db(), aid)
        return web.json_response(res, status=200 if res.get("success") else 400)

    async def handle_test_keenetic(self, request):
        res = await KeeneticPlugin.test_connection(get_db(), self.ha_api)
        return web.json_response(res, status=200 if res.get("success") else 400)

    async def handle_kinowatch_auth_start(self, request):
        res = await KinoWatchPlugin.start_device_auth(get_db())
        return web.json_response(res, status=200 if res.get("success") else 400)

    async def handle_kinowatch_auth_poll(self, request):
        res = await KinoWatchPlugin.poll_device_auth(get_db())
        return web.json_response(res, status=200 if res.get("success") else 400)

    async def handle_kinowatch_folders(self, request):
        res = await KinoWatchPlugin.sync_folders(get_db())
        return web.json_response(res, status=200 if res.get("success") else 400)

    async def handle_test_yandex_maps(self, request):
        res = await YandexMapsPlugin.test_connection(get_db())
        return web.json_response(res, status=200 if res.get("success") else 400)

    async def handle_test_homelab(self, request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        data = data or {}
        add_domain = bool(data.get("add_speedtest_domain", False))
        send_tg = bool(data.get("send_to_telegram", True))
        target = str(data.get("target") or "denis").strip() or "denis"

        keenetic_res = None
        if add_domain:
            try:
                from plugins.keenetic import KeeneticPlugin
            except ImportError:
                from .plugins.keenetic import KeeneticPlugin
            k_prov = get_db().get_provider("builtin.keenetic", mask_secrets=False)
            if k_prov and k_prov.get("enabled"):
                keenetic_res = await KeeneticPlugin().execute_tool(
                    "keenetic_add_domains",
                    {"domains": ["speed.cloudflare.com"], "group": "domain-list12"},
                    {"db": get_db(), "provider": k_prov, "ha_api": self.ha_api},
                )
                await asyncio.sleep(2.0)

        try:
            from plugins.homelab import HomelabPlugin
        except ImportError:
            from .plugins.homelab import HomelabPlugin
        diag = await HomelabPlugin()._diagnose_internet(
            get_db(),
            with_speedtest=True,
            send_to_telegram=send_tg,
            ha_api=self.ha_api,
            target=target,
        )
        return web.json_response({"success": True, "keenetic": keenetic_res, "diagnose": diag})

    async def handle_max_account_qr_start(self, request):
        aid = request.match_info.get("account_id", "").strip()
        try:
            from plugins.max_userbot import MaxUserbotPlugin
        except ImportError:
            from .plugins.max_userbot import MaxUserbotPlugin
        res = await MaxUserbotPlugin.start_qr_auth_for_account(get_db(), aid, ha_api=self.ha_api)
        return web.json_response(res, status=200 if res.get("success") else 400)

    async def handle_max_account_auth_status(self, request):
        aid = request.match_info.get("account_id", "").strip()
        try:
            from plugins.max_userbot import MaxUserbotPlugin
        except ImportError:
            from .plugins.max_userbot import MaxUserbotPlugin
        res = MaxUserbotPlugin.get_auth_status(get_db(), aid)
        return web.json_response(res, status=200 if res.get("success") else 404)

    async def handle_max_qr_auth(self, request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        owner = str((data or {}).get("owner") or "").strip()
        try:
            from plugins.max_userbot import MaxUserbotPlugin
        except ImportError:
            from .plugins.max_userbot import MaxUserbotPlugin
        prov = get_db().get_provider("builtin.max_userbot", mask_secrets=False) or {}
        res = await MaxUserbotPlugin().execute_tool(
            "max_start_qr_auth",
            {"owner": owner} if owner else {},
            {"db": get_db(), "provider": prov, "ha_api": self.ha_api},
        )
        return web.json_response(res, status=200 if res.get("status") == "ok" else 400)

    async def handle_test_big_model(self, request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        model_id = str((data or {}).get("model") or "").strip()
        enable_search = bool((data or {}).get("enable_google_search", False))
        opts = self.options_callback() if self.options_callback else {}
        res = await get_big_models().test_model(
            model_id,
            opts.get("gemini_api_key", ""),
            enable_google_search=enable_search,
        )
        return web.json_response(res, status=200 if res.get("success") else 400)

    async def handle_test_web_search(self, request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        opts = self.options_callback() if self.options_callback else {}
        raw_key = str((data or {}).get("serper_api_key") or "").strip()
        if not raw_key or "..." in raw_key or "*" in raw_key:
            raw_key = str(opts.get("serper_api_key") or "").strip()
        query = str((data or {}).get("query") or "курс доллара к рублю сегодня").strip()
        res = await get_serper().search(query, raw_key)
        payload = {
            "success": bool(res.get("success")),
            "provider": res.get("provider", "serper.dev"),
            "latency_ms": res.get("latency_ms", 0),
            "results_count": res.get("results_count", 0),
            "reply": (res.get("answer") or "")[:240],
            "error": res.get("error", ""),
        }
        return web.json_response(payload, status=200 if payload["success"] else 400)

    async def handle_test_provider(self, request):
        pid = request.match_info.get("provider_id", "").strip()
        prov = get_db().get_provider(pid, mask_secrets=False)
        if not prov:
            return web.json_response({"success": False, "error": "Провайдер не найден"}, status=404)
        if prov.get("kind") == "agy_agent":
            from agy_agent_client import AgyAgentClient, agy_agent_client_singleton, agy_availability_cache
            cfg = AgyAgentClient._cfg_from_provider(prov)
            res = await agy_agent_client_singleton.health(cfg["url"], api_token=cfg["api_token"])
            if res.get("success"):
                agy_availability_cache.mark_available(pid, res.get("usage") if isinstance(res.get("usage"), dict) else None)
            else:
                agy_availability_cache.mark_unavailable(pid, str(res.get("error") or ""), retry_after_s=120.0)
            return web.json_response(res, status=200 if res.get("success") else 502)
        return web.json_response({"success": False, "error": f"Тест не поддерживается для kind={prov.get('kind')}"}, status=400)

    async def handle_get_provider_usage(self, request):
        pid = request.match_info.get("provider_id", "").strip()
        prov = get_db().get_provider(pid, mask_secrets=False)
        if not prov or prov.get("kind") != "agy_agent":
            return web.json_response({"success": False, "error": "Провайдер agy_agent не найден"}, status=404)
        force = str(request.query.get("force") or "").lower() in ("1", "true", "yes")
        from agy_agent_client import AgyAgentClient, agy_agent_client_singleton, agy_availability_cache
        cfg = AgyAgentClient._cfg_from_provider(prov)
        res = await agy_agent_client_singleton.usage(cfg["url"], api_token=cfg["api_token"], force=force)
        if res.get("success"):
            agy_availability_cache.mark_available(pid, res.get("usage") if isinstance(res.get("usage"), dict) else None)
        else:
            agy_availability_cache.mark_unavailable(pid, str(res.get("error") or ""), retry_after_s=120.0)
        return web.json_response(res, status=200 if res.get("success") else 502)

    async def handle_get_provider_models(self, request):
        pid = request.match_info.get("provider_id", "").strip()
        prov = get_db().get_provider(pid, mask_secrets=False)
        if not prov or prov.get("kind") != "agy_agent":
            return web.json_response({"success": False, "error": "Провайдер agy_agent не найден"}, status=404)
        force = str(request.query.get("force") or "").lower() in ("1", "true", "yes")
        from agy_agent_client import AgyAgentClient, agy_agent_client_singleton
        cfg = AgyAgentClient._cfg_from_provider(prov)
        res = await agy_agent_client_singleton.models(cfg["url"], api_token=cfg["api_token"], force=force)
        return web.json_response(res, status=200 if res.get("success") else 502)

    async def handle_sync_provider_mcp(self, request):
        pid = request.match_info.get("provider_id", "").strip()
        prov = get_db().get_provider(pid, mask_secrets=False)
        if not prov:
            return web.json_response({"success": False, "error": "Провайдер не найден"}, status=404)
        if prov.get("kind") != "agy_agent":
            return web.json_response({"success": False, "error": "Синхронизация MCP поддерживается только для agy_agent"}, status=400)
        from agy_agent_client import sync_agent_mcps_for_provider
        res = await sync_agent_mcps_for_provider(get_db(), pid)
        return web.json_response(res, status=200 if res.get("success") else 502)

    async def handle_get_agent_jobs(self, request):
        from agy_agent_client import AgyAgentClient, agy_agent_client_singleton, agy_job_watcher_singleton
        pid = str(request.query.get("provider_id") or "").strip()
        jobs_out: List[Dict[str, Any]] = []
        bridge_error = ""
        agents = [
            p for p in get_db().list_providers(mask_secrets=False, enabled_only=False)
            if p.get("kind") == "agy_agent" and (not pid or p.get("id") == pid)
        ]
        for ag in agents:
            cfg = AgyAgentClient._cfg_from_provider(ag)
            if not cfg["url"]:
                continue
            r = await agy_agent_client_singleton.list_jobs(cfg["url"], api_token=cfg["api_token"], timeout_s=6.0)
            if r.get("success"):
                for j in (r.get("jobs") or []):
                    if isinstance(j, dict):
                        jobs_out.append({"provider_id": ag["id"], **j})
            else:
                bridge_error = str(r.get("error") or "")
        return web.json_response({
            "success": True,
            "jobs": jobs_out,
            "tracked_local": list(agy_job_watcher_singleton.list_active_jobs().values()),
            "bridge_error": bridge_error,
        })

    async def handle_cancel_agent_job(self, request):
        jid = request.match_info.get("job_id", "").strip()
        try:
            data = await request.json()
        except Exception:
            data = {}
        pid = str((data or {}).get("provider_id") or request.query.get("provider_id") or "").strip()
        from agy_agent_client import agy_agent_client_singleton, agy_job_watcher_singleton, resolve_default_agy_provider, AgyAgentClient
        prov = resolve_default_agy_provider(get_db(), pid)
        if not prov:
            return web.json_response({"success": False, "error": "Активный провайдер agy_agent не найден"}, status=404)
        cfg = AgyAgentClient._cfg_from_provider(prov)
        res = await agy_agent_client_singleton.cancel_job(cfg["url"], jid, api_token=cfg["api_token"])
        if res.get("success"):
            agy_job_watcher_singleton.unregister_job(jid)
        return web.json_response(res, status=200 if res.get("success") else 502)
