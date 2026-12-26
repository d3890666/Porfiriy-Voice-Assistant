"""Client & restart-surviving job watcher for Antigravity CLI (`agy`) Bridge (`agy_agent`)."""
from __future__ import annotations

import asyncio
import html
import logging
import re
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
AGY_THREADS_KV_KEY = "agy_threads"
AGY_THREADS_MAX = 100
AGY_THREADS_TTL_S = 7 * 24 * 3600


class AgyAvailabilityCache:
    """Lightweight in-memory availability & quota cache per `agy_agent` provider."""

    def __init__(self, ttl_s: float = 60.0) -> None:
        self._ttl_s = float(ttl_s)
        self._state: Dict[str, Dict[str, Any]] = {}

    def is_available(self, provider_id: str) -> bool:
        entry = self._state.get(str(provider_id or ""))
        if not entry:
            return True
        if entry.get("available", True):
            return True
        # Auto-recover after retry_after / reset deadline
        return time.time() >= float(entry.get("retry_after_ts") or 0.0)

    def mark_unavailable(self, provider_id: str, reason: str = "", retry_after_s: float = 300.0) -> None:
        self._state[str(provider_id or "")] = {
            "available": False,
            "reason": str(reason or ""),
            "updated_at": time.time(),
            "retry_after_ts": time.time() + max(30.0, float(retry_after_s)),
        }

    def mark_available(self, provider_id: str, usage: Optional[Dict[str, Any]] = None) -> None:
        if isinstance(usage, dict) and usage.get("ok") and not usage.get("any_quota_ok", True):
            self.mark_unavailable(provider_id, "Квота agy исчерпана", retry_after_s=600.0)
            return
        self._state[str(provider_id or "")] = {
            "available": True,
            "reason": "",
            "usage": usage or {},
            "updated_at": time.time(),
            "retry_after_ts": 0.0,
        }

    def get_state(self, provider_id: str) -> Dict[str, Any]:
        return dict(self._state.get(str(provider_id or "")) or {"available": True})


agy_availability_cache = AgyAvailabilityCache()


def save_agy_thread(
    db: Any,
    tg_msg_id: Any,
    conversation_id: str,
    provider_id: str,
    topic: str = "",
    workdir: str = "",
) -> None:
    """Stores Telegram message_id -> agy conversation_id mapping (shared Moscow <-> Dacha)."""
    if not tg_msg_id or not conversation_id:
        return
    try:
        raw = db.get_kv(AGY_THREADS_KV_KEY)
        threads = dict(raw) if isinstance(raw, dict) else {}
    except Exception:
        threads = {}
    now = time.time()
    # Prune expired
    threads = {
        k: v for k, v in threads.items()
        if isinstance(v, dict) and (now - float(v.get("updated_at") or 0.0)) < AGY_THREADS_TTL_S
    }
    threads[str(tg_msg_id)] = {
        "conversation_id": str(conversation_id),
        "provider_id": str(provider_id),
        "topic": str(topic or "")[:120],
        "workdir": str(workdir or ""),
        "updated_at": now,
    }
    if len(threads) > AGY_THREADS_MAX:
        ordered = sorted(threads.items(), key=lambda kv: float((kv[1] or {}).get("updated_at") or 0.0))
        threads = dict(ordered[-AGY_THREADS_MAX:])
    try:
        db.set_kv(AGY_THREADS_KV_KEY, threads, sync_scope="shared")
    except Exception as exc:
        logger.warning(f"[AGY_THREADS] Failed to save thread mapping: {exc}")


def lookup_agy_thread(db: Any, tg_msg_id: Any) -> Optional[Dict[str, Any]]:
    if not tg_msg_id:
        return None
    try:
        raw = db.get_kv(AGY_THREADS_KV_KEY)
        if not isinstance(raw, dict):
            return None
        entry = raw.get(str(tg_msg_id))
        if not isinstance(entry, dict) or not entry.get("conversation_id"):
            return None
        if (time.time() - float(entry.get("updated_at") or 0.0)) >= AGY_THREADS_TTL_S:
            return None
        return dict(entry)
    except Exception:
        return None


def _join_url(base_url: str, path: str) -> str:
    return f"{(base_url or '').strip().rstrip('/')}/{path.lstrip('/')}"


def _auth_headers(api_token: str = "") -> Dict[str, str]:
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    tok = (api_token or "").strip()
    if tok:
        headers["Authorization"] = tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"
    return headers


