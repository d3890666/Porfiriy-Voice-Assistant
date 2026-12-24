"""Client & restart-surviving job watcher for Antigravity CLI (`agy`) Bridge (`agy_agent`)."""
from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Any, Dict, List, Optional

import aiohttp

try:
    from .app_context import borrow_http_session
    from .watchers_base import PersistentWatcherBase
except ImportError:
    from app_context import borrow_http_session
    from watchers_base import PersistentWatcherBase

logger = logging.getLogger("agy_agent")

TERMINAL_STATUSES = {"done", "error", "cancelled"}


def _join_url(base_url: str, path: str) -> str:
    return f"{(base_url or '').strip().rstrip('/')}/{path.lstrip('/')}"


def _auth_headers(api_token: str = "") -> Dict[str, str]:
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    tok = (api_token or "").strip()
    if tok:
        headers["Authorization"] = tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"
    return headers


class AgyAgentClient:
    """Async HTTP client talking to `PorfiriyAgyBridge` on the Windows PC (LAN / WireGuard)."""

    @staticmethod
    def _cfg_from_provider(provider: Dict[str, Any]) -> Dict[str, Any]:
        cfg = (provider or {}).get("config") or {}
        return {
            "url": str(cfg.get("url") or "").strip(),
            "api_token": str(cfg.get("api_token") or "").strip(),
            "model": str(cfg.get("model") or "").strip(),
            "timeout_s": int(cfg.get("timeout_s") or 600),
            "workdir": str(cfg.get("workdir") or "").strip(),
        }

    async def _request(
        self,
        method: str,
        base_url: str,
        path: str,
        *,
        api_token: str = "",
        payload: Optional[Dict[str, Any]] = None,
        timeout_s: float = 15.0,
    ) -> Dict[str, Any]:
        url = _join_url(base_url, path)
        if not base_url.strip():
            return {"success": False, "error": "URL моста agy_agent не задан."}
        headers = _auth_headers(api_token)
        timeout = aiohttp.ClientTimeout(total=timeout_s)
        try:
            async with borrow_http_session() as sess:
                async with sess.request(method, url, json=payload, headers=headers, timeout=timeout) as resp:
                    raw = await resp.text()
                    try:
                        data = await resp.json(content_type=None) if raw.strip() else {}
                    except Exception:
                        data = {"raw": raw[:400]}
                    if resp.status >= 400:
                        err = data.get("error") if isinstance(data, dict) else raw[:300]
                        return {
                            "success": False,
                            "status_code": resp.status,
                            "error": f"HTTP {resp.status}: {err or raw[:200]}",
                        }
                    if isinstance(data, dict):
                        return {"success": True, **data}
                    return {"success": True, "data": data}
        except (aiohttp.ClientConnectorError, asyncio.TimeoutError, OSError) as exc:
            return {
                "success": False,
                "unreachable": True,
                "error": (
                    f"Мост agy_agent недоступен ({base_url}): {exc}. "
                    "Возможно, Windows-ПК спит или сервис не запущен (можно разбудить через Wake-on-LAN / homelab)."
                ),
            }
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    async def health(self, base_url: str, api_token: str = "", timeout_s: float = 8.0) -> Dict[str, Any]:
        return await self._request("GET", base_url, "/health", api_token=api_token, timeout_s=timeout_s)

    async def sync_mcp(
        self,
        base_url: str,
        mcps: List[Dict[str, Any]],
        api_token: str = "",
        timeout_s: float = 30.0,
    ) -> Dict[str, Any]:
        return await self._request(
            "POST",
            base_url,
            "/mcp/sync",
            api_token=api_token,
            payload={"mcps": mcps},
            timeout_s=timeout_s,
        )

    async def submit_job(
        self,
        base_url: str,
        *,
        prompt: str,
        mode: str = "research",
        model: str = "",
        timeout_s: int = 600,
        workdir: str = "",
        origin_site: str = "",
        job_id: Optional[str] = None,
        api_token: str = "",
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "prompt": prompt,
            "mode": mode,
            "timeout_s": int(timeout_s or 600),
            "origin_site": origin_site,
        }
        if model:
            body["model"] = model
        if workdir:
            body["workdir"] = workdir
        if job_id:
            body["job_id"] = job_id
        return await self._request("POST", base_url, "/jobs", api_token=api_token, payload=body, timeout_s=15.0)

    async def get_job(self, base_url: str, job_id: str, api_token: str = "", timeout_s: float = 10.0) -> Dict[str, Any]:
        return await self._request("GET", base_url, f"/jobs/{job_id}", api_token=api_token, timeout_s=timeout_s)

    async def list_jobs(self, base_url: str, api_token: str = "", timeout_s: float = 10.0) -> Dict[str, Any]:
        return await self._request("GET", base_url, "/jobs", api_token=api_token, timeout_s=timeout_s)

    async def cancel_job(self, base_url: str, job_id: str, api_token: str = "", timeout_s: float = 10.0) -> Dict[str, Any]:
        return await self._request(
            "POST",
            base_url,
            f"/jobs/{job_id}/cancel",
            api_token=api_token,
            payload={},
            timeout_s=timeout_s,
        )


