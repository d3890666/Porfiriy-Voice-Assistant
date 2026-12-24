"""PorfiriyAgyBridge — lightweight HTTP bridge on Windows PC for Antigravity CLI (`agy`).

Runtime state & secrets are stored strictly outside git in:
  %LOCALAPPDATA%\\PorfiriyAgyBridge\\
    config.json        (port, host, bearer token, agy_path)
    managed_mcps.json  (list of MCP names managed by Porfiriy — manual MCPs are untouched)
    jobs.json          (last 50 jobs)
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
from typing import Any, Dict, List, Optional

from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("agy_bridge")

STATE_DIR = Path(os.environ.get("AGY_BRIDGE_STATE_DIR") or (Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PorfiriyAgyBridge"))
CONFIG_PATH = STATE_DIR / "config.json"
MANAGED_MCPS_PATH = STATE_DIR / "managed_mcps.json"
JOBS_PATH = STATE_DIR / "jobs.json"
MAX_STORED_JOBS = 50
MAX_CONCURRENT_JOBS = 2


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


def load_or_init_config() -> Dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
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
    # Env overrides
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


def _extract_result_text(stdout_text: str) -> str:
    txt = (stdout_text or "").strip()
    if not txt:
        return ""
    try:
        data = json.loads(txt)
        if isinstance(data, dict):
            for key in ("response", "result", "text", "output"):
                if isinstance(data.get(key), str) and data.get(key).strip():
                    return data[key].strip()
    except Exception:
        pass
    return txt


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
        self._sem = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
        self._jobs: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._procs: Dict[str, asyncio.subprocess.Process] = {}
        self._tasks: Dict[str, asyncio.Task] = {}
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
        try:
            proc = await asyncio.create_subprocess_exec(
                self.agy_path, "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=10.0)
            self.agy_version = out.decode("utf-8", errors="replace").strip().splitlines()[0] if out else ""
        except Exception as exc:
            logger.warning(f"Failed to probe agy --version: {exc}")
            self.agy_version = ""
        return self.agy_version

    @web.middleware
    async def auth_middleware(self, request: web.Request, handler):
        if self.token:
            auth = (request.headers.get("Authorization") or "").strip()
            expected = f"Bearer {self.token}"
            if not secrets.compare_digest(auth, expected):
                return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        return await handler(request)

    async def run_agy_update(self) -> Dict[str, Any]:
        # Wait briefly if any agy job is currently running
        for _ in range(60):
            if not any(j.get("status") == "running" for j in self._jobs.values()):
                break
            await asyncio.sleep(5)
        res = await self._run_agy_cmd(["update"], timeout_s=180.0)
        self.last_update_at = datetime.datetime.now().isoformat(timespec="seconds")
        self.last_update_ok = bool(res.get("ok"))
        self.last_update_output = (res.get("stdout") or res.get("stderr") or res.get("error") or "")[:1000]
        await self.probe_version()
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

    async def handle_health(self, request: web.Request) -> web.Response:
        if not self.agy_version:
            await self.probe_version()
        active = sum(1 for j in self._jobs.values() if j.get("status") == "running")
        queued = sum(1 for j in self._jobs.values() if j.get("status") == "queued")
        return web.json_response({
            "ok": True,
            "agy_path": self.agy_path,
            "agy_version": self.agy_version,
            "active_jobs": active,
            "queued_jobs": queued,
            "managed_mcps": load_managed_mcps(),
            "auto_update_hour": self.auto_update_hour,
            "last_update_at": self.last_update_at,
            "last_update_ok": self.last_update_ok,
        })

    async def _run_agy_cmd(self, args: List[str], timeout_s: float = 20.0) -> Dict[str, Any]:
        proc = await asyncio.create_subprocess_exec(
            self.agy_path, *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            return {"ok": False, "rc": -1, "error": "timeout"}
        return {
            "ok": proc.returncode == 0,
            "rc": proc.returncode,
            "stdout": out.decode("utf-8", errors="replace").strip(),
            "stderr": err.decode("utf-8", errors="replace").strip(),
        }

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

        # Remove previously managed MCPs that are no longer enabled/attached
        to_remove = sorted(prev_managed - set(next_managed))
        for m_name in to_remove:
            res = await self._run_agy_cmd(["mcp", "remove", m_name])
            if res["ok"]:
                removed.append(m_name)
            else:
                # If already absent, treat as removed; otherwise keep tracking
                low = (res.get("stderr") or res.get("stdout") or "").lower()
                if "not found" in low or "does not exist" in low:
                    removed.append(m_name)
                else:
                    next_managed.append(m_name)
                    errors.append({"name": m_name, "op": "remove", "error": res.get("stderr") or res.get("stdout")})

        save_managed_mcps(next_managed)
        return web.json_response({
            "ok": True,
            "managed_mcps": sorted(set(next_managed)),
            "added_or_updated": added,
            "removed": removed,
            "errors": errors,
        })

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
        workdir = str((data or {}).get("workdir") or "").strip()
        origin_site = str((data or {}).get("origin_site") or "").strip()
        timeout_s = max(30, min(3600, int((data or {}).get("timeout_s") or 600)))
        job_id = str((data or {}).get("job_id") or f"agy-{uuid.uuid4().hex[:8]}").strip()

        job: Dict[str, Any] = {
            "job_id": job_id,
            "status": "queued",
            "mode": mode,
            "prompt": prompt,
            "model": model,
            "workdir": workdir,
            "timeout_s": timeout_s,
            "origin_site": origin_site,
            "result_text": "",
            "error": "",
            "created_at": time.time(),
            "started_at": None,
            "finished_at": None,
            "duration_s": None,
        }
        self._jobs[job_id] = job
        self._save_jobs()
        self._tasks[job_id] = asyncio.create_task(self._execute_job(job_id))
        return web.json_response({"ok": True, "job_id": job_id, "status": "queued"}, status=202)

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

                mode = job["mode"]
                timeout_s = int(job["timeout_s"])
                args = ["-p", job["prompt"], "--output-format", "json", "--print-timeout", f"{timeout_s}s"]
                if mode in ("research", "plan"):
                    args.extend(["--mode", "plan"])
                else:
                    args.extend(["--mode", "accept-edits", "--dangerously-skip-permissions"])
                if job.get("model"):
                    args.extend(["--model", str(job["model"])])

                cwd = str(job.get("workdir") or "").strip() or None
                if cwd and not Path(cwd).exists():
                    logger.warning(f"workdir does not exist, ignoring: {cwd}")
                    cwd = None

                creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                proc = await asyncio.create_subprocess_exec(
                    self.agy_path, *args,
                    cwd=cwd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=creationflags,
                )
                self._procs[job_id] = proc
                try:
                    out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s + 30)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    job["status"] = "error"
                    job["error"] = f"Превышен таймаут {timeout_s} с."
                else:
                    out_s = out.decode("utf-8", errors="replace").strip()
                    err_s = err.decode("utf-8", errors="replace").strip()
                    if job.get("status") == "cancelled":
                        return
                    if proc.returncode == 0:
                        job["status"] = "done"
                        job["result_text"] = _extract_result_text(out_s)
                    else:
                        job["status"] = "error"
                        job["error"] = (err_s or out_s or f"Exit code {proc.returncode}")[:1500]
                        job["result_text"] = _extract_result_text(out_s)[:1500]
                finally:
                    self._procs.pop(job_id, None)
                    fin = time.time()
                    job["finished_at"] = fin
                    if job.get("started_at"):
                        job["duration_s"] = round(fin - float(job["started_at"]), 1)
                    self._save_jobs()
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
    logger.info(f"State dir: {STATE_DIR}")
    web.run_app(srv.create_app(), host=str(cfg["host"]), port=int(cfg["port"]), print=None)


if __name__ == "__main__":
    main()
