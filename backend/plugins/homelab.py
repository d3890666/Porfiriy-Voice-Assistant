from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import aiohttp
from app_context import borrow_http_session

try:
    from ..big_models import big_model_pool_singleton
    from ..db import PorfiriyDB
    from ..plugin_registry import PorfiriyPlugin
    from ..tg_approvals import approval_manager
    from .telegram_bot import TelegramBotPlugin
except ImportError:
    from big_models import big_model_pool_singleton
    from db import PorfiriyDB
    from plugin_registry import PorfiriyPlugin
    from tg_approvals import approval_manager
    from plugins.telegram_bot import TelegramBotPlugin

logger = logging.getLogger("plugins.homelab")

WATCHDOG_KV_KEY = "homelab_watchdog_state"
ALLOWED_ACTIONS = {"resume_job", "restart_addon", "wol", "ha_button"}


async def _tcp_probe(host: str, port: int, timeout_s: float = 3.0) -> Dict[str, Any]:
    t0 = time.monotonic()
    try:
        fut = asyncio.open_connection(host, port)
        _, writer = await asyncio.wait_for(fut, timeout=timeout_s)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return {"ok": True, "latency_ms": int((time.monotonic() - t0) * 1000)}
    except Exception as e:
        return {"ok": False, "latency_ms": int((time.monotonic() - t0) * 1000), "error": str(e)}


def _send_wol_packet(mac_str: str) -> None:
    clean = re.sub(r"[^0-9a-fA-F]", "", mac_str or "")
    if len(clean) != 12:
        raise ValueError(f"Некорректный MAC-адрес: '{mac_str}'")
    packet = b"\xff" * 6 + bytes.fromhex(clean) * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, ("255.255.255.255", 9))


