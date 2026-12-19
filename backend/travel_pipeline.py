"""Expert multi-step tour search pipeline for mcp.travel (`search_tours`).

Flow:
1. Parse offers from initial `search_tours` response (and relax stars_min=5 -> 4 if < 3 offers).
2. Deduplicate by hotel name, score offers by quality/budget, pick top 6 candidates.
3. Fetch `get_tour_details(offer_id=...)` concurrently (Semaphore(3)) to inspect real routes,
   direct vs connecting flights, airlines, times, oil_tax, room, and booking URLs.
4. If none of the top 6 has a direct flight, probe up to 3 higher-priced distinct hotels
   in budget (direct flights are often slightly pricier than connecting ones).
5. Ask BigModelPool to synthesize an expert Telegram HTML card prioritizing direct flights
   when they exist, highlighting total prices (with oil_tax) and catches.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("travel_pipeline")


def _extract_mcp_json(res: Any) -> Dict[str, Any]:
    if not isinstance(res, dict):
        return {}
    if isinstance(res.get("offers"), list) or isinstance(res.get("routes"), list):
        return res
    if isinstance(res.get("data"), dict):
        inner = res["data"]
        if isinstance(inner.get("offers"), list) or isinstance(inner.get("routes"), list):
            return inner
    for key in ("text", "result", "raw"):
        val = res.get(key)
        if isinstance(val, str) and val.strip().startswith("{"):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    content = res.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                txt = item["text"].strip()
                if txt.startswith("{"):
                    try:
                        parsed = json.loads(txt)
                        if isinstance(parsed, dict):
                            return parsed
                    except Exception:
                        pass
    return res


def _extract_url(offer: Dict[str, Any], details: Dict[str, Any]) -> str:
    for src in (details, offer):
        if not isinstance(src, dict):
            continue
        for k in ("url", "booking_url", "link", "offer_url", "deep_link"):
            v = src.get(k)
            if isinstance(v, str) and v.startswith(("http://", "https://")):
                return v
    return ""


def _fmt_leg(indices: List[int], flights: List[Dict[str, Any]]) -> str:
    if not indices or not flights:
        return ""
    segs: List[str] = []
    for idx in indices:
        if isinstance(idx, int) and 0 <= idx < len(flights) and isinstance(flights[idx], dict):
            f = flights[idx]
            dep = str(f.get("departure_airport") or f.get("from") or f.get("origin") or "").strip()
            arr = str(f.get("arrival_airport") or f.get("to") or f.get("destination") or "").strip()
            dep_t = str(f.get("departure_time") or f.get("depart_at") or f.get("departure") or "").strip()
            arr_t = str(f.get("arrival_time") or f.get("arrive_at") or f.get("arrival") or "").strip()
            airline = str(f.get("airline") or f.get("carrier") or "").strip()
            part = f"{dep}->{arr}" if (dep or arr) else ""
            if dep_t or arr_t:
                part = f"{part} ({dep_t}-{arr_t})".strip()
            if airline:
                part = f"{airline} {part}".strip()
            if part:
                segs.append(part)
    return " + ".join(segs)


def _summarize_tour_details(offer: Dict[str, Any], details: Dict[str, Any]) -> Dict[str, Any]:
    price_raw = details.get("price") if details.get("price") is not None else offer.get("price")
    oil_raw = details.get("oil_tax") if details.get("oil_tax") is not None else 0
    try:
        price = int(round(float(price_raw or 0)))
    except (TypeError, ValueError):
        price = 0
    try:
        oil_tax = int(round(float(oil_raw or 0)))
    except (TypeError, ValueError):
        oil_tax = 0
    total_price = price + oil_tax

    routes = details.get("routes") if isinstance(details.get("routes"), list) else []
    flights = details.get("flights") if isinstance(details.get("flights"), list) else []

    direct_routes = [
        r for r in routes
        if isinstance(r, dict)
        and isinstance(r.get("outbound"), list) and len(r["outbound"]) == 1
        and isinstance(r.get("return"), list) and len(r["return"]) == 1
    ]
    has_direct = bool(direct_routes)
    chosen_route: Optional[Dict[str, Any]] = None
    if direct_routes:
        chosen_route = direct_routes[0]
    elif routes:
        valid_routes = [
            r for r in routes
            if isinstance(r, dict) and isinstance(r.get("outbound"), list) and isinstance(r.get("return"), list)
        ]
        if valid_routes:
            chosen_route = min(valid_routes, key=lambda r: len(r["outbound"]) + len(r["return"]))

    flight_summary = "данные о рейсе не указаны"
    if chosen_route:
        out_n = len(chosen_route.get("outbound") or [])
        ret_n = len(chosen_route.get("return") or [])
        if out_n == 1 and ret_n == 1:
            tag = "ПРЯМОЙ рейс"
        else:
            stops_out = max(0, out_n - 1)
            stops_ret = max(0, ret_n - 1)
            tag = f"с пересадкой ({stops_out} туда / {stops_ret} обратно)"
        out_txt = _fmt_leg(chosen_route.get("outbound") or [], flights)
        ret_txt = _fmt_leg(chosen_route.get("return") or [], flights)
        extra = "; ".join(x for x in (f"туда: {out_txt}" if out_txt else "", f"обратно: {ret_txt}" if ret_txt else "") if x)
        flight_summary = f"{tag} — {extra}" if extra else tag

    return {
        "hotel": details.get("hotel") or offer.get("hotel") or "",
        "stars": offer.get("stars") or details.get("stars"),
        "rating": offer.get("rating") or details.get("rating"),
        "resort": offer.get("resort") or details.get("resort") or "",
        "country": offer.get("country") or details.get("country") or "",
        "meal": offer.get("meal") or details.get("meal") or "",
        "nights": details.get("nights") or offer.get("nights"),
        "check_in": details.get("check_in") or offer.get("check_in") or "",
        "beach_distance_m": offer.get("beach_distance_m"),
        "beach_line": offer.get("beach_line"),
        "room": details.get("room") or offer.get("room") or "",
        "operator": details.get("operator") or offer.get("operator") or "",
        "price": price,
        "oil_tax": oil_tax,
        "total_price": total_price,
        "has_direct_route": has_direct,
        "routes_count": len(routes),
        "flight_summary": flight_summary,
        "url": _extract_url(offer, details),
    }


def _score_offer(offer: Dict[str, Any], prefer_quality: bool) -> Tuple[Any, ...]:
    stars = float(offer.get("stars") or 0)
    rating = float(offer.get("rating") or 0)
    price = float(offer.get("price") or 0)
    beach_m = offer.get("beach_distance_m")
    beach_score = -(float(beach_m) if beach_m is not None else 5000.0)
    if prefer_quality:
        return (stars, rating, beach_score, price)
    return (rating, stars, -price)


async def run_expert_tour_pipeline(
    *,
    mcp_client: Any,
    url: str,
    api_token: str,
    extra_headers: Optional[Dict[str, str]],
    timeout_s: float,
    clean_args: Dict[str, Any],
    initial_res: Dict[str, Any],
    user_query: str,
    options: Dict[str, Any],
    big_model_pool: Any,
    on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
) -> Optional[Dict[str, Any]]:
    data = _extract_mcp_json(initial_res)
    offers = list(data.get("offers") or []) if isinstance(data.get("offers"), list) else []

    # Fallback: if < 3 offers for 5★, retry with stars_min=4 and merge
    if len(offers) < 3 and clean_args.get("stars_min") == 5:
        try:
            relaxed = dict(clean_args)
            relaxed["stars_min"] = 4
            relaxed_res = await mcp_client.call_tool(
                url,
                "search_tours",
                relaxed,
                api_token=api_token,
                timeout_s=timeout_s,
                extra_headers=extra_headers,
            )
            relaxed_data = _extract_mcp_json(relaxed_res)
            if isinstance(relaxed_data.get("offers"), list):
                offers.extend(relaxed_data["offers"])
        except Exception as e_rel:
            logger.debug(f"[TRAVEL-PIPELINE] stars_min=4 fallback failed: {e_rel}")

    if not offers:
        return None

    if on_progress:
        try:
            await on_progress("✈️ Проверяю перелёты, доплаты и карточки лучших отелей...")
        except Exception:
            pass

    q_low = (user_query or "").lower()
    price_max = float(clean_args.get("price_max") or 0)
    stars_min = float(clean_args.get("stars_min") or 0)
    prefer_quality = (
        stars_min >= 5
        or price_max >= 120000
        or any(w in q_low for w in ("лучш", "хорош", "топ", "классн", "красив"))
    )

    # Deduplicate by hotel name
    seen_hotels = set()
    unique_offers: List[Dict[str, Any]] = []
    for off in offers:
        if not isinstance(off, dict) or not off.get("offer_id"):
            continue
        hkey = str(off.get("hotel") or "").strip().lower()
        if hkey and hkey in seen_hotels:
            continue
        if hkey:
            seen_hotels.add(hkey)
        unique_offers.append(off)

    if not unique_offers:
        return None

    unique_offers.sort(key=lambda o: _score_offer(o, prefer_quality), reverse=True)
    primary_batch = unique_offers[:6]
    remaining = unique_offers[6:]

    sem = asyncio.Semaphore(3)

    async def _fetch_one(off: Dict[str, Any]) -> Dict[str, Any]:
        oid = str(off.get("offer_id") or "")
        async with sem:
            try:
                det_res = await asyncio.wait_for(
                    mcp_client.call_tool(
                        url,
                        "get_tour_details",
                        {"offer_id": oid},
                        api_token=api_token,
                        timeout_s=min(15.0, timeout_s),
                        extra_headers=extra_headers,
                    ),
                    timeout=16.0,
                )
                det = _extract_mcp_json(det_res)
            except Exception as e_det:
                logger.debug(f"[TRAVEL-PIPELINE] get_tour_details failed for {oid[:24]}: {e_det}")
                det = {}
        return _summarize_tour_details(off, det)

    enriched = await asyncio.gather(*[_fetch_one(o) for o in primary_batch])

    # Direct-flight expansion: probe up to 3 higher-priced hotels if none had direct flights
    if not any(e.get("has_direct_route") for e in enriched) and remaining:
        higher_priced = sorted(remaining, key=lambda o: float(o.get("price") or 0), reverse=True)[:3]
        extra_enriched = await asyncio.gather(*[_fetch_one(o) for o in higher_priced])
        enriched.extend(extra_enriched)

    any_direct = any(e.get("has_direct_route") for e in enriched)
    # Put direct-flight options first if any exist
    enriched.sort(
        key=lambda e: (
            1 if (any_direct and e.get("has_direct_route")) else 0,
            float(e.get("stars") or 0),
            float(e.get("rating") or 0),
            -float(e.get("total_price") or 0) if not prefer_quality else float(e.get("total_price") or 0),
        ),
        reverse=True,
    )

    enriched_json = json.dumps(enriched, ensure_ascii=False, indent=2)
    direct_rule = (
        "В выдаче ЕСТЬ ПРЯМЫЕ рейсы — отдай строгий приоритет вариантам с `has_direct_route: true`!"
        if any_direct
        else "Прямых рейсов среди проверенных вариантов не найдено — честно укажи это и отбери лучшие по стыковкам/рейтингу."
    )

    expert_prompt = (
        f"Ты опытный персональный турагент. Исходный запрос пользователя: {user_query or 'Подбери лучшие туры.'}\n\n"
        f"Ниже проверенные карточки {len(enriched)} лучших туров (уже запрошены полные детали перелётов, доплат `oil_tax`, номеров и ссылок).\n"
        f"ВАЖНО: {direct_rule}\n\n"
        f"Сформируй компактную экспертную карточку строго в формате **Telegram HTML**:\n"
        f"1. Разрешены ТОЛЬКО теги: <b>, <i>, <a href=\"URL\">, <code>. НЕ используй Markdown (**, ##, []()), списки <ul>/<li> и <br>. Символ & экранируй как &amp;.\n"
        f"2. Все цены пиши СТРОГО ЦИФРАМИ (используй `total_price` с учётом `oil_tax`; если `oil_tax > 0`, упомяни «с учётом топливного сбора»).\n"
        f"3. Выбери 4–5 лучших проверенных туров. Для каждого укажи:\n"
        f"   1. <a href=\"URL\">Отель X★</a> — <b>ИТОГОВАЯ ЦЕНА ₽</b> (рейтинг, пляж м, питание, даты/ночи)\n"
        f"      ✈️ <i>прямой / пересадка, авиакомпания и время вылета если есть</i>\n"
        f"   Если URL пуст — пиши название без тега <a>.\n"
        f"4. Заголовок в начале: ✈️ <b>Экспертная подборка туров: {user_query or 'путешествия'}</b>\n"
        f"5. В конце: 💡 <b>Вердикт турагента:</b> 1–2 предложения — какой вариант лучший и какие есть подвохи (пересадки, ночной вылет, далёкий пляж, сборы).\n\n"
        f"ДАННЫЕ:\n{enriched_json[:120000]}"
    )

    big_res = await big_model_pool.run_text_task(expert_prompt, options)
    if not (big_res.get("success") and (big_res.get("text") or "").strip()):
        return None

    card_html = big_res["text"].strip()
    if card_html.startswith("```"):
        card_html = card_html.split("\n", 1)[-1]
        if card_html.endswith("```"):
            card_html = card_html[:-3].strip()

    return {
        "card_html": card_html,
        "model": big_res.get("model", "unknown"),
        "checked_count": len(enriched),
        "direct_found": any_direct,
    }