def build_managed_mcps_for_agent(
    db: Any,
    agent_provider: Dict[str, Any],
    *,
    mcp_ids_override: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Collects unmasked `mcp_http` provider specs attached to an `agy_agent` provider."""
    cfg = (agent_provider or {}).get("config") or {}
    raw_ids = mcp_ids_override if mcp_ids_override is not None else (cfg.get("mcp_ids") or [])
    if isinstance(raw_ids, str):
        raw_ids = [x.strip() for x in raw_ids.split(",") if x.strip()]
    wanted = {str(x).strip() for x in raw_ids if str(x).strip()}
    if not wanted:
        return []

    out: List[Dict[str, Any]] = []
    for prov in db.list_providers(mask_secrets=False, enabled_only=False):
        if prov.get("kind") != "mcp_http":
            continue
        pid = str(prov.get("id") or "").strip()
        if pid not in wanted:
            continue
        p_cfg = prov.get("config") or {}
        url = str(p_cfg.get("url") or "").strip()
        if not url:
            continue
        headers = p_cfg.get("headers") if isinstance(p_cfg.get("headers"), dict) else {}
        out.append(
            {
                "id": pid,
                "name": str(prov.get("title") or pid),
                "url": url,
                "api_token": str(p_cfg.get("api_token") or "").strip(),
                "headers": headers,
                "enabled": bool(prov.get("enabled", True)),
            }
        )
    return out


def format_agy_report_html(job: Dict[str, Any], meta: Dict[str, Any]) -> str:
    """Formats a finished agy_agent job into safe Telegram HTML."""
    status = str(job.get("status") or "done").lower()
    icon = "✅" if status == "done" else ("🛑" if status == "cancelled" else "⚠️")
    title = html.escape(str(meta.get("provider_title") or "agy Агент"))
    job_id = html.escape(str(job.get("job_id") or meta.get("job_id") or ""))
    mode = html.escape(str(job.get("mode") or meta.get("mode") or "research"))
    dur = job.get("duration_s")
    dur_txt = f" • {int(dur)} с" if isinstance(dur, (int, float)) else ""
    prompt_preview = html.escape(str(meta.get("prompt") or "")[:260])

    header = f"{icon} <b>{title}</b> (<code>{job_id}</code>, {mode}{dur_txt})"
    if status == "done":
        body = html.escape(str(job.get("result_text") or "").strip() or "(пустой ответ)")
    elif status == "cancelled":
        body = "Задача была отменена."
    else:
        body = f"<b>Ошибка:</b> {html.escape(str(job.get('error') or 'неизвестная ошибка'))}"
        partial = str(job.get("result_text") or "").strip()
        if partial:
            body += "\n\n" + html.escape(partial[:1200])

    # Telegram limit is 4096 chars
    max_body = 3300
    if len(body) > max_body:
        body = body[:max_body] + "\n…(ответ сокращён)"

    parts = [header]
    if prompt_preview:
        parts.append(f"<i>Запрос:</i> {prompt_preview}")
    parts.append("")
    parts.append(body)
    return "\n".join(parts).strip()


def resolve_default_agy_provider(db: Any, preferred_id: str = "") -> Optional[Dict[str, Any]]:
    pref = (preferred_id or "").strip()
    if pref:
        p = db.get_provider(pref, mask_secrets=False)
        if p and p.get("kind") == "agy_agent" and p.get("enabled"):
            return p
    for p in db.list_providers(mask_secrets=False, enabled_only=True):
        if p.get("kind") == "agy_agent":
            return p
    return None


async def sync_agent_mcps_for_provider(
    db: Any,
    provider_id: str,
    client: Optional[AgyAgentClient] = None,
) -> Dict[str, Any]:
    prov = db.get_provider(provider_id, mask_secrets=False)
    if not prov or prov.get("kind") != "agy_agent":
        return {"success": False, "error": "Провайдер agy_agent не найден"}
    cfg = AgyAgentClient._cfg_from_provider(prov)
    mcps = build_managed_mcps_for_agent(db, prov)
    cli = client or agy_agent_client_singleton
    return await cli.sync_mcp(cfg["url"], mcps, api_token=cfg["api_token"])


async def sync_linked_agents_for_mcp(db: Any, mcp_provider_id: str) -> List[Dict[str, Any]]:
    """Best-effort sync for any enabled `agy_agent` providers referencing `mcp_provider_id`."""
    results: List[Dict[str, Any]] = []
    for prov in db.list_providers(mask_secrets=False, enabled_only=True):
        if prov.get("kind") != "agy_agent":
            continue
        raw_ids = (prov.get("config") or {}).get("mcp_ids") or []
        if isinstance(raw_ids, str):
            raw_ids = [x.strip() for x in raw_ids.split(",") if x.strip()]
        if mcp_provider_id in {str(x).strip() for x in raw_ids}:
            try:
                r = await sync_agent_mcps_for_provider(db, prov["id"])
                results.append({"agent_id": prov["id"], **r})
            except Exception as exc:
                results.append({"agent_id": prov["id"], "success": False, "error": str(exc)})
    return results


class AgyJobWatcher(PersistentWatcherBase):
    """Restart-surviving local watcher polling active `agy_agent` jobs and sending Telegram reports."""

    kv_key = "agy_active_jobs"

    def __init__(self, db: Any = None, client: Optional[AgyAgentClient] = None, poll_interval_s: float = 4.0):
        super().__init__(db=db)
        self.client = client or agy_agent_client_singleton
        self.poll_interval_s = float(poll_interval_s)
        self._task: Optional[asyncio.Task] = None
        self._ha_api: Any = None

    def _load_jobs(self) -> Dict[str, Dict[str, Any]]:
        st = self.load_persisted_state()
        jobs = st.get("jobs") if isinstance(st, dict) else None
        return dict(jobs) if isinstance(jobs, dict) else {}

    def _save_jobs(self, jobs: Dict[str, Dict[str, Any]]) -> None:
        if not jobs:
            self.clear_persisted_state()
            return
        max_exp = max((float(j.get("expires_at") or 0.0) for j in jobs.values()), default=0.0)
        self.save_persisted_state({"active": True, "expires_at": max_exp, "jobs": jobs})

    def register_job(
        self,
        job_id: str,
        *,
        provider_id: str,
        provider_title: str = "",
        prompt: str = "",
        mode: str = "research",
        tg_target: str = "denis",
        timeout_s: int = 600,
    ) -> None:
        jobs = self._load_jobs()
        now = time.time()
        jobs[str(job_id)] = {
            "job_id": str(job_id),
            "provider_id": str(provider_id),
            "provider_title": str(provider_title or provider_id),
            "prompt": str(prompt or "")[:500],
            "mode": str(mode or "research"),
            "tg_target": str(tg_target or "denis"),
            "created_at": now,
            "expires_at": now + max(180, int(timeout_s or 600) + 180),
        }
        self._save_jobs(jobs)
        self._ensure_loop()

    def unregister_job(self, job_id: str) -> None:
        jobs = self._load_jobs()
        if str(job_id) in jobs:
            jobs.pop(str(job_id), None)
            self._save_jobs(jobs)

    def list_active_jobs(self) -> Dict[str, Dict[str, Any]]:
        return self._load_jobs()

    def _ensure_loop(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._poll_loop())

    async def restore_if_active(self, ha_api: Any = None) -> int:
        if ha_api is not None:
            self._ha_api = ha_api
        jobs = self._load_jobs()
        if not jobs:
            return 0
        logger.info(f"[AGY_WATCHER] Restoring {len(jobs)} active job(s) after startup")
        self._ensure_loop()
        return len(jobs)

    async def _send_report(self, meta: Dict[str, Any], job: Dict[str, Any]) -> None:
        db = self._resolve_db()
        tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
        if not tg_prov or not tg_prov.get("enabled"):
            logger.info(f"[AGY_WATCHER] telegram_bot disabled; skipping report for {meta.get('job_id')}")
            return
        try:
            from .plugins.telegram_bot import TelegramBotPlugin
        except ImportError:
            from plugins.telegram_bot import TelegramBotPlugin
        text_html = format_agy_report_html(job, meta)
        target = str(meta.get("tg_target") or "denis").strip() or "denis"
        try:
            await TelegramBotPlugin.send_message(
                db=db,
                provider=tg_prov,
                ha_api=self._ha_api,
                target=target,
                text=text_html,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.warning(f"[AGY_WATCHER] Failed to send Telegram report for {meta.get('job_id')}: {exc}")

    async def poll_once(self) -> int:
        """Polls every persisted active job once. Returns count of still-active jobs."""
        db = self._resolve_db()
        jobs = self._load_jobs()
        if not jobs:
            return 0
        now = time.time()
        changed = False
        for jid, meta in list(jobs.items()):
            exp = float(meta.get("expires_at") or 0.0)
            if exp > 0 and now >= exp:
                await self._send_report(meta, {"job_id": jid, "status": "error", "error": "Истекло время ожидания задачи."})
                jobs.pop(jid, None)
                changed = True
                continue
            prov = db.get_provider(str(meta.get("provider_id") or ""), mask_secrets=False)
            if not prov:
                jobs.pop(jid, None)
                changed = True
                continue
            cfg = AgyAgentClient._cfg_from_provider(prov)
            res = await self.client.get_job(cfg["url"], jid, api_token=cfg["api_token"], timeout_s=8.0)
            if not res.get("success"):
                # Keep job alive on temporary network hiccup / bridge restart until deadline
                if res.get("status_code") == 404:
                    await self._send_report(meta, {"job_id": jid, "status": "error", "error": "Задача не найдена на мосту agy (возможно, мост перезапустился)."})
                    jobs.pop(jid, None)
                    changed = True
                continue
            job = res.get("job") if isinstance(res.get("job"), dict) else res
            st = str(job.get("status") or "").lower()
            if st in TERMINAL_STATUSES:
                await self._send_report(meta, job)
                jobs.pop(jid, None)
                changed = True
        if changed:
            self._save_jobs(jobs)
        return len(jobs)

    async def _poll_loop(self) -> None:
        try:
            while True:
                remaining = await self.poll_once()
                if remaining <= 0:
                    return
                await asyncio.sleep(self.poll_interval_s)
        except asyncio.CancelledError:
            # Invariant: NEVER clear persisted state on container shutdown/restart
            logger.info("[AGY_WATCHER] Loop cancelled; preserving active jobs in SQLite")
            raise


agy_agent_client_singleton = AgyAgentClient()
agy_job_watcher_singleton = AgyJobWatcher(client=agy_agent_client_singleton)
