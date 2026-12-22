"""Interactive Telegram Search Wizard (Constructor) for travel_search & shop_search.

Behavior:
- Skips automatically for concrete queries, scheduled jobs (`sched_`), or non-Telegram channels.
- For broad/ambiguous queries in Telegram, sends ONE compact card with 1-3 parameter groups
  as inline toggle buttons (checkbox/radio with live `✅` updates via editMessageReplyMarkup).
- Always includes both `🔍 Искать с выбранным` and `🚀 Искать сразу как есть` buttons.
"""
from __future__ import annotations

import json
import logging
import re as _re
import time
import uuid
from typing import Any, Dict, List, Optional

import aiohttp

logger = logging.getLogger("search_wizard")

_KV_KEY = "search_wizards_v1"
_TTL_S = 24 * 3600
_MAX_WIZARDS = 30

_SKIP_MARKERS = ("ищи сразу", "без вопросов", "как есть", "не спрашивай", "не уточняй", "сразу ищи")
_BROAD_SHOP_WORDS = ("подбери", "посоветуй", "выбрать", "какую", "какой", "какие", "лучший", "лучшую", "хороший", "хорошую")


def _load_wizards(db: Any) -> Dict[str, Dict[str, Any]]:
    raw = db.get_kv(_KV_KEY, {}) if db else {}
    if not isinstance(raw, dict):
        return {}
    now = time.time()
    return {
        k: v for k, v in raw.items()
        if isinstance(v, dict) and (now - float(v.get("created_at") or 0)) < _TTL_S
    }


def _save_wizards(db: Any, wizards: Dict[str, Dict[str, Any]]) -> None:
    if not db:
        return
    if len(wizards) > _MAX_WIZARDS:
        ordered = sorted(wizards.items(), key=lambda kv: float(kv[1].get("created_at") or 0))
        wizards = dict(ordered[-_MAX_WIZARDS:])
    db.set_kv(_KV_KEY, wizards)


def _detect_date_range_anomaly(query: str) -> str:
    """Detect inverted date ranges like 'с 27.02 по 8.02' and return a warning hint."""
    low = (query or "").lower()
    m = _re.search(r"(\d{1,2})[./](\d{1,2})\s*(?:по|до|-|—|–)\s*(\d{1,2})[./](\d{1,2})", low)
    if not m:
        return ""
    try:
        d1, m1, d2, m2 = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    except ValueError:
        return ""
    if not (1 <= m1 <= 12 and 1 <= m2 <= 12 and 1 <= d1 <= 31 and 1 <= d2 <= 31):
        return ""
    if (m2, d2) < (m1, d1) and not (m1 == 12 and m2 == 1):
        next_m = (m1 % 12) + 1
        return (
            f"ОБНАРУЖЕНА ОПЕЧАТКА В ДАТАХ: указано {d1:02d}.{m1:02d} — {d2:02d}.{m2:02d} "
            f"(вторая дата раньше первой!). ОБЯЗАТЕЛЬНО уточни кнопками: "
            f"['с {d1:02d}.{m1:02d} по {d2:02d}.{next_m:02d}', 'весь месяц']."
        )
    return ""


def _is_obviously_concrete(kind: str, query: str) -> bool:
    low = (query or "").lower().strip()
    if not low or any(m in low for m in _SKIP_MARKERS):
        return True
    has_price = bool(_re.search(r"(\d[\d\s]{2,}\s*(?:₽|руб|р\b|тыс|к\b|k\b)|до\s*\d+)", low))
    if kind == "travel":
        has_date = bool(_re.search(r"(\d{1,2}[./-]\d{1,2}|\d{4}-\d{2}-\d{2}|27[- ]?(?:го|е)|январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр|ноябр|декабр)", low))
        has_detail = bool(_re.search(r"(ноч|дн[ея]|зв[её]зд|\d\*|все включено|всё включено|\bai\b|\buai\b|бухт|макади|сахл)", low))
        if has_date and (has_price or has_detail):
            return True
        return False
    # shop
    has_broad = any(w in low for w in _BROAD_SHOP_WORDS)
    words = [w for w in low.split() if len(w) >= 2]
    if not has_broad and (has_price or len(words) >= 5):
        return True
    return False


