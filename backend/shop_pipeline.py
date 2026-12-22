"""3-stage smart marketplace search pipeline (`shop_search`) on top of `mcp.marketplaces`.

Flow:
1. Stage 1 — Lightweight JSON Planner (1 fast flash-lite call): cleans query, selects
   relevant sources (`aliexpress`/`taobao`/`megamarket` excluded by default, allowed when
   explicitly requested), chooses `quick` vs `deep` mode,
   and sets `max_items` (default 5; higher only when user explicitly asks for more).
2. Stage 2 — Python Worker (0 LLM calls, gentle on home IP): executes 1 `compare_prices`
   call (`in_stock_only=True`, `per_source_limit=8`). In `deep` mode, gently pulls reviews
   for at most 2 top candidates (`Semaphore(2)`).
3. Stage 3 — Expert Aggregator (1 BigModelPool call): filters junk/accessories, applies
   **Ozon priority (<10% price difference)**, prefers card/wallet prices (Ozon Карта,
   WB Кошелёк, Яндекс Пэй), sends a crisp Telegram HTML card with `🔔 Следить за ценой`
   & `📌 В память` buttons, and returns a concise summary for voice reply.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re as _re
from typing import Any, Awaitable, Callable, Dict, List, Optional

from travel_pipeline import _extract_mcp_json, _pick_light_model

logger = logging.getLogger("shop_pipeline")

_ALLOWED_SOURCES = {
    "ozon", "wildberries", "yandex_market", "dns", "citilink",
    "lamoda", "avito", "detmir", "aliexpress", "taobao", "megamarket",
}
_DEFAULT_SOURCES = ["ozon", "wildberries", "yandex_market"]

_SOURCE_ALIASES: Dict[str, tuple] = {
    "aliexpress": ("aliexpress", "алиэкспресс", "алиекспресс", "алик", "алике", "алика", "ali"),
    "ozon": ("ozon", "озон", "озоне", "озона"),
    "wildberries": ("wildberries", "вайлдберриз", "валберис", "вб", "wb"),
    "yandex_market": ("yandex_market", "яндекс маркет", "яндексмаркет", "ямаркет", "я.маркет", "я маркет"),
    "avito": ("avito", "авито"),
    "dns": ("dns", "днс"),
    "citilink": ("citilink", "ситилинк"),
    "lamoda": ("lamoda", "ламода", "ламоде"),
    "detmir": ("detmir", "детский мир", "детмир"),
    "taobao": ("taobao", "таобао"),
    "megamarket": ("megamarket", "мегамаркет", "мегамаркете"),
}


def _match_sources_in_text(text: str) -> List[str]:
    low = (text or "").lower()
    matched: List[str] = []
    for src, aliases in _SOURCE_ALIASES.items():
        for al in aliases:
            if _re.search(rf"(?<![a-zа-яё0-9]){_re.escape(al)}(?![a-zа-яё0-9])", low):
                if src not in matched:
                    matched.append(src)
                break
    return matched


def _detect_explicit_only_sources(query: str) -> Optional[List[str]]:
    low = (query or "").lower()
    if not _re.search(r"(?<![a-zа-яё])(только|чисто|лишь|исключительно|only)(?![a-zа-яё])", low):
        return None
    matched = _match_sources_in_text(low)
    return matched if matched else None


def _strip_marketplace_mentions(text: str) -> str:
    cleaned = str(text or "")
    all_aliases = sorted(
        (al for aliases in _SOURCE_ALIASES.values() for al in aliases),
        key=len,
        reverse=True,
    )
    for al in all_aliases:
        cleaned = _re.sub(
            rf"(?:\b(?:только|чисто|лишь|исключительно|на|в|с|from|on|only)\s+)*"
            rf"(?<![a-zа-яё0-9]){_re.escape(al)}(?![a-zа-яё0-9])",
            " ",
            cleaned,
            flags=_re.IGNORECASE,
        )
    return _re.sub(r"\s+", " ", cleaned).strip(" ,.;:-")


def _fallback_clean_query(raw_query: str) -> str:
    cleaned = _strip_marketplace_mentions(raw_query)
    words = [w for w in cleaned.split() if w]
    return " ".join(words[:6]) if words else str(raw_query or "").strip()


def _detect_mentioned_extra_sources(query: str) -> List[str]:
    matched = _match_sources_in_text(query)
    return [s for s in matched if s in ("aliexpress", "taobao", "megamarket")]


def _has_offers(parsed: Any) -> bool:
    if not isinstance(parsed, dict):
        return False
    for key in ("items", "offers", "results", "products"):
        val = parsed.get(key)
        if isinstance(val, list) and len(val) > 0:
            return True
    if isinstance(parsed.get("sources"), dict):
        for src_items in parsed["sources"].values():
            if isinstance(src_items, list) and len(src_items) > 0:
                return True
    return False


def _sanitize_sources(raw_sources: Any) -> List[str]:
    if not isinstance(raw_sources, list):
        return list(_DEFAULT_SOURCES)
    cleaned: List[str] = []
    for s in raw_sources:
        name = str(s or "").strip().lower()
        if not name or name not in _ALLOWED_SOURCES or name in cleaned:
            continue
        cleaned.append(name)
    return cleaned or list(_DEFAULT_SOURCES)


def _extract_candidate_review_calls(parsed: Dict[str, Any]) -> List[tuple]:
    """Extract up to 2 gentle review/card lookup tuples (tool_name, args, label) from compare_prices."""
    calls: List[tuple] = []
    candidates: List[Dict[str, Any]] = []
    for key in ("items", "offers", "results", "products"):
        val = parsed.get(key)
        if isinstance(val, list):
            candidates.extend([x for x in val if isinstance(x, dict)])
    if not candidates and isinstance(parsed.get("sources"), dict):
        for src_items in parsed["sources"].values():
            if isinstance(src_items, list):
                candidates.extend([x for x in src_items if isinstance(x, dict)])

    seen = set()
    for item in candidates:
        if len(calls) >= 2:
            break
        src = str(item.get("source") or item.get("marketplace") or "").strip().lower()
        title = str(item.get("title") or item.get("name") or "").strip()[:60]
        if "ozon" in src:
            sku = str(item.get("sku") or item.get("url") or item.get("product_id") or "").strip()
            if sku and ("ozon", sku) not in seen:
                seen.add(("ozon", sku))
                calls.append(("ozon_reviews", {"sku_or_path": sku, "limit": 5}, f"Ozon: {title}"))
        elif "wb" in src or "wildberries" in src:
            imt = item.get("imt_id") or item.get("root")
            if imt and ("wb", str(imt)) not in seen:
                seen.add(("wb", str(imt)))
                calls.append(("wb_reviews", {"imt_id": imt, "limit": 5}, f"WB: {title}"))
        elif "yandex" in src:
            pid = str(item.get("product_id") or item.get("id") or "").strip()
            if pid and ("yandex", pid) not in seen:
                seen.add(("yandex", pid))
                calls.append(("yandex_card", {"product_id": pid, "include_reviews": True}, f"Я.Маркет: {title}"))
    return calls


def _shop_arg_sanitizer(tool_name: str, call_args: Dict[str, Any], combined_q: str) -> Dict[str, Any]:
    """Enforce explicit-only marketplace rules and default source exclusions on MCP calls."""
    clean = dict(call_args or {})
    if tool_name == "compare_prices" or "search" in tool_name:
        explicit_only = _detect_explicit_only_sources(combined_q)
        extra_mentioned = _detect_mentioned_extra_sources(combined_q)
        if "sources" in clean or tool_name == "compare_prices":
            if explicit_only:
                clean["sources"] = explicit_only
                if isinstance(clean.get("query"), str):
                    stripped = _strip_marketplace_mentions(clean["query"])
                    if stripped:
                        clean["query"] = stripped
            else:
                srcs = _sanitize_sources(clean.get("sources"))
                srcs = [s for s in srcs if s not in ("aliexpress", "taobao", "megamarket") or s in extra_mentioned]
                for em in extra_mentioned:
                    if em not in srcs:
                        srcs.append(em)
                clean["sources"] = srcs or list(_DEFAULT_SOURCES)
    return clean


async def run_shop_agent(
    *,
    query: str,
    db: Any,
    ha_api: Any,
    options: Dict[str, Any],
    dev: Optional[Dict[str, Any]] = None,
    speaker: str = "",
    on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    """Universal ReAct marketplace search agent on top of `smart_search_engine`."""
    try:
        from .smart_search_engine import run_smart_search
    except ImportError:
        from smart_search_engine import run_smart_search

    extra_rules = (
        "1. **Экономия IP:** если запрос широкий или содержит качественные критерии — сначала используй `web_research` (Serper), чтобы выбрать конкретные модели, затем пробивай их в `compare_prices`.\n"
        "2. **ПРИОРИТЕТ OZON (<10%):** если сопоставимый товар на Ozon стоит меньше чем на 10% дороже самого дешёвого варианта — ставь Ozon на 1-е место с пометкой <i>(🏆 приоритет Ozon)</i>.\n"
        "3. У пользователя есть <b>Ozon Карта</b>, <b>WB Кошелёк</b> и <b>Яндекс Пэй</b> — приоритетно указывай цену по карте/кошельку (подписывай в скобках).\n"
        "4. Исключай `aliexpress`/`taobao`/`megamarket`, если пользователь не попросил их явно. Если написал «только на <площадке>» — показывай строго её.\n"
        "5. Отсеивай чехлы/кабели/расходники/мусор. Выбери до 5 лучших предложений (больше — только если пользователь явно попросил).\n"
        "6. При желании в `deep`-сценарии можно подтянуть отзывы для 1–2 лидеров."
    )
    return await run_smart_search(
        provider_id="mcp.marketplaces",
        query=query,
        db=db,
        ha_api=ha_api,
        options=options,
        dev=dev,
        speaker=speaker,
        on_progress=on_progress,
        tool_filter=lambda n: not str(n).startswith("cian_"),
        extra_rules=extra_rules,
        card_title_prefix="🛒 Подборка",
        watch_payload_extra={"is_cian": False, "is_shop": True},
        rich_kind="marketplace",
        wizard_kind="shop",
        default_max_steps=4,
        default_max_mcp_calls=6,
        arg_sanitizer=_shop_arg_sanitizer,
    )
    hist_text = "\n".join(hist_lines) if hist_lines else "(история пуста)"

    if on_progress:
        try:
            await on_progress("🛒 Подбираю площадки и ищу лучшие цены...")
        except Exception:
            pass

    try:
        from search_wizard import maybe_start_search_wizard
    except ImportError:
        from .search_wizard import maybe_start_search_wizard
    wiz_res = await maybe_start_search_wizard(
        kind="shop",
        query=query,
        hist_text=hist_text,
        db=db,
        ha_api=ha_api,
        options=options,
        dev=dev,
        speaker=speaker,
    )
    if wiz_res:
        return wiz_res

    # Stage 1: Lightweight JSON Planner (1 fast flash-lite call)
    planner_prompt = (
        f"Ты планировщик поиска товаров на российских маркетплейсах.\n"
        f"История диалога:\n{hist_text}\n\n"
        f"Текущий запрос пользователя: {query}\n\n"
        f"ПРАВИЛА:\n"
        f"1. `query`: КОРОТКИЙ поисковый запрос из 3–5 ключевых слов без разговорного мусора и длинных характеристик (например 'Makita 18v циркулярная пила' или 'Sony WH-1000XM5'). НЕ включай в `query` пожелания вроде «бюджетное», «тормоз диска», «двигатель справа» — эти детали отбираются на этапе фильтрации карточек.\n"
        f"2. `sources`:\n"
        f"   - По умолчанию (еда, быт, повседневное): [\"ozon\", \"wildberries\", \"yandex_market\"]\n"
        f"   - Техника/электроника: добавь \"dns\", \"citilink\"\n"
        f"   - Одежда/обувь: добавь \"lamoda\"\n"
        f"   - Б/у, редкое или явно Авито: добавь \"avito\"\n"
        f"   - Детские товары/игрушки: добавь \"detmir\"\n"
        f"   - \"aliexpress\", \"taobao\", \"megamarket\": НЕ добавляй по умолчанию, но ОБЯЗАТЕЛЬНО используй, если пользователь явно попросил (например «на алике / AliExpress», «на Таобао», «на Мегамаркете»). Если пользователь сказал «только на <площадке>» — верни в sources ТОЛЬКО эту площадку (например [\"aliexpress\"]).\n"
        f"3. `mode`: \"deep\" ТОЛЬКО для дорогой/сложной техники или если пользователь явно просил отзывы/проверку; иначе \"quick\".\n"
        f"4. `max_items`: 5 (увеличивай до 8–10 только если пользователь сам попросил «покажи больше вариантов»).\n\n"
        f"Верни СТРОГО валидный JSON без markdown:\n"
        f"{{\"query\": \"...\", \"sources\": [\"ozon\", \"wildberries\", \"yandex_market\"], \"mode\": \"quick\", \"max_items\": 5, \"soft_criteria\": []}}\n"
        f"В `soft_criteria` выноси тонкие тех. требования, которые плохо фильтрует поиск маркетплейса (например: «тормоз диска», «двигатель справа», «бесщёточный»)."
    )

    plan_res = await big_model_pool_singleton.run_text_task(
        planner_prompt,
        options,
        preferred_model=_pick_light_model(options),
    )
    clean_query = _fallback_clean_query(query)
    sources = list(_DEFAULT_SOURCES)
    mode = "quick"
    max_items = 5
    soft_criteria: List[str] = []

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
            clean_query = _strip_marketplace_mentions(str(plan.get("query") or "")) or _fallback_clean_query(query)
            sources = _sanitize_sources(plan.get("sources"))
            mode = "deep" if str(plan.get("mode") or "").lower() == "deep" else "quick"
            if isinstance(plan.get("soft_criteria"), list):
                soft_criteria = [str(x).strip() for x in plan["soft_criteria"] if str(x).strip()]
            try:
                max_items = max(1, min(12, int(plan.get("max_items") or 5)))
            except (TypeError, ValueError):
                max_items = 5

    only_sources = _detect_explicit_only_sources(query) or _detect_explicit_only_sources(last_user_msg)
    if only_sources:
        sources = only_sources
    else:
        for extra_src in _detect_mentioned_extra_sources(query) + _detect_mentioned_extra_sources(last_user_msg):
            if extra_src not in sources:
                sources.append(extra_src)

    per_source_limit = 15 if len(sources) == 1 else 8
    logger.info(
        f"[SHOP-AGENT] Planned query='{clean_query}' sources={sources} "
        f"per_source_limit={per_source_limit} mode={mode} max_items={max_items}"
    )

    # Stage 2: Python Worker (1 compare_prices call; gentle reviews in deep mode)
    cmp_res = await mcp_http_client_singleton.call_tool(
        url,
        "compare_prices",
        {
            "query": clean_query,
            "sources": sources,
            "per_source_limit": per_source_limit,
            "in_stock_only": True,
        },
        api_token=api_token,
        timeout_s=timeout_s,
        extra_headers=extra_headers,
    )
    parsed = _extract_mcp_json(cmp_res)
    if len(sources) == 1 and "aliexpress" in sources and not _has_offers(parsed):
        words = clean_query.split()
        if len(words) > 4:
            short_q = " ".join(words[:4])
            logger.info(f"[SHOP-AGENT] AliExpress returned empty for '{clean_query}', retrying with '{short_q}'")
            cmp_res = await mcp_http_client_singleton.call_tool(
                url,
                "compare_prices",
                {
                    "query": short_q,
                    "sources": sources,
                    "per_source_limit": per_source_limit,
                    "in_stock_only": True,
                },
                api_token=api_token,
                timeout_s=timeout_s,
                extra_headers=extra_headers,
            )
            parsed = _extract_mcp_json(cmp_res)
    raw_json = json.dumps(parsed, ensure_ascii=False)

    reviews_section = ""
    if mode == "deep" and isinstance(cmp_res, dict) and cmp_res.get("status") == "ok":
        rev_calls = _extract_candidate_review_calls(parsed)
        if rev_calls:
            if on_progress:
                try:
                    await on_progress("🔎 Проверяю отзывы по лидерам подборки...")
                except Exception:
                    pass
            sem = asyncio.Semaphore(2)

            async def _run_rev(t_name: str, t_args: Dict[str, Any], label: str) -> str:
                async with sem:
                    try:
                        r = await asyncio.wait_for(
                            mcp_http_client_singleton.call_tool(
                                url, t_name, t_args,
                                api_token=api_token, timeout_s=12.0, extra_headers=extra_headers,
                            ),
                            timeout=13.0,
                        )
                        txt = json.dumps(_extract_mcp_json(r), ensure_ascii=False)
                        return f"### {label}\n{txt[:4000]}"
                    except Exception:
                        return ""

            rev_parts = await asyncio.gather(*[_run_rev(tn, ta, lb) for tn, ta, lb in rev_calls])
            joined = "\n\n".join(p for p in rev_parts if p)
            if joined:
                reviews_section = f"\n\nОТЗЫВЫ ПО ЛИДЕРАМ:\n{joined}\n"

    # Stage 3: Expert Aggregator (1 BigModelPool call)
    ozon_rule = (
        f"4. <b>ПРИОРИТЕТ OZON (&lt;10%):</b> если сопоставимый товар на Ozon стоит <b>меньше чем на 10% дороже</b> самого дешёвого варианта (например, WB 1 000 ₽, Ozon 1 080 ₽) — СТАВЬ OZON НА 1-е МЕСТО и добавь пометку <i>(🏆 приоритет Ozon)</i>. Если разница <b>10% и больше</b> — побеждает более выгодная цена.\n"
        if "ozon" in sources
        else "4. Оценивай найденные предложения строго по всем требованиям из исходного запроса (размер, особенности, бюджет). Если конкретный параметр не подтверждён в названии карточки — честно пометь это.\n"
    )
    serper_text = ""
    serper_key = str((options or {}).get("serper_api_key") or "").strip()
    if soft_criteria and serper_key:
        serper_client = None
        try:
            try:
                from .serper_search import SerperSearchClient
            except ImportError:
                from serper_search import SerperSearchClient
            serper_client = SerperSearchClient()
            serper_q = f"{clean_query} {' '.join(soft_criteria[:2])} характеристики обзор"
            serper_res = await serper_client.search(serper_q, serper_key, num=6, timeout_s=6.0)
            if isinstance(serper_res, dict):
                serper_text = str(serper_res.get("answer") or serper_res.get("text") or "").strip()
            elif isinstance(serper_res, str):
                serper_text = serper_res.strip()
            logger.info(f"[SHOP-AGENT] Serper soft-criteria lookup: {len(serper_text)} chars")
        except Exception as e_serp:
            logger.warning(f"[SHOP-AGENT] Serper soft-criteria lookup failed: {e_serp}")
        finally:
            if serper_client is not None:
                try:
                    await serper_client.close()
                except Exception:
                    pass

    soft_block = ""
    if soft_criteria:
        soft_block = (
            f"\nКАЧЕСТВЕННЫЕ КРИТЕРИИ ОТБОРА (проверь модели по названиям — по известным характеристикам или через поиск):\n"
            f"- {'; '.join(soft_criteria)}\n"
            f"Выбирай СТРОГО из найденных товаров ниже; если какая-то характеристика не подтверждена — честно предупреди.\n"
        )
    serper_section = f"\n\nСПРАВКА ИЗ GOOGLE (Serper):\n{serper_text[:5000]}\n" if serper_text else ""
    card_prompt = (
        f"Исходный запрос пользователя: {query}\n"
        f"Поисковый запрос: {clean_query} | Площадки: {', '.join(sources)}\n{soft_block}\n"
        f"Сформируй компактную, красивую карточку для Telegram строго в формате **Telegram HTML**.\n"
        f"ПРАВИЛА:\n"
        f"1. Разрешены ТОЛЬКО теги: <b>, <i>, <a href=\"URL\">, <code>. НЕ используй Markdown (**, ##, []()), <ul>/<li>, <br>. Символ & экранируй как &amp;.\n"
        f"2. Все цены пиши СТРОГО ЦИФРАМИ (например: <b>1 490 ₽</b>), никогда прописью.\n"
        f"3. У пользователя есть <b>Ozon Карта</b>, <b>WB Кошелёк</b> и <b>Яндекс Пэй</b> — приоритетно указывай цену по карте/кошельку (подписывай в скобках).\n"
        f"{ozon_rule}"
        f"5. Выбери до <b>{max_items} лучших</b> релевантных предложений (строго отсеивай чехлы/кабели/расходники/мусор). Формат каждой строки:\n"
        f"   1. <a href=\"URL\">Короткое название</a> — <b>ЦЕНА ₽</b> (площадка, карта/кошелёк, рейтинг/доставка если есть)\n"
        f"   Если URL нет — пиши название без тега <a>.\n"
        f"6. Если ниже есть блок отзывов — добавь 1 короткую строку плюсов/подвохов для лидера.\n"
        f"7. В начале заголовок: 🛒 <b>Подборка: {query}</b>\n"
        f"8. В конце: 💡 <b>Рекомендация:</b> 1–2 предложения, что лучше взять и почему.\n\n"
        f"ДАННЫЕ:\n{raw_json[:120000]}{reviews_section}{serper_section}"
    )

    big_res = await big_model_pool_singleton.run_text_task(
        card_prompt,
        options,
        enable_google_search=False,
    )
    if not (big_res.get("success") and (big_res.get("text") or "").strip()):
        return {"status": "error", "error": "Не удалось сформировать подборку товаров."}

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
                    "payload": {
                        "query": clean_query,
                        "is_cian": False,
                        "is_shop": True,
                        "summary": plain_summary[:500],
                    },
                },
                {
                    "text": "📌 В память",
                    "action_type": "save_memory",
                    "payload": {
                        "title": clean_query[:100],
                        "content": plain_summary[:600],
                    },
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
            logger.warning(f"[SHOP-AGENT] Telegram send failed: {tg_ex}")

    try:
        db.save_rich_result(
            kind="marketplace",
            topic=clean_query[:120],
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
            f"Подробная карточка с ценами цифрами и кликабельными ссылками УЖЕ отправлена в {tg_dest_label}. "
            "НЕ перечисляй весь список и НЕ читай ссылки. Кратко (1–2 предложения) назови лучший вариант и главную цену."
            if tg_sent
            else "Кратко озвучь лучшие варианты и цены из summary."
        ),
    }