def resolve_model_for_complexity(
    cfg: Dict[str, Any],
    complexity: str = "",
    model_override: str = "",
) -> tuple[str, str]:
    """Returns (model_id, tier_label) for an `agy_agent` task."""
    ovr = (model_override or "").strip()
    if ovr:
        return ovr, "override"
    comp = (complexity or "").strip().lower()
    if comp == "fast":
        return str(cfg.get("model_fast") or "gemini-4-hydrogen-medium").strip(), "fast"
    if comp == "balanced":
        return str(cfg.get("model_balanced") or "gemini-4-neon-medium").strip(), "balanced"
    if comp == "deep":
        return str(cfg.get("model_deep") or cfg.get("model") or "gemini-pro-orchestrator-neon").strip(), "deep"
    return str(cfg.get("model_deep") or cfg.get("model") or "gemini-pro-orchestrator-neon").strip(), "deep"


def extract_agent_suggested_actions(raw_text: str) -> tuple[str, List[Dict[str, str]]]:
    """Extracts optional trailing `<!-- ACTIONS: [...] -->` marker from agent output."""
    txt = str(raw_text or "")
    actions: List[Dict[str, str]] = []
    m = re.search(r"<!--\s*ACTIONS:\s*(\[.*?\])\s*-->", txt, flags=re.DOTALL | re.IGNORECASE)
    if m:
        import json as _json
        try:
            parsed = _json.loads(m.group(1))
            if isinstance(parsed, list):
                for item in parsed[:2]:
                    if isinstance(item, dict) and item.get("label") and item.get("prompt"):
                        actions.append({
                            "label": str(item["label"]).strip()[:36],
                            "prompt": str(item["prompt"]).strip()[:600],
                        })
        except Exception:
            pass
        txt = (txt[:m.start()] + txt[m.end():]).strip()
    return txt, actions


class AgyAgentClient:
    """Async HTTP client talking to `PorfiriyAgyBridge` on the Windows PC (LAN / WireGuard)."""

    @staticmethod
    def _cfg_from_provider(provider: Dict[str, Any]) -> Dict[str, Any]:
        cfg = (provider or {}).get("config") or {}
        base_deep = str(cfg.get("model_deep") or cfg.get("model") or "gemini-pro-orchestrator-neon").strip()
        return {
            "url": str(cfg.get("url") or "").strip(),
            "api_token": str(cfg.get("api_token") or "").strip(),
            "model": base_deep,
            "model_fast": str(cfg.get("model_fast") or "gemini-4-hydrogen-medium").strip(),
            "model_balanced": str(cfg.get("model_balanced") or "gemini-4-neon-medium").strip(),
            "model_deep": base_deep,
            "fallback_model": str(cfg.get("fallback_model") or "claude-sonnet-5-5-medium").strip(),
            "min_quota_pct": int(cfg.get("min_quota_pct") if cfg.get("min_quota_pct") is not None else 5),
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
                            "quota_exhausted": bool(isinstance(data, dict) and data.get("quota_exhausted")),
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

    async def usage(self, base_url: str, api_token: str = "", force: bool = False, timeout_s: float = 20.0) -> Dict[str, Any]:
        path = "/usage?force=1" if force else "/usage"
        return await self._request("GET", base_url, path, api_token=api_token, timeout_s=timeout_s)

    async def models(self, base_url: str, api_token: str = "", force: bool = False, timeout_s: float = 20.0) -> Dict[str, Any]:
        path = "/models?force=1" if force else "/models"
        return await self._request("GET", base_url, path, api_token=api_token, timeout_s=timeout_s)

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
        fallback_model: str = "",
        min_quota_pct: int = 5,
        conversation_id: str = "",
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
            "min_quota_pct": int(min_quota_pct),
            "origin_site": origin_site,
        }
        if model:
            body["model"] = model
        if fallback_model:
            body["fallback_model"] = fallback_model
        if conversation_id:
            body["conversation_id"] = conversation_id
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
                "prompt_hint": str(p_cfg.get("prompt_hint") or "").strip(),
                "enabled": bool(prov.get("enabled", True)),
            }
        )
    return out


