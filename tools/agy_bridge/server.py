"""PorfiriyAgyBridge — lightweight HTTP bridge on Windows PC for Antigravity CLI (`agy`).

Runtime state & secrets are stored strictly outside git in:
  %LOCALAPPDATA%\\PorfiriyAgyBridge\\
    config.json        (port, host, bearer token, agy_path, auto_update_hour)
    managed_mcps.json  (list of MCP names managed by Porfiriy — manual MCPs are untouched)
    jobs.json          (last 50 jobs)
    workspace\\         (default sandboxed workspace directory for agy)
"""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("agy_bridge")

STATE_DIR = Path(
    os.environ.get("AGY_BRIDGE_STATE_DIR")
    or (Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PorfiriyAgyBridge")
)
WORKSPACE_DIR = STATE_DIR / "workspace"
CONFIG_PATH = STATE_DIR / "config.json"
MANAGED_MCPS_PATH = STATE_DIR / "managed_mcps.json"
JOBS_PATH = STATE_DIR / "jobs.json"
MAX_STORED_JOBS = 50
MAX_CONCURRENT_JOBS = 2

_QUOTA_ERR_RE = re.compile(
    r"(quota|rate[_\s-]?limit|resource[_\s-]?exhausted|\b429\b|limit\s+exceeded|too\s+many\s+requests)",
    re.IGNORECASE,
)


def _find_agy_path(configured: str = "") -> str:
    if configured and Path(configured).exists():
        return str(configured)
    found = shutil.which("agy")
    if found:
        return found
    default_win = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"
    if default_win.exists():
        return str(default_win)
    return configured or "agy"


def _slugify_mcp_name(raw_id: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", (raw_id or "").strip().lower()).strip("_-")
    if not clean:
        clean = uuid.uuid4().hex[:8]
    if not clean.startswith("porfiriy_"):
        clean = f"porfiriy_{clean}"
    return clean[:64]


def _model_pool(model_name: str) -> str:
    low = (model_name or "").strip().lower()
    if any(tok in low for tok in ("claude", "gpt", "opus", "sonnet", "3p")):
        return "claude"
    return "gemini"


def load_or_init_config() -> Dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    cfg: Dict[str, Any] = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        except Exception:
            cfg = {}
    changed = False
    if not cfg.get("token"):
        cfg["token"] = secrets.token_hex(32)
        changed = True
    if "host" not in cfg:
        cfg["host"] = "0.0.0.0"
        changed = True
    if "port" not in cfg:
        cfg["port"] = 8790
        changed = True
    if "auto_update_hour" not in cfg:
        cfg["auto_update_hour"] = 4
        changed = True
    if not cfg.get("agy_path"):
        cfg["agy_path"] = _find_agy_path()
        changed = True
    if changed:
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.environ.get("AGY_BRIDGE_TOKEN"):
        cfg["token"] = os.environ["AGY_BRIDGE_TOKEN"].strip()
    if os.environ.get("AGY_BRIDGE_HOST"):
        cfg["host"] = os.environ["AGY_BRIDGE_HOST"].strip()
    if os.environ.get("AGY_BRIDGE_PORT"):
        cfg["port"] = int(os.environ["AGY_BRIDGE_PORT"])
    if os.environ.get("AGY_PATH"):
        cfg["agy_path"] = os.environ["AGY_PATH"].strip()
    return cfg


def load_managed_mcps() -> List[str]:
    if not MANAGED_MCPS_PATH.exists():
        return []
    try:
        data = json.loads(MANAGED_MCPS_PATH.read_text(encoding="utf-8"))
        return [str(x) for x in data] if isinstance(data, list) else []
    except Exception:
        return []


def save_managed_mcps(names: List[str]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    MANAGED_MCPS_PATH.write_text(json.dumps(sorted(set(names)), ensure_ascii=False, indent=2), encoding="utf-8")


def parse_usage_json(raw_stdout: str, min_quota_pct: int = 5) -> Dict[str, Any]:
    """Parses `agy usage --json` into a compact quota summary."""
    summary: Dict[str, Any] = {
        "ok": False,
        "gemini_5h_pct": None,
        "gemini_weekly_pct": None,
        "gemini_reset_at": None,
        "gemini_ok": True,
        "claude_5h_pct": None,
        "claude_weekly_pct": None,
        "claude_reset_at": None,
        "claude_ok": True,
        "any_quota_ok": True,
        "fetched_at": time.time(),
    }
    try:
        data = json.loads((raw_stdout or "").strip())
    except Exception:
        return summary
    groups = (((data.get("command") or {}).get("data") or {}).get("groups")) or []
    if not isinstance(groups, list) or not groups:
        return summary
    summary["ok"] = True
    gem_resets: List[str] = []
    cl_resets: List[str] = []
    for g in groups:
        g_name = str(g.get("name") or "").lower()
        for b in g.get("buckets") or []:
            bid = str(b.get("id") or "").lower()
            win = str(b.get("window") or "").lower()
            frac = b.get("remaining_fraction")
            pct = round(float(frac) * 100.0, 1) if isinstance(frac, (int, float)) else None
            reset = str(b.get("reset_time") or "").strip()
            if bid == "gemini-5h" or ("gemini" in g_name and win == "5h"):
                summary["gemini_5h_pct"] = pct
                if reset:
                    gem_resets.append(reset)
            elif bid == "gemini-weekly" or ("gemini" in g_name and win == "weekly"):
                summary["gemini_weekly_pct"] = pct
                if reset:
                    gem_resets.append(reset)
            elif bid == "3p-5h" or (("claude" in g_name or "gpt" in g_name) and win == "5h"):
                summary["claude_5h_pct"] = pct
                if reset:
                    cl_resets.append(reset)
            elif bid == "3p-weekly" or (("claude" in g_name or "gpt" in g_name) and win == "weekly"):
                summary["claude_weekly_pct"] = pct
                if reset:
                    cl_resets.append(reset)

    if gem_resets:
        summary["gemini_reset_at"] = sorted(gem_resets)[0]
    if cl_resets:
        summary["claude_reset_at"] = sorted(cl_resets)[0]

    def _pool_ok(p5: Optional[float], pw: Optional[float]) -> bool:
        vals = [v for v in (p5, pw) if v is not None]
        if not vals:
            return True
        return min(vals) > float(min_quota_pct)

    summary["gemini_ok"] = _pool_ok(summary["gemini_5h_pct"], summary["gemini_weekly_pct"])
    summary["claude_ok"] = _pool_ok(summary["claude_5h_pct"], summary["claude_weekly_pct"])
    summary["any_quota_ok"] = bool(summary["gemini_ok"] or summary["claude_ok"])
    return summary


def parse_agy_json_output(stdout_text: str, stderr_text: str, returncode: int) -> Tuple[str, str, List[Any], bool, str]:
    """Returns (response_text, conversation_id, denied_actions, quota_hit, error_msg)."""
    txt = (stdout_text or "").strip()
    err_s = (stderr_text or "").strip()
    conv_id = ""
    denied: List[Any] = []
    resp_text = ""
    err_msg = ""
    quota_hit = False

    if txt:
        try:
            data = json.loads(txt)
            if isinstance(data, dict):
                conv_id = str(data.get("conversation_id") or "").strip()
                raw_denied = data.get("denied_actions")
                if isinstance(raw_denied, list):
                    denied = raw_denied
                for key in ("response", "result", "text", "output"):
                    if isinstance(data.get(key), str):
                        resp_text = data[key].strip()
                        if resp_text:
                            break
                if data.get("error"):
                    err_msg = str(data.get("error"))
                if str(data.get("status") or "").upper() == "ERROR" and not err_msg:
                    err_msg = "agy вернул status=ERROR"
            else:
                resp_text = txt
        except Exception:
            resp_text = txt

    combined_err = f"{err_msg} {err_s}".strip()
    if _QUOTA_ERR_RE.search(combined_err) or (not resp_text and _QUOTA_ERR_RE.search(txt)):
        quota_hit = True

    if returncode != 0 and not err_msg:
        err_msg = (err_s or resp_text or f"Exit code {returncode}")[:1500]
    if not resp_text and denied and not err_msg:
        names = ", ".join(str(d.get("display_name") or d.get("action") or d) for d in denied if isinstance(d, dict))
        err_msg = f"agy заблокировал выполнение действий: {names or denied}"
    if not resp_text and not err_msg and returncode == 0:
        err_msg = "agy вернул пустой ответ."

    return resp_text, conv_id, denied, quota_hit, err_msg


def _map_step_progress(ev: Dict[str, Any]) -> str:
    """Maps an agy `stream-json` step_update event to a concise Russian status string."""
    st_type = str(ev.get("step_type") or "").strip().lower()
    raw_blob = json.dumps(ev, ensure_ascii=False).lower()
    if st_type == "agent_response":
        return "✍️ Формирую ответ…"
    if "get_tour_details" in raw_blob:
        return "🔎 Проверяю детали тура и рейсы…"
    if "search_tours" in raw_blob:
        return "🔍 Ищу туры…"
    if "search_flights" in raw_blob or "flight_price" in raw_blob:
        return "✈️ Проверяю прямые рейсы…"
    if "search_hotels" in raw_blob:
        return "🏨 Проверяю цены отеля…"
    if "compare_prices" in raw_blob or "compare_basket" in raw_blob or "ozon_search" in raw_blob or "wb_search" in raw_blob or "yandex_search" in raw_blob:
        return "🛒 Сравниваю цены на маркетплейсах…"
    if "search_web" in raw_blob or "read_url" in raw_blob:
        return "🌐 Ищу в интернете…"
    if "run_command" in raw_blob:
        return "💻 Выполняю команду…"
    if "view_file" in raw_blob or "read_file" in raw_blob or "grep_search" in raw_blob:
        return "📄 Читаю файлы…"
    if "write_to_file" in raw_blob or "replace_file_content" in raw_blob or "edit_file" in raw_blob:
        return "✏️ Редактирую файлы…"
    return "🧠 Анализирую данные…"


class AgyBridgeServer:
    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.token = str(config.get("token") or "").strip()
        self.agy_path = _find_agy_path(str(config.get("agy_path") or ""))
        self.agy_version = ""
        self.auto_update_hour = int(config.get("auto_update_hour", 4))
        self.last_update_at: Optional[str] = None
        self.last_update_ok: Optional[bool] = None
        self.last_update_output: str = ""
        self._update_task: Optional[asyncio.Task] = None
        self._usage_cache: Optional[Dict[str, Any]] = None
        self._usage_fetched_at: float = 0.0
        self._models_cache: List[Dict[str, str]] = []
        self._models_fetched_at: float = 0.0
        self._sem = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
        self._jobs: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._procs: Dict[str, asyncio.subprocess.Process] = {}
        self._tasks: Dict[str, asyncio.Task] = {}
        WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
        self._load_jobs()

    def _load_jobs(self) -> None:
        if not JOBS_PATH.exists():
            return
        try:
            items = json.loads(JOBS_PATH.read_text(encoding="utf-8"))
            if isinstance(items, list):
                for j in items[-MAX_STORED_JOBS:]:
                    if isinstance(j, dict) and j.get("job_id"):
                        if j.get("status") in ("queued", "running"):
                            j["status"] = "error"
                            j["error"] = "Мост был перезапущен во время выполнения задачи."
                        self._jobs[str(j["job_id"])] = j
        except Exception:
            pass

    def _save_jobs(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        while len(self._jobs) > MAX_STORED_JOBS:
            self._jobs.popitem(last=False)
        JOBS_PATH.write_text(json.dumps(list(self._jobs.values()), ensure_ascii=False, indent=2), encoding="utf-8")

    async def probe_version(self) -> str:
        res = await self._run_agy_cmd(["--version"], timeout_s=10.0)
        if res.get("ok") and res.get("stdout"):
            self.agy_version = res["stdout"].splitlines()[0].strip()
        return self.agy_version

    async def fetch_usage(self, *, force: bool = False, min_quota_pct: int = 5) -> Dict[str, Any]:
        now = time.time()
        if not force and self._usage_cache and (now - self._usage_fetched_at) < 120.0:
            return self._usage_cache
        res = await self._run_agy_cmd(["usage", "--json"], timeout_s=20.0)
        if res.get("ok"):
            parsed = parse_usage_json(res.get("stdout") or "", min_quota_pct=min_quota_pct)
            if parsed.get("ok"):
                self._usage_cache = parsed
                self._usage_fetched_at = now
                return parsed
        return self._usage_cache or parse_usage_json("", min_quota_pct=min_quota_pct)

    def _invalidate_usage_cache(self) -> None:
        self._usage_fetched_at = 0.0

    async def fetch_models(self, *, force: bool = False) -> List[Dict[str, str]]:
        now = time.time()
        if not force and self._models_cache and (now - self._models_fetched_at) < 600.0:
            return self._models_cache
        res = await self._run_agy_cmd(["models"], timeout_s=20.0)
        models: List[Dict[str, str]] = []
        raw = (res.get("stdout") or "").strip()
        for ln in raw.splitlines():
            ln = ln.strip()
            if not ln or ln.lower().startswith("fetching "):
                continue
            if "\t" in ln:
                slug, label = ln.split("\t", 1)
                slug, label = slug.strip(), label.strip()
            else:
                parts = ln.split(None, 1)
                slug = parts[0].strip()
                label = parts[1].strip() if len(parts) > 1 else slug
            if slug and re.match(r"^[a-zA-Z0-9._-]+$", slug):
                models.append({"id": slug, "label": label or slug})
        if models:
            self._models_cache = models
            self._models_fetched_at = now
        return self._models_cache

    async def handle_models(self, request: web.Request) -> web.Response:
        force = str(request.query.get("force") or "").lower() in ("1", "true", "yes")
        models = await self.fetch_models(force=force)
        return web.json_response({"ok": bool(models), "models": models})

    @web.middleware
    async def auth_middleware(self, request: web.Request, handler):
        if self.token:
            auth = (request.headers.get("Authorization") or "").strip()
            expected = f"Bearer {self.token}"
            if not secrets.compare_digest(auth, expected):
                return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        return await handler(request)

    async def _run_agy_cmd(self, args: List[str], timeout_s: float = 20.0, cwd: Optional[str] = None) -> Dict[str, Any]:
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = await asyncio.create_subprocess_exec(
            self.agy_path, *args,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return {"ok": False, "rc": -1, "stdout": "", "stderr": "", "error": "timeout"}
        return {
            "ok": proc.returncode == 0,
            "rc": proc.returncode,
            "stdout": out.decode("utf-8", errors="replace").strip(),
            "stderr": err.decode("utf-8", errors="replace").strip(),
        }

    async def run_agy_update(self) -> Dict[str, Any]:
        for _ in range(60):
            if not any(j.get("status") == "running" for j in self._jobs.values()):
                break
            await asyncio.sleep(5)
        res = await self._run_agy_cmd(["update"], timeout_s=180.0)
        self.last_update_at = datetime.datetime.now().isoformat(timespec="seconds")
        self.last_update_ok = bool(res.get("ok"))
        self.last_update_output = (res.get("stdout") or res.get("stderr") or res.get("error") or "")[:1000]
        await self.probe_version()
        # Best-effort cleanup of old idle conversations
        try:
            await self._run_agy_cmd(["conversations", "clean"], timeout_s=30.0)
        except Exception:
            pass
        logger.info(f"[AUTO-UPDATE] ok={self.last_update_ok} version={self.agy_version} out={self.last_update_output[:200]}")
        return {
            "ok": self.last_update_ok,
            "agy_version": self.agy_version,
            "last_update_at": self.last_update_at,
            "output": self.last_update_output,
        }

    async def _nightly_update_loop(self) -> None:
        if self.auto_update_hour < 0 or self.auto_update_hour > 23:
            return
        try:
            while True:
                now = datetime.datetime.now()
                target = now.replace(hour=self.auto_update_hour, minute=0, second=0, microsecond=0)
                if target <= now:
                    target += datetime.timedelta(days=1)
                wait_s = max(60.0, (target - now).total_seconds())
                logger.info(f"[AUTO-UPDATE] Next nightly agy update scheduled at {target.isoformat(timespec='seconds')} ({int(wait_s)}s)")
                await asyncio.sleep(wait_s)
                await self.run_agy_update()
        except asyncio.CancelledError:
            raise

    async def on_startup(self, app: web.Application) -> None:
        await self.probe_version()
        try:
            await self.fetch_usage(force=True)
        except Exception:
            pass
        if 0 <= self.auto_update_hour <= 23:
            self._update_task = asyncio.create_task(self._nightly_update_loop())

    async def on_cleanup(self, app: web.Application) -> None:
        if self._update_task and not self._update_task.done():
            self._update_task.cancel()
            try:
                await self._update_task
            except asyncio.CancelledError:
                pass

    async def handle_agy_update(self, request: web.Request) -> web.Response:
        res = await self.run_agy_update()
        return web.json_response(res, status=200 if res.get("ok") else 500)

    async def handle_usage(self, request: web.Request) -> web.Response:
        force = str(request.query.get("force") or "").lower() in ("1", "true", "yes")
        usage = await self.fetch_usage(force=force)
        return web.json_response({"ok": bool(usage.get("ok")), "usage": usage})

    async def handle_health(self, request: web.Request) -> web.Response:
        if not self.agy_version:
            await self.probe_version()
        usage = self._usage_cache or {}
        active = sum(1 for j in self._jobs.values() if j.get("status") == "running")
        queued = sum(1 for j in self._jobs.values() if j.get("status") == "queued")
        return web.json_response({
            "ok": True,
            "agy_path": self.agy_path,
            "agy_version": self.agy_version,
            "workspace_dir": str(WORKSPACE_DIR),
            "active_jobs": active,
            "queued_jobs": queued,
            "managed_mcps": load_managed_mcps(),
            "auto_update_hour": self.auto_update_hour,
            "last_update_at": self.last_update_at,
            "last_update_ok": self.last_update_ok,
            "usage": usage,
        })

    async def handle_mcp_sync(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)
        mcps = data.get("mcps") if isinstance(data, dict) else None
        if not isinstance(mcps, list):
            return web.json_response({"ok": False, "error": "'mcps' list required"}, status=400)

        prev_managed = set(load_managed_mcps())
        next_managed: List[str] = []
        errors: List[Dict[str, Any]] = []
        added: List[str] = []
        removed: List[str] = []

        for item in mcps:
            if not isinstance(item, dict):
                continue
            if not bool(item.get("enabled", True)):
                continue
            raw_id = str(item.get("id") or item.get("name") or "").strip()
            url = str(item.get("url") or "").strip()
            if not raw_id or not url:
                continue
            m_name = _slugify_mcp_name(raw_id)
            args = ["mcp", "add", "--type", "http"]
            tok = str(item.get("api_token") or "").strip()
            headers = item.get("headers") if isinstance(item.get("headers"), dict) else {}
            if tok and not any(str(k).lower() == "authorization" for k in headers):
                auth_val = tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"
                args.extend(["--header", f"Authorization: {auth_val}"])
            for k, v in headers.items():
                if k and v is not None:
                    args.extend(["--header", f"{k}: {v}"])
            args.extend([m_name, url])
            res = await self._run_agy_cmd(args)
            if res["ok"]:
                next_managed.append(m_name)
                added.append(m_name)
            else:
                errors.append({"name": m_name, "error": res.get("stderr") or res.get("stdout") or res.get("error")})

        to_remove = sorted(prev_managed - set(next_managed))
        for m_name in to_remove:
            res = await self._run_agy_cmd(["mcp", "remove", m_name])
            if res["ok"]:
                removed.append(m_name)
            else:
                low = (res.get("stderr") or res.get("stdout") or "").lower()
                if "not found" in low or "does not exist" in low:
                    removed.append(m_name)
                else:
                    next_managed.append(m_name)
                    errors.append({"name": m_name, "op": "remove", "error": res.get("stderr") or res.get("stdout")})

        save_managed_mcps(next_managed)
        agents_md_path = self._write_workspace_agents_md(mcps)
        return web.json_response({
            "ok": True,
            "managed_mcps": sorted(set(next_managed)),
            "added_or_updated": added,
            "removed": removed,
            "errors": errors,
            "agents_md": agents_md_path,
        })

    @staticmethod
    def _write_workspace_agents_md(mcps: List[Dict[str, Any]]) -> str:
        """Auto-generates workspace/AGENTS.md from Porfiriy MCP prompt_hints so agy always sees them."""
        WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
        out_path = WORKSPACE_DIR / "AGENTS.md"
        sections: List[str] = [
            "# Porfiriy agy Agent — MCP Rules & Hints",
            "",
            "Этот файл автоматически синхронизируется из Web UI Порфирия (`POST /mcp/sync`).",
            "Обязательно учитывай все правила ниже при вызове соответствующих MCP-инструментов.",
        ]
        has_travel = False
        for item in mcps:
            if not isinstance(item, dict) or not bool(item.get("enabled", True)):
                continue
            raw_id = str(item.get("id") or item.get("name") or "").strip()
            name = str(item.get("name") or raw_id).strip()
            hint = str(item.get("prompt_hint") or "").strip()
            m_name = _slugify_mcp_name(raw_id)
            if "travel" in raw_id.lower() or "travel" in name.lower():
                has_travel = True
            if not hint:
                continue
            sections.extend([
                "",
                f"## {name} (`{raw_id}` / `{m_name}`)",
                hint,
            ])
        if has_travel:
            sections.extend([
                "",
                "## Level.Travel & Travelata Expert Hints",
                "- Если в `offer_id` от Level.Travel есть формат `leveltravel:...:<hotel_id>?<query>`, можно собрать прямую ссылку с фильтром прямых рейсов: `https://level.travel/hotels/<hotel_id>-<Hotel_Slug>?<query>&filter_flight=direct_flight`.",
                "- Для GDS-офферов Travelata всегда проверяй `get_tour_details`, чтобы увидеть реальные прямые сегменты, багаж, `oil_tax` и наличие `transfer`.",
                "- При сравнении цен проверяй не только Travelata, но и Level.Travel — прямые перелёты на странице Level.Travel часто выходят дешевле GDS-доплат Travelata.",
            ])
        infra_path = WORKSPACE_DIR / "INFRA_RULES.md"
        if infra_path.exists():
            try:
                infra_txt = infra_path.read_text(encoding="utf-8-sig").strip()
                if infra_txt:
                    sections.extend(["", infra_txt])
            except Exception:
                pass
        out_path.write_text("\n".join(sections).strip() + "\n", encoding="utf-8")
        return str(out_path)

    def _pick_model(self, requested: str, fallback: str, usage: Dict[str, Any], min_quota_pct: int) -> Tuple[Optional[str], bool, str]:
        """Returns (model_to_use, used_fallback, reason). None means all pools exhausted."""
        req = (requested or "").strip()
        fb = (fallback or "").strip()
        if not usage or not usage.get("ok"):
            return req, False, ""

        def _is_ok(model_id: str) -> bool:
            pool = _model_pool(model_id)
            return bool(usage.get("claude_ok", True) if pool == "claude" else usage.get("gemini_ok", True))

        if _is_ok(req):
            return req, False, ""
        if fb and fb != req and _is_ok(fb):
            return fb, True, f"Квота пула {_model_pool(req)} <= {min_quota_pct}%, переключил на {fb}"
        return None, False, f"Квота agy исчерпана (<= {min_quota_pct}%)"

    async def handle_create_job(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)
        prompt = str((data or {}).get("prompt") or "").strip()
        if not prompt:
            return web.json_response({"ok": False, "error": "prompt required"}, status=400)
        mode = str((data or {}).get("mode") or "research").strip().lower()
        if mode not in ("research", "plan", "code"):
            mode = "research"
        model = str((data or {}).get("model") or "").strip()
        fallback_model = str((data or {}).get("fallback_model") or "").strip()
        min_quota_pct = max(0, min(50, int((data or {}).get("min_quota_pct", 5))))
        workdir = str((data or {}).get("workdir") or "").strip() or str(WORKSPACE_DIR)
        conversation_id = str((data or {}).get("conversation_id") or "").strip()
        origin_site = str((data or {}).get("origin_site") or "").strip()
        timeout_s = max(30, min(3600, int((data or {}).get("timeout_s") or 600)))
        job_id = str((data or {}).get("job_id") or f"agy-{uuid.uuid4().hex[:8]}").strip()

        usage = await self.fetch_usage(force=False, min_quota_pct=min_quota_pct)
        chosen_model, used_fb, fb_reason = self._pick_model(model, fallback_model, usage, min_quota_pct)
        if chosen_model is None:
            return web.json_response({
                "ok": False,
                "quota_exhausted": True,
                "error": fb_reason,
                "usage": usage,
            }, status=429)

        job: Dict[str, Any] = {
            "job_id": job_id,
            "status": "queued",
            "mode": mode,
            "prompt": prompt,
            "model": model,
            "model_used": chosen_model,
            "fallback_model": fallback_model,
            "used_fallback_model": used_fb,
            "fallback_reason": fb_reason,
            "min_quota_pct": min_quota_pct,
            "workdir": workdir,
            "conversation_id": conversation_id,
            "timeout_s": timeout_s,
            "origin_site": origin_site,
            "result_text": "",
            "error": "",
            "progress_text": "🚀 Запускаю агента…",
            "steps_count": 0,
            "quota_exhausted": False,
            "denied_actions": [],
            "created_at": time.time(),
            "started_at": None,
            "finished_at": None,
            "duration_s": None,
        }
        self._jobs[job_id] = job
        self._save_jobs()
        self._tasks[job_id] = asyncio.create_task(self._execute_job(job_id))
        return web.json_response({
            "ok": True,
            "job_id": job_id,
            "status": "queued",
            "model_used": chosen_model,
            "used_fallback_model": used_fb,
        }, status=202)

    async def _run_once(self, job: Dict[str, Any], model_to_use: str) -> Tuple[int, str, str, bool]:
        timeout_s = int(job["timeout_s"])
        args = [
            "-p", job["prompt"],
            "--output-format", "stream-json",
            "--print-timeout", f"{timeout_s}s",
            "--mode", "auto",
            "--dangerously-skip-permissions",
        ]
        if job.get("conversation_id"):
            args.extend(["-r", str(job["conversation_id"])])
        if model_to_use:
            args.extend(["--model", model_to_use])

        cwd = str(job.get("workdir") or "").strip() or str(WORKSPACE_DIR)
        Path(cwd).mkdir(parents=True, exist_ok=True)

        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = await asyncio.create_subprocess_exec(
            self.agy_path, *args,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
            creationflags=creationflags,
        )
        self._procs[job["job_id"]] = proc
        final_result_obj: Optional[Dict[str, Any]] = None
        last_line = ""
        text_deltas: List[str] = []

        async def _read_stdout() -> None:
            nonlocal final_result_obj, last_line
            assert proc.stdout is not None
            while True:
                raw_ln = await proc.stdout.readline()
                if not raw_ln:
                    break
                ln = raw_ln.decode("utf-8", errors="replace").strip()
                if not ln:
                    continue
                last_line = ln
                try:
                    ev = json.loads(ln)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_type = str(ev.get("event") or "").strip().lower()
                if ev_type == "init":
                    cid = str(ev.get("conversation_id") or "").strip()
                    if cid:
                        job["conversation_id"] = cid
                    job["progress_text"] = "🚀 Запускаю агента…"
                elif ev_type == "step_update":
                    su = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else {}
                    if su.get("conversation_id"):
                        job["conversation_id"] = str(su["conversation_id"])
                    idx = su.get("step_index")
                    if isinstance(idx, int):
                        job["steps_count"] = max(int(job.get("steps_count") or 0), idx + 1)
                    if su.get("text_delta"):
                        text_deltas.append(str(su["text_delta"]))
                    job["progress_text"] = _map_step_progress(su)
                elif ev_type == "result" and isinstance(ev.get("result"), dict):
                    final_result_obj = ev["result"]

        try:
            err_task = asyncio.create_task(proc.stderr.read()) if proc.stderr else None
            await asyncio.wait_for(_read_stdout(), timeout=timeout_s + 30)
            await asyncio.wait_for(proc.wait(), timeout=15.0)
            err_bytes = await err_task if err_task else b""
            if final_result_obj is not None:
                out_str = json.dumps(final_result_obj, ensure_ascii=False)
            elif text_deltas:
                out_str = json.dumps({
                    "conversation_id": job.get("conversation_id") or "",
                    "status": "SUCCESS" if proc.returncode == 0 else "ERROR",
                    "response": "".join(text_deltas).strip(),
                }, ensure_ascii=False)
            else:
                out_str = last_line
            return proc.returncode or 0, out_str, err_bytes.decode("utf-8", errors="replace"), False
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return -1, "", "", True
        finally:
            self._procs.pop(job["job_id"], None)

    async def _execute_job(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if not job:
            return
        try:
            async with self._sem:
                if job.get("status") == "cancelled":
                    return
                job["status"] = "running"
                job["started_at"] = time.time()
                self._save_jobs()

                model_to_use = str(job.get("model_used") or job.get("model") or "")
                fallback_model = str(job.get("fallback_model") or "")
                rc, out_s, err_s, timed_out = await self._run_once(job, model_to_use)
                if job.get("status") == "cancelled":
                    return

                if timed_out:
                    job["status"] = "error"
                    job["error"] = f"Превышен таймаут {job['timeout_s']} с."
                else:
                    resp_text, conv_id, denied, quota_hit, err_msg = parse_agy_json_output(out_s, err_s, rc)
                    if quota_hit:
                        self._invalidate_usage_cache()
                        if fallback_model and fallback_model != model_to_use and not job.get("used_fallback_model"):
                            logger.warning(f"[{job_id}] Quota hit on {model_to_use}; retrying on fallback {fallback_model}")
                            job["used_fallback_model"] = True
                            job["model_used"] = fallback_model
                            job["fallback_reason"] = f"Лимит на {model_to_use}, повтор на {fallback_model}"
                            self._save_jobs()
                            rc, out_s, err_s, timed_out = await self._run_once(job, fallback_model)
                            if job.get("status") == "cancelled":
                                return
                            if timed_out:
                                job["status"] = "error"
                                job["error"] = f"Превышен таймаут {job['timeout_s']} с (на резервной модели)."
                                resp_text, conv_id, denied, quota_hit, err_msg = "", "", [], False, ""
                            else:
                                resp_text, conv_id, denied, quota_hit, err_msg = parse_agy_json_output(out_s, err_s, rc)
                    if not timed_out:
                        if conv_id:
                            job["conversation_id"] = conv_id
                        job["denied_actions"] = denied
                        job["quota_exhausted"] = bool(quota_hit)
                        if resp_text and not err_msg:
                            job["status"] = "done"
                            job["result_text"] = resp_text
                        else:
                            job["status"] = "error"
                            job["error"] = (err_msg or f"Exit code {rc}")[:1500]
                            job["result_text"] = resp_text[:1500]

                fin = time.time()
                job["finished_at"] = fin
                if job.get("started_at"):
                    job["duration_s"] = round(fin - float(job["started_at"]), 1)
                self._save_jobs()
                self._invalidate_usage_cache()
        except asyncio.CancelledError:
            job["status"] = "cancelled"
            job["finished_at"] = time.time()
            self._save_jobs()
            raise
        except Exception as exc:
            job["status"] = "error"
            job["error"] = str(exc)
            job["finished_at"] = time.time()
            self._save_jobs()
        finally:
            self._tasks.pop(job_id, None)

    async def handle_list_jobs(self, request: web.Request) -> web.Response:
        items = list(reversed(self._jobs.values()))
        return web.json_response({"ok": True, "jobs": items[:30]})

    async def handle_get_job(self, request: web.Request) -> web.Response:
        jid = request.match_info.get("job_id", "").strip()
        job = self._jobs.get(jid)
        if not job:
            return web.json_response({"ok": False, "error": "Job not found"}, status=404)
        return web.json_response({"ok": True, "job": job})

    async def handle_cancel_job(self, request: web.Request) -> web.Response:
        jid = request.match_info.get("job_id", "").strip()
        job = self._jobs.get(jid)
        if not job:
            return web.json_response({"ok": False, "error": "Job not found"}, status=404)
        job["status"] = "cancelled"
        job["finished_at"] = time.time()
        proc = self._procs.get(jid)
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
        task = self._tasks.get(jid)
        if task and not task.done():
            task.cancel()
        self._save_jobs()
        return web.json_response({"ok": True, "job_id": jid, "cancelled": True})

    def create_app(self) -> web.Application:
        app = web.Application(middlewares=[self.auth_middleware])
        app.on_startup.append(self.on_startup)
        app.on_cleanup.append(self.on_cleanup)
        app.router.add_get("/health", self.handle_health)
        app.router.add_get("/usage", self.handle_usage)
        app.router.add_get("/models", self.handle_models)
        app.router.add_post("/agy/update", self.handle_agy_update)
        app.router.add_post("/mcp/sync", self.handle_mcp_sync)
        app.router.add_post("/jobs", self.handle_create_job)
        app.router.add_get("/jobs", self.handle_list_jobs)
        app.router.add_get("/jobs/{job_id}", self.handle_get_job)
        app.router.add_post("/jobs/{job_id}/cancel", self.handle_cancel_job)
        return app


def main() -> None:
    cfg = load_or_init_config()
    srv = AgyBridgeServer(cfg)
    logger.info(f"Starting PorfiriyAgyBridge on http://{cfg['host']}:{cfg['port']} (agy={srv.agy_path})")
    logger.info(f"Workspace dir: {WORKSPACE_DIR}")
    web.run_app(srv.create_app(), host=str(cfg["host"]), port=int(cfg["port"]), print=None)


if __name__ == "__main__":
    main()
