"""3-stage cross-source personal search pipeline (`personal_search`) across Mail IMAP, Telegram, and MAX.

Flow:
1. Stage 1 — Lightweight JSON Planner (1 fast flash-lite call): picks relevant sources
   (`mail`, `telegram`, `max`), up to 2 crisp keywords/synonyms, optional `owner`/`days`,
   and whether to send a summary card to Telegram.
2. Stage 2 — Parallel Python Workers (0 LLM calls): calls `mail_search`, `tg_search_messages`,
   `max_search_messages` concurrently via `plugin_registry_singleton.execute_tool(...)`.
3. Stage 3 — Expert Analyst (1 BigModelPool call): cross-references findings across all
   sources, cites exact source/sender/date/amounts/codes, and returns a concise summary.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re as _re
from typing import Any, Awaitable, Callable, Dict, List, Optional

from travel_pipeline import _pick_light_model

logger = logging.getLogger("personal_search")


async def run_personal_search_agent(
    *,
    query: str,
    owner: str = "",
    db: Any,
    ha_api: Any,
    options: Dict[str, Any],
    dev: Optional[Dict[str, Any]] = None,
    speaker: str = "",
    on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    """Cross-search across Mail IMAP, Telegram userbot, and MAX userbot."""
    try:
        from .plugin_registry import plugin_registry_singleton
        from .big_models import big_model_pool_singleton
    except ImportError:
        from plugin_registry import plugin_registry_singleton
        from big_models import big_model_pool_singleton

    if not plugin_registry_singleton:
        return {"status": "error", "error": "PluginRegistry недоступен."}

    available_sources: List[str] = []
    for key, pid in (
        ("mail", "builtin.mail_imap"),
        ("telegram", "builtin.telegram_userbot"),
        ("max", "builtin.max_userbot"),
    ):
        prov = db.get_provider(pid, mask_secrets=False) if db else None
        if prov and prov.get("enabled"):
            available_sources.append(key)

    if not available_sources:
        return {"status": "error", "error": "Нет подключённых источников (почта, Telegram, MAX)."}

    mac = str((dev or {}).get("mac") or "").strip()
    channel = "tg" if mac.startswith("tg_") else "station"
    scope_id = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else mac
    hist_lines: List[str] = []
    if db and scope_id:
        try:
            reply_pid = (dev or {}).get("tg_reply_parent_id")
            hist = []
            if channel == "tg" and reply_pid is not None:
                hist = db.get_reply_thread(scope_id=scope_id, start_msg_id=int(reply_pid), channel="tg", max_depth=24, ttl_days=14)
            if not hist:
                hist = db.get_recent_dialogue(channel=channel, scope_id=scope_id, limit=12, ttl_seconds=3600)
            for h in hist:
                role = "Пользователь" if h.get("role") == "user" else "Ассистент"
                txt = str(h.get("text") or "").strip()
                if txt:
                    hist_lines.append(f"{role}: {txt[:400]}")
        except Exception:
            pass
    hist_text = "\n".join(hist_lines) if hist_lines else "(история пуста)"

    if on_progress:
        try:
            await on_progress("🔎 Подбираю ключевые слова и ищу по почте и мессенджерам...")
        except Exception:
            pass

    # Stage 1: Lightweight Planner
    planner_prompt = (
        f"Ты планировщик поиска по личным сообщениям и почте.\n"
        f"Доступные источники: {', '.join(available_sources)}.\n"
        f"История диалога:\n{hist_text}\n\n"
        f"Запрос пользователя: {query}\n"
        f"Владелец (если задан): {owner or 'не указан'}\n\n"
        f"ПРАВИЛА:\n"
        f"1. `sources`: выбери только нужные из доступных (если пользователь сказал «в почте» — только mail; если «в телеге и максе» — telegram, max; если не уточнил — все доступные).\n"
        f"2. `keywords`: 1–2 коротких точных ключевых слова или синонима (например, [\"страховка\", \"полис\"], [\"Ozon\", \"заказ\"]).\n"
        f"3. `days`: число дней для почты (или null для авто-расширения).\n"
        f"4. `send_to_tg`: true, если просят прислать сводку/подробности в Telegram.\n\n"
        f"Верни СТРОГО валидный JSON без markdown:\n"
        f"{{\"sources\": [...], \"keywords\": [\"...\"], \"days\": null, \"send_to_tg\": false}}"
    )

    plan_res = await big_model_pool_singleton.run_text_task(
        planner_prompt,
        options,
        preferred_model=_pick_light_model(options),
    )

    sel_sources = list(available_sources)
    keywords = [query.strip()[:40]]
    days = None
    send_to_tg = False

    if plan_res.get("success") and (plan_res.get("text") or "").strip():
        raw_p = plan_res["text"].strip()
        if raw_p.startswith("```"):
            raw_p = raw_p.split("\n", 1)[-1]
            if raw_p.endswith("```"):
                raw_p = raw_p[:-3].strip()
        try:
            plan = json.loads(raw_p)
        except Exception:
            m = _re.search(r"\{.*\}", raw_p, _re.S)
            plan = json.loads(m.group(0)) if m else {}
        if isinstance(plan, dict):
            req_s = [s for s in (plan.get("sources") or []) if s in available_sources]
            if req_s:
                sel_sources = req_s
            kws = [str(k).strip() for k in (plan.get("keywords") or []) if str(k).strip()]
            if kws:
                keywords = kws[:2]
            if plan.get("days") is not None:
                try:
                    days = max(0, min(3650, int(plan["days"])))
                except (TypeError, ValueError):
                    days = None
            send_to_tg = bool(plan.get("send_to_tg"))

    logger.info(f"[PERSONAL-SEARCH] sources={sel_sources} keywords={keywords} owner='{owner}' days={days}")

    # Stage 2: Parallel Python Workers (0 LLM calls)
    ctx_dict: Dict[str, Any] = {
        "options": options,
        "dev": dev,
        "ha_api": ha_api,
        "user_query": query,
        "speaker": speaker,
    }

    async def _run_source(src: str, kw: str) -> str:
        t_name = ""
        t_args: Dict[str, Any] = {"query": kw}
        if owner:
            t_args["owner"] = owner
        if src == "mail":
            t_name = "mail_search"
            t_args["limit"] = 10
            if days is not None:
                t_args["days"] = days
        elif src == "telegram":
            t_name = "tg_search_messages"
            t_args["limit"] = 15
        elif src == "max":
            t_name = "max_search_messages"
            t_args["limit"] = 15
        try:
            res = await asyncio.wait_for(
                plugin_registry_singleton.execute_tool(t_name, t_args, ctx_dict),
                timeout=22.0,
            )
            label = {"mail": "Почта", "telegram": "Telegram", "max": "MAX"}.get(src, src)
            return f"### {label} (запрос: {kw})\n{json.dumps(res, ensure_ascii=False)[:8000]}"
        except Exception as ex:
            logger.debug(f"[PERSONAL-SEARCH] {src}/{kw} failed: {ex}")
            return ""

    tasks = [_run_source(src, kw) for src in sel_sources for kw in keywords]
    parts = await asyncio.gather(*tasks)
    combined = "\n\n".join(p for p in parts if p)
    if not combined.strip():
        return {"status": "ok", "summary": "По запросу ничего не нашлось ни в одном из проверенных источников.", "hits_found": False}

    # Stage 3: Expert Analyst (1 BigModelPool call)
    analyst_prompt = (
        f"Пользователь задал вопрос: {query}\n\n"
        f"Ниже сырые результаты параллельного поиска по источникам ({', '.join(sel_sources)}).\n"
        f"Проанализируй их и дай ТОЧНЫЙ, структурированный ответ на русском:\n"
        f"1. Обязательно указывай источник (Почта / Telegram / MAX), отправителя/чат и дату.\n"
        f"2. Все суммы, номера заказов, даты и коды подтверждения выписывай СТРОГО ЦИФРАМИ.\n"
        f"3. Если есть противоречия или дубли — сверь и подсвети.\n"
        f"4. Если ничего релевантного нет — честно скажи об этом.\n"
        f"5. Без Markdown-звёздочек (`**`), пиши чисто и кратко (до 8–10 строк).\n\n"
        f"ДАННЫЕ:\n{combined[:60000]}"
    )

    big_res = await big_model_pool_singleton.run_text_task(analyst_prompt, options)
    if not (big_res.get("success") and (big_res.get("text") or "").strip()):
        return {"status": "error", "error": "Не удалось проанализировать найденные сообщения."}

    summary = big_res["text"].strip()
    tg_sent = False
    if send_to_tg and not mac.startswith("tg_"):
        try:
            try:
                from .plugins.telegram_bot import TelegramBotPlugin
            except ImportError:
                from plugins.telegram_bot import TelegramBotPlugin
            tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
            if tg_prov and tg_prov.get("enabled"):
                target = owner if owner else (speaker if speaker else "family")
                tg_res = await TelegramBotPlugin.send_message(
                    db=db,
                    provider=tg_prov,
                    ha_api=ha_api,
                    target=target,
                    text=f"🔎 Сводка поиска: {query}\n\n{summary}",
                    parse_mode="",
                    disable_web_page_preview=True,
                )
                tg_sent = tg_res.get("status") == "ok"
        except Exception as tg_ex:
            logger.warning(f"[PERSONAL-SEARCH] Telegram send failed: {tg_ex}")

    return {
        "status": "ok",
        "hits_found": True,
        "sent_to_telegram": tg_sent,
        "sources_checked": sel_sources,
        "keywords_used": keywords,
        "summary": summary[:2000],
    }
