"""Fast structured home scenarios (`run_scenario` / `manage_scenario`).

Stores site-local HA action sequences in SQLite `kv_store` (`scenarios_v1`, `sync_scope="local"`).
When triggered, executes wave 1 (turn_off / close_cover / stop) concurrently first, then wave 2
(turn_on / open_cover / other) after a short 0.15s gap so `light.turn_off("all")` never turns off
a light that the same scenario turns on.
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger("scenarios")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower().replace("ё", "е"))


class ScenariosManager:
    KV_KEY = "scenarios_v1"

    def __init__(self, db: Any = None) -> None:
        self._db = db

    def _get_db(self) -> Any:
        if self._db is not None:
            return self._db
        try:
            from .db import db_singleton
            return db_singleton
        except ImportError:
            from db import db_singleton
            return db_singleton

    def list_scenarios(self) -> List[Dict[str, Any]]:
        try:
            data = self._get_db().kv_get(self.KV_KEY, [])
            return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
        except Exception as exc:
            logger.debug(f"[SCENARIOS] list failed: {exc}")
            return []

    def _save_all(self, items: List[Dict[str, Any]]) -> None:
        self._get_db().kv_set(self.KV_KEY, items, sync_scope="local")

    def save_scenario(
        self,
        *,
        name: str,
        triggers: Optional[List[str]] = None,
        steps: List[Dict[str, Any]],
        description: str = "",
        scenario_id: str = "",
    ) -> Dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("Укажите название сценария.")
        if not isinstance(steps, list) or not steps:
            raise ValueError("Укажите хотя бы один шаг (domain, service, entity_id).")

        clean_steps: List[Dict[str, Any]] = []
        for st in steps:
            if not isinstance(st, dict):
                continue
            dom = str(st.get("domain") or "").strip()
            svc = str(st.get("service") or "").strip()
            if not dom or not svc:
                continue
            entry: Dict[str, Any] = {"domain": dom, "service": svc}
            if st.get("entity_id"):
                entry["entity_id"] = str(st["entity_id"]).strip()
            if isinstance(st.get("parameters"), dict) and st["parameters"]:
                entry["parameters"] = dict(st["parameters"])
            clean_steps.append(entry)
        if not clean_steps:
            raise ValueError("Не найдено ни одного валидного шага.")

        clean_triggers = [str(t).strip() for t in (triggers or []) if str(t).strip()]
        if not clean_triggers:
            clean_triggers = [clean_name.lower()]

        items = self.list_scenarios()
        sid = str(scenario_id or "").strip()
        target_norm = _norm(clean_name)
        existing_idx = None
        for i, it in enumerate(items):
            if (sid and it.get("id") == sid) or _norm(it.get("name", "")) == target_norm:
                existing_idx = i
                sid = str(it.get("id") or sid or uuid.uuid4().hex[:8])
                break
        if not sid:
            sid = uuid.uuid4().hex[:8]

        record = {
            "id": sid,
            "name": clean_name,
            "triggers": clean_triggers,
            "description": str(description or "").strip(),
            "steps": clean_steps,
        }
        if existing_idx is not None:
            items[existing_idx] = record
        else:
            items.append(record)
        self._save_all(items)
        return record

    def delete_scenario(self, name_or_id: str) -> bool:
        q = _norm(name_or_id)
        if not q:
            return False
        items = self.list_scenarios()
        new_items = [
            it for it in items
            if _norm(it.get("id", "")) != q and _norm(it.get("name", "")) != q
        ]
        if len(new_items) == len(items):
            return False
        self._save_all(new_items)
        return True

    def find_scenario(self, query: str) -> Optional[Dict[str, Any]]:
        q = _norm(query)
        if not q:
            return None
        items = self.list_scenarios()
        # Exact match first
        for it in items:
            if _norm(it.get("id", "")) == q or _norm(it.get("name", "")) == q:
                return it
            if any(_norm(t) == q for t in (it.get("triggers") or [])):
                return it
        # Substring match fallback
        for it in items:
            if q in _norm(it.get("name", "")) or _norm(it.get("name", "")) in q:
                return it
            if any((q in _norm(t) or _norm(t) in q) for t in (it.get("triggers") or []) if _norm(t)):
                return it
        return None

    async def execute_scenario(
        self,
        name: str,
        ha_api: Any,
        *,
        turn_state: Optional[Dict[str, Any]] = None,
        on_feedback: Optional[Callable[[str, bool], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        sc = self.find_scenario(name)
        if not sc:
            if on_feedback:
                await on_feedback("error", False)
            return {"status": "error", "error": f"Сценарий '{name}' не найден."}
        if not ha_api:
            if on_feedback:
                await on_feedback("error", False)
            return {"status": "error", "error": "Home Assistant API недоступен."}

        steps = sc.get("steps") or []
        wave1: List[Dict[str, Any]] = []
        wave2: List[Dict[str, Any]] = []
        for st in steps:
            svc = str(st.get("service") or "").lower()
            if svc in ("turn_off", "close_cover", "stop", "lock"):
                wave1.append(st)
            else:
                wave2.append(st)

        async def _run_step(st: Dict[str, Any]) -> Dict[str, Any]:
            sdata = dict(st.get("parameters") or {})
            if st.get("entity_id"):
                sdata["entity_id"] = st["entity_id"]
            try:
                res = await ha_api.call_ha_action(
                    domain=st["domain"],
                    service=st["service"],
                    service_data=sdata,
                )
                ok = not (isinstance(res, dict) and res.get("status") == "error")
                return {"step": f"{st['domain']}.{st['service']}({st.get('entity_id', '')})", "ok": ok}
            except Exception as exc:
                return {"step": f"{st['domain']}.{st['service']}({st.get('entity_id', '')})", "ok": False, "error": str(exc)}

        results: List[Dict[str, Any]] = []
        if wave1:
            results.extend(await asyncio.gather(*[_run_step(st) for st in wave1]))
            if wave2 and any(st.get("entity_id") == "all" for st in wave1):
                await asyncio.sleep(0.15)
        if wave2:
            results.extend(await asyncio.gather(*[_run_step(st) for st in wave2]))

        ok_count = sum(1 for r in results if r.get("ok"))
        all_ok = ok_count > 0
        if turn_state is not None and all_ok:
            turn_state["tool_executed"] = True
            turn_state["simple_smarthome_executed"] = True
        if on_feedback:
            await on_feedback("success" if all_ok else "error", False)
        return {
            "status": "success" if all_ok else "error",
            "scenario": sc.get("name"),
            "steps_executed": ok_count,
            "steps_total": len(results),
            "details": results,
        }

    def format_prompt_block(self) -> str:
        items = self.list_scenarios()
        if not items:
            return ""
        lines = [
            "### ⚡ ACTIVE HOME SCENARIOS (HIGHEST PRIORITY — ALWAYS CALL `run_scenario`!)",
            "Whenever the user's request matches ANY scenario name or trigger phrase below, "
            "IMMEDIATELY call `run_scenario(name=\"...\")` instead of chatting or calling multiple `call_ha_service` tools:",
        ]
        for sc in items:
            nm = sc.get("name") or sc.get("id")
            trigs = ", ".join(f"\"{t}\"" for t in (sc.get("triggers") or [])[:6])
            desc = f" | does: {sc['description']}" if sc.get("description") else ""
            lines.append(f"- \"{nm}\" | triggers: {trigs}{desc}")
        return "\n".join(lines)


scenarios_manager_singleton = ScenariosManager()