def markdown_to_telegram_html(md_text: str) -> str:
    """Converts Markdown (headings, bold, italic, code, links, tables, quotes) to safe Telegram HTML."""
    raw = (md_text or "").replace("\r\n", "\n").strip()
    if not raw:
        return ""

    # Normalize HTML <br> tags commonly emitted inside Markdown tables
    raw = re.sub(r"<br\s*/?>", "; ", raw, flags=re.IGNORECASE)

    # Extract fenced code blocks first
    placeholders: List[str] = []

    def _stash(html_snippet: str) -> str:
        idx = len(placeholders)
        placeholders.append(html_snippet)
        return f"\x00PH{idx}\x00"

    raw = re.sub(
        r"```[a-zA-Z0-9_-]*\n(.*?)```",
        lambda m: _stash(f"<pre>{html.escape(m.group(1).strip())}</pre>"),
        raw,
        flags=re.DOTALL,
    )

    def _convert_table_block(lines: List[str]) -> str:
        rows: List[List[str]] = []
        for ln in lines:
            stripped = ln.strip().strip("|")
            cells = [c.strip() for c in stripped.split("|")]
            if all(re.match(r"^:?-{2,}:?$", c.replace(" ", "")) for c in cells if c):
                continue
            rows.append(cells)
        if not rows:
            return ""
        headers = rows[0] if len(rows) > 1 else []
        data_rows = rows[1:] if len(rows) > 1 else rows
        out_lines: List[str] = []
        for r in data_rows:
            if not any(c for c in r):
                continue
            if headers and len(headers) == len(r):
                first = r[0]
                rest = [f"{headers[i]}: {r[i]}" for i in range(1, len(r)) if r[i]]
                out_lines.append(f"• {first}" + ("\n  " + "\n  ".join(rest) if rest else ""))
            else:
                out_lines.append("• " + " — ".join(c for c in r if c))
        return "\n\n".join(out_lines)

    # Transform Markdown table blocks into mobile-friendly bullet cards
    src_lines = raw.split("\n")
    rebuilt: List[str] = []
    i = 0
    while i < len(src_lines):
        ln = src_lines[i]
        if ln.strip().startswith("|") and ln.strip().endswith("|") and i + 1 < len(src_lines) and re.match(r"^\s*\|[\s:\-\|]+\|\s*$", src_lines[i + 1]):
            tbl: List[str] = []
            while i < len(src_lines) and src_lines[i].strip().startswith("|"):
                tbl.append(src_lines[i])
                i += 1
            rebuilt.append(_convert_table_block(tbl))
            continue
        rebuilt.append(ln)
        i += 1
    raw = "\n".join(rebuilt)

    # Extract inline code and Markdown links before HTML escaping
    raw = re.sub(
        r"`([^`\n]+)`",
        lambda m: _stash(f"<code>{html.escape(m.group(1))}</code>"),
        raw,
    )
    raw = re.sub(
        r"\[([^\]]+)\]\((https?://[^\s\)]+)\)",
        lambda m: _stash(f'<a href="{html.escape(m.group(2), quote=True)}">{html.escape(m.group(1))}</a>'),
        raw,
    )

    # Escape remaining text
    txt = html.escape(raw)

    # Horizontal rules
    txt = re.sub(r"^\s*---+\s*$", "────────", txt, flags=re.MULTILINE)
    # Headings
    txt = re.sub(r"^\s*#{1,6}\s+(.+?)\s*$", r"\n<b>\1</b>", txt, flags=re.MULTILINE)
    # Blockquotes (note '>' was escaped to '&gt;')
    txt = re.sub(r"^\s*&gt;\s?(.+)$", r"<i>\1</i>", txt, flags=re.MULTILINE)
    # Bold & Italic
    txt = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", txt)
    txt = re.sub(r"(?<!\*)\*([^\*\n]+?)\*(?!\*)", r"<i>\1</i>", txt)

    # Restore placeholders
    for idx, snippet in enumerate(placeholders):
        txt = txt.replace(f"\x00PH{idx}\x00", snippet)

    # Collapse excessive blank lines
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    return txt


def split_telegram_html_chunks(text: str, max_len: int = 3800) -> List[str]:
    """Splits Telegram HTML text cleanly on line boundaries without cutting mid-tag."""
    txt = (text or "").strip()
    if not txt:
        return []
    if len(txt) <= max_len:
        return [txt]
    chunks: List[str] = []
    cur: List[str] = []
    cur_len = 0
    for line in txt.split("\n"):
        line_len = len(line) + (1 if cur else 0)
        if cur and cur_len + line_len > max_len:
            chunks.append("\n".join(cur).strip())
            cur = [line]
            cur_len = len(line)
        else:
            cur.append(line)
            cur_len += line_len
    if cur:
        chunks.append("\n".join(cur).strip())
    return [c for c in chunks if c]