def _build_wizard_keyboard(wid: str, state: Dict[str, Any], db: Any) -> Dict[str, Any]:
    from tg_actions import action_manager

    selected: Dict[str, List[str]] = state.get("selected") or {}
    chat_id = str(state.get("chat_id") or "")
    speaker = str(state.get("speaker") or "family")
    rows: List[List[Dict[str, Any]]] = []
    for g in state.get("groups") or []:
        gid = str(g.get("id") or "")
        opts = [str(x).strip() for x in (g.get("options") or []) if str(x).strip()][:3]
        if not gid or not opts:
            continue
        cur_sel = selected.get(gid) or []
        row: List[Dict[str, Any]] = []
        for opt in opts:
            prefix = "✅ " if opt in cur_sel else ""
            row.append({
                "text": f"{prefix}{opt}"[:40],
                "action_type": "wizard_toggle",
                "payload": {"wid": wid, "gid": gid, "opt": opt, "one_shot": False},
            })
        rows.append(row)

    rows.append([
        {
            "text": "🔍 Искать с выбранным",
            "action_type": "wizard_run",
            "payload": {"wid": wid, "as_is": False},
        },
        {
            "text": "🚀 Искать сразу как есть",
            "action_type": "wizard_run",
            "payload": {"wid": wid, "as_is": True},
        },
    ])
    return action_manager.build_keyboard(
        rows,
        owner_user_id=speaker,
        chat_id=chat_id,
        ttl_hours=24,
        db=db,
    )


