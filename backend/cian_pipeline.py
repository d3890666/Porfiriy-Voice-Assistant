"""3-stage real estate search pipeline (`realty_search`) on top of `mcp.marketplaces` Cian tools.

Flow:
1. Stage 1 — Lightweight JSON Planner (1 fast flash-lite call): builds exact `cian_search`
   arguments (`region`, `deal`, `offer_type`, `rooms`, `area_min/max`, `price_min/max`, `page`)
   and `fallback_args` from user query + recent chat history.
2. Stage 2 — Python Worker (0 LLM calls, gentle on IP): executes `cian_search` once (plus
   `fallback_args` if empty), then fetches `cian_card` for up to 4 top unique listings
   (`Semaphore(2)`) to inspect floor, apartment status, building year, metro, and catches.
3. Stage 3 — Expert Aggregator (1 BigModelPool call): filters out fakes/undesired options,
   sends a Telegram HTML card `🏠 Подборка Циан` with clickable links and `🔔 Следить за ценой`
   / `📌 В память` buttons, and returns a concise summary for voice reply.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re as _re
from typing import Any, Awaitable, Callable, Dict, List, Optional

from travel_pipeline import _extract_mcp_json, _pick_light_model

logger = logging.getLogger("cian_pipeline")


def _extract_cian_items(parsed: Dict[str, Any]) -> List[Dict[str, Any]]:
    for key in ("items", "offers", "listings", "results"):
        val = parsed.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
    return []


async def run_cian_agent(
    *,
    query: str,
    db: Any,
    ha_api: Any,
    options: Dict[str, Any],
    dev: Optional[Dict[str, Any]] = None,
    speaker: str = "",
    on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    """3-stage Cian real estate search agent."""
    try:
        from .mcp_client import mcp_http_client_singleton
        from .big_models import big_model_pool_singleton
    except ImportError:
        from mcp_client import mcp_http_client_singleton
        from big_models import big_model_pool_singleton

    prov = db.get_provider("mcp.marketplaces", mask_secrets=False) if db else None
    if not prov or not prov.get("enabled"):
        return {"status": "error", "error": "Провайдер mcp.marketplaces не подключён или выключен."}
    cfg = prov.get("config") or {}
    url = str(cfg.get("url") or "").strip()
    api_token = str(cfg.get("api_token") or "").strip()
    extra_headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else None
    timeout_s = float(cfg.get("timeout_s") or 45.0)
    if not url:
        return {"status": "error", "error": "Не указан URL для mcp.marketplaces."}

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
                    hist_lines.append(f"{role}: {txt[:600]}")
        except Exception:
            pass
    hist_text = "\n".join(hist_lines) if hist_lines else "(история пуста)"

    if on_progress:
        try:
            await on_progress("🏠 Подбираю параметры поиска на Циан...")
        except Exception:
            pass

    planner_prompt = (
        f"Ты планировщик поиска недвижимости на Циан.\n"
        f"История диалога:\n{hist_text}\n\n"
        f"Текущий запрос пользователя: {query}\n\n"
        f"Доступные параметры `cian_search`: region, deal ('sale'/'rent'), offer_type ('flat'/'house'/'room'), "
        f"rooms (int или list), area_min, area_max, price_min, price_max, page (1).\n"
        f"ПРАВИЛА:\n"
        f"1. Перенеси все ограничения из истории и запроса (бюджет, комнаты, площадь, аренда/покупка, регион).\n"
        f"2. Если регион не указан — ставь Москва.\n"
        f"3. Заполни `fallback_args` (чуть шире бюджет или площадь), если основной запрос может вернуть пусто.\n"
        f"4. `max_items`: 5 (больше — только если пользователь явно попросил).\n\n"
        f"Верни СТРОГО валидный JSON без markdown:\n"
        f"{{\"args\": {{...}}, \"fallback_args\": {{...}}, \"max_items\": 5}}"
    )

    plan_res = await big_model_pool_singleton.run_text_task(
        planner_prompt,
        options,
        preferred_model=_pick_light_model(options),
    )
    if not plan_res.get("success") or not (plan_res.get("text") or "").strip():
        return {"status": "error", "error": "Не удалось составить план поиска на Циан."}

    raw_p = plan_res["text"].strip()
    if raw_p.startswith("```"):
        raw_p = raw_p.split("\n", 1)[-1]
        if raw_p.endswith("```"):
            raw_p = raw_p[:-3].strip()
    try:
        plan = json.loads(raw_p)
    except Exception:
        m = _re.search(r"\{.*\}", raw_p, _re.S)
        if not m:
            return {"status": "error", "error": "Планировщик Циан вернул некорректный JSON."}
        plan = json.loads(m.group(0))

    args = plan.get("args") if isinstance(plan.get("args"), dict) else {}
    fallback_args = plan.get("fallback_args") if isinstance(plan.get("fallback_args"), dict) and plan.get("fallback_args") else None
    try:
        max_items = max(1, min(10, int(plan.get("max_items") or 5)))
    except (TypeError, ValueError):
        max_items = 5

    logger.info(f"[CIAN-AGENT] Planned args={json.dumps(args, ensure_ascii=False)}")

    res = await mcp_http_client_singleton.call_tool(
        url, "cian_search", args,
        api_token=api_token, timeout_s=timeout_s, extra_headers=extra_headers,
    )
    parsed = _extract_mcp_json(res)
    items = _extract_cian_items(parsed)

    if not items and fallback_args:
        fb_res = await mcp_http_client_singleton.call_tool(
            url, "cian_search", fallback_args,
            api_token=api_token, timeout_s=timeout_s, extra_headers=extra_headers,
        )
        fb_parsed = _extract_mcp_json(fb_res)
        fb_items = _extract_cian_items(fb_parsed)
        if fb_items:
            items = fb_items
            parsed = fb_parsed
            args = fallback_args

    # Gently enrich top 4 unique listings via cian_card
    enriched: List[Dict[str, Any]] = []
    if items:
        if on_progress:
            try:
                await on_progress("🏠 Проверяю карточки лучших объявлений на Циан...")
            except Exception:
                pass
        seen_ids = set()
        top_items: List[Dict[str, Any]] = []
        for it in items:
            ref = str(it.get("offer_id") or it.get("url") or it.get("id") or "").strip()
            if ref and ref in seen_ids:
                continue
            if ref:
                seen_ids.add(ref)
            top_items.append(it)
            if len(top_items) >= 4:
                break

        sem = asyncio.Semaphore(2)

        async def _fetch_card(it: Dict[str, Any]) -> Dict[str, Any]:
            ref = str(it.get("offer_id") or it.get("url") or it.get("id") or "").strip()
            if not ref:
                return it
            async with sem:
                try:
                    c_res = await asyncio.wait_for(
                        mcp_http_client_singleton.call_tool(
                            url, "cian_card", {"offer_id_or_url": ref},
                            api_token=api_token, timeout_s=12.0, extra_headers=extra_headers,
                        ),
                        timeout=13.0,
                    )
                    c_data = _extract_mcp_json(c_res)
                    return {"listing": it, "card": c_data}
                except Exception:
                    return {"listing": it}

        enriched = await asyncio.gather(*[_fetch_card(it) for it in top_items])

    raw_json = json.dumps(enriched if enriched else parsed, ensure_ascii=False)
    card_prompt = (
        f"Исходный запрос пользователя: {query}\n\n"
        f"Ниже проверенные объявления и карточки Циан.\n"
        f"Сформируй компактную, экспертную карточку для Telegram строго в формате **Telegram HTML**:\n"
        f"1. Разрешены ТОЛЬКО теги: <b>, <i>, <a href=\"URL\">, <code>. НЕ используй Markdown (**, ##, []()), <ul>/<li>, <br>. Символ & экранируй как &amp;.\n"
        f"2. Все цены пиши СТРОГО ЦИФРАМИ (например: <b>16,8 млн ₽</b>, <b>75 000 ₽/мес</b>).\n"
        f"3. Выбери до <b>{max_items} лучших</b> объявлений. Отсеивай подозрительные фейки, и отмечай важные детали (этаж, апартаменты или жилая, год дома, метро).\n"
        f"   Формат каждой строки:\n"
        f"   1. <a href=\"URL\">Комнаты, м², этаж</a> — <b>ЦЕНА</b> (метро/адрес, особенности)\n"
        f"4. В начале заголовок: 🏠 <b>Подборка Циан: {query}</b>\n"
        f"5. В конце: 💡 <b>Сводка:</b> 1–2 предложения — реальная вилка цен и на что обратить внимание.\n\n"
        f"ДАННЫЕ:\n{raw_json[:120000]}"
    )

    big_res = await big_model_pool_singleton.run_text_task(card_prompt, options)
    if not (big_res.get("success") and (big_res.get("text") or "").strip()):
        return {"status": "error", "error": "Не удалось сформировать подборку Циан."}

    card_html = big_res["text"].strip()
    if card_html.startswith("```"):
        card_html = card_html.split("\n", 1)[-1]
        if card_html.endswith("```"):
            card_html = card_html[:-3].strip()

    plain_summary = _re.sub(r"<[^>]+>", "", card_html)
    tg_target = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else "family"
    tg_sent = False
    tg_dest_label = "этот Telegram-чат" if mac.startswith("tg_") else "общий семейный Telegram-чат"

    card_kb = None
    try:
        try:
            from .tg_actions import action_manager
        except ImportError:
            from tg_actions import action_manager
        card_kb = action_manager.build_keyboard(
            [[
                {
                    "text": "🔔 Следить за ценой",
                    "action_type": "watch_price",
                    "payload": {"query": query, "is_cian": True, "summary": plain_summary[:500]},
                },
                {
                    "text": "📌 В память",
                    "action_type": "save_memory",
                    "payload": {"title": query[:100], "content": plain_summary[:600]},
                },
            ]],
            owner_user_id=speaker or "family",
            chat_id=tg_target,
            db=db,
        )
    except Exception:
        pass

    is_scheduled = mac.startswith("sched_")
    if not is_scheduled:
        try:
            try:
                from .plugins.telegram_bot import TelegramBotPlugin
            except ImportError:
                from plugins.telegram_bot import TelegramBotPlugin
            tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
            if tg_prov and tg_prov.get("enabled"):
                tg_res = await TelegramBotPlugin.send_message(
                    db=db,
                    provider=tg_prov,
                    ha_api=ha_api,
                    target=tg_target,
                    text=card_html,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=card_kb,
                    reply_to_msg_id=(dev or {}).get("tg_msg_id"),
                )
                tg_sent = tg_res.get("status") == "ok"
        except Exception as tg_ex:
            logger.warning(f"[CIAN-AGENT] Telegram send failed: {tg_ex}")

    try:
        db.save_rich_result(
            kind="cian",
            topic=query[:120],
            query=query,
            html_text=card_html,
            plain_text=plain_summary,
            device_mac=mac,
        )
    except Exception:
        pass

    return {
        "status": "ok",
        "sent_to_telegram": tg_sent,
        "card_sent_in_same_chat": bool(tg_sent and mac.startswith("tg_")),
        "telegram_target": tg_dest_label,
        "summary": plain_summary[:1000],
        "instruction": (
            f"Подробная подборка Циан с ценами и ссылками УЖЕ отправлена в {tg_dest_label}. "
            "НЕ перечисляй весь список и НЕ читай ссылки. Кратко (1–2 предложения) озвучь главный вариант и вилку цен."
            if tg_sent
            else "Кратко озвучь лучшие варианты из summary."
        ),
    }