def format_agy_report_html(job: Dict[str, Any], meta: Dict[str, Any]) -> str:
    """Formats a finished agy_agent job into safe Telegram HTML (no truncation; split on send)."""
    status = str(job.get("status") or "done").lower()
    icon = "✅" if status == "done" else ("🛑" if status == "cancelled" else "⚠️")
    title = html.escape(str(meta.get("provider_title") or "agy Агент"))
    job_id = html.escape(str(job.get("job_id") or meta.get("job_id") or ""))
    mode = html.escape(str(job.get("mode") or meta.get("mode") or "research"))
    dur = job.get("duration_s")
    dur_txt = f" • {int(dur)} с" if isinstance(dur, (int, float)) else ""
    model_used = str(job.get("model_used") or "").strip()
    fb_badge = f" • 🔀 {html.escape(model_used)}" if job.get("used_fallback_model") and model_used else ""
    prompt_preview = html.escape(str(meta.get("prompt") or "")[:260])

    header = f"{icon} <b>{title}</b> (<code>{job_id}</code>, {mode}{dur_txt}{fb_badge})"
    if status == "done":
        clean_md, _ = extract_agent_suggested_actions(str(job.get("result_text") or "").strip())
        body = markdown_to_telegram_html(clean_md) or "(пустой ответ)"
    elif status == "cancelled":
        body = "Задача была отменена."
    else:
        body = f"<b>Ошибка:</b> {html.escape(str(job.get('error') or 'неизвестная ошибка'))}"
        partial = str(job.get("result_text") or "").strip()
        if partial:
            body += "\n\n" + markdown_to_telegram_html(partial)

    parts = [header]
    if prompt_preview:
        parts.append(f"<i>Запрос:</i> {prompt_preview}")
    parts.append("")
    parts.append(body)
    conv_id = str(job.get("conversation_id") or meta.get("conversation_id") or "").strip()
    if conv_id:
        parts.append("")
        parts.append("💬 <i>Ответьте (Reply) на это сообщение, чтобы продолжить в этой ветке агента.</i>")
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
        conversation_id: str = "",
        reply_to_msg_id: Optional[int] = None,
        status_msg_id: Optional[int] = None,
        model_used: str = "",
        job_kind: str = "",
        workdir: str = "",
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
            "conversation_id": str(conversation_id or ""),
            "reply_to_msg_id": reply_to_msg_id,
            "status_msg_id": status_msg_id,
            "model_used": str(model_used or ""),
            "job_kind": str(job_kind or ""),
            "workdir": str(workdir or ""),
            "last_progress_text": "",
            "last_progress_ts": now,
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
        if job.get("quota_exhausted"):
            agy_availability_cache.mark_unavailable(
                str(meta.get("provider_id") or ""),
                "Квота agy исчерпана — временный фолбэк на классического Порфирия",
                retry_after_s=600.0,
            )
        text_html = format_agy_report_html(job, meta)
        chunks = split_telegram_html_chunks(text_html, max_len=3800)
        target = str(meta.get("tg_target") or "denis").strip() or "denis"
        conv_id = str(job.get("conversation_id") or meta.get("conversation_id") or "").strip()
        prov_id = str(meta.get("provider_id") or "")
        status = str(job.get("status") or "done").lower()
        reply_markup = None
        if status == "done":
            try:
                try:
                    from .tg_actions import action_manager
                except ImportError:
                    from tg_actions import action_manager
                clean_md, extra_actions = extract_agent_suggested_actions(str(job.get("result_text") or ""))
                rows = []
                if str(meta.get("job_kind") or "") == "log_audit" and conv_id:
                    fix_prompt = (
                        "Ограничение READ-ONLY снято — пользователь нажал кнопку «Исправить и обновить HA».\n"
                        "1. Сначала проверь `git status --porcelain`: если рабочее дерево НЕ чистое (есть чужие незакоммиченные правки), "
                        "ОСТАНОВИСЬ и сообщи об этом в Telegram, ничего не изменяя.\n"
                        "2. Если дерево чистое — выполни `git pull --ff-only`.\n"
                        "3. Примени предложенное выше исправление строго по правилам AGENTS.md, прогони проверки (`py_compile` / тесты).\n"
                        "4. Подними версию в `config.yaml`, добавь запись в `CHANGELOG.md`, закоммить и запушь в `origin main`.\n"
                        "5. Обнови аддон на `ha-moscow` и `ha-dacha`, проверь статус `started` и кратко отчитайся."
                    )
                    rows.append([
                        {
                            "text": "🔧 Исправить и обновить HA",
                            "action_type": "agy_followup",
                            "payload": {
                                "conversation_id": conv_id,
                                "provider_id": prov_id,
                                "workdir": str(meta.get("workdir") or ""),
                                "mode": "code",
                                "prompt": fix_prompt,
                            },
                        }
                    ])
                rows.append([
                    {
                        "text": "🔔 В отслеживание",
                        "action_type": "agy_watch_prepare",
                        "payload": {
                            "conversation_id": conv_id,
                            "provider_id": prov_id,
                            "prompt": str(meta.get("prompt") or "")[:500],
                            "summary": clean_md[:1500],
                            "one_shot": False,
                        },
                    },
                    {
                        "text": "📌 В память",
                        "action_type": "save_memory",
                        "payload": {
                            "title": str(meta.get("prompt") or "Отчёт агента")[:100],
                            "content": clean_md[:1200],
                        },
                    },
                ])
                if extra_actions and conv_id:
                    rows.append([
                        {
                            "text": act["label"],
                            "action_type": "agy_followup",
                            "payload": {
                                "conversation_id": conv_id,
                                "provider_id": prov_id,
                                "prompt": act["prompt"],
                            },
                        }
                        for act in extra_actions[:2]
                    ])
                reply_markup = action_manager.build_keyboard(
                    rows,
                    owner_user_id="denis" if target in ("denis", "") else "family",
                    chat_id=target,
                    db=db,
                )
            except Exception as kb_ex:
                logger.warning(f"[AGY_WATCHER] Failed to build action keyboard: {kb_ex}")
        try:
            for idx, chunk in enumerate(chunks):
                is_last = idx == len(chunks) - 1
                res = await TelegramBotPlugin.send_message(
                    db=db,
                    provider=tg_prov,
                    ha_api=self._ha_api,
                    target=target,
                    text=chunk,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=reply_markup if is_last else None,
                    reply_to_msg_id=meta.get("reply_to_msg_id") if idx == 0 else None,
                )
                msg_id = res.get("message_id") if isinstance(res, dict) else None
                if msg_id and conv_id:
                    save_agy_thread(
                        db, msg_id, conv_id, prov_id,
                        str(meta.get("prompt") or ""),
                        workdir=str(meta.get("workdir") or ""),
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
            status_msg_id = meta.get("status_msg_id")
            if st in TERMINAL_STATUSES:
                if status_msg_id:
                    try:
                        tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
                        if tg_prov and tg_prov.get("enabled"):
                            try:
                                from .plugins.telegram_bot import TelegramBotPlugin
                            except ImportError:
                                from plugins.telegram_bot import TelegramBotPlugin
                            dur_s = int(job.get("duration_s") or max(0, now - float(meta.get("created_at") or now)))
                            icon = "✅" if st == "done" else ("🛑" if st == "cancelled" else "⚠️")
                            lbl = "завершил задачу" if st == "done" else ("отменён" if st == "cancelled" else "ошибка")
                            await TelegramBotPlugin.edit_message(
                                db=db,
                                provider=tg_prov,
                                target=str(meta.get("tg_target") or "denis"),
                                message_id=int(status_msg_id),
                                text=f"{icon} Агент agy {lbl} (<code>{jid}</code> • {dur_s} с)",
                                parse_mode="HTML",
                            )
                    except Exception:
                        pass
                await self._send_report(meta, job)
                jobs.pop(jid, None)
                changed = True
            elif status_msg_id and st in ("queued", "running"):
                prog = str(job.get("progress_text") or "").strip()
                steps = int(job.get("steps_count") or 0)
                last_ts = float(meta.get("last_progress_ts") or 0.0)
                last_prog = str(meta.get("last_progress_text") or "")
                sig = f"{prog}|{steps}"
                if (now - last_ts) >= 8.0 and (sig != last_prog or (now - last_ts) >= 16.0):
                    try:
                        tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
                        if tg_prov and tg_prov.get("enabled"):
                            try:
                                from .plugins.telegram_bot import TelegramBotPlugin
                            except ImportError:
                                from plugins.telegram_bot import TelegramBotPlugin
                            elapsed = max(0, int(now - float(meta.get("created_at") or now)))
                            m_lbl = str(job.get("model_used") or meta.get("model_used") or "agy")
                            step_part = f" • шаг {steps}" if steps > 0 else ""
                            await TelegramBotPlugin.edit_message(
                                db=db,
                                provider=tg_prov,
                                target=str(meta.get("tg_target") or "denis"),
                                message_id=int(status_msg_id),
                                text=(
                                    f"🚀 <b>Агент agy работает</b> (<code>{jid}</code> • {m_lbl})\n"
                                    f"⏳ {html.escape(prog or 'Анализирую…')} ({elapsed} с{step_part})"
                                ),
                                parse_mode="HTML",
                            )
                            meta["last_progress_ts"] = now
                            meta["last_progress_text"] = sig
                            changed = True
                    except Exception:
                        pass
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