class HomelabPlugin(PorfiriyPlugin):
    """Домашний сисадмин: read-only диагностика, разбор логов через BigModelPool, watchdog и безопасные действия через tg_approvals."""

    provider_id = "builtin.homelab"

    def get_tool_specs(self, db: PorfiriyDB, provider: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            {
                "name": "homelab_status",
                "description": (
                    "Быстрый read-only чекап домашней инфраструктуры: колонки, MCP-серверы, Home Assistant, "
                    "упавшие задачи планировщика и недавние ошибки инструментов."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scope": {
                            "type": "string",
                            "enum": ["all", "devices", "mcp", "ha", "jobs", "audit"],
                            "description": "Область проверки (по умолчанию 'all').",
                        },
                    },
                },
            },
            {
                "name": "homelab_diagnose_internet",
                "description": (
                    "Пошаговая диагностика сети: DNS -> внешний HTTPS -> Google Gemini API -> Serper -> локальный MCP "
                    "+ короткий speedtest через speed.cloudflare.com. Честно выявляет высокий пинг и низкую скорость."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "with_speedtest": {
                            "type": "boolean",
                            "description": "Выполнить короткий замер скорости (5 МБ) через speed.cloudflare.com (по умолчанию true).",
                        },
                        "send_to_telegram": {
                            "type": "boolean",
                            "description": "Отправить подробный HTML-отчёт в Telegram (по умолчанию false).",
                        },
                    },
                },
            },
            {
                "name": "homelab_investigate",
                "description": (
                    "Глубокий многошаговый read-only разбор проблемы через большую модель: анализирует логи HA, "
                    "логи Порфирия, ошибки инструментов и состояние сети, находит первопричину."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "question": {
                            "type": "string",
                            "description": "Что именно проверить или почему что-то не работает.",
                        },
                        "send_to_telegram": {
                            "type": "boolean",
                            "description": "Отправить подробный диагноз в Telegram (по умолчанию true).",
                        },
                    },
                    "required": ["question"],
                },
            },
            {
                "name": "homelab_action",
                "description": (
                    "Безопасное действие из строгого белого списка (resume_job, restart_addon, wol, ha_button). "
                    "НИКОГДА не выполняется без подтверждения кнопкой в Telegram."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["resume_job", "restart_addon", "wol", "ha_button"],
                            "description": "Разрешённое действие: resume_job, restart_addon, wol, ha_button.",
                        },
                        "target": {
                            "type": "string",
                            "description": "Цель (job_id, slug аддона или 'self', имя/MAC ПК для WoL, entity_id кнопки).",
                        },
                        "reason": {
                            "type": "string",
                            "description": "Короткое пояснение, зачем это действие.",
                        },
                    },
                    "required": ["action", "target"],
                },
            },
            {
                "name": "homelab_watchdog_tick",
                "description": (
                    "Фоновая проверка здоровья (интернет, MCP, упавшие задачи) без траты LLM. "
                    "Шлёт алерт в Telegram только при смене состояния после порога сбоев."
                ),
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "homelab_audit_logs_to_agy",
                "description": (
                    "Бесплатная (0 токенов) двухуровневая проверка лога Порфирия за последние N часов: "
                    "мелкие повторяющиеся WARNING (3–9 раз) тихо складываются в локальный накопитель homelab_log_backlog "
                    "без запуска agy; при серьёзных проблемах (ERROR/CRITICAL/Traceback или шторм WARNING от 10 раз) "
                    "запускает agy (с безопасным git pull --ff-only) и шлёт аларм в Telegram с кнопкой исправления."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "hours": {
                            "type": "integer",
                            "description": "Глубина проверки лога в часах (по умолчанию 6).",
                        },
                        "force": {
                            "type": "boolean",
                            "description": "Отправить в agy даже если серьёзных ошибок не найдено (по умолчанию false).",
                        },
                        "target": {
                            "type": "string",
                            "description": "Получатель отчёта в Telegram (по умолчанию 'denis').",
                        },
                    },
                },
            },
        ]

    def get_prompt_snippet(self, db: PorfiriyDB, provider: Dict[str, Any], options: Dict[str, Any]) -> str:
        return (
            "### HOMELAB SYSADMIN (builtin.homelab):\n"
            "- На «что с домом/сервером/колонками», «статус системы» -> `homelab_status`.\n"
            "- На «почему тупит интернет / не работает сеть» -> `homelab_diagnose_internet`.\n"
            "- На «посмотри логи / разберись почему падает X» -> `homelab_investigate`.\n"
            "- На безопасное восстановление (перезапустить аддон, разбудить ПК по WoL, возобновить задачу) -> `homelab_action` (отправит кнопку подтверждения в Telegram)."
        )

    @staticmethod
    async def _supervisor_get(path: str, timeout_s: float = 6.0) -> Optional[Any]:
        token = os.environ.get("SUPERVISOR_TOKEN") or ""
        if not token:
            return None
        url = f"http://supervisor{path}"
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with borrow_http_session() as sess:
                async with sess.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout_s)) as resp:
                    if resp.status != 200:
                        return None
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if "json" in ctype:
                        return await resp.json(content_type=None)
                    return await resp.text()
        except Exception:
            return None

    async def _collect_status(self, scope: str, db: Any, ctx: Dict[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {"scope": scope}

        if scope in ("all", "devices"):
            dm = ctx.get("device_manager")
            devs = dm.get_all_devices() if dm and hasattr(dm, "get_all_devices") else []
            out["devices"] = [
                {
                    "name": d.get("name") or d.get("mac"),
                    "type": d.get("device_type"),
                    "online": bool(d.get("is_online") or d.get("online")),
                    "fw": d.get("fw_version") or d.get("firmware_version") or "",
                }
                for d in devs
            ]

        if scope in ("all", "mcp"):
            mcp_list = []
            for p in db.list_providers(mask_secrets=True, enabled_only=True):
                if p.get("kind") != "mcp_http":
                    continue
                url = str((p.get("config") or {}).get("url") or "").strip()
                parsed = urlparse(url)
                host = parsed.hostname or ""
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                probe = await _tcp_probe(host, port, 2.5) if host else {"ok": False, "error": "no host"}
                mcp_list.append({"id": p["id"], "title": p.get("title"), **probe})
            out["mcp"] = mcp_list

        if scope in ("all", "ha"):
            ha_info: Dict[str, Any] = {}
            core = await self._supervisor_get("/core/info")
            if isinstance(core, dict):
                ha_info["core_version"] = (core.get("data") or {}).get("version")
            host_i = await self._supervisor_get("/host/info")
            if isinstance(host_i, dict):
                d = host_i.get("data") or {}
                ha_info["hostname"] = d.get("hostname")
                ha_info["disk_free_gb"] = d.get("disk_free")
            ha_api = ctx.get("ha_api")
            if ha_api:
                try:
                    states = await ha_api.get_states()
                    sensors = []
                    for s in states or []:
                        eid = str(s.get("entity_id") or "")
                        if any(k in eid for k in ("cpu", "memory", "disk_use", "processor_temperature", "keenetic")):
                            sensors.append({"entity_id": eid, "state": s.get("state")})
                    ha_info["key_sensors"] = sensors[:15]
                except Exception:
                    pass
            out["ha"] = ha_info

        if scope in ("all", "jobs"):
            jobs = db.list_scheduled_jobs()
            out["failed_jobs"] = [
                {"id": j["id"], "title": j.get("title"), "status": j.get("status"), "last_error": j.get("last_error")}
                for j in jobs
                if j.get("status") in ("paused_error", "error")
            ]

        if scope in ("all", "audit"):
            logs = db.list_audit_log(limit=40)
            out["recent_errors"] = [
                {"ts": r.get("ts"), "tool": r.get("tool_name"), "error": r.get("error")}
                for r in logs
                if r.get("status") != "ok"
            ][:10]

        return out

    async def _diagnose_internet(
        self,
        db: Any,
        *,
        with_speedtest: bool = True,
        send_to_telegram: bool = False,
        ha_api: Any = None,
        target: str = "denis",
    ) -> Dict[str, Any]:
        checks: Dict[str, Any] = {}
        loop = asyncio.get_running_loop()

        # 1. DNS
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(loop.getaddrinfo("google.com", 443), timeout=3.0)
            checks["dns"] = {"ok": True, "latency_ms": int((time.monotonic() - t0) * 1000)}
        except Exception as e:
            checks["dns"] = {"ok": False, "error": str(e)}

        # 2. External HTTPS
        t1 = time.monotonic()
        try:
            async with borrow_http_session() as sess:
                async with sess.get("https://www.google.com/generate_204", timeout=aiohttp.ClientTimeout(total=4.0)) as resp:
                    checks["https_ext"] = {"ok": resp.status in (200, 204), "status": resp.status, "latency_ms": int((time.monotonic() - t1) * 1000)}
        except Exception as e:
            checks["https_ext"] = {"ok": False, "error": str(e)}

        # 3. Gemini API & Serper
        checks["gemini_api"] = await _tcp_probe("generativelanguage.googleapis.com", 443, 3.0)
        checks["serper_api"] = await _tcp_probe("google.serper.dev", 443, 3.0)

        # 4. Local MCP
        mcp_prov = db.get_provider("mcp.marketplaces", mask_secrets=True)
        if mcp_prov and mcp_prov.get("enabled"):
            url = str((mcp_prov.get("config") or {}).get("url") or "").strip()
            p = urlparse(url)
            if p.hostname:
                checks["local_mcp"] = await _tcp_probe(p.hostname, p.port or (443 if p.scheme == "https" else 80), 2.5)

        # 5. Short Western Speedtest via Cloudflare (5 MB)
        if with_speedtest:
            st_res: Dict[str, Any] = {"ok": False}
            try:
                async with borrow_http_session() as sess:
                    t_st = time.monotonic()
                    total_bytes = 0
                    async with sess.get(
                        "https://speed.cloudflare.com/__down?bytes=5000000",
                        timeout=aiohttp.ClientTimeout(total=12.0),
                    ) as resp:
                        if resp.status == 200:
                            async for chunk in resp.content.iter_chunked(65536):
                                total_bytes += len(chunk)
                            elapsed = max(0.05, time.monotonic() - t_st)
                            mbps = round((total_bytes * 8) / (elapsed * 1_000_000), 1)
                            st_res = {
                                "ok": True,
                                "download_mbps": mbps,
                                "bytes": total_bytes,
                                "elapsed_ms": int(elapsed * 1000),
                            }
                        else:
                            st_res["error"] = f"HTTP {resp.status}"
                    try:
                        async with sess.get("https://speed.cloudflare.com/meta", timeout=aiohttp.ClientTimeout(total=3.0)) as mresp:
                            if mresp.status == 200:
                                meta = await mresp.json(content_type=None)
                                if isinstance(meta, dict):
                                    st_res["vpn_country"] = meta.get("country") or ""
                                    st_res["vpn_city"] = meta.get("city") or ""
                                    st_res["vpn_org"] = meta.get("asOrganization") or ""
                    except Exception:
                        pass
            except Exception as e:
                st_res["error"] = str(e)
            checks["speedtest"] = st_res

        # Честная оценка задержек и скорости
        degraded: List[str] = []
        if checks["dns"]["ok"] and checks["dns"].get("latency_ms", 0) > 150:
            degraded.append(f"медленный DNS ({checks['dns']['latency_ms']} мс)")
        if checks["https_ext"]["ok"] and checks["https_ext"].get("latency_ms", 0) > 450:
            degraded.append(f"высокий пинг HTTPS ({checks['https_ext']['latency_ms']} мс)")
        if checks["gemini_api"]["ok"] and checks["gemini_api"].get("latency_ms", 0) > 250:
            degraded.append(f"высокий пинг до Gemini API ({checks['gemini_api']['latency_ms']} мс)")
        if with_speedtest:
            st = checks.get("speedtest") or {}
            if not st.get("ok"):
                degraded.append("спидтест speed.cloudflare.com недоступен")
            elif float(st.get("download_mbps") or 0) < 10.0:
                degraded.append(f"низкая скорость VPN ({st.get('download_mbps')} Мбит/с)")

        if not checks["dns"]["ok"]:
            verdict = "Проблема с DNS (не резолвятся домены)."
        elif not checks["https_ext"]["ok"]:
            verdict = "Нет внешнего интернета (HTTPS недоступен)."
        elif not checks["gemini_api"]["ok"]:
            verdict = "Интернет есть, но недоступен Google Gemini API."
        elif "local_mcp" in checks and not checks["local_mcp"]["ok"]:
            verdict = "Внешний интернет в норме, но отвалился локальный MCP на ПК."
        elif degraded:
            verdict = "Интернет есть, но канал тормозит: " + "; ".join(degraded) + "."
        else:
            gem_ms = checks["gemini_api"].get("latency_ms", "?")
            if with_speedtest and (checks.get("speedtest") or {}).get("ok"):
                mbps = checks["speedtest"]["download_mbps"]
                verdict = f"Сеть и VPN в норме (Gemini {gem_ms} мс, скорость {mbps} Мбит/с)."
            else:
                verdict = f"Все ключевые узлы сети и API в норме (Gemini {gem_ms} мс)."

        lines = [
            f"🌐 <b>Диагностика сети и VPN</b>",
            f"• DNS: {'✅ ' + str(checks['dns'].get('latency_ms', 0)) + ' мс' if checks['dns']['ok'] else '❌'}",
            f"• HTTPS (Google): {'✅ ' + str(checks['https_ext'].get('latency_ms', 0)) + ' мс' if checks['https_ext']['ok'] else '❌'}",
            f"• Gemini API: {'✅ ' + str(checks['gemini_api'].get('latency_ms', 0)) + ' мс' if checks['gemini_api']['ok'] else '❌'}",
            f"• Serper API: {'✅ ' + str(checks['serper_api'].get('latency_ms', 0)) + ' мс' if checks['serper_api']['ok'] else '❌'}",
        ]
        if "local_mcp" in checks:
            lines.append(f"• Локальный MCP: {'✅ ' + str(checks['local_mcp'].get('latency_ms', 0)) + ' мс' if checks['local_mcp']['ok'] else '❌'}")
        if with_speedtest:
            st = checks["speedtest"]
            if st.get("ok"):
                loc = ", ".join(x for x in (st.get("vpn_country"), st.get("vpn_city"), st.get("vpn_org")) if x)
                loc_str = f" ({loc})" if loc else ""
                lines.append(f"• Speedtest (Cloudflare): <b>{st['download_mbps']} Мбит/с</b>{loc_str}")
            else:
                lines.append(f"• Speedtest (Cloudflare): ❌ {st.get('error', 'ошибка')}")
        lines.append(f"\n💡 <b>Вердикт:</b> {verdict}")
        report_html = "\n".join(lines)

        tg_sent = False
        if send_to_telegram:
            tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
            if tg_prov and tg_prov.get("enabled"):
                s_res = await TelegramBotPlugin.send_message(
                    db=db,
                    provider=tg_prov,
                    ha_api=ha_api,
                    target=target,
                    text=report_html,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                tg_sent = s_res.get("status") == "ok"

        return {
            "status": "ok",
            "checks": checks,
            "degraded": degraded,
            "verdict": verdict,
            "report_html": report_html,
            "sent_to_telegram": tg_sent,
        }

    @staticmethod
    def _collect_recent_log_issues(
        hours: int = 6,
        max_chars: int = 6000,
        min_warning_repeats: int = 3,
        storm_warning_repeats: int = 10,
    ) -> Dict[str, Any]:
        """Two-tier scan of porfiriy.log within the last `hours` hours:
        - severe: ERROR/CRITICAL/Traceback OR WARNING repeated >= storm_warning_repeats (triggers agy alarm)
        - minor: WARNING repeated min_warning_repeats..storm_warning_repeats-1 (stored in homelab_log_backlog)
        - ignored: WARNING repeated < min_warning_repeats
        """
        import datetime as _dt
        log_candidates = [
            "/data/logs/porfiriy.log",
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs", "porfiriy.log"),
        ]
        log_path = next((p for p in log_candidates if os.path.exists(p)), "")
        if not log_path:
            return {
                "log_path": "", "hours": max(1, int(hours or 6)),
                "issues_count": 0, "unique_count": 0,
                "severe_count": 0, "severe_unique": 0, "severe_digest": "",
                "minor_count": 0, "minor_items": [],
                "error_count": 0, "warning_count": 0, "ignored_warnings": 0, "digest": "",
            }

        cutoff = _dt.datetime.now() - _dt.timedelta(hours=max(1, int(hours or 6)))
        ts_re = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
        noise_markers = (
            "message is not modified",
            "turn cancelled by",
            "connectionclosedok",
            "client disconnected cleanly",
        )
        entries: List[tuple] = []
        in_recent = False
        collecting_tb = False
        cur_block: List[str] = []
        cur_sev = "warning"

        def _flush_block() -> None:
            nonlocal cur_block, cur_sev
            if cur_block:
                entries.append((cur_sev, "\n".join(cur_block)[:900]))
                cur_block = []
                cur_sev = "warning"

        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-4000:]
        except Exception as exc:
            return {
                "log_path": log_path, "hours": max(1, int(hours or 6)),
                "issues_count": 0, "unique_count": 0,
                "severe_count": 0, "severe_unique": 0, "severe_digest": "",
                "minor_count": 0, "minor_items": [],
                "error_count": 0, "warning_count": 0, "ignored_warnings": 0,
                "digest": "", "error": str(exc),
            }

        for raw in lines:
            line = raw.rstrip("\r\n")
            m = ts_re.match(line)
            if m:
                _flush_block()
                collecting_tb = False
                try:
                    dt = _dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                    in_recent = dt >= cutoff
                except Exception:
                    in_recent = False
                if not in_recent:
                    continue
                low = line.lower()
                if any(nm in low for nm in noise_markers):
                    continue
                if " - ERROR - " in line or " - CRITICAL - " in line:
                    cur_sev = "error"
                    cur_block = [line]
                    collecting_tb = True
                elif " - WARNING - " in line:
                    cur_sev = "warning"
                    cur_block = [line]
            elif in_recent and (collecting_tb or line.startswith("Traceback ") or (bool(cur_block) and line.startswith("  "))):
                if not cur_block and line.startswith("Traceback "):
                    cur_sev = "error"
                    collecting_tb = True
                cur_block.append(line)
                if len(cur_block) >= 18:
                    _flush_block()
                    collecting_tb = False
        _flush_block()

        # Deduplicate repeated entries (ignoring timestamp prefix)
        grouped: Dict[str, Dict[str, Any]] = {}
        for sev, ent in entries:
            sig = ts_re.sub("", ent, count=1).strip()[:220]
            if sig in grouped:
                grouped[sig]["count"] += 1
                if sev == "error":
                    grouped[sig]["severity"] = "error"
            else:
                grouped[sig] = {"sig": sig, "severity": sev, "count": 1, "sample": ent}

        severe = [
            g for g in grouped.values()
            if g["severity"] == "error" or g["count"] >= storm_warning_repeats
        ]
        minor = [
            g for g in grouped.values()
            if g["severity"] == "warning" and min_warning_repeats <= g["count"] < storm_warning_repeats
        ]
        ignored_warnings = sum(
            g["count"] for g in grouped.values()
            if g["severity"] == "warning" and g["count"] < min_warning_repeats
        )

        out_lines: List[str] = []
        total_len = 0
        for g in severe:
            prefix = f"[x{g['count']}] " if g["count"] > 1 else ""
            chunk = prefix + g["sample"]
            if total_len + len(chunk) > max_chars:
                break
            out_lines.append(chunk)
            total_len += len(chunk) + 2

        severe_digest = "\n\n".join(out_lines)
        sig_error_count = sum(g["count"] for g in severe if g["severity"] == "error")
        sig_warning_count = sum(g["count"] for g in severe if g["severity"] == "warning")
        severe_count = sig_error_count + sig_warning_count
        minor_count = sum(g["count"] for g in minor)
        minor_items = [
            {"sig": g["sig"], "count": g["count"], "sample": g["sample"]}
            for g in minor
        ]

        return {
            "log_path": log_path,
            "hours": max(1, int(hours or 6)),
            "issues_count": severe_count,
            "unique_count": len(severe),
            "severe_count": severe_count,
            "severe_unique": len(severe),
            "severe_digest": severe_digest,
            "minor_count": minor_count,
            "minor_items": minor_items,
            "error_count": sig_error_count,
            "warning_count": sig_warning_count,
            "ignored_warnings": ignored_warnings,
            "digest": severe_digest,
        }

    @staticmethod
    def _append_log_backlog(db: Any, minor_items: List[Dict[str, Any]], max_items: int = 40) -> int:
        if not db or not minor_items:
            return 0
        import datetime as _dt
        now_iso = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()
        raw = db.get_kv("homelab_log_backlog", {"items": {}})
        items = dict(raw.get("items") or {}) if isinstance(raw, dict) else {}
        for it in minor_items:
            sig = str(it.get("sig") or "").strip()[:220]
            if not sig:
                continue
            prev = items.get(sig) if isinstance(items.get(sig), dict) else {}
            items[sig] = {
                "count": int(prev.get("count") or 0) + int(it.get("count") or 1),
                "last_seen": now_iso,
                "sample": str(it.get("sample") or prev.get("sample") or "")[:500],
            }
        if len(items) > max_items:
            ordered = sorted(items.items(), key=lambda kv: str((kv[1] or {}).get("last_seen") or ""))
            items = dict(ordered[-max_items:])
        db.set_kv("homelab_log_backlog", {"items": items, "updated_at": now_iso}, sync_scope="local")
        return len(items)

    async def execute_tool(self, tool_name: str, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        db = ctx.get("db")
        prov = ctx.get("provider") or {}
        cfg = dict(prov.get("config") or {})
        opts = ctx.get("options") or {}

        if tool_name == "homelab_audit_logs_to_agy":
            hours = max(1, int(args.get("hours") or 6))
            force = bool(args.get("force", False))
            target = str(args.get("target") or "denis").strip() or "denis"
            scan = self._collect_recent_log_issues(hours=hours)
            backlog_total = 0
            if scan.get("minor_items") and db:
                backlog_total = self._append_log_backlog(db, scan["minor_items"])
            if not scan.get("severe_count") and not force:
                ignored_w = int(scan.get("ignored_warnings") or 0)
                minor_added = int(scan.get("minor_count") or 0)
                parts_s = [f"За последние {hours} ч серьёзных ошибок не найдено"]
                details_s = []
                if minor_added > 0:
                    details_s.append(f"в бэклог добавлено warning: {minor_added}, всего тем: {backlog_total}")
                if ignored_w > 0:
                    details_s.append(f"единичных пропущено: {ignored_w}")
                summary = parts_s[0] + (f" ({'; '.join(details_s)})." if details_s else ".")
                return {
                    "status": "ok",
                    "skipped_agy": True,
                    "hours": hours,
                    "severe_count": 0,
                    "minor_added": minor_added,
                    "backlog_total": backlog_total,
                    "issues_count": 0,
                    "ignored_warnings": ignored_w,
                    "summary": summary,
                }
            try:
                from ..agy_agent_client import (
                    AgyAgentClient,
                    agy_agent_client_singleton,
                    agy_job_watcher_singleton,
                    resolve_default_agy_provider,
                )
            except ImportError:
                from agy_agent_client import (
                    AgyAgentClient,
                    agy_agent_client_singleton,
                    agy_job_watcher_singleton,
                    resolve_default_agy_provider,
                )
            ag_prov = resolve_default_agy_provider(db)
            if not ag_prov:
                return {"status": "error", "error": "Активный провайдер agy_agent не найден", **scan}
            ag_cfg = AgyAgentClient._cfg_from_provider(ag_prov)
            digest = scan.get("severe_digest") or scan.get("digest") or "(Ошибок не найдено — запрошена ручная проверка.)"
            repo_dir = r"C:\Users\denis\.gemini\antigravity\scratch\Porfiriy-Voice-Assistant"
            audit_prompt = (
                f"🚨 АЛАРМ — строго READ-ONLY аудит серьёзных ошибок Порфирия за последние {hours} ч "
                f"(errors={scan.get('error_count', 0)}, storm_warnings={scan.get('warning_count', 0)}, unique={scan.get('severe_unique', 0)}).\n"
                f"НЕ редактируй файлы, НЕ делай git push и НЕ перезапускай сервисы.\n"
                f"Перед чтением кода в локальном репозитории `{repo_dir}` выполни `git status --porcelain`: "
                f"если рабочее дерево чистое — сделай `git pull --ff-only`; если есть незакоммиченные правки — не трогай их и упомяни об этом в отчёте.\n\n"
                "Формат ответа (компактно для Telegram):\n"
                "1. **Что случилось и почему** (1–3 конкретных пункта с файлами/функциями; отдели реальные баги от безобидного сетевого шума).\n"
                "2. **Критичность:** низкая / средняя / высокая.\n"
                "3. **Готовый промпт для исправления** — строго одним блоком ``` ... ``` (чтобы скопировать одним тапом и передать разработчику/Antigravity).\n\n"
                f"ВЫЖИМКА ЛОГА:\n{digest}"
            )
            sub = await agy_agent_client_singleton.submit_job(
                ag_cfg["url"],
                prompt=audit_prompt,
                mode="research",
                model=ag_cfg["model_balanced"],
                fallback_model=ag_cfg["fallback_model"],
                min_quota_pct=ag_cfg["min_quota_pct"],
                timeout_s=300,
                workdir=repo_dir,
                origin_site=str(opts.get("cluster_site_id") or "").strip(),
                api_token=ag_cfg["api_token"],
            )
            if not sub.get("success") or not sub.get("job_id"):
                return {"status": "error", "error": str(sub.get("error") or "Ошибка отправки в agy"), **scan}
            jid = str(sub["job_id"])
            status_msg_id = None
            tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
            if tg_prov and tg_prov.get("enabled"):
                try:
                    b_res = await TelegramBotPlugin.send_message(
                        db=db,
                        provider=tg_prov,
                        ha_api=ctx.get("ha_api"),
                        target=target,
                        text=(
                            f"🚨 <b>АЛАРМ: аудит логов за {hours} ч запущен</b> (<code>{jid}</code>)\n"
                            f"Найдено: {scan.get('error_count', 0)} error, {scan.get('warning_count', 0)} storm warning"
                        ),
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                    if isinstance(b_res, dict) and b_res.get("status") == "ok":
                        status_msg_id = b_res.get("message_id")
                except Exception:
                    pass
            agy_job_watcher_singleton.register_job(
                jid,
                provider_id=ag_prov["id"],
                provider_title="Аудит логов (agy)",
                prompt=f"Аудит логов Порфирия за {hours} ч",
                mode="research",
                tg_target=target,
                timeout_s=300,
                status_msg_id=status_msg_id,
                model_used=str(sub.get("model_used") or ag_cfg["model_balanced"]),
                job_kind="log_audit",
                workdir=repo_dir,
            )
            return {
                "status": "ok",
                "job_id": jid,
                "hours": hours,
                "error_count": scan.get("error_count", 0),
                "warning_count": scan.get("warning_count", 0),
                "unique_count": scan.get("unique_count", 0),
            }

        if tool_name == "homelab_status":
            scope = str(args.get("scope") or "all").strip().lower()
            data = await self._collect_status(scope, db, ctx)
            return {"status": "ok", **data}

        if tool_name == "homelab_diagnose_internet":
            with_sp = bool(args.get("with_speedtest", True))
            send_tg = bool(args.get("send_to_telegram", False))
            dev = ctx.get("dev") or {}
            mac = str(dev.get("mac") or "")
            tg_target = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else "denis"
            return await self._diagnose_internet(
                db,
                with_speedtest=with_sp,
                send_to_telegram=send_tg,
                ha_api=ctx.get("ha_api"),
                target=tg_target,
            )

        if tool_name == "homelab_investigate":
            question = str(args.get("question") or "Проверь общее состояние и ошибки").strip()
            send_tg = bool(args.get("send_to_telegram", cfg.get("auto_send_telegram", True)))
            observations: List[Dict[str, Any]] = []
            diagnosis_html = ""
            voice_summary = ""

            for step in range(4):
                prompt = (
                    "Ты — домашний сисадмин Порфирий (строго READ-ONLY диагностика, никаких деструктивных советов).\n"
                    f"ВОПРОС: {question}\n"
                    f"НАБЛЮДЕНИЯ: {json.dumps(observations, ensure_ascii=False)[:35000]}\n\n"
                    "ДОСТУПНЫЕ READ-ONLY ЗОНДЫ:\n"
                    "- status: состояние колонок, MCP, HA, упавших задач\n"
                    "- diagnose_internet: проверка DNS, HTTPS, Gemini API, Serper, MCP\n"
                    "- ha_error_log: последние строки error_log Home Assistant\n"
                    "- self_logs: последние строки логов аддона Порфирия\n"
                    "- audit_errors: последние ошибки инструментов из SQLite\n\n"
                    "ОТВЕТЬ СТРОГО ОДНИМ JSON-ОБЪЕКТОМ:\n"
                    "- Если нужен зонд (макс. 3 шага): {\"probe\": \"status|diagnose_internet|ha_error_log|self_logs|audit_errors\"}\n"
                    "- Если готов диагноз: {\"diagnosis_html\": \"Telegram HTML (<b>, <code>, <i>)\", \"voice_summary\": \"2-3 фразы для голоса\"}"
                )
                res = await big_model_pool_singleton.run_text_task(prompt, opts)
                if not res.get("success"):
                    return {"status": "error", "error": res.get("error") or "BigModelPool failed"}
                raw = (res.get("text") or "").strip()
                if raw.startswith("```"):
                    raw = raw.split("\n", 1)[-1].rstrip("`").strip()
                try:
                    parsed = json.loads(raw)
                except Exception:
                    m = re.search(r"\{[\s\S]*\}", raw)
                    parsed = json.loads(m.group(0)) if m else {"diagnosis_html": raw, "voice_summary": raw[:250]}

                probe_name = str(parsed.get("probe") or "").strip()
                if probe_name and step < 3:
                    if probe_name == "status":
                        p_res = await self._collect_status("all", db, ctx)
                    elif probe_name == "diagnose_internet":
                        p_res = await self._diagnose_internet(db)
                    elif probe_name == "ha_error_log":
                        txt = await self._supervisor_get("/core/api/error_log")
                        p_res = (str(txt)[-8000:] if txt else "Supervisor API недоступен")
                    elif probe_name == "self_logs":
                        txt = await self._supervisor_get("/addons/self/logs")
                        p_res = (str(txt)[-8000:] if txt else "Supervisor API недоступен")
                    elif probe_name == "audit_errors":
                        p_res = [r for r in db.list_audit_log(limit=50) if r.get("status") != "ok"][:15]
                    else:
                        p_res = f"Неизвестный зонд: {probe_name}"
                    observations.append({"probe": probe_name, "result": p_res})
                    continue

                diagnosis_html = str(parsed.get("diagnosis_html") or "").strip()
                voice_summary = str(parsed.get("voice_summary") or "").strip()
                break

            if not diagnosis_html:
                diagnosis_html = f"🛠️ <b>Диагностика:</b> {question}\nНе удалось сформировать отчёт."
            if not voice_summary:
                voice_summary = re.sub(r"<[^>]+>", "", diagnosis_html)[:280]

            tg_sent = False
            if send_tg:
                tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
                if tg_prov and tg_prov.get("enabled"):
                    dev = ctx.get("dev") or {}
                    mac = str(dev.get("mac") or "")
                    tg_target = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else "denis"
                    s_res = await TelegramBotPlugin.send_message(
                        db=db,
                        provider=tg_prov,
                        ha_api=ctx.get("ha_api"),
                        target=tg_target,
                        text=diagnosis_html,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                    tg_sent = s_res.get("status") == "ok"

            return {
                "status": "ok",
                "sent_to_telegram": tg_sent,
                "voice_summary": voice_summary,
                "diagnosis_html": diagnosis_html,
            }

        if tool_name == "homelab_action":
            action = str(args.get("action") or "").strip().lower()
            target = str(args.get("target") or "").strip()
            reason = str(args.get("reason") or "Запрос пользователя").strip()
            if action not in ALLOWED_ACTIONS:
                return {"status": "error", "error": f"Действие '{action}' запрещено политикой безопасности."}
            if not target:
                return {"status": "error", "error": "Не указана цель (target)."}

            if action == "restart_addon":
                allowed = set(str(x) for x in (cfg.get("allowed_restart_addons") or ["self"]))
                if target not in allowed:
                    return {"status": "error", "error": f"Перезапуск аддона '{target}' не разрешён в настройках."}

            if action == "ha_button" and not target.startswith("button."):
                return {"status": "error", "error": "Для ha_button разрешён только домен button.*"}

            async def _exec() -> str:
                if action == "resume_job":
                    job = db.get_scheduled_job(target)
                    if not job:
                        return f"Задача '{target}' не найдена."
                    db.upsert_scheduled_job(
                        job_id=job["id"],
                        job_type=job["job_type"],
                        title=job["title"],
                        owner_user_id=job["owner_user_id"],
                        cron_or_run_at=job["cron_or_run_at"],
                        trigger=job["trigger"],
                        action=job["action"],
                        notify_channel=job["notify_channel"],
                        quiet_hours=job["quiet_hours"],
                        one_shot=job["one_shot"],
                        enabled=True,
                        status="active",
                        next_run_at=job.get("next_run_at"),
                    )
                    return f"Задача '{job['title']}' возобновлена."
                if action == "wol":
                    mac_addr = str((cfg.get("wol_targets") or {}).get(target) or target).strip()
                    _send_wol_packet(mac_addr)
                    return f"WoL-пакет отправлен на {mac_addr}."
                if action == "ha_button":
                    ha_api = ctx.get("ha_api")
                    if not ha_api:
                        return "HA API недоступен."
                    await ha_api.call_service("button", "press", {"entity_id": target})
                    return f"Кнопка {target} нажата."
                if action == "restart_addon":
                    token = os.environ.get("SUPERVISOR_TOKEN") or ""
                    if not token:
                        return "SUPERVISOR_TOKEN недоступен."
                    async with borrow_http_session() as sess:
                        async with sess.post(
                            f"http://supervisor/addons/{target}/restart",
                            headers={"Authorization": f"Bearer {token}"},
                            timeout=aiohttp.ClientTimeout(total=15),
                        ) as resp:
                            return f"Рестарт аддона {target}: HTTP {resp.status}."
                return "Выполнено."

            appr = await approval_manager.request_approval(
                title=f"🛠️ Homelab: {action}",
                details_text=f"Цель: {target}\nПричина: {reason}",
                on_approve=_exec,
                db=db,
            )
            if not appr.get("success"):
                return {"status": "error", "error": appr.get("error") or "Не удалось отправить подтверждение"}
            return {
                "status": "pending_approval",
                "message": f"Запрос на '{action}' ({target}) отправлен в Telegram для подтверждения.",
            }

        if tool_name == "homelab_watchdog_tick":
            threshold = max(1, int(cfg.get("watchdog_fail_threshold") or 2))
            raw_state = db.get_kv(WATCHDOG_KV_KEY, "")
            try:
                state = json.loads(raw_state) if raw_state else {}
            except Exception:
                state = {}
            if not isinstance(state, dict):
                state = {}

            checks: Dict[str, bool] = {}
            if cfg.get("watchdog_check_internet", True):
                inet = await self._diagnose_internet(db)
                checks["internet"] = bool(inet["checks"]["dns"]["ok"] and inet["checks"]["https_ext"]["ok"])
            if cfg.get("watchdog_check_mcp", True):
                st_mcp = await self._collect_status("mcp", db, ctx)
                mcp_items = st_mcp.get("mcp") or []
                if mcp_items:
                    checks["mcp"] = all(m.get("ok") for m in mcp_items)
            if cfg.get("watchdog_check_jobs", True):
                st_jobs = await self._collect_status("jobs", db, ctx)
                checks["jobs"] = len(st_jobs.get("failed_jobs") or []) == 0

            alerts: List[str] = []
            for key, is_ok in checks.items():
                entry = state.get(key) or {"status": "ok", "fails": 0}
                if is_ok:
                    if entry.get("status") == "fail":
                        alerts.append(f"✅ <b>Восстановилось:</b> {key}")
                    state[key] = {"status": "ok", "fails": 0}
                else:
                    fails = int(entry.get("fails") or 0) + 1
                    prev_st = entry.get("status", "ok")
                    new_st = prev_st
                    if fails >= threshold and prev_st != "fail":
                        new_st = "fail"
                        alerts.append(f"🚨 <b>Сбой Homelab:</b> {key} (ошибок подряд: {fails})")
                    state[key] = {"status": new_st, "fails": fails}

            db.set_kv(WATCHDOG_KV_KEY, json.dumps(state, ensure_ascii=False))
            if alerts:
                return {
                    "status": "ok",
                    "notify": True,
                    "alert_sent": True,
                    "message_html": "\n".join(alerts),
                    "state": state,
                }
            return {"status": "ok", "notify": False, "alert_sent": False, "state": state}

        return {"status": "error", "error": f"Unknown tool: {tool_name}"}
