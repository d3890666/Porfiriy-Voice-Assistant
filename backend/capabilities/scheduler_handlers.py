from __future__ import annotations
import asyncio
import datetime
import html as _html
import json
import logging
import re as _re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from audio_utils import get_earcon_pcm, is_simple_smarthome_action
from net_utils import get_device_ip
from prompt_builder import resolve_target_player

try:
    from .plugin_registry import plugin_registry_singleton
except ImportError:
    try:
        from plugin_registry import plugin_registry_singleton
    except ImportError:
        plugin_registry_singleton = None

tool_logger = logging.getLogger("tools")


from dataclasses import dataclass

from .context import ToolExecutionCall

def _build_schedule_trigger_and_action(
    args: Dict[str, Any],
    *,
    dev: Optional[Dict[str, Any]] = None,
    base_trigger: Optional[Dict[str, Any]] = None,
    base_action: Optional[Dict[str, Any]] = None,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Собирает trigger и action как из плоских аргументов Gemini Live, так и из вложенных словарей."""
    raw_trig = args.get("trigger")
    if isinstance(raw_trig, str) and raw_trig.strip().startswith("{"):
        try:
            raw_trig = json.loads(raw_trig)
        except Exception:
            raw_trig = None
    trig: Dict[str, Any] = dict(raw_trig) if isinstance(raw_trig, dict) and raw_trig else dict(base_trigger or {})

    if args.get("trigger_type"):
        trig["type"] = str(args["trigger_type"]).strip().lower()
    elif args.get("cron_expr"):
        trig["type"] = "cron"
    elif args.get("every_minutes") is not None:
        trig["type"] = "interval"
    elif args.get("run_at") or args.get("delay_seconds") is not None:
        trig["type"] = "once"
    if trig.get("type") == "cron":
        for stale in ("every_minutes", "run_at", "delay_seconds", "jitter_minutes"):
            trig.pop(stale, None)
    elif trig.get("type") == "interval":
        for stale in ("expr", "run_at", "delay_seconds"):
            trig.pop(stale, None)
    elif trig.get("type") == "once":
        for stale in ("expr", "every_minutes"):
            trig.pop(stale, None)
    if args.get("delay_seconds") is not None:
        trig["delay_seconds"] = args["delay_seconds"]
    if args.get("run_at"):
        trig["run_at"] = str(args["run_at"]).strip()
    if args.get("every_minutes") is not None:
        trig["every_minutes"] = args["every_minutes"]
    if args.get("jitter_minutes") is not None:
        trig["jitter_minutes"] = args["jitter_minutes"]
    if args.get("cron_expr"):
        trig["expr"] = str(args["cron_expr"]).strip()
    if args.get("entity_id"):
        trig["entity_id"] = str(args["entity_id"]).strip()
    if args.get("to_state"):
        trig["to_state"] = str(args["to_state"]).strip()
    if args.get("above") is not None:
        trig["above"] = float(args["above"])
    if args.get("below") is not None:
        trig["below"] = float(args["below"])
    if args.get("attribute"):
        trig["attribute"] = str(args["attribute"]).strip()
    if args.get("for_seconds") is not None:
        trig["for_seconds"] = args["for_seconds"]
    if args.get("conditions_json"):
        raw_conds = args["conditions_json"]
        if isinstance(raw_conds, str) and raw_conds.strip().startswith("["):
            try:
                parsed_conds = json.loads(raw_conds)
                if isinstance(parsed_conds, list):
                    trig["conditions"] = parsed_conds
            except Exception:
                pass
    elif isinstance(args.get("conditions"), list):
        trig["conditions"] = args["conditions"]

    raw_act = args.get("action")
    if isinstance(raw_act, str) and raw_act.strip().startswith("{"):
        try:
            raw_act = json.loads(raw_act)
        except Exception:
            raw_act = None
    act: Dict[str, Any] = dict(raw_act) if isinstance(raw_act, dict) and raw_act else dict(base_action or {})

    if args.get("action_type"):
        act["type"] = str(args["action_type"]).strip().lower()
    elif not act.get("type"):
        if args.get("tool_name") or args.get("telegram_text") or (args.get("ha_domain") and args.get("ha_service")):
            act["type"] = "direct_tool"
        elif args.get("prompt"):
            act["type"] = "ai_prompt"

    if act.get("type") == "direct_tool":
        t_name = str(args.get("tool_name") or act.get("tool") or "").strip()
        if not t_name:
            if args.get("telegram_text"):
                t_name = "send_to_telegram"
            elif args.get("ha_domain") and args.get("ha_service"):
                t_name = "call_ha_service"
        if t_name:
            act["tool"] = t_name
        tool_args: Dict[str, Any] = dict(act.get("args") or {})
        raw_extra = args.get("tool_args_json")
        if isinstance(raw_extra, str) and raw_extra.strip().startswith("{"):
            try:
                parsed_extra = json.loads(raw_extra)
                if isinstance(parsed_extra, dict):
                    tool_args.update(parsed_extra)
            except Exception:
                pass
        if t_name == "send_to_telegram":
            if args.get("telegram_target"):
                tool_args["target"] = str(args["telegram_target"]).strip()
            elif not tool_args.get("target"):
                mac = (dev or {}).get("mac", "")
                if mac.startswith("tg_") and len(mac) > 3:
                    tool_args["target"] = mac[3:]
            if args.get("telegram_text"):
                tool_args["text"] = str(args["telegram_text"]).strip()
        elif t_name == "call_ha_service":
            if args.get("ha_domain"):
                tool_args["domain"] = str(args["ha_domain"]).strip()
            if args.get("ha_service"):
                tool_args["service"] = str(args["ha_service"]).strip()
            if args.get("ha_entity_id"):
                tool_args["entity_id"] = str(args["ha_entity_id"]).strip()
        elif t_name == "alarm_chime":
            if dev and dev.get("mac") and not tool_args.get("mac"):
                tool_args["mac"] = dev["mac"]
            if args.get("title") and not tool_args.get("label"):
                tool_args["label"] = str(args["title"]).strip()
        elif t_name == "voice_announce":
            v_txt = str(args.get("voice_text") or args.get("telegram_text") or tool_args.get("text") or args.get("title") or "").strip()
            if v_txt:
                tool_args["text"] = v_txt
        act["args"] = tool_args
    elif act.get("type") == "ai_prompt":
        if args.get("prompt"):
            act["prompt"] = str(args["prompt"]).strip()
        if args.get("allowed_tools") is not None:
            act["allowed_tools"] = args["allowed_tools"]

    return trig, act


async def handle_scheduler_and_bus(call: ToolExecutionCall) -> Dict[str, Any]:
    self = call.executor
    name = call.name
    args = call.args
    options = call.options
    dev = call.dev
    turn_state = call.turn_state
    on_feedback = call.on_feedback
    target_default_player = call.target_default_player
    default_player_fallback = call.default_player_fallback
    user_query = call.user_query
    on_progress = call.on_progress
    on_media = call.on_media
    if name == "bus_watch":
        try:
            from scheduler import scheduler_singleton
        except ImportError:
            from .scheduler import scheduler_singleton
        spk = (turn_state or {}).get("speaker") or {}
        caller_mac = (dev or {}).get("mac", "")
        owner = (
            spk.get("user_id")
            or (caller_mac[3:] if caller_mac.startswith("tg_") and len(caller_mac) > 3 else None)
            or None
        )
        return await scheduler_singleton.manage_bus_watch(
            action=str(args.get("action") or "status"),
            stop=str(args.get("stop") or ""),
            route=str(args.get("route") or ""),
            lead_minutes=int(args.get("lead_minutes") or 4),
            duration_minutes=int(args.get("duration_minutes") or 30),
            allow_in_quiet=bool(args.get("allow_in_quiet", True)),
            owner_user_id=owner,
        )

    if name == "schedule_create":
        caller_mac = str((dev or {}).get("mac") or "").strip()
        if caller_mac.startswith("sched_"):
            tool_logger.warning(f"[SCHEDULER TOOL] Blocked recursive schedule_create from scheduled job {caller_mac}")
            return {
                "status": "error",
                "error": "Запрещено создавать новые расписания изнутри уже запущенной фоновой задачи. Выполни саму проверку/действие прямо сейчас!",
            }
        try:
            from scheduler import scheduler_singleton, format_iso_local
        except ImportError:
            from .scheduler import scheduler_singleton, format_iso_local
        trig, act = _build_schedule_trigger_and_action(args, dev=dev)
        title = str(args.get("title") or "").strip()
        default_owner = caller_mac[3:] if caller_mac.startswith("tg_") and len(caller_mac) > 3 else "family"
        owner = str(args.get("owner_user_id") or default_owner).strip() or "family"
        notify_ch = str(args.get("notify_channel") or "").strip()
        if not notify_ch and act.get("type") == "direct_tool" and act.get("tool") == "voice_announce":
            notify_ch = "voice"
        quiet_h = str(args.get("quiet_hours") or "").strip()
        one_shot = args.get("one_shot")
        if one_shot is not None:
            one_shot = bool(one_shot)

        if act.get("type") == "ai_prompt" and not one_shot and not args.get("force_new"):
            import re as _re
            new_words = {
                w for w in _re.findall(r"[a-zа-яё0-9]+", f"{title} {act.get('prompt') or ''}".lower())
                if len(w) >= 4
            }
            skip_words = {"отслеживание", "проверь", "цену", "цены", "если", "цена", "телеграм", "telegram", "денису", "отправь", "уведомление", "изменится"}
            new_words -= skip_words
            if new_words:
                for existing in scheduler_singleton.db.list_scheduled_jobs(enabled_only=True):
                    ex_act = existing.get("action") or {}
                    if ex_act.get("type") != "ai_prompt":
                        continue
                    ex_words = {
                        w for w in _re.findall(r"[a-zа-яё0-9]+", f"{existing.get('title') or ''} {ex_act.get('prompt') or ''}".lower())
                        if len(w) >= 4
                    } - skip_words
                    if len(new_words & ex_words) >= 2:
                        tool_logger.info(
                            f"[SCHEDULER TOOL] Duplicate watcher detected: '{title}' matches existing {existing['id']} ('{existing.get('title')}')"
                        )
                        return {
                            "status": "duplicate_exists",
                            "existing_job_id": existing["id"],
                            "existing_title": existing.get("title"),
                            "existing_prompt": str(ex_act.get("prompt") or "")[:300],
                            "instruction": (
                                "У пользователя уже есть похожее активное отслеживание! НЕ создавай дубль: "
                                f"обнови его через schedule_manage(operation='update', query='{existing['id']}', prompt=...) "
                                "или уточни у пользователя."
                            ),
                        }
        tool_logger.info(f"[SCHEDULER TOOL] schedule_create args={json.dumps(args, ensure_ascii=False)[:400]}")
        job = await scheduler_singleton.create_job(
            title=title,
            trigger=trig,
            action=act,
            owner_user_id=owner,
            notify_channel=notify_ch,
            quiet_hours=quiet_h,
            one_shot=one_shot,
        )
        if turn_state is not None:
            turn_state["tool_executed"] = True
        job_out = dict(job) if isinstance(job, dict) else job
        if isinstance(job_out, dict):
            if job_out.get("next_run_at"):
                job_out["next_run_at"] = format_iso_local(job_out["next_run_at"])
            cr = str(job_out.get("cron_or_run_at") or "")
            if len(cr) >= 16 and cr[4:5] == "-" and "T" in cr:
                job_out["cron_or_run_at"] = format_iso_local(cr)
        return {"status": "scheduled", "job": job_out}

    if name == "schedule_list":
        try:
            from scheduler import scheduler_singleton, format_iso_local
        except ImportError:
            from .scheduler import scheduler_singleton, format_iso_local
        status_filter = str(args.get("status") or "").strip() or None
        jobs = scheduler_singleton.db.list_scheduled_jobs(status=status_filter)
        compact = []
        for j in jobs:
            cr = str(j["cron_or_run_at"] or "")
            if len(cr) >= 16 and cr[4:5] == "-" and "T" in cr:
                cr = format_iso_local(cr) or cr
            compact.append(
                {
                    "id": j["id"],
                    "title": j["title"],
                    "job_type": j["job_type"],
                    "cron_or_run_at": cr,
                    "enabled": j["enabled"],
                    "status": j["status"],
                    "next_run_at": format_iso_local(j["next_run_at"]),
                    "last_status": j["last_status"],
                    "last_error": j["last_error"],
                }
            )
        return {"status": "ok", "count": len(compact), "jobs": compact}

    if name == "schedule_manage":
        try:
            from scheduler import scheduler_singleton
        except ImportError:
            from .scheduler import scheduler_singleton
        op = str(args.get("operation") or "").strip().lower()
        query = str(args.get("job_id") or args.get("query") or "").strip()
        matches = scheduler_singleton.find_jobs_by_query(query) if query else []
        if not matches:
            return {"status": "not_found", "error": f"Задача '{query}' не найдена"}
        target_job = matches[0]
        jid = target_job["id"]

        if op == "delete":
            ok = scheduler_singleton.db.delete_scheduled_job(jid)
            return {"status": "ok" if ok else "not_found", "deleted_id": jid, "title": target_job["title"]}
        if op in ("pause", "resume"):
            en = (op == "resume")
            nxt = target_job.get("next_run_at")
            if en and not nxt and (target_job.get("trigger") or {}).get("type") in ("interval", "cron"):
                nxt = scheduler_singleton._compute_following_run(target_job["trigger"])
            upd = scheduler_singleton.db.upsert_scheduled_job(
                job_id=jid,
                job_type=target_job["job_type"],
                title=target_job["title"],
                owner_user_id=target_job["owner_user_id"],
                cron_or_run_at=target_job["cron_or_run_at"],
                trigger=target_job["trigger"],
                action=target_job["action"],
                notify_channel=target_job["notify_channel"],
                quiet_hours=target_job["quiet_hours"],
                one_shot=target_job["one_shot"],
                enabled=en,
                status="active" if en else "paused",
                next_run_at=nxt,
            )
            return {"status": "ok", "job": upd}
        if op == "run_now":
            res = await scheduler_singleton.run_job_now(jid)
            return {"status": "ok", "job_id": jid, "run_result": res}
        if op == "update":
            new_title = str(args.get("title") or target_job["title"]).strip()
            new_trig, new_act = _build_schedule_trigger_and_action(
                args,
                dev=dev,
                base_trigger=target_job["trigger"],
                base_action=target_job["action"],
            )
            new_ch = str(args.get("notify_channel") if args.get("notify_channel") is not None else target_job["notify_channel"])
            new_qh = str(args.get("quiet_hours") if args.get("quiet_hours") is not None else target_job["quiet_hours"])
            upd = await scheduler_singleton.create_job(
                job_id=jid,
                title=new_title,
                trigger=new_trig,
                action=new_act,
                owner_user_id=str(args.get("owner_user_id") or target_job["owner_user_id"]),
                notify_channel=new_ch,
                quiet_hours=new_qh,
                one_shot=target_job["one_shot"],
                enabled=target_job["enabled"],
            )
            return {"status": "ok", "job": upd}
        return {"status": "error", "error": f"Unknown schedule_manage operation: {op}"}