async def maybe_start_search_wizard(
    *,
    kind: str,
    query: str,
    hist_text: str,
    db: Any,
    ha_api: Any,
    options: Dict[str, Any],
    dev: Optional[Dict[str, Any]] = None,
    speaker: str = "",
    extra_probe_info: str = "",
) -> Optional[Dict[str, Any]]:
    mac = str((dev or {}).get("mac") or "").strip()
    if not mac.startswith("tg_") or mac.startswith("sched_") or (dev or {}).get("skip_wizard"):
        return None
    low_q = (query or "").lower().strip()
    if not low_q or any(m in low_q for m in _SKIP_MARKERS):
        return None

    date_anomaly = _detect_date_range_anomaly(query) if kind == "travel" else ""
    if kind != "travel":
        if _is_obviously_concrete(kind, query):
            return None
        if hist_text and hist_text != "(история пуста)":
            # In an ongoing reply chain with context, don't annoy user with a wizard unless very vague
            if len((query or "").split()) >= 4:
                return None

    try:
        from big_models import big_model_pool_singleton
        from travel_pipeline import _pick_light_model
    except ImportError:
        from .big_models import big_model_pool_singleton
        from .travel_pipeline import _pick_light_model

    if kind == "travel":
        hist_block = f"\nИстория треда:\n{hist_text[:1500]}\n" if hist_text and hist_text != "(история пуста)" else ""
        anomaly_block = f"\n⚠️ {date_anomaly}\n" if date_anomaly else ""
        prompt = (
            f"Ты умный Шаг 0 (проверка перед запуском) для подбора туров.\n"
            f"{hist_block}"
            f"Текущий запрос пользователя: {query}\n"
            f"{anomaly_block}\n"
            f"ПРАВИЛА:\n"
            f"1. Дефолты НЕ спрашивать: вылет Москва, прямой рейс, 2 взрослых, AI для Египта/Турции/ОАЭ.\n"
            f"2. Спрашивай (`need_wizard: true`, 1–3 группы, по 2–3 коротких варианта до 24 символов) ТОЛЬКО если:\n"
            f"   - есть опечатка или противоречие (например, кривые даты или конфликт старого бюджета со списком дорогих отелей);\n"
            f"   - ИЛИ не хватает ключевых параметров (направление, даты, бюджет или пожелания).\n"
            f"3. Если всё понятно и однозначно — верни `{{\"need_wizard\": false}}`.\n\n"
            f"Верни СТРОГО валидный JSON без markdown:\n"
            f"{{\"need_wizard\": true, \"intro\": \"1 короткое предложение\", \"groups\": ["
            f"{{\"id\": \"g1\", \"title\": \"Уточнение\", \"multi\": false, \"options\": [\"вариант 1\", \"вариант 2\"]}}"
            f"]}}"
        )
    elif kind == "cian":
        hist_block = f"\nИстория треда:\n{hist_text[:1500]}\n" if hist_text and hist_text != "(история пуста)" else ""
        extra_block = f"\nПравила провайдера:\n{extra_probe_info[:1500]}\n" if extra_probe_info else ""
        prompt = (
            f"Ты умный Шаг 0 (проверка перед запуском) для подбора недвижимости на Циан.\n"
            f"{hist_block}{extra_block}"
            f"Текущий запрос пользователя: {query}\n\n"
            f"Реши, нужно ли уточнить 1–3 важных параметра (покупка/аренда, бюджет, комнаты, район, апартаменты/1 этаж).\n"
            f"- Если запрос уже достаточно конкретный — верни `{{\"need_wizard\": false}}`.\n"
            f"- Если широкий — верни СТРОГО валидный JSON без markdown (по 2–3 коротких варианта до 22 символов):\n"
            f"{{\"need_wizard\": true, \"intro\": \"1 короткое предложение\", \"groups\": ["
            f"{{\"id\": \"g1\", \"title\": \"Бюджет\", \"multi\": false, \"options\": [\"до 15 млн\", \"до 25 млн\", \"до 40 млн\"]}}"
            f"]}}"
        )
    else:
        domain_hint = (
            f"Умный подбор через MCP-провайдер ({kind[6:]}). Опирайся на правила провайдера ниже."
            if kind.startswith("smart:")
            else "Подбор товара на маркетплейсах. Полезные группы: бюджет, ключевая фишка/характеристика, площадка (РФ или AliExpress)."
        )
        hist_block = f"\nИстория треда:\n{hist_text[:1200]}\n" if hist_text and hist_text != "(история пуста)" else ""
        extra_block = f"\nДанные справочника/правила провайдера:\n{extra_probe_info[:1500]}\n" if extra_probe_info else ""
        prompt = (
            f"Ты умный конструктор подбора. {domain_hint}\n"
            f"{hist_block}{extra_block}"
            f"Запрос пользователя: {query}\n\n"
            f"Реши, нужно ли уточнить 1–3 важных параметра перед запуском тяжёлого поиска.\n"
            f"- Если запрос уже достаточно конкретный — верни `{{\"need_wizard\": false}}`.\n"
            f"- Если широкий — верни СТРОГО валидный JSON без markdown с 1–3 группами (по 2–3 коротких варианта в каждой, до 20 символов на кнопку):\n"
            f"{{\"need_wizard\": true, \"intro\": \"1 короткое предложение\", \"groups\": ["
            f"{{\"id\": \"g1\", \"title\": \"Бюджет\", \"multi\": false, \"options\": [\"до 150к\", \"до 200к\", \"до 250к\"]}}"
            f"]}}"
        )
    res = await big_model_pool_singleton.run_text_task(
        prompt,
        options,
        preferred_model=_pick_light_model(options),
        enable_google_search=False,
    )
    if not res.get("success") or not (res.get("text") or "").strip():
        return None
    raw = res["text"].strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1]
        if raw.endswith("```"):
            raw = raw[:-3].strip()
    try:
        data = json.loads(raw)
    except Exception:
        m = _re.search(r"\{.*\}", raw, _re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except Exception:
            return None
    if not isinstance(data, dict) or not data.get("need_wizard"):
        return None
    groups = [g for g in (data.get("groups") or []) if isinstance(g, dict) and g.get("options")][:3]
    if not groups:
        return None

    chat_id = mac[3:] if len(mac) > 3 else "family"
    wid = uuid.uuid4().hex[:8]
    intro = str(data.get("intro") or "Уточним пару параметров перед поиском?").strip()
    state: Dict[str, Any] = {
        "wid": wid,
        "kind": kind,
        "query": query,
        "groups": groups,
        "selected": {},
        "chat_id": chat_id,
        "speaker": speaker or "family",
        "created_at": time.time(),
    }
    wizards = _load_wizards(db)
    wizards[wid] = state
    _save_wizards(db, wizards)

    kb = _build_wizard_keyboard(wid, state, db)
    lines = [f"🧩 <b>Конструктор подбора</b>\n{intro}"]
    for g in groups:
        opts_preview = " / ".join(str(x) for x in (g.get("options") or [])[:3])
        lines.append(f"• <b>{g.get('title') or 'Параметр'}:</b> {opts_preview}")
    lines.append("\nОтметь нужное кнопками или сразу жми <b>«Искать сразу как есть»</b>.")
    text_html = "\n".join(lines)

    try:
        from plugins.telegram_bot import TelegramBotPlugin
    except ImportError:
        from .plugins.telegram_bot import TelegramBotPlugin
    tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
    if not (tg_prov and tg_prov.get("enabled")):
        return None
    tg_res = await TelegramBotPlugin.send_message(
        db=db,
        provider=tg_prov,
        ha_api=ha_api,
        target=chat_id,
        text=text_html,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=kb,
        reply_to_msg_id=(dev or {}).get("tg_msg_id"),
    )
    if tg_res.get("status") != "ok":
        return None
    return {
        "status": "ok",
        "wizard_sent": True,
        "sent_to_telegram": True,
        "card_sent_in_same_chat": True,
        "instruction": (
            "Карточка-конструктор с кнопками уточнения уже отправлена в этот Telegram-чат. "
            "Кратко (1 предложение) предложи выбрать параметры кнопками или нажать «Искать сразу как есть»."
        ),
    }


async def handle_wizard_toggle(payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
    db = ctx.get("db")
    wid = str(payload.get("wid") or "").strip()
    gid = str(payload.get("gid") or "").strip()
    opt = str(payload.get("opt") or "").strip()
    if not (db and wid and gid and opt):
        return ""
    wizards = _load_wizards(db)
    state = wizards.get(wid)
    if not state:
        return "Конструктор устарел"

    group = next((g for g in (state.get("groups") or []) if str(g.get("id")) == gid), None)
    is_multi = bool(group.get("multi")) if group else False
    selected = dict(state.get("selected") or {})
    cur = list(selected.get(gid) or [])
    if is_multi:
        if opt in cur:
            cur.remove(opt)
        else:
            cur.append(opt)
    else:
        cur = [] if opt in cur else [opt]
    selected[gid] = cur
    state["selected"] = selected
    wizards[wid] = state
    _save_wizards(db, wizards)

    bot_token = str(ctx.get("bot_token") or "")
    chat_id = str(ctx.get("chat_id") or state.get("chat_id") or "")
    message_id = ctx.get("message_id")
    if bot_token and chat_id and message_id:
        kb = _build_wizard_keyboard(wid, state, db)
        url = f"https://api.telegram.org/bot{bot_token}/editMessageReplyMarkup"
        try:
            async with aiohttp.ClientSession() as sess:
                await sess.post(
                    url,
                    json={"chat_id": chat_id, "message_id": int(message_id), "reply_markup": kb},
                    timeout=aiohttp.ClientTimeout(total=10),
                )
        except Exception as e:
            logger.debug(f"[WIZARD] editMessageReplyMarkup failed: {e}")
    return ""


async def handle_wizard_run(payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
    db = ctx.get("db")
    ha_api = ctx.get("ha_api")
    wid = str(payload.get("wid") or "").strip()
    as_is = bool(payload.get("as_is"))
    if not (db and wid):
        return "Конструктор устарел"
    wizards = _load_wizards(db)
    state = wizards.get(wid)
    if not state:
        return "Конструктор устарел"

    base_q = str(state.get("query") or "").strip()
    chosen: List[str] = []
    if not as_is:
        for g in state.get("groups") or []:
            gid = str(g.get("id") or "")
            for v in (state.get("selected") or {}).get(gid) or []:
                chosen.append(str(v))
    final_query = f"{base_q} ({', '.join(chosen)})" if chosen else base_q

    chat_id = str(ctx.get("chat_id") or state.get("chat_id") or "family")
    speaker = str(state.get("speaker") or "family")
    kind = str(state.get("kind") or "travel")
    message_id = ctx.get("message_id")

    try:
        from config import get_options
    except ImportError:
        from .config import get_options
    opts = get_options()

    try:
        from plugins.telegram_bot import TelegramBotPlugin
    except ImportError:
        from .plugins.telegram_bot import TelegramBotPlugin
    tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
    if tg_prov and tg_prov.get("enabled"):
        await TelegramBotPlugin.send_message(
            db=db,
            provider=tg_prov,
            ha_api=ha_api,
            target=chat_id,
            text=f"🧭 Запускаю подбор: <i>{final_query}</i>...",
            parse_mode="HTML",
            reply_to_msg_id=int(message_id) if message_id else None,
        )

    dev = {
        "mac": f"tg_{chat_id}",
        "name": "Telegram",
        "area_name": "",
        "skip_wizard": True,
        "tg_msg_id": int(message_id) if message_id else None,
    }
    if kind == "shop":
        from shop_pipeline import run_shop_agent
        await run_shop_agent(query=final_query, db=db, ha_api=ha_api, options=opts, dev=dev, speaker=speaker)
    elif kind == "cian":
        from cian_pipeline import run_cian_agent
        await run_cian_agent(query=final_query, db=db, ha_api=ha_api, options=opts, dev=dev, speaker=speaker)
    elif kind.startswith("smart:"):
        from smart_search_engine import run_smart_search
        await run_smart_search(provider_id=kind[6:], query=final_query, db=db, ha_api=ha_api, options=opts, dev=dev, speaker=speaker)
    else:
        from travel_pipeline import run_travel_agent
        await run_travel_agent(query=final_query, db=db, ha_api=ha_api, options=opts, dev=dev, speaker=speaker)
    return ""
