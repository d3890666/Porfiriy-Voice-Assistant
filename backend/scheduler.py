from __future__ import annotations

import asyncio
import datetime
import json
import logging
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

try:
    from .audio_utils import get_earcon_pcm
    from .big_models import big_model_pool_singleton
    from .db import PorfiriyDB, db_singleton
    from .plugin_registry import plugin_registry_singleton
    from .plugins.telegram_bot import TelegramBotPlugin
except ImportError:
    from audio_utils import get_earcon_pcm
    from big_models import big_model_pool_singleton
    from db import PorfiriyDB, db_singleton
    from plugin_registry import plugin_registry_singleton
    from plugins.telegram_bot import TelegramBotPlugin

logger = logging.getLogger("scheduler")

_DOW_MAP = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}


def _parse_cron_field(expr: str, min_v: int, max_v: int, is_dow: bool = False) -> Set[int]:
    """Парсит одно поле 5-польного cron-выражения."""
    out: Set[int] = set()
    for part in expr.split(","):
        p = part.strip().lower()
        if not p:
            raise ValueError(f"Empty cron part in '{expr}'")
        step = 1
        if "/" in p:
            base, step_s = p.split("/", 1)
            step = int(step_s)
            if step <= 0:
                raise ValueError(f"Invalid cron step in '{expr}'")
        else:
            base = p

        if base == "*":
            lo, hi = min_v, max_v
        elif "-" in base:
            lo_s, hi_s = base.split("-", 1)
            lo = _DOW_MAP[lo_s] if is_dow and lo_s in _DOW_MAP else int(lo_s)
            hi = _DOW_MAP[hi_s] if is_dow and hi_s in _DOW_MAP else int(hi_s)
        else:
            val = _DOW_MAP[base] if is_dow and base in _DOW_MAP else int(base)
            lo = hi = val

        if is_dow:
            if lo == 7:
                lo = 0
            if hi == 7:
                hi = 0
            if lo <= hi:
                vals = range(lo, hi + 1, step)
            else:
                vals = [v % 7 for v in range(lo, hi + 8, step)]
            for v in vals:
                if min_v <= v <= max_v:
                    out.add(v)
        else:
            if lo < min_v or hi > max_v or lo > hi:
                raise ValueError(f"Cron value out of range [{min_v}..{max_v}]: '{p}'")
            out.update(range(lo, hi + 1, step))

    if not out:
        raise ValueError(f"Empty cron set for '{expr}'")
    return out


def compute_next_cron_utc(expr: str, after_utc: Optional[datetime.datetime] = None) -> datetime.datetime:
    """Вычисляет следующее срабатывание 5-польного cron в локальной TZ, возвращает UTC datetime."""
    fields = (expr or "").strip().split()
    if len(fields) != 5:
        raise ValueError("Cron должен содержать ровно 5 полей: '<мин> <час> <день> <месяц> <день_недели>'")

    minutes = _parse_cron_field(fields[0], 0, 59)
    hours = _parse_cron_field(fields[1], 0, 23)
    doms = _parse_cron_field(fields[2], 1, 31)
    months = _parse_cron_field(fields[3], 1, 12)
    dows = _parse_cron_field(fields[4], 0, 7, is_dow=True)

    dom_wild = fields[2].strip() == "*"
    dow_wild = fields[4].strip() == "*"

    now_utc = after_utc or datetime.datetime.now(datetime.timezone.utc)
    local_tz = datetime.datetime.now().astimezone().tzinfo
    cand = now_utc.astimezone(local_tz).replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)

    for _ in range(366 * 24 * 60):
        if cand.month not in months:
            # Перескакиваем на 1 число следующего месяца
            if cand.month == 12:
                cand = cand.replace(year=cand.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cand = cand.replace(month=cand.month + 1, day=1, hour=0, minute=0)
            continue

        # Стандартный cron: в Python Monday=0..Sunday=6 -> cron Sunday=0..Saturday=6
        cron_dow = (cand.weekday() + 1) % 7
        if dom_wild and dow_wild:
            day_ok = True
        elif dom_wild:
            day_ok = cron_dow in dows
        elif dow_wild:
            day_ok = cand.day in doms
        else:
            day_ok = (cand.day in doms) or (cron_dow in dows)

        if not day_ok:
            cand = (cand + datetime.timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cand.hour not in hours:
            cand = (cand + datetime.timedelta(hours=1)).replace(minute=0)
            continue
        if cand.minute not in minutes:
            cand += datetime.timedelta(minutes=1)
            continue
        return cand.astimezone(datetime.timezone.utc)

    raise ValueError(f"Cron expression '{expr}' has no trigger within 366 days")


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime.datetime]:
    s = (raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        local_tz = datetime.datetime.now().astimezone().tzinfo
        dt = dt.replace(tzinfo=local_tz)
    return dt.astimezone(datetime.timezone.utc)


def _parse_user_run_at_utc(raw: Optional[str]) -> Optional[datetime.datetime]:
    """Парсит run_at от модели/пользователя: всегда трактует naive и ошибочно дописанный 'Z' как локальное время сервера."""
    s = (raw or "").strip()
    if not s:
        return None
    local_tz = datetime.datetime.now().astimezone().tzinfo
    if s.endswith("Z"):
        s = s[:-1]
    elif s.endswith("+00:00"):
        s = s[:-6]
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=local_tz)
    return dt.astimezone(datetime.timezone.utc)


def format_iso_local(raw: Optional[str]) -> Optional[str]:
    """Форматирует ISO UTC строку в локальное время сервера (для ответов модели без UTC-путаницы)."""
    dt = _parse_iso_utc(raw)
    if dt is None:
        return raw
    dt_local = dt.astimezone()
    tz_name = dt_local.strftime("%Z") or dt_local.strftime("%z")
    return f"{dt_local.strftime('%Y-%m-%d %H:%M:%S')} {tz_name}"


def _is_in_quiet_hours(quiet_hours: str, now_local: Optional[datetime.datetime] = None) -> bool:
    qh = (quiet_hours or "").strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", qh)
    if not m:
        return False
    h1, m1, h2, m2 = map(int, m.groups())
    if not (0 <= h1 <= 23 and 0 <= h2 <= 23 and 0 <= m1 <= 59 and 0 <= m2 <= 59):
        return False
    cur = now_local or datetime.datetime.now().astimezone()
    cur_min = cur.hour * 60 + cur.minute
    start_min = h1 * 60 + m1
    end_min = h2 * 60 + m2
    if start_min <= end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def _matches_ha_trigger(trig: Dict[str, Any], new_state: str, old_state: str = "") -> Tuple[bool, bool]:
    """Проверяет срабатывание HA-триггера (above/below или to_state/from_state). Возвращает (matches_now, is_rising_edge)."""
    above = trig.get("above")
    below = trig.get("below")
    if above is not None or below is not None:
        try:
            val = float(new_state)
        except (ValueError, TypeError):
            return False, False
        matches_now = (above is None or val > float(above)) and (below is None or val < float(below))
        if not matches_now:
            return False, False
        try:
            prev_val = float(old_state)
            prev_matched = (above is None or prev_val > float(above)) and (below is None or prev_val < float(below))
        except (ValueError, TypeError):
            prev_matched = False
        return True, not prev_matched

    to_target = str(trig.get("to_state") or "").strip()
    from_target = str(trig.get("from_state") or "").strip()
    matches_now = bool(to_target) and (new_state == to_target)
    is_rising_edge = matches_now and (not from_target or old_state == from_target)
    return matches_now, is_rising_edge


def _format_minutes_ru(mins: int) -> str:
    m = abs(int(mins))
    if m <= 0:
        return "меньше минуты"
    if m % 100 in (11, 12, 13, 14):
        return f"{m} минут"
    if m % 10 == 1:
        return f"{m} минуту"
    if m % 10 in (2, 3, 4):
        return f"{m} минуты"
    return f"{m} минут"


def _scale_pcm16(pcm: bytes, factor: float) -> bytes:
    if not pcm or factor >= 0.99:
        return pcm
    f = max(0.05, min(1.0, float(factor)))
    from audio_utils import scale_pcm16
    return scale_pcm16(pcm, f)


async def _fetch_moscow_transport_arrivals(ha_api: Any, stop: str, route: str = "") -> Dict[str, Any]:
    if not ha_api:
        return {"error": "Home Assistant API недоступен", "arrivals": []}
    s = (stop or "").strip()
    r = (route or "").strip()
    service_data: Dict[str, Any] = {}
    if s.startswith("sensor."):
        service_data["entity_id"] = s
    elif s:
        service_data["stop_name"] = s
    if r:
        service_data["route"] = r
    try:
        res = await ha_api.call_service_ws("moscow_transport", "get_arrivals", service_data, return_response=True)
        if isinstance(res, dict) and isinstance(res.get("response"), dict):
            res = res["response"]
        if not isinstance(res, dict):
            return {"error": "Некорректный ответ moscow_transport.get_arrivals", "arrivals": []}
        return res
    except Exception as e:
        return {"error": str(e), "arrivals": []}


class SchedulerEngine:
    """Универсальный персистентный планировщик задач (SQLite, HA events, direct_tool + ai_prompt)."""

    def __init__(self) -> None:
        self.db: PorfiriyDB = db_singleton
        self.ha_api: Any = None
        self.tool_executor: Any = None
        self.device_manager: Any = None
        self.options_callback: Optional[Callable[[], Dict[str, Any]]] = None

        self._loop_task: Optional[asyncio.Task] = None
        self._running_jobs: Set[str] = set()
        self._ha_hold_tasks: Dict[str, asyncio.Task] = {}
        self._chrome_sem = asyncio.Semaphore(1)
        self._stop_event = asyncio.Event()

    def configure(
        self,
        *,
        ha_api: Any,
        tool_executor: Any,
        device_manager: Any = None,
        options_callback: Optional[Callable[[], Dict[str, Any]]] = None,
        db: Optional[PorfiriyDB] = None,
    ) -> None:
        if db is not None:
            self.db = db
        self.ha_api = ha_api
        self.tool_executor = tool_executor
        self.device_manager = device_manager
        self.options_callback = options_callback

    async def start(self) -> None:
        if self._loop_task and not self._loop_task.done():
            return
        self._stop_event.clear()
        await self._reconcile_on_startup()
        self._loop_task = asyncio.create_task(self._tick_loop(), name="porfiriy_scheduler_loop")
        logger.info("[SCHEDULER] Started persistent scheduler engine")

    def stop(self) -> None:
        self._stop_event.set()
        if self._loop_task and not self._loop_task.done():
            self._loop_task.cancel()
        for t in list(self._ha_hold_tasks.values()):
            t.cancel()
        self._ha_hold_tasks.clear()

    # ------------------------------------------------------------------ #
    # Валидация и вычисление next_run_at (Fail-Fast)
    # ------------------------------------------------------------------ #
    def validate_and_prepare(
        self,
        *,
        trigger: Dict[str, Any],
        action: Dict[str, Any],
        owner_user_id: str = "family",
        notify_channel: str = "",
        quiet_hours: str = "",
        one_shot: Optional[bool] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], str, Optional[str], bool]:
        """Валидирует trigger и action до записи в БД. Возвращает (trigger, action, cron_or_run_at, next_run_at, one_shot)."""
        if not isinstance(trigger, dict):
            raise ValueError("trigger должен быть JSON-объектом")
        if not isinstance(action, dict):
            raise ValueError("action должен быть JSON-объектом")

        trig = dict(trigger)
        act = dict(action)
        t_type = str(trig.get("type") or "").strip().lower()
        a_type = str(act.get("type") or "").strip().lower()

        if a_type not in ("direct_tool", "ai_prompt"):
            raise ValueError("action.type должен быть 'direct_tool' или 'ai_prompt'")

        if a_type == "direct_tool":
            tool_name = str(act.get("tool") or "").strip()
            if not tool_name:
                raise ValueError("Для action.type='direct_tool' обязательно поле action.tool")
            args = act.get("args")
            if args is not None and not isinstance(args, dict):
                raise ValueError("action.args должен быть словарём")
            act["args"] = dict(args or {})
            if tool_name == "call_ha_service":
                if not act["args"].get("domain") or not act["args"].get("service"):
                    raise ValueError("Для call_ha_service обязательны args.domain и args.service")
            elif tool_name == "send_to_telegram":
                if not act["args"].get("text"):
                    raise ValueError("Для send_to_telegram обязательно args.text")
                if not act["args"].get("target"):
                    act["args"]["target"] = owner_user_id or "family"
            elif tool_name == "voice_announce":
                if not act["args"].get("text"):
                    raise ValueError("Для voice_announce обязательно args.text")
        else:
            if not str(act.get("prompt") or "").strip():
                raise ValueError("Для action.type='ai_prompt' обязательно непустое поле action.prompt")
            allowed = act.get("allowed_tools") or []
            if isinstance(allowed, str):
                allowed = [x.strip() for x in allowed.split(",") if x.strip()]
            act["allowed_tools"] = list(allowed)

        if quiet_hours and not re.fullmatch(r"\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}", quiet_hours.strip()):
            raise ValueError("quiet_hours должен быть в формате 'HH:MM-HH:MM', например '23:00-08:00'")

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        uses_marketplace = (
            a_type == "ai_prompt"
            and any(
                t in ("compare_prices", "compare_verify_offer") or t.startswith(("ozon_", "avito_", "wb_", "dns_", "citilink_", "lamoda_"))
                for t in act.get("allowed_tools", [])
            )
        )

        resolved_one_shot = bool(one_shot) if one_shot is not None else (t_type == "once")
        cron_or_run_at = ""
        next_run_iso: Optional[str] = None

        if t_type == "once":
            delay_s = trig.get("delay_seconds")
            if delay_s is not None and str(delay_s).strip() != "":
                sec = int(delay_s)
                if sec <= 0 or sec > 30 * 86400:
                    raise ValueError("trigger.delay_seconds должен быть от 1 до 2592000 (30 дней)")
                run_dt = now_utc + datetime.timedelta(seconds=sec)
            else:
                run_dt = _parse_user_run_at_utc(str(trig.get("run_at") or ""))
                if not run_dt:
                    raise ValueError("Для trigger.type='once' укажите delay_seconds или ISO-время run_at")
                if (now_utc - run_dt).total_seconds() > 60:
                    raise ValueError("Время срабатывания run_at уже в прошлом")
            next_run_iso = run_dt.replace(microsecond=0).isoformat()
            trig["run_at"] = next_run_iso
            cron_or_run_at = next_run_iso
            if one_shot is None:
                resolved_one_shot = True

        elif t_type == "interval":
            every_min = int(trig.get("every_minutes") or 0)
            if every_min < 1 or every_min > 43200:
                raise ValueError("trigger.every_minutes должен быть от 1 до 43200")
            if uses_marketplace and every_min < 60:
                raise ValueError("Для задач маркетплейсов минимальный интервал — 60 минут (защита от антибота)")
            if a_type == "ai_prompt" and every_min < 15:
                raise ValueError("Для ai_prompt задач минимальный интервал — 15 минут")
            jitter_min = max(0, min(60, int(trig.get("jitter_minutes") or 0)))
            trig["every_minutes"] = every_min
            trig["jitter_minutes"] = jitter_min
            jitter_s = random.randint(0, jitter_min * 60) if jitter_min > 0 else 0
            next_dt = now_utc + datetime.timedelta(minutes=every_min, seconds=jitter_s)
            next_run_iso = next_dt.replace(microsecond=0).isoformat()
            cron_or_run_at = f"every {every_min}m"

        elif t_type == "cron":
            expr = str(trig.get("expr") or "").strip()
            next_dt = compute_next_cron_utc(expr, after_utc=now_utc)
            trig["expr"] = expr
            next_run_iso = next_dt.replace(microsecond=0).isoformat()
            cron_or_run_at = expr

        elif t_type == "ha_event":
            eid = str(trig.get("entity_id") or "").strip()
            to_st = str(trig.get("to_state") or "").strip()
            above_v = trig.get("above")
            below_v = trig.get("below")
            if not eid or "." not in eid:
                raise ValueError("Для trigger.type='ha_event' укажите корректный entity_id (например, person.denis)")
            if not to_st and above_v is None and below_v is None:
                raise ValueError("Для trigger.type='ha_event' укажите to_state или пороги above/below")
            trig["entity_id"] = eid
            if to_st:
                trig["to_state"] = to_st
            if above_v is not None:
                trig["above"] = float(above_v)
            if below_v is not None:
                trig["below"] = float(below_v)
            if trig.get("attribute"):
                trig["attribute"] = str(trig["attribute"]).strip()
            trig["for_seconds"] = max(0, min(86400, int(trig.get("for_seconds") or 0)))
            trig["cooldown_seconds"] = max(0, min(86400, int(trig.get("cooldown_seconds") or 300)))
            if to_st:
                cron_or_run_at = f"{eid}->{to_st}"
            else:
                parts = []
                if above_v is not None:
                    parts.append(f">{trig['above']}")
                if below_v is not None:
                    parts.append(f"<{trig['below']}")
                cron_or_run_at = f"{eid}({','.join(parts)})"
            next_run_iso = None
        else:
            raise ValueError("trigger.type должен быть одним из: 'once', 'interval', 'cron', 'ha_event'")

        raw_conds = trig.get("conditions")
        if raw_conds is not None:
            if not isinstance(raw_conds, list) or len(raw_conds) > 5:
                raise ValueError("trigger.conditions должен быть списком (макс. 5 условий)")
            clean_conds: List[Dict[str, Any]] = []
            for c in raw_conds:
                if not isinstance(c, dict):
                    raise ValueError("Каждое условие в trigger.conditions должно быть объектом")
                ctype = str(c.get("type") or "").strip().lower()
                if ctype == "ha_state":
                    ceid = str(c.get("entity_id") or "").strip()
                    if not ceid or "." not in ceid or (c.get("state") is None and c.get("not_state") is None):
                        raise ValueError("Условие ha_state требует entity_id и state/not_state")
                    clean_conds.append({k: v for k, v in c.items() if k in ("type", "entity_id", "state", "not_state")})
                elif ctype == "weekdays":
                    days = c.get("days")
                    if not isinstance(days, list) or not all(isinstance(d, int) and 0 <= d <= 7 for d in days):
                        raise ValueError("Условие weekdays требует список days из целых 0..7")
                    clean_conds.append({"type": "weekdays", "days": days})
                elif ctype == "time_window":
                    f_hm, t_hm = str(c.get("from") or "").strip(), str(c.get("to") or "").strip()
                    if not re.fullmatch(r"\d{1,2}:\d{2}", f_hm) or not re.fullmatch(r"\d{1,2}:\d{2}", t_hm):
                        raise ValueError("Условие time_window требует 'from' и 'to' в формате HH:MM")
                    clean_conds.append({"type": "time_window", "from": f_hm, "to": t_hm})
                else:
                    raise ValueError(f"Неизвестный тип условия: '{ctype}'")
            trig["conditions"] = clean_conds

        return trig, act, cron_or_run_at, next_run_iso, resolved_one_shot

    def _compute_following_run(self, trigger: Dict[str, Any], from_utc: Optional[datetime.datetime] = None) -> Optional[str]:
        now_utc = from_utc or datetime.datetime.now(datetime.timezone.utc)
        t_type = str(trigger.get("type") or "").lower()
        if t_type == "interval":
            every_min = max(1, int(trigger.get("every_minutes") or 60))
            jitter_min = max(0, min(60, int(trigger.get("jitter_minutes") or 0)))
            jitter_s = random.randint(0, jitter_min * 60) if jitter_min > 0 else 0
            return (now_utc + datetime.timedelta(minutes=every_min, seconds=jitter_s)).replace(microsecond=0).isoformat()
        if t_type == "cron":
            expr = str(trigger.get("expr") or "").strip()
            if expr:
                return compute_next_cron_utc(expr, after_utc=now_utc).replace(microsecond=0).isoformat()
        return None

    # ------------------------------------------------------------------ #
    # CRUD & управление задачами
    # ------------------------------------------------------------------ #
    async def create_job(
        self,
        *,
        title: str,
        trigger: Dict[str, Any],
        action: Dict[str, Any],
        owner_user_id: str = "family",
        notify_channel: str = "",
        quiet_hours: str = "",
        one_shot: Optional[bool] = None,
        job_id: Optional[str] = None,
        enabled: bool = True,
    ) -> Dict[str, Any]:
        # Доп. проверка HA entity_id если ha_api доступен
        if str(trigger.get("type") or "").lower() == "ha_event" and self.ha_api:
            eid = str(trigger.get("entity_id") or "").strip()
            st = await self.ha_api.get_entity_state(eid)
            if not st:
                raise ValueError(f"Сущность '{eid}' не найдена в Home Assistant")

        trig, act, cron_or_run_at, next_run_iso, resolved_one_shot = self.validate_and_prepare(
            trigger=trigger,
            action=action,
            owner_user_id=owner_user_id,
            notify_channel=notify_channel,
            quiet_hours=quiet_hours,
            one_shot=one_shot,
        )
        job_type = f"{trig.get('type')}:{act.get('type')}"
        job = self.db.upsert_scheduled_job(
            job_id=job_id,
            job_type=job_type,
            title=(title or cron_or_run_at).strip()[:160],
            owner_user_id=owner_user_id,
            cron_or_run_at=cron_or_run_at,
            trigger=trig,
            action=act,
            notify_channel=notify_channel.strip(),
            quiet_hours=quiet_hours.strip(),
            one_shot=resolved_one_shot,
            enabled=enabled,
            status="active",
            next_run_at=next_run_iso,
        )
        logger.info(f"[SCHEDULER] Created job {job['id']} '{job['title']}' ({job_type}, next={job.get('next_run_at')})")
        return job

    def find_jobs_by_query(self, query: str) -> List[Dict[str, Any]]:
        q = (query or "").strip().lower()
        jobs = self.db.list_scheduled_jobs()
        if not q:
            return jobs
        exact = [j for j in jobs if j["id"].lower() == q]
        if exact:
            return exact
        return [
            j for j in jobs
            if q in (j.get("title") or "").lower()
            or q in json.dumps(j.get("action") or {}, ensure_ascii=False).lower()
            or q in (j.get("cron_or_run_at") or "").lower()
        ]

    # ------------------------------------------------------------------ #
    # Misfire recovery & Тикер
    # ------------------------------------------------------------------ #
    async def _reconcile_on_startup(self) -> None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        try:
            from cluster_manager import cluster_manager_singleton
            is_primary = cluster_manager_singleton.is_primary()
        except Exception:
            is_primary = True
        jobs = self.db.list_scheduled_jobs(enabled_only=True, status="active")
        for job in jobs:
            if job.get("sync_scope") == "shared" and not is_primary:
                continue
            trig = job.get("trigger") or {}
            t_type = str(trig.get("type") or "").lower()
            next_dt = _parse_iso_utc(job.get("next_run_at"))
            if not next_dt:
                continue
            if next_dt < now_utc:
                overdue_s = (now_utc - next_dt).total_seconds()
                if t_type == "once":
                    if overdue_s > 15 * 60:
                        self.db.record_job_run(
                            job["id"],
                            status="missed",
                            summary=f"Пропущено из-за простоя ({int(overdue_s // 60)} мин)",
                            error="Misfire > 15m",
                            next_run_at=None,
                            new_status="missed",
                            enabled=False,
                        )
                        await self._deliver_notification(
                            job,
                            html_text=f"⏰ <b>Пропущена задача:</b> {job['title']}\n<i>Сервер был выключен дольше 15 минут.</i>",
                            voice_text="",
                        )
                elif t_type in ("interval", "cron"):
                    new_next = self._compute_following_run(trig, from_utc=now_utc)
                    self.db.upsert_scheduled_job(
                        job_id=job["id"],
                        job_type=job["job_type"],
                        title=job["title"],
                        owner_user_id=job["owner_user_id"],
                        cron_or_run_at=job["cron_or_run_at"],
                        trigger=trig,
                        action=job["action"],
                        notify_channel=job["notify_channel"],
                        quiet_hours=job["quiet_hours"],
                        one_shot=job["one_shot"],
                        enabled=True,
                        status="active",
                        next_run_at=new_next,
                    )

    async def _tick_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                now_utc = datetime.datetime.now(datetime.timezone.utc)
                try:
                    from cluster_manager import cluster_manager_singleton
                    is_primary = cluster_manager_singleton.is_primary()
                except Exception:
                    is_primary = True
                due = []
                for job in self.db.list_scheduled_jobs(enabled_only=True, status="active"):
                    if job.get("sync_scope") == "shared" and not is_primary:
                        continue
                    if job["id"] in self._running_jobs:
                        continue
                    next_dt = _parse_iso_utc(job.get("next_run_at"))
                    if next_dt and next_dt <= now_utc:
                        due.append(job)

                for job in due:
                    self._running_jobs.add(job["id"])
                    asyncio.create_task(self._run_job_safe(job, reason="schedule"))
            except Exception as e:
                logger.warning(f"[SCHEDULER] Tick error: {e}")

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------ #
    # Обработка событий Home Assistant (ha_event + for_seconds)
    # ------------------------------------------------------------------ #
    async def on_ha_state_changed(self, entity_id: str, new_state: str, old_state: str) -> None:
        if not entity_id:
            return
        jobs = self.db.list_scheduled_jobs(enabled_only=True, status="active")
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        for job in jobs:
            trig = job.get("trigger") or {}
            if str(trig.get("type") or "").lower() != "ha_event":
                continue
            if str(trig.get("entity_id") or "").strip() != entity_id:
                continue

            for_s = int(trig.get("for_seconds") or 0)
            cooldown_s = int(trig.get("cooldown_seconds") or 300)
            jid = job["id"]

            matches_now, is_rising_edge = _matches_ha_trigger(trig, new_state, old_state)
            if matches_now and is_rising_edge:
                last_dt = _parse_iso_utc(job.get("last_run_at"))
                if cooldown_s > 0 and last_dt and (now_utc - last_dt).total_seconds() < cooldown_s:
                    continue
                old_task = self._ha_hold_tasks.pop(jid, None)
                if old_task and not old_task.done():
                    old_task.cancel()

                async def _delayed_fire(captured_job: Dict[str, Any], wait_s: int, target_eid: str, cap_trig: Dict[str, Any]):
                    try:
                        if wait_s > 0:
                            await asyncio.sleep(wait_s)
                        if self.ha_api and wait_s > 0:
                            cur = await self.ha_api.get_entity_state(target_eid)
                            if isinstance(cur, dict):
                                attr_name = str(cap_trig.get("attribute") or "").strip()
                                cur_val = (cur.get("attributes") or {}).get(attr_name) if attr_name else cur.get("state")
                                still_ok, _ = _matches_ha_trigger(cap_trig, str(cur_val if cur_val is not None else ""), "")
                                if not still_ok:
                                    return
                        if captured_job["id"] not in self._running_jobs:
                            self._running_jobs.add(captured_job["id"])
                            await self._run_job_safe(captured_job, reason="ha_event")
                    except asyncio.CancelledError:
                        logger.info(f"[SCHEDULER] Hold timer cancelled for {captured_job['id']} ({target_eid} left trigger)")
                    finally:
                        self._ha_hold_tasks.pop(captured_job["id"], None)

                self._ha_hold_tasks[jid] = asyncio.create_task(_delayed_fire(job, for_s, entity_id, trig))
            elif not matches_now:
                pending = self._ha_hold_tasks.pop(jid, None)
                if pending and not pending.done():
                    pending.cancel()

    # ------------------------------------------------------------------ #
    # Выполнение задачи + изоляция ошибок + доставка
    # ------------------------------------------------------------------ #
    async def run_job_now(self, job_id: str) -> Dict[str, Any]:
        job = self.db.get_scheduled_job(job_id)
        if not job:
            return {"status": "error", "error": f"Задача '{job_id}' не найдена"}
        if job["id"] in self._running_jobs:
            return {"status": "error", "error": "Задача уже выполняется"}
        self._running_jobs.add(job["id"])
        return await self._run_job_safe(job, reason="manual")

    async def _check_conditions(self, job: Dict[str, Any]) -> Tuple[bool, str]:
        conditions = (job.get("trigger") or {}).get("conditions") or []
        if not conditions:
            return True, ""
        now_local = datetime.datetime.now().astimezone()
        for cond in conditions:
            ctype = str(cond.get("type") or "").strip().lower()
            if ctype == "weekdays":
                days = {7 if d == 0 else int(d) for d in (cond.get("days") or [])}
                if now_local.isoweekday() not in days:
                    return False, f"день недели {now_local.isoweekday()} не в {sorted(days)}"
            elif ctype == "time_window":
                win = f"{cond.get('from')}-{cond.get('to')}"
                if not _is_in_time_window(win, now_local):
                    return False, f"вне окна {win}"
            elif ctype == "ha_state":
                if self.ha_api:
                    eid = str(cond.get("entity_id") or "").strip()
                    st = await self.ha_api.get_entity_state(eid)
                    cur = str(st.get("state") or "") if isinstance(st, dict) else ""
                    if cond.get("state") is not None and cur != str(cond["state"]):
                        return False, f"{eid}=='{cur}' != '{cond['state']}'"
                    if cond.get("not_state") is not None and cur == str(cond["not_state"]):
                        return False, f"{eid}=='{cur}' == not_state"
        return True, ""

    async def _run_job_safe(self, job: Dict[str, Any], *, reason: str = "schedule") -> Dict[str, Any]:
        jid = job["id"]
        t0 = time.monotonic()
        trig = job.get("trigger") or {}
        act = job.get("action") or {}
        a_type = str(act.get("type") or "").lower()
        t_type = str(trig.get("type") or "").lower()
        if a_type == "ai_prompt":
            timeout_s = 150.0
        elif a_type == "direct_tool" and str(act.get("tool") or "") == "refresh_big_models_pool":
            timeout_s = 180.0
        else:
            timeout_s = 45.0

        try:
            if reason != "manual":
                cond_ok, cond_reason = await self._check_conditions(job)
                if not cond_ok:
                    next_run = self._compute_following_run(trig) if t_type in ("interval", "cron") else None
                    self.db.record_job_run(
                        jid,
                        status="skipped",
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        summary=f"Пропущено по условию: {cond_reason}"[:240],
                        next_run_at=next_run,
                        new_status="active" if not job.get("one_shot") else "completed",
                        enabled=not bool(job.get("one_shot")),
                    )
                    logger.info(f"[SCHEDULER] Job {jid} skipped by condition: {cond_reason}")
                    return {"status": "skipped", "reason": cond_reason}

            result = await asyncio.wait_for(self._execute_action(job), timeout=timeout_s)
            dur_ms = int((time.monotonic() - t0) * 1000)

            done = bool(result.get("done")) or (bool(job.get("one_shot")) and reason != "manual")
            if reason == "manual" and not bool(result.get("done")) and t_type in ("interval", "cron"):
                next_run = job.get("next_run_at")
            elif done:
                next_run = None
            elif t_type == "once":
                next_run = None if reason != "manual" else job.get("next_run_at")
            else:
                next_run = self._compute_following_run(trig)

            new_status = "completed" if done else "active"
            new_enabled = False if done else True

            if result.get("notify"):
                await self._deliver_notification(
                    job,
                    html_text=str(result.get("message_html") or result.get("summary") or "").strip(),
                    voice_text=str(result.get("message_voice") or "").strip(),
                )

            self.db.record_job_run(
                jid,
                status="ok",
                duration_ms=dur_ms,
                summary=str(result.get("summary") or "Выполнено")[:300],
                next_state=result.get("next_state"),
                next_run_at=next_run,
                new_status=new_status,
                consecutive_errors=0,
                enabled=new_enabled,
            )
            logger.info(f"[SCHEDULER] Job {jid} '{job['title']}' OK ({dur_ms} ms, reason={reason})")
            return {"status": "ok", "duration_ms": dur_ms, **result}

        except Exception as e:
            dur_ms = int((time.monotonic() - t0) * 1000)
            err_txt = str(e) or type(e).__name__
            errs = int(job.get("consecutive_errors") or 0) + 1
            logger.warning(f"[SCHEDULER] Job {jid} '{job['title']}' FAILED ({errs}/5): {err_txt}")

            if errs >= 5:
                self.db.record_job_run(
                    jid,
                    status="error",
                    duration_ms=dur_ms,
                    error=err_txt,
                    next_run_at=None,
                    new_status="paused_error",
                    consecutive_errors=errs,
                    enabled=False,
                )
                await self._deliver_notification(
                    job,
                    html_text=(
                        f"⚠️ <b>Задача поставлена на паузу после 5 сбоев:</b> {job['title']}\n"
                        f"<code>{err_txt[:220]}</code>"
                    ),
                    voice_text="",
                )
            else:
                backoff_min = 10 if errs <= 2 else 30
                retry_next = (
                    datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=backoff_min)
                ).replace(microsecond=0).isoformat() if t_type in ("interval", "cron") else None
                new_st = "error" if t_type == "once" else "active"
                new_en = False if t_type == "once" else True
                self.db.record_job_run(
                    jid,
                    status="error",
                    duration_ms=dur_ms,
                    error=err_txt,
                    next_run_at=retry_next,
                    new_status=new_st,
                    consecutive_errors=errs,
                    enabled=new_en,
                )
            return {"status": "error", "error": err_txt, "consecutive_errors": errs}
        finally:
            self._running_jobs.discard(jid)

    async def _execute_action(self, job: Dict[str, Any]) -> Dict[str, Any]:
        act = job.get("action") or {}
        a_type = str(act.get("type") or "").lower()
        opts = self.options_callback() if self.options_callback else {}

        if a_type == "direct_tool":
            tool_name = str(act.get("tool") or "").strip()
            args = dict(act.get("args") or {})

            if tool_name == "alarm_chime":
                mac = str(args.get("mac") or "").strip()
                label = str(args.get("label") or job.get("title") or "Таймер").strip()
                rang = False
                if self.device_manager and mac:
                    ws = self.device_manager.active_sockets.get(mac)
                    if ws and not getattr(ws, "closed", False):
                        opts = self.options_callback() if self.options_callback else {}
                        try:
                            try:
                                from quiet_mode import quiet_mode_singleton
                            except ImportError:
                                from .quiet_mode import quiet_mode_singleton
                            in_quiet = _is_in_quiet_hours(job.get("quiet_hours") or "") or quiet_mode_singleton.is_active(opts)
                        except Exception:
                            in_quiet = _is_in_quiet_hours(job.get("quiet_hours") or "")
                        try:
                            from audio_utils import compute_response_voice_gain, compute_earcon_volume
                        except ImportError:
                            from .audio_utils import compute_response_voice_gain, compute_earcon_volume
                        dev_cfg = (
                            self.device_manager.get_device_config(mac)
                            if hasattr(self.device_manager, "get_device_config")
                            else (getattr(self.device_manager, "devices", {}) or {}).get(mac, {})
                        )
                        base_gain = compute_response_voice_gain(-28.0, dev_cfg, opts, in_quiet)
                        chime_vol = compute_earcon_volume(base_gain, dev_cfg, opts, in_quiet)
                        if chime_vol <= 0.0:
                            chime_vol = min(0.12, float((dev_cfg or {}).get("speaker_volume") or 0.12))
                        chime = get_earcon_pcm("smarthome", "apple_homepod", sample_rate=24000, volume=chime_vol)
                        if chime:
                            for _ in range(3):
                                await ws.send(chime)
                                await asyncio.sleep(0.45)
                            await ws.send(json.dumps({"type": "turn_complete"}))
                            rang = True
                return {
                    "notify": not rang,
                    "message_html": f"⏰ <b>Таймер сработал:</b> {label}",
                    "summary": f"Будильник '{label}' ({'сигнал на колонку' if rang else 'в Telegram'})",
                    "done": job.get("one_shot", True),
                }

            if tool_name == "voice_announce":
                text = str(args.get("text") or "").strip()
                return {
                    "notify": True,
                    "message_html": f"🔔 <b>{job['title']}</b>\n{text}",
                    "message_voice": text,
                    "summary": f"Голосовое напоминание: {text[:80]}",
                    "done": job.get("one_shot", True),
                }

            if tool_name == "bus_watch_tick":
                state = dict(job.get("state") or {})
                stop = str(state.get("stop") or args.get("stop") or "").strip()
                route = str(state.get("route") or args.get("route") or "").strip()
                lead_minutes = max(1, min(30, int(state.get("lead_minutes") or args.get("lead_minutes") or 4)))
                expires_at = str(state.get("expires_at") or "").strip()
                now_utc = datetime.datetime.now(datetime.timezone.utc)
                if not expires_at:
                    expires_at = (now_utc + datetime.timedelta(minutes=30)).replace(microsecond=0).isoformat()
                    state["expires_at"] = expires_at
                if expires_at:
                    try:
                        exp_dt = datetime.datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                        if exp_dt.tzinfo is None:
                            exp_dt = exp_dt.replace(tzinfo=datetime.timezone.utc)
                        if now_utc >= exp_dt:
                            return {"notify": False, "summary": "Время отслеживания автобуса истекло", "done": True}
                    except Exception:
                        pass

                data = await _fetch_moscow_transport_arrivals(self.ha_api, stop, route)
                if data.get("error"):
                    return {"notify": False, "summary": f"Ошибка опроса: {data['error']}", "done": False}

                arrivals = data.get("arrivals") or []
                stop_name = str(data.get("stop_name") or state.get("stop_name") or stop)
                mins: Optional[int] = None
                if arrivals and arrivals[0].get("minutes") is not None:
                    try:
                        mins = int(arrivals[0]["minutes"])
                    except Exception:
                        mins = None
                route_label = str(route or (arrivals[0].get("route") if arrivals else "") or "транспорт")

                if state.get("skip_until_above"):
                    if mins is not None and mins > lead_minutes:
                        state["skip_until_above"] = False
                    else:
                        return {
                            "notify": False,
                            "next_state": state,
                            "summary": f"{route_label}: пропускаем уходящий ({mins} мин)",
                            "done": False,
                        }

                if mins is not None and mins <= lead_minutes:
                    next_mins: List[int] = []
                    for a in arrivals[1:3]:
                        if a.get("minutes") is not None:
                            try:
                                next_mins.append(int(a["minutes"]))
                            except Exception:
                                pass
                    next_voice = ""
                    if len(next_mins) == 1:
                        next_voice = f" Следующий через {_format_minutes_ru(next_mins[0])}."
                    elif len(next_mins) >= 2:
                        next_voice = f" Следующие через {next_mins[0]} и {_format_minutes_ru(next_mins[1])}."
                    voice_text = (
                        f"Автобус {route_label} уже подъезжает, пора выходить.{next_voice}"
                        if mins <= 0
                        else f"Автобус {route_label} через {_format_minutes_ru(mins)}, пора выходить.{next_voice}"
                    )
                    next_hint = ""
                    if len(arrivals) > 1:
                        next_vals = [f"{a.get('minutes')} мин" for a in arrivals[1:3] if a.get("minutes") is not None]
                        if next_vals:
                            next_hint = f"\nСледующие: {', '.join(next_vals)}"
                    html_text = f"🚌 <b>Автобус {route_label}</b> ({stop_name})\nПрибытие через <b>{mins} мин</b> — пора выходить!{next_hint}"
                    state["skip_until_above"] = True
                    state["last_alert_at"] = now_utc.isoformat()
                    return {
                        "notify": True,
                        "message_html": html_text,
                        "message_voice": voice_text,
                        "next_state": state,
                        "summary": f"Оповещение: {route_label} через {mins} мин",
                        "done": False,
                    }

                return {
                    "notify": False,
                    "next_state": state,
                    "summary": f"{route_label}: через {mins} мин (ждём <= {lead_minutes})" if mins is not None else f"{route_label}: пока нет данных",
                    "done": False,
                }

            if tool_name == "send_to_telegram":
                tg_prov = self.db.get_provider("builtin.telegram_bot", mask_secrets=False)
                if not tg_prov or not tg_prov.get("enabled"):
                    raise RuntimeError("Провайдер builtin.telegram_bot отключён")
                target = str(args.get("target") or job.get("owner_user_id") or "family").strip()
                text = str(args.get("text") or "").strip()
                title = str(args.get("title") or "").strip()
                res = await TelegramBotPlugin.send_message(
                    db=self.db,
                    provider=tg_prov,
                    ha_api=self.ha_api,
                    target=target,
                    text=text,
                    title=title,
                    parse_mode="HTML" if ("<b>" in text or "<a " in text) else "",
                )
                if res.get("status") != "ok":
                    raise RuntimeError(res.get("error") or "Ошибка отправки в Telegram")
                return {
                    "notify": False,
                    "summary": f"Отправлено в Telegram ({target}): {text[:80]}",
                    "done": job.get("one_shot", False),
                }

            if not self.tool_executor:
                raise RuntimeError("ToolExecutor не подключён к планировщику")
            res = await self.tool_executor.execute(tool_name, args, opts)
            if isinstance(res, dict) and res.get("status") == "error":
                raise RuntimeError(res.get("error") or f"Ошибка инструмента {tool_name}")
            return {
                "notify": False,
                "summary": f"{tool_name}({json.dumps(args, ensure_ascii=False)[:120]}) -> ok",
                "done": job.get("one_shot", False),
            }

        # Универсальный ai_prompt через единую точку входа 2-модельного пайплайна (PorfiriyKernel: Gemini Live -> CapabilityRegistry / BigModelPool)
        from kernel import PorfiriyKernel, TurnRequest

        prompt = str(act.get("prompt") or "").strip()
        allowed_tools = list(act.get("allowed_tools") or [])
        prev_state = job.get("state") or {}
        owner_uid = str(job.get("owner_user_id") or "family").strip()

        sched_ctx = (
            "### SCHEDULED BACKGROUND TASK (ПЛАНИРОВЩИК ПОРФИРИЯ):\n"
            f"- Задача: {job.get('title') or job.get('id')}\n"
            f"- Прошлое состояние (state_json): {json.dumps(prev_state, ensure_ascii=False)}\n"
            "- Выполни необходимые инструменты. Если условие уведомления НЕ выполнилось (например, цена не упала или новых важных событий нет), "
            "начни итоговый ответ строго с маркера [NO_NOTIFY] и кратко укажи причину. "
            "Если нужно уведомить пользователя — дай готовый содержательный ответ на русском (цены и числа цифрами)."
        )
        kernel = PorfiriyKernel(
            ha_api=self.ha_api,
            tool_executor=self.tool_executor,
            options_callback=getattr(self, "options_callback", None),
        )
        turn_started_iso = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
        k_res = await kernel.run_turn(
            TurnRequest(
                channel="scheduler_ai",
                user_text=prompt,
                device={"mac": f"sched_{job.get('id')}", "name": "Планировщик", "area_name": ""},
                speaker_user_id=owner_uid if owner_uid != "family" else None,
                speaker_verified=True,
                extra_context=sched_ctx,
                allowed_tools=set(allowed_tools) if allowed_tools else None,
                chrome_semaphore=self._chrome_sem,
                apply_russian_itn=True,
            ),
            options=opts,
        )
        if k_res.status != "ok":
            raise RuntimeError(k_res.error or "PorfiriyKernel scheduled turn failed")

        reply = (k_res.reply_text or "").strip()
        no_notify = reply.startswith("[NO_NOTIFY]")
        clean_reply = reply[len("[NO_NOTIFY]"):].strip() if no_notify else reply
        should_notify = bool(clean_reply) and not no_notify
        final_html = clean_reply
        if should_notify:
            try:
                _db = getattr(self, "db", None)
                if _db is None:
                    from db import db_singleton as _db
                rich = _db.find_rich_result(device_mac=f"sched_{job.get('id')}", ttl_hours=1)
                if (
                    isinstance(rich, dict)
                    and rich.get("html_text")
                    and str(rich.get("created_at") or "") >= turn_started_iso
                ):
                    final_html = str(rich["html_text"]).strip()
            except Exception as e_rich:
                logger.debug(f"[SCHEDULER] rich_result lookup skipped: {e_rich}")
        next_state = dict(prev_state)
        next_state["last_reply_preview"] = clean_reply[:300]
        return {
            "notify": should_notify,
            "message_html": final_html,
            "message_voice": clean_reply[:280],
            "next_state": next_state,
            "done": bool(job.get("one_shot", False)),
            "summary": (clean_reply or "Выполнено без уведомления")[:240],
        }

    async def _call_scheduler_tool(self, tool_name: str, args: Dict[str, Any], opts: Dict[str, Any]) -> Any:
        if not self.tool_executor:
            return {"status": "error", "error": "ToolExecutor unavailable"}
        is_marketplace = tool_name in ("compare_prices", "compare_verify_offer") or tool_name.startswith(
            ("ozon_", "avito_", "wb_", "yandex_", "dns_", "citilink_", "lamoda_")
        )
        if is_marketplace:
            async with self._chrome_sem:
                return await self.tool_executor.execute(tool_name, args, opts)
        return await self.tool_executor.execute(tool_name, args, opts)

    @staticmethod
    def _describe_allowed_tools(allowed: List[str]) -> str:
        builtins = {
            "get_ha_state": "get_ha_state(entity_id) -> текущее состояние/атрибуты сущности Home Assistant",
            "call_ha_service": "call_ha_service(domain, service, entity_id?, parameters?) -> управление Home Assistant",
            "web_search": "web_search(query) -> быстрый поиск в интернете",
        }
        lines: List[str] = []
        active_specs = {s["name"]: s for s in plugin_registry_singleton.get_active_tool_specs()} if plugin_registry_singleton else {}
        names = allowed or (list(builtins.keys()) + list(active_specs.keys()))
        for name in names:
            if name in builtins:
                lines.append(f"- {builtins[name]}")
            elif name in active_specs:
                spec = active_specs[name]
                desc = (spec.get("description") or "").splitlines()[0][:140]
                props = list(((spec.get("parameters") or {}).get("properties") or {}).keys())
                lines.append(f"- {name}({', '.join(props)}): {desc}")
        return "\n".join(lines) if lines else "(инструменты не заданы)"

    @staticmethod
    def _extract_json_object(raw: str) -> Dict[str, Any]:
        txt = (raw or "").strip()
        if txt.startswith("```"):
            txt = txt.split("\n", 1)[-1]
            if txt.endswith("```"):
                txt = txt[:-3].strip()
        try:
            obj = json.loads(txt)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        m = re.search(r"\{[\s\S]*\}", txt)
        if m:
            try:
                obj = json.loads(m.group(0))
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass
        raise ValueError(f"LLM вернула невалидный JSON: {txt[:180]}")

    async def _deliver_notification(
        self,
        job: Dict[str, Any],
        *,
        html_text: str = "",
        voice_text: str = "",
    ) -> None:
        try:
            try:
                from quiet_mode import quiet_mode_singleton
            except ImportError:
                from .quiet_mode import quiet_mode_singleton
            global_quiet = quiet_mode_singleton.is_active()
        except Exception:
            global_quiet = False
        in_quiet = _is_in_quiet_hours(job.get("quiet_hours") or "") or global_quiet
        channel = (job.get("notify_channel") or "").strip().lower()
        owner = (job.get("owner_user_id") or "family").strip().lower()

        allow_in_quiet = bool(((job.get("action") or {}).get("args") or {}).get("allow_in_quiet", False))
        wants_voice = bool(voice_text) and (
            channel in ("voice", "tg_and_voice") or channel.startswith(("voice:", "tg_and_voice:"))
        )
        wants_tg = bool(html_text) and (
            channel == "" or channel.startswith("tg_") or channel.startswith("tg_and_voice")
        )

        if wants_voice and in_quiet and not allow_in_quiet:
            logger.info(f"[SCHEDULER] Voice suppressed by quiet mode for job {job['id']}")
            if not wants_tg:
                wants_tg = True
                if not html_text:
                    html_text = f"🔇 <b>{job.get('title') or 'Напоминание'}</b>\n{voice_text}"

        if wants_tg and html_text:
            tg_prov = self.db.get_provider("builtin.telegram_bot", mask_secrets=False)
            if tg_prov and tg_prov.get("enabled"):
                target = owner
                if channel.startswith("tg_") and not channel.startswith("tg_and_voice"):
                    target = channel[3:] or owner
                elif channel == "tg_family":
                    target = "family"
                await TelegramBotPlugin.send_message(
                    db=self.db,
                    provider=tg_prov,
                    ha_api=self.ha_api,
                    target=target,
                    text=html_text,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    disable_notification=in_quiet,
                )

        if wants_voice and (not in_quiet or allow_in_quiet) and self.device_manager:
            room_filter = channel.split(":", 1)[1].strip().lower() if ":" in channel else ""
            targets = []
            for mac, ws in list(getattr(self.device_manager, "active_sockets", {}).items()):
                if str(mac).startswith("tg_") or not ws or getattr(ws, "closed", False):
                    continue
                if room_filter:
                    dev_info = (getattr(self.device_manager, "devices", {}) or {}).get(mac, {})
                    hay = f"{mac} {dev_info.get('name', '')} {dev_info.get('room', '')}".lower()
                    if room_filter not in hay:
                        continue
                targets.append((mac, ws))

            if targets:
                opts = self.options_callback() if self.options_callback else {}
                try:
                    try:
                        from phrase_manager import phrase_manager_singleton
                        from audio_utils import compute_response_voice_gain
                    except ImportError:
                        from .phrase_manager import phrase_manager_singleton
                        from .audio_utils import compute_response_voice_gain
                    pcm = await phrase_manager_singleton.synthesize_text(voice_text, opts)
                    if pcm:
                        chunk_size = 4096
                        for mac, ws in targets:
                            try:
                                dev_cfg = (
                                    self.device_manager.get_device_config(mac)
                                    if hasattr(self.device_manager, "get_device_config")
                                    else (getattr(self.device_manager, "devices", {}) or {}).get(mac, {})
                                )
                                gain = compute_response_voice_gain(-28.0, dev_cfg, opts, in_quiet)
                                if in_quiet and allow_in_quiet and gain <= 0.0:
                                    gain = min(0.12, float((dev_cfg or {}).get("speaker_volume") or 0.12))
                                dev_pcm = _scale_pcm16(pcm, gain) if gain < 0.99 else pcm
                                for i in range(0, len(dev_pcm), chunk_size):
                                    await ws.send(dev_pcm[i : i + chunk_size])
                                    await asyncio.sleep(0.04)
                                await ws.send(json.dumps({"type": "turn_complete"}))
                                logger.info(f"[SCHEDULER] Delivered voice notification for job {job['id']} to {mac} (gain={gain:.2f})")
                            except Exception as e_ws:
                                logger.warning(f"[SCHEDULER] Failed to send voice to {mac}: {e_ws}")
                except Exception as e_syn:
                    logger.warning(f"[SCHEDULER] Voice synthesis failed for job {job['id']}: {e_syn}")


    async def manage_bus_watch(
        self,
        *,
        action: str,
        stop: str = "",
        route: str = "",
        lead_minutes: int = 4,
        duration_minutes: int = 30,
        allow_in_quiet: bool = True,
        owner_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        act_name = (action or "status").strip().lower()
        stop_q = (stop or "").strip()
        route_q = (route or "").strip()
        all_jobs = self.db.list_scheduled_jobs(enabled_only=False) if self.db else []
        bus_jobs = [
            j for j in all_jobs
            if (j.get("action") or {}).get("type") == "direct_tool"
            and (j.get("action") or {}).get("tool") == "bus_watch_tick"
        ]

        if act_name == "status":
            active = []
            for j in bus_jobs:
                if not j.get("enabled"):
                    continue
                st = j.get("state") or {}
                args = (j.get("action") or {}).get("args") or {}
                active.append({
                    "job_id": j["id"],
                    "stop": st.get("stop") or args.get("stop") or "",
                    "stop_name": st.get("stop_name") or args.get("stop_name") or "",
                    "route": st.get("route") or args.get("route") or "",
                    "lead_minutes": st.get("lead_minutes") or args.get("lead_minutes") or 4,
                    "expires_at": st.get("expires_at") or "",
                    "last_summary": j.get("last_summary") or "",
                })
            return {"status": "ok", "active_count": len(active), "watchers": active}

        if act_name == "stop":
            stopped = 0
            for j in bus_jobs:
                if not j.get("enabled"):
                    continue
                st = j.get("state") or {}
                args = (j.get("action") or {}).get("args") or {}
                j_route = str(st.get("route") or args.get("route") or "").strip()
                j_stop = str(st.get("stop") or args.get("stop") or "").strip()
                if route_q and j_route != route_q:
                    continue
                if stop_q and stop_q.lower() not in j_stop.lower() and stop_q.lower() not in str(st.get("stop_name") or "").lower():
                    continue
                self.db.upsert_scheduled_job(
                    job_id=j["id"],
                    job_type=j.get("job_type") or "interval:direct_tool",
                    title=j["title"],
                    owner_user_id=j.get("owner_user_id"),
                    trigger=j["trigger"],
                    action=j["action"],
                    cron_or_run_at=j.get("cron_or_run_at") or "",
                    next_run_at=None,
                    enabled=False,
                    status="paused",
                    notify_channel=j.get("notify_channel") or "tg_and_voice",
                    quiet_hours=j.get("quiet_hours") or "",
                    one_shot=bool(j.get("one_shot", False)),
                    state=st,
                )
                stopped += 1
            return {"status": "ok", "stopped_count": stopped}

        now_utc = datetime.datetime.now(datetime.timezone.utc)

        if act_name == "start":
            if not stop_q:
                return {"status": "error", "error": "Укажите остановку (stop: entity_id или название)."}
            lead_m = max(1, min(30, int(lead_minutes or 4)))
            dur_m = max(5, min(180, int(duration_minutes or 30)))

            for j in bus_jobs:
                if not j.get("enabled"):
                    continue
                st = j.get("state") or {}
                args = (j.get("action") or {}).get("args") or {}
                if str(st.get("stop") or args.get("stop") or "") == stop_q and str(st.get("route") or args.get("route") or "") == route_q:
                    self.db.upsert_scheduled_job(
                        job_id=j["id"],
                        job_type=j.get("job_type") or "interval:direct_tool",
                        title=j["title"],
                        owner_user_id=j.get("owner_user_id"),
                        trigger=j["trigger"],
                        action=j["action"],
                        cron_or_run_at=j.get("cron_or_run_at") or "",
                        next_run_at=None,
                        enabled=False,
                        status="paused",
                        notify_channel=j.get("notify_channel") or "tg_and_voice",
                        quiet_hours=j.get("quiet_hours") or "",
                        one_shot=bool(j.get("one_shot", False)),
                        state=st,
                    )

            data = await _fetch_moscow_transport_arrivals(self.ha_api, stop_q, route_q)
            if data.get("error"):
                return {"status": "error", "error": data["error"]}
            arrivals = data.get("arrivals") or []
            stop_name = str(data.get("stop_name") or stop_q)
            first_min: Optional[int] = None
            if arrivals and arrivals[0].get("minutes") is not None:
                try:
                    first_min = int(arrivals[0]["minutes"])
                except Exception:
                    first_min = None
            already_due = first_min is not None and first_min <= lead_m
            expires_iso = (now_utc + datetime.timedelta(minutes=dur_m)).replace(microsecond=0).isoformat()

            job = await self.create_job(
                title=f"Автобус {route_q or 'любой'} ({stop_name})",
                trigger={"type": "interval", "every_minutes": 1},
                action={
                    "type": "direct_tool",
                    "tool": "bus_watch_tick",
                    "args": {
                        "stop": stop_q,
                        "stop_name": stop_name,
                        "route": route_q,
                        "lead_minutes": lead_m,
                        "allow_in_quiet": bool(allow_in_quiet),
                    },
                },
                owner_user_id=owner_user_id,
                notify_channel="tg_and_voice",
                one_shot=False,
            )
            init_state = {
                "stop": stop_q,
                "stop_name": stop_name,
                "route": route_q,
                "lead_minutes": lead_m,
                "expires_at": expires_iso,
                "skip_until_above": already_due,
                "allow_in_quiet": bool(allow_in_quiet),
            }
            self.db.upsert_scheduled_job(
                job_id=job["id"],
                job_type=job.get("job_type") or "interval:direct_tool",
                title=job["title"],
                owner_user_id=job.get("owner_user_id"),
                trigger=job["trigger"],
                action=job["action"],
                cron_or_run_at=job.get("cron_or_run_at") or "",
                next_run_at=job.get("next_run_at"),
                enabled=True,
                status="active",
                notify_channel=job.get("notify_channel") or "tg_and_voice",
                quiet_hours=job.get("quiet_hours") or "",
                one_shot=False,
                state=init_state,
            )
            return {
                "status": "ok",
                "job_id": job["id"],
                "stop_name": stop_name,
                "route": route_q,
                "lead_minutes": lead_m,
                "duration_minutes": dur_m,
                "current_minutes": first_min,
                "already_due": already_due,
                "arrivals": arrivals[:4],
                "summary": data.get("summary") or "",
            }

        if act_name == "extend":
            candidates = []
            for j in bus_jobs:
                st = j.get("state") or {}
                args = (j.get("action") or {}).get("args") or {}
                if route_q and str(st.get("route") or args.get("route") or "") != route_q:
                    continue
                if stop_q and stop_q.lower() not in str(st.get("stop") or args.get("stop") or "").lower() and stop_q.lower() not in str(st.get("stop_name") or "").lower():
                    continue
                candidates.append(j)
            if not candidates:
                return {"status": "error", "error": "Нет недавнего отслеживания автобуса для продления."}
            candidates.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
            job = candidates[0]
            st = dict(job.get("state") or {})
            args = dict((job.get("action") or {}).get("args") or {})
            j_stop = str(st.get("stop") or args.get("stop") or "").strip()
            j_route = str(st.get("route") or args.get("route") or "").strip()
            lead_m = max(1, min(30, int(lead_minutes or st.get("lead_minutes") or args.get("lead_minutes") or 4)))
            dur_m = max(5, min(180, int(duration_minutes or 30)))

            data = await _fetch_moscow_transport_arrivals(self.ha_api, j_stop, j_route)
            if data.get("error"):
                return {"status": "error", "error": data["error"]}
            arrivals = data.get("arrivals") or []
            stop_name = str(data.get("stop_name") or st.get("stop_name") or j_stop)
            first_min: Optional[int] = None
            if arrivals and arrivals[0].get("minutes") is not None:
                try:
                    first_min = int(arrivals[0]["minutes"])
                except Exception:
                    first_min = None
            skip_departing = first_min is not None and first_min <= lead_m
            expires_iso = (now_utc + datetime.timedelta(minutes=dur_m)).replace(microsecond=0).isoformat()
            next_run_iso = (now_utc + datetime.timedelta(minutes=1)).replace(microsecond=0).isoformat()

            st.update({
                "stop": j_stop,
                "stop_name": stop_name,
                "route": j_route,
                "lead_minutes": lead_m,
                "expires_at": expires_iso,
                "skip_until_above": skip_departing,
            })
            self.db.upsert_scheduled_job(
                job_id=job["id"],
                job_type=job.get("job_type") or "interval:direct_tool",
                title=job["title"],
                owner_user_id=job.get("owner_user_id"),
                trigger=job["trigger"],
                action=job["action"],
                cron_or_run_at=job.get("cron_or_run_at") or "",
                next_run_at=next_run_iso,
                enabled=True,
                status="active",
                notify_channel=job.get("notify_channel") or "tg_and_voice",
                quiet_hours=job.get("quiet_hours") or "",
                one_shot=False,
                state=st,
            )
            return {
                "status": "ok",
                "job_id": job["id"],
                "stop_name": stop_name,
                "route": j_route,
                "lead_minutes": lead_m,
                "extended_minutes": dur_m,
                "skipping_departing": skip_departing,
                "current_minutes": first_min,
                "arrivals": arrivals[:4],
                "summary": data.get("summary") or "",
            }

        return {"status": "error", "error": f"Неизвестное действие bus_watch: {action}"}


scheduler_singleton = SchedulerEngine()
