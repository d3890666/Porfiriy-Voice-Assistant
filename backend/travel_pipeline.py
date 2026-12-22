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


def _resolve_flight_destination(resort: str, country: str, user_query: str = "") -> str:
    r = (resort or "").strip()
    c = (country or "").strip()
    r_low = r.lower()
    c_low = c.lower()
    q_low = (user_query or "").lower()

    if any(k in r_low for k in ("макади", "сахл", "эль-гун", "эль гун", "сома б", "сафаг", "марса алам", "хургад")):
        return "Хургада"
    if any(k in r_low for k in ("шарм", "дахаб", "наама", "шаркс", "набк")):
        return "Шарм-эль-Шейх"
    if r:
        return r.split(":", 1)[0].strip()

    if "египет" in c_low or "egypt" in c_low:
        return "Шарм-эль-Шейх" if any(k in q_low for k in ("шарм", "дахаб", "наама", "набк")) else "Хургада"
    if "турци" in c_low or "turkey" in c_low:
        return "Бодрум" if "бодрум" in q_low else ("Даламан" if any(k in q_low for k in ("далам", "мармар", "фетх")) else "Анталья")
    if "оаэ" in c_low or "uae" in c_low or "эмират" in c_low:
        return "Абу-Даби" if "абу" in q_low else "Дубай"
    if "таиланд" in c_low or "thailand" in c_low:
        return "Паттайя" if "паттай" in q_low else "Пхукет"
    return c


def _extract_mcp_json(res: Any) -> Dict[str, Any]:
    if not isinstance(res, dict):
        return {}
    if isinstance(res.get("offers"), list) or isinstance(res.get("routes"), list):
        return res
    if isinstance(res.get("data"), dict):
        return res["data"]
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
    raw_flights = (
        details.get("flight_segments")
        if details.get("flight_segments") is not None
        else details.get("flights")
    )
    flights: List[Dict[str, Any]] = []
    if isinstance(raw_flights, list):
        flights = raw_flights
    elif isinstance(raw_flights, dict):
        # Convert dict keyed by string/int id into list-like lookup via wrapper
        def _fmt_leg_map(indices: List[Any], seg_map: Dict[str, Any]) -> str:
            segs: List[str] = []
            for idx in indices:
                f = seg_map.get(str(idx)) or seg_map.get(idx)
                if not isinstance(f, dict):
                    continue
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
    else:
        flights = []

    def _fmt_any_leg(indices: List[Any]) -> str:
        if isinstance(raw_flights, dict):
            return _fmt_leg_map(indices, raw_flights)
        return _fmt_leg(indices, flights)

    default_route = routes[0] if (routes and isinstance(routes[0], dict)) else None
    default_route_is_direct = bool(
        default_route
        and isinstance(default_route.get("outbound"), list) and len(default_route["outbound"]) == 1
        and isinstance(default_route.get("return"), list) and len(default_route["return"]) == 1
    )

    direct_routes = [
        r for r in routes
        if isinstance(r, dict)
        and isinstance(r.get("outbound"), list) and len(r["outbound"]) == 1
        and isinstance(r.get("return"), list) and len(r["return"]) == 1
    ]
    has_direct = bool(direct_routes)
    direct_flights_sample: List[str] = []
    if has_direct:
        seen_df = set()
        for dr in direct_routes:
            if len(direct_flights_sample) >= 2:
                break
            out_txt = _fmt_any_leg(dr.get("outbound") or [])
            ret_txt = _fmt_any_leg(dr.get("return") or [])
            lbl = "; ".join(x for x in (f"туда: {out_txt}" if out_txt else "", f"обратно: {ret_txt}" if ret_txt else "") if x)
            if lbl and lbl not in seen_df:
                seen_df.add(lbl)
                direct_flights_sample.append(lbl)

    flight_summary = "данные о рейсе не указаны"
    if default_route_is_direct:
        out_txt = _fmt_any_leg(default_route.get("outbound") or [])
        ret_txt = _fmt_any_leg(default_route.get("return") or [])
        extra = "; ".join(x for x in (f"туда: {out_txt}" if out_txt else "", f"обратно: {ret_txt}" if ret_txt else "") if x)
        flight_summary = f"ПРЯМОЙ рейс (включён в цену) — {extra}" if extra else "ПРЯМОЙ рейс (включён в цену)"
    elif has_direct:
        extra = direct_flights_sample[0] if direct_flights_sample else ""
        flight_summary = (
            f"⚠️ базовая цена с пересадкой; прямой рейс ({extra}) доступен за доплату на сайте"
            if extra
            else "⚠️ базовая цена с пересадкой; прямой рейс доступен за доплату на сайте"
        )
    elif routes:
        valid_routes = [
            r for r in routes
            if isinstance(r, dict) and isinstance(r.get("outbound"), list) and isinstance(r.get("return"), list)
        ]
        if valid_routes:
            chosen_route = min(valid_routes, key=lambda r: len(r["outbound"]) + len(r["return"]))
            out_n = len(chosen_route.get("outbound") or [])
            ret_n = len(chosen_route.get("return") or [])
            stops_out = max(0, out_n - 1)
            stops_ret = max(0, ret_n - 1)
            tag = f"с пересадкой ({stops_out} туда / {stops_ret} обратно)"
            out_txt = _fmt_any_leg(chosen_route.get("outbound") or [])
            ret_txt = _fmt_any_leg(chosen_route.get("return") or [])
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
        "default_route_is_direct": default_route_is_direct,
        "has_direct_route": has_direct,
        "direct_flights_sample": direct_flights_sample,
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
    strict_direct: bool = False,
    soft_criteria: Optional[List[str]] = None,
    target_hotels: Optional[List[str]] = None,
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
    primary_batch = unique_offers[:5]
    remaining = unique_offers[5:]

    sem = asyncio.Semaphore(5)

    # Pre-compute DIY flight/hotel params and launch them in parallel with get_tour_details
    # when strict_direct is active so Stage 2 finishes in ~20-25s instead of ~65s.
    import datetime as _dt
    dep_city = str(clean_args.get("departure_city") or "Москва").strip()
    dest = _resolve_flight_destination(
        str(clean_args.get("resort") or ""),
        str(clean_args.get("country") or ""),
        user_query,
    )
    d_from = str(clean_args.get("date_from") or "").strip()
    nights_min = int(clean_args.get("nights_min") or 6)
    adults = int(clean_args.get("adults") or 2)
    ret_date = ""
    if len(d_from) >= 10:
        try:
            ret_date = (_dt.date.fromisoformat(d_from[:10]) + _dt.timedelta(days=nights_min)).isoformat()
        except ValueError:
            ret_date = ""

    async def _diy_flights():
        if not (dep_city and dest and d_from):
            return {}
        f_args: Dict[str, Any] = {
            "origin": dep_city,
            "destination": dest,
            "depart_date": d_from,
            "adults": adults,
            "direct": True,
            "limit": 8,
        }
        if ret_date:
            f_args["return_date"] = ret_date
        try:
            r = await asyncio.wait_for(
                mcp_client.call_tool(
                    url, "search_flights", f_args,
                    api_token=api_token, timeout_s=min(25.0, timeout_s), extra_headers=extra_headers,
                ),
                timeout=26.0,
            )
            return _extract_mcp_json(r)
        except Exception as ef:
            logger.warning(f"[TRAVEL-PIPELINE] DIY flights failed: {ef}")
            return {}

    async def _diy_hotels():
        h_args = {k: v for k, v in clean_args.items() if k != "price_max"}
        h_args["limit"] = 40
        try:
            r = await asyncio.wait_for(
                mcp_client.call_tool(
                    url, "search_hotels", h_args,
                    api_token=api_token, timeout_s=min(40.0, timeout_s), extra_headers=extra_headers,
                ),
                timeout=41.0,
            )
            return _extract_mcp_json(r)
        except Exception as eh:
            logger.warning(f"[TRAVEL-PIPELINE] DIY hotels failed: {eh}")
            return {}

    diy_f_task = asyncio.create_task(_diy_flights()) if strict_direct else None
    diy_h_task = asyncio.create_task(_diy_hotels()) if strict_direct else None

    async def _fetch_one(off: Dict[str, Any]) -> Dict[str, Any]:
        oid = str(off.get("offer_id") or "")
        primary_src = str(off.get("source") or "").strip().lower()
        target_off = off
        # Prefer travelata provider_offer because leveltravel get_tour_details returns empty routes: [].
        if primary_src == "leveltravel":
            prov_offers = off.get("provider_offers") if isinstance(off.get("provider_offers"), list) else []
            trav_po = next(
                (
                    po for po in prov_offers
                    if isinstance(po, dict)
                    and str(po.get("source") or "").strip().lower() == "travelata"
                    and po.get("offer_id")
                ),
                None,
            )
            if trav_po:
                target_off = trav_po
                oid = str(trav_po["offer_id"])
                primary_src = "travelata"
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
        summary = _summarize_tour_details(target_off, det)

        # If strict_direct is requested and primary provider offer has a connecting route,
        # probe 1 alternative provider_offer (e.g. level.travel vs travelata) for the same hotel.
        if strict_direct and not summary.get("default_route_is_direct"):
            prov_offers = off.get("provider_offers") if isinstance(off.get("provider_offers"), list) else []
            alt_offer = next(
                (
                    po for po in prov_offers
                    if isinstance(po, dict)
                    and po.get("offer_id")
                    and str(po.get("offer_id")) != oid
                    and str(po.get("source") or "").strip().lower() != primary_src
                ),
                None,
            )
            if alt_offer:
                alt_oid = str(alt_offer["offer_id"])
                async with sem:
                    try:
                        alt_res = await asyncio.wait_for(
                            mcp_client.call_tool(
                                url,
                                "get_tour_details",
                                {"offer_id": alt_oid},
                                api_token=api_token,
                                timeout_s=min(15.0, timeout_s),
                                extra_headers=extra_headers,
                            ),
                            timeout=16.0,
                        )
                        alt_det = _extract_mcp_json(alt_res)
                        alt_summary = _summarize_tour_details(alt_offer, alt_det)
                        if alt_summary.get("default_route_is_direct"):
                            summary = alt_summary
                    except Exception as e_alt:
                        logger.debug(f"[TRAVEL-PIPELINE] alt provider probe failed: {e_alt}")

        return summary

    enriched = await asyncio.gather(*[_fetch_one(o) for o in primary_batch])

    # Direct-flight expansion: probe up to 2 higher-priced hotels if none has direct included by default
    if not any(e.get("default_route_is_direct") for e in enriched) and remaining:
        higher_priced = sorted(remaining, key=lambda o: float(o.get("price") or 0), reverse=True)[:2]
        extra_enriched = await asyncio.gather(*[_fetch_one(o) for o in higher_priced])
        enriched.extend(extra_enriched)

    any_direct_included = any(e.get("default_route_is_direct") for e in enriched)
    direct_included_count = sum(1 for e in enriched if e.get("default_route_is_direct"))
    any_direct = any(e.get("has_direct_route") for e in enriched)
    enriched.sort(
        key=lambda e: (
            2 if e.get("default_route_is_direct") else (1 if e.get("has_direct_route") else 0),
            float(e.get("stars") or 0),
            float(e.get("rating") or 0),
            -float(e.get("total_price") or 0) if not prefer_quality else float(e.get("total_price") or 0),
        ),
        reverse=True,
    )

    # DIY Constructor: await the already-running parallel direct flights + hotels tasks when needed.
    diy_section = ""
    if strict_direct and direct_included_count < 2:
        diy_f, diy_h = await asyncio.gather(
            diy_f_task if diy_f_task is not None else _diy_flights(),
            diy_h_task if diy_h_task is not None else _diy_hotels(),
        )
        raw_flights_list = (diy_f.get("flights") or diy_f.get("results") or diy_f.get("offers") or []) if isinstance(diy_f, dict) else []
        raw_hotels_list = (diy_h.get("offers") or diy_h.get("hotels") or diy_h.get("results") or []) if isinstance(diy_h, dict) else []

        direct_flights_parsed: List[Dict[str, Any]] = []
        for f in raw_flights_list:
            if not isinstance(f, dict):
                continue
            if int(f.get("transfers") or 0) != 0 or int(f.get("return_transfers") or 0) != 0:
                continue
            p_adult = int(round(float(f.get("price_per_adult") or 0)))
            p_tot = int(round(float(f.get("price_total_adults") or 0)))
            if adults > 1 and p_adult > 0 and p_tot <= p_adult:
                flight_total = p_adult * adults
            else:
                flight_total = p_tot or (p_adult * adults)
            if flight_total <= 0:
                continue

            dep_raw = str(f.get("departure_at") or "").strip()
            ret_raw = str(f.get("return_at") or "").strip()
            dur_to = int(f.get("duration_to_minutes") or 0)
            dep_str = dep_raw[:16].replace("T", " ")
            arr_str = ""
            ret_str = ret_raw[:16].replace("T", " ")
            stay_hours = 0.0
            stay_days = 0.0
            conv_score = 0
            try:
                dep_dt = _dt.datetime.fromisoformat(dep_raw) if dep_raw else None
                ret_dt = _dt.datetime.fromisoformat(ret_raw) if ret_raw else None
                if dep_dt:
                    dep_str = dep_dt.strftime("%d.%m %H:%M")
                    if 5 <= dep_dt.hour <= 13:
                        conv_score += 2
                    elif dep_dt.hour >= 20 or dep_dt.hour <= 2:
                        conv_score -= 2
                    if dur_to > 0:
                        arr_dt = dep_dt + _dt.timedelta(minutes=dur_to)
                        arr_str = arr_dt.strftime("%H:%M")
                        if ret_dt:
                            stay_hours = round(max(0.0, (ret_dt - arr_dt).total_seconds() / 3600.0), 1)
                            stay_days = round(stay_hours / 24.0, 1)
                if ret_dt:
                    ret_str = ret_dt.strftime("%d.%m %H:%M")
                    if 16 <= ret_dt.hour <= 23:
                        conv_score += 2
            except Exception:
                pass

            direct_flights_parsed.append({
                "airline": str(f.get("airline") or "").strip(),
                "flight_number": str(f.get("flight_number") or "").strip(),
                "origin_airport": str(f.get("origin_airport") or "").strip(),
                "destination_airport": str(f.get("destination_airport") or "").strip(),
                "departure_at": dep_raw,
                "return_at": ret_raw,
                "dep_str": dep_str,
                "arr_str": arr_str,
                "ret_str": ret_str,
                "stay_hours": stay_hours,
                "stay_days": stay_days,
                "conv_score": conv_score,
                "flight_total": flight_total,
                "url": str(f.get("url") or f.get("link") or "").strip(),
            })
        if direct_flights_parsed:
            cheapest_f = min(x["flight_total"] for x in direct_flights_parsed)
            direct_flights_parsed.sort(
                key=lambda x: (
                    0 if x["flight_total"] <= cheapest_f * 1.10 else 1,
                    -x["stay_hours"],
                    -x["conv_score"],
                    x["flight_total"],
                )
            )

        diy_combos: List[Dict[str, Any]] = []
        min_over_budget = 0
        if direct_flights_parsed and raw_hotels_list:
            best_f = direct_flights_parsed[0]
            for h in raw_hotels_list:
                if not isinstance(h, dict):
                    continue
                try:
                    h_price = int(round(float(h.get("price") or 0)))
                except (TypeError, ValueError):
                    continue
                if h_price <= 0:
                    continue
                combo_total = best_f["flight_total"] + h_price
                if min_over_budget == 0 or combo_total < min_over_budget:
                    min_over_budget = combo_total
                if price_max > 0 and combo_total > price_max:
                    continue
                diy_combos.append({
                    "hotel": h.get("hotel") or "",
                    "stars": h.get("stars"),
                    "rating": h.get("rating"),
                    "beach_line": h.get("beach_line"),
                    "beach_distance_m": h.get("beach_distance_m"),
                    "meal": h.get("meal") or "",
                    "check_in": h.get("check_in") or d_from,
                    "nights": h.get("nights") or nights_min,
                    "hotel_price": h_price,
                    "hotel_url": h.get("url") or "",
                    "flight_airline": best_f["airline"],
                    "flight_number": best_f["flight_number"],
                    "origin_airport": best_f["origin_airport"],
                    "destination_airport": best_f["destination_airport"],
                    "dep_str": best_f["dep_str"],
                    "arr_str": best_f["arr_str"],
                    "ret_str": best_f["ret_str"],
                    "stay_hours": best_f["stay_hours"],
                    "stay_days": best_f["stay_days"],
                    "flight_total": best_f["flight_total"],
                    "combo_total": combo_total,
                })
            diy_combos.sort(
                key=lambda c: (
                    float(c.get("stars") or 0),
                    float(c.get("rating") or 0),
                    -(float(c.get("beach_distance_m")) if c.get("beach_distance_m") is not None else 5000.0),
                    -float(c.get("combo_total") or 0),
                ) if prefer_quality else (
                    float(c.get("rating") or 0),
                    float(c.get("stars") or 0),
                    -float(c.get("combo_total") or 0),
                ),
                reverse=True,
            )

        logger.info(
            f"[TRAVEL-PIPELINE] DIY direct_flights={len(direct_flights_parsed)} "
            f"hotels={len(raw_hotels_list)} combos_in_budget={len(diy_combos)} min_over={min_over_budget}"
        )
        soft_list = [str(x).strip() for x in (soft_criteria or []) if str(x).strip()]
        target_list = [str(x).strip().lower() for x in (target_hotels or []) if str(x).strip()]
        if target_list and diy_combos:
            matched_t = [c for c in diy_combos if any(t in str(c.get("hotel") or "").lower() for t in target_list)]
            other_t = [c for c in diy_combos if c not in matched_t]
            diy_combos = matched_t + other_t
        combo_cap = 25 if soft_list else 5
        if diy_combos:
            diy_section = (
                "\n\nГОТОВЫЕ КОМБИНАЦИИ С ПРЯМЫМ РЕЙСОМ В БЮДЖЕТЕ (перелёт туда-обратно на всех туристов + отель отдельно, ПОЛНАЯ СУММА УЖЕ ПОСЧИТАНА!):\n"
                f"{json.dumps(diy_combos[:combo_cap], ensure_ascii=False, indent=2)[:36000]}\n"
            )
            if len(direct_flights_parsed) > 1:
                diy_section += (
                    f"Другие прямые рейсы: {json.dumps(direct_flights_parsed[1:3], ensure_ascii=False)}\n"
                )
        elif direct_flights_parsed or raw_hotels_list:
            diy_section = (
                "\n\nКОНСТРУКТОР (отдельно прямой авиабилет + отель без перелёта):\n"
                f"Прямые авиабилеты: {json.dumps(direct_flights_parsed[:3], ensure_ascii=False)[:10000]}\n"
                f"Отели отдельно: {json.dumps(raw_hotels_list[:5], ensure_ascii=False)[:12000]}\n"
            )

    direct_packages = [e for e in enriched if e.get("default_route_is_direct")]
    if strict_direct:
        if not direct_packages and not (diy_section and "ГОТОВЫЕ КОМБИНАЦИИ С ПРЯМЫМ РЕЙСОМ" in diy_section):
            budget_note = f" до {int(price_max):,} ₽".replace(",", " ") if price_max > 0 else ""
            min_note = ""
            if "min_over_budget" in locals() and min_over_budget > 0:
                min_note = f" (ближайший прямой вариант от {int(min_over_budget):,} ₽)".replace(",", " ")
            no_direct_html = (
                f"✈️ <b>Прямых вариантов в бюджете не нашлось</b>\n"
                f"По запросу «{user_query or 'тур'}» нет вариантов с прямым рейсом{budget_note}{min_note}.\n\n"
                f"💡 Поменяйте параметры (бюджет/даты) или напишите, чтобы я поискал варианты с пересадками."
            )
            return {
                "card_html": no_direct_html,
                "voice_summary": f"Прямых вариантов{budget_note} сейчас не нашлось{min_note}. Поменяйте параметры или скажите, чтобы я поискал с пересадками.",
                "offers_count": 0,
            }
        enriched_for_llm = direct_packages
    else:
        enriched_for_llm = enriched

    enriched_json = json.dumps(enriched_for_llm, ensure_ascii=False, indent=2)
    has_diy_combos = "ГОТОВЫЕ КОМБИНАЦИИ С ПРЯМЫМ РЕЙСОМ" in diy_section
    if strict_direct:
        if has_diy_combos and not direct_packages:
            direct_rule = (
                "СТРОГИЙ РЕЖИМ «ТОЛЬКО ПРЯМЫЕ РЕЙСЫ» (`strict_direct: true`): "
                "Пересадочные туры ПОЛНОСТЬЮ ИСКЛЮЧЕНЫ — не упоминай ни пересадки, ни «доплату на сайте». "
                "Покажи ТОЛЬКО проверенные прямые варианты из раздела <b>ГОТОВЫЕ КОМБИНАЦИИ С ПРЯМЫМ РЕЙСОМ В БЮДЖЕТЕ</b>: "
                "для каждого укажи `combo_total` (полная сумма за всех туристов!), отель/звёзды/рейтинг/пляж/питание со ссылкой, "
                "авиакомпанию, номер рейса, время вылета/прилёта/обратно (`dep_str`, `arr_str`, `ret_str`) и чистое время на курорте (`stay_days` дн. / `stay_hours` ч)."
            )
        else:
            direct_rule = (
                "СТРОГИЙ РЕЖИМ «ТОЛЬКО ПРЯМЫЕ РЕЙСЫ» (`strict_direct: true`): "
                "В данных оставлены ТОЛЬКО проверенные прямые варианты (пересадки полностью исключены). "
                "Не упоминай пересадки или доплаты на сайте. Покажи точную итоговую цену, время вылета/прилёта и чистое время на курорте."
            )
    else:
        direct_rule = (
            "В выдаче есть туры, где ПРЯМОЙ рейс УЖЕ ВКЛЮЧЁН в цену (`default_route_is_direct: true`) — ставь их строго первыми!"
            if any_direct_included
            else (
                "ВАЖНО: среди проверенных вариантов базовая цена идёт С ПЕРЕСАДКОЙ (`default_route_is_direct: false`), "
                "но у части туров прямой рейс (`has_direct_route: true`) доступен ЗА ДОПЛАТУ на сайте — ОБЯЗАТЕЛЬНО честно предупреждай об этом!"
                if any_direct
                else "Прямых рейсов среди проверенных вариантов не найдено — честно укажи это и отбери лучшие по стыковкам/рейтингу."
            )
        )

    soft_list_prompt = [str(x).strip() for x in (soft_criteria or []) if str(x).strip()]
    serper_text = ""
    serper_key = str((options or {}).get("serper_api_key") or "").strip()
    if soft_list_prompt and serper_key:
        serper_client = None
        try:
            try:
                from .serper_search import SerperSearchClient
            except ImportError:
                from serper_search import SerperSearchClient
            serper_client = SerperSearchClient()
            serper_q = f"{dest} отели 5 звезд {' '.join(soft_list_prompt[:2])} год открытия реновация"
            serper_res = await serper_client.search(serper_q, serper_key, num=8, timeout_s=6.0)
            if isinstance(serper_res, dict):
                serper_text = str(serper_res.get("answer") or serper_res.get("text") or "").strip()
            elif isinstance(serper_res, str):
                serper_text = serper_res.strip()
            logger.info(f"[TRAVEL-PIPELINE] Serper soft-criteria lookup: {len(serper_text)} chars")
        except Exception as e_serp:
            logger.warning(f"[TRAVEL-PIPELINE] Serper soft-criteria lookup failed: {e_serp}")
        finally:
            if serper_client is not None:
                try:
                    await serper_client.close()
                except Exception:
                    pass

    soft_block = ""
    if soft_list_prompt:
        soft_block = (
            f"\nКАЧЕСТВЕННЫЕ КРИТЕРИИ ОТБОРА (проверь отели из списка ниже по справке из Google/Serper, если она есть, и по собственным знаниям о годах открытия/реновации, бухтах, подогреваемых бассейнах и т.д.!):\n"
            f"- {'; '.join(soft_list_prompt)}\n"
            f"Выбирай СТРОГО из реально доступных в бюджете отелей выше (не выдумывай отели вне списка). "
            f"Жёстко отсеивай старые/неподходящие отели и под каждым из 3–5 лучших коротко напиши, почему он прошёл проверку.\n"
        )
    serper_section = f"\n\nСПРАВКА ИЗ GOOGLE (Serper):\n{serper_text[:6000]}\n" if serper_text else ""
    expert_prompt = (
        f"Ты опытный персональный турагент. Исходный запрос пользователя: {user_query or 'Подбери лучшие туры.'}\n\n"
        f"Ниже проверенные карточки {len(enriched)} лучших туров (уже запрошены полные детали перелётов, доплат `oil_tax`, номеров и ссылок).\n"
        f"ВАЖНО: {direct_rule}\n{soft_block}\n"
        f"Сформируй компактную экспертную карточку строго в формате **Telegram HTML**:\n"
        f"1. Разрешены ТОЛЬКО теги: <b>, <i>, <a href=\"URL\">, <code>. НЕ используй Markdown (**, ##, []()), списки <ul>/<li> и <br>. Символ & экранируй как &amp;.\n"
        f"2. Все цены пиши СТРОГО ЦИФРАМИ (используй `total_price` с учётом `oil_tax`; если `oil_tax > 0`, упомяни «с учётом топливного сбора»).\n"
        f"3. Выбери 4–5 лучших проверенных туров. Для каждого укажи:\n"
        f"   1. <a href=\"URL\">Отель X★</a> — <b>ИТОГОВАЯ ЦЕНА ₽</b> (рейтинг, пляж м, питание, даты/ночи)\n"
        f"      ✈️ <i>прямой / пересадка, авиакомпания и время вылета если есть</i>\n"
        f"   Если URL пуст — пиши название без тега <a>.\n"
        f"4. Заголовок в начале: ✈️ <b>Экспертная подборка туров: {user_query or 'путешествия'}</b>\n"
        f"5. В конце: 💡 <b>Вердикт турагента:</b> 1–2 предложения — какой вариант лучший и какие есть подвохи (пересадки, ночной вылет, далёкий пляж, сборы).\n\n"
        f"ДАННЫЕ:\n{enriched_json[:100000]}{diy_section}{serper_section}"
    )

    big_res = await big_model_pool.run_text_task(
        expert_prompt,
        options,
        enable_google_search=False,
    )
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


def _sanitize_travel_dates(tool_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure travel dates are never in the past and limits are sensible."""
    import datetime

    clean = dict(args or {})
    today = datetime.date.today()

    def _fix_iso(val: Any) -> Optional[datetime.date]:
        s = str(val or "").strip()
        if len(s) < 10:
            return None
        try:
            d = datetime.date.fromisoformat(s[:10])
        except ValueError:
            return None
        while d < today:
            try:
                d = d.replace(year=d.year + 1)
            except ValueError:
                d = d + datetime.timedelta(days=365)
        return d

    for key in ("date_from", "date_to", "depart_date", "return_date"):
        if key in clean and clean[key]:
            fixed = _fix_iso(clean[key])
            if fixed is not None:
                clean[key] = fixed.isoformat()

    if clean.get("date_from") and clean.get("date_to"):
        d1 = _fix_iso(clean["date_from"])
        d2 = _fix_iso(clean["date_to"])
        if d1 and d2 and d2 < d1:
            clean["date_to"] = (d1 + datetime.timedelta(days=5)).isoformat()

    if tool_name in ("search_tours", "search_hotels"):
        try:
            lim = int(clean.get("limit") or 0)
        except (TypeError, ValueError):
            lim = 0
        if lim < 20:
            clean["limit"] = 20
    elif tool_name == "search_flights":
        try:
            lim = int(clean.get("limit") or 0)
        except (TypeError, ValueError):
            lim = 0
        if lim < 10:
            clean["limit"] = 10

    return clean


def _pick_light_model(options: Dict[str, Any]) -> str:
    models = options.get("big_models") if isinstance(options.get("big_models"), list) else []
    for m in models:
        if isinstance(m, dict) and m.get("enabled", True):
            mid = str(m.get("id") or m.get("model") or "").strip()
            if "flash-lite" in mid.lower():
                return mid
    for m in models:
        if isinstance(m, dict) and m.get("enabled", True):
            mid = str(m.get("id") or m.get("model") or "").strip()
            if "flash" in mid.lower():
                return mid
    return ""


async def run_travel_agent(
    *,
    query: str,
    db: Any,
    ha_api: Any,
    options: Dict[str, Any],
    dev: Optional[Dict[str, Any]] = None,
    speaker: str = "",
    on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    """3-stage travel agent: Lightweight JSON Planner -> Python MCP Workers -> Expert Aggregator."""
    import datetime
    import re as _re

    try:
        from .mcp_client import mcp_http_client_singleton
        from .big_models import big_model_pool_singleton
    except ImportError:
        from mcp_client import mcp_http_client_singleton
        from big_models import big_model_pool_singleton

    prov = db.get_provider("mcp.travel", mask_secrets=False) if db else None
    if not prov or not prov.get("enabled"):
        return {"status": "error", "error": "Провайдер mcp.travel не подключён или выключен."}
    cfg = prov.get("config") or {}
    url = str(cfg.get("url") or "").strip()
    api_token = str(cfg.get("api_token") or "").strip()
    extra_headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else None
    timeout_s = float(cfg.get("timeout_s") or 45.0)
    if not url:
        return {"status": "error", "error": "Не указан URL для mcp.travel."}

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
                hist = db.get_recent_dialogue(channel=channel, scope_id=scope_id, limit=12, ttl_seconds=7200)
            for h in hist:
                role = "Пользователь" if h.get("role") == "user" else "Ассистент"
                txt = str(h.get("text") or "").strip()
                if txt:
                    hist_lines.append(f"{role}: {txt[:800]}")
        except Exception:
            pass
    hist_text = "\n".join(hist_lines) if hist_lines else "(история пуста)"

    today = datetime.date.today()
    weekdays_ru = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
    today_str = f"{today.isoformat()} ({weekdays_ru[today.weekday()]})"

    if on_progress:
        try:
            await on_progress("🧭 Анализирую запрос, даты и параметры поиска...")
        except Exception:
            pass

    try:
        from search_wizard import maybe_start_search_wizard
    except ImportError:
        from .search_wizard import maybe_start_search_wizard
    wiz_res = await maybe_start_search_wizard(
        kind="travel",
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

    # Stage 1: Lightweight Planner (1 fast LLM call)
    planner_prompt = (
        f"Ты планировщик запросов для Travel Search RU MCP.\n"
        f"Сегодня: {today_str}.\n\n"
        f"История диалога (ОБЯЗАТЕЛЬНО учитывай списки отелей, даты, состав и бюджет из неё!):\n{hist_text}\n\n"
        f"Текущий запрос пользователя: {query}\n\n"
        f"Доступные инструменты и их основные аргументы:\n"
        f"- search_tours: departure_city, country, resort, date_from (YYYY-MM-DD), date_to (YYYY-MM-DD, окно <=31 дня), "
        f"nights_min, nights_max, adults, kids_ages (list int), meal (RO/BB/HB/FB/AI/UAI), stars_min, stars_max, price_max, limit (20), hotels (list латиницей), beach_line_max.\n"
        f"- search_hotels: те же аргументы, без перелёта.\n"
        f"- search_flights: origin, destination, depart_date (YYYY-MM-DD), return_date (YYYY-MM-DD), adults, children, infants, direct (bool), limit (10).\n"
        f"- search_train_tickets: origin, destination, depart_date (YYYY-MM-DD), limit (10).\n"
        f"- search_activities: city, query, date_from, date_to, persons, limit (10).\n\n"
        f"ПРАВИЛА:\n"
        f"1. Если нужный месяц уже прошёл в текущем году — ставь следующий год.\n"
        f"2. `date_to` — это ПОСЛЕДНЯЯ ДАТА ВЫЛЕТА, а НЕ дата возвращения! Если пользователь указал «прилёт до DD.MM включительно, N ночей», вычитай N дней (например, прилёт до 08.03, 6 ночей -> `date_to = \"2027-03-02\"`). Если названа конкретная дата вылета («на 27-е», «вылет 27 февраля») — ставь `date_from = date_to = \"2027-02-27\"`. Для search_tours/search_hotels всегда ставь `limit=20`, `adults=2` и `departure_city=\"Москва\"` (если город вылета не указан явно). Для бухт/районов (Макади Бэй, Сахл Хашиш, Эль-Гуна, Сома Бэй, Наама Бэй, Шаркс Бэй) используй формат `resort=\"Регион: Район\"` (например, `\"Хургада: Макади Бэй\"` или `\"Хургада: Сахл Хашиш\"`), а в `fallback_args` ставь общий `resort=\"Хургада\"`.\n"
        f"3. НЕ придумывай длинные списки отелей для `hotels`! Передавай `hotels` (не более 5 названий латиницей) ТОЛЬКО если пользователь сам явно назвал конкретные отели для сравнения.\n"
        f"4. Для «лучший/хороший отель» или бюджета >=120000₽ ставь stars_min=5 и для пляжных стран (Египет/Турция/ОАЭ) meal=\"AI\".\n"
        f"5. Заполни `fallback_args` (чуть шире даты или без price_max/stars_min=4), если основной запрос может вернуть пусто.\n\n"
        f"Верни СТРОГО валидный JSON без markdown:\n"
        f"{{\"tool\": \"search_tours\", \"strict_direct\": true, \"soft_criteria\": [], \"target_hotels\": [], \"args\": {{...}}, \"fallback_args\": {{...}}}}\n"
        f"В `soft_criteria` выноси качественные пожелания к отелю, которых нет в API (например: «безветренная бухта», «подогреваемый бассейн», «свежая реновация», «коралловый риф», «18+»). В `target_hotels` — только явно названные пользователем отели (максимум 5)."
    )

    plan_res = await big_model_pool_singleton.run_text_task(
        planner_prompt,
        options,
        preferred_model=_pick_light_model(options),
    )
    if not plan_res.get("success") or not (plan_res.get("text") or "").strip():
        return {"status": "error", "error": "Не удалось составить план поиска путешествия."}

    plan_raw = plan_res["text"].strip()
    if plan_raw.startswith("```"):
        plan_raw = plan_raw.split("\n", 1)[-1]
        if plan_raw.endswith("```"):
            plan_raw = plan_raw[:-3].strip()
    try:
        plan = json.loads(plan_raw)
    except Exception:
        m = _re.search(r"\{.*\}", plan_raw, _re.S)
        if not m:
            return {"status": "error", "error": "Планировщик вернул некорректный JSON."}
        plan = json.loads(m.group(0))

    tool_name = str(plan.get("tool") or "search_tours").strip()
    q_low_agent = (query or "").lower()
    allow_transfers = (
        "без пересад" not in q_low_agent
        and any(tok in q_low_agent for tok in ("с пересадк", "можно пересад", "любой рейс", "с любым перел", "необязательно прям", "пересадки ок"))
    )
    strict_direct = not allow_transfers
    args = _sanitize_travel_dates(tool_name, plan.get("args") or {})
    if tool_name in ("search_tours", "search_hotels", "get_cheapest_travelata_tours") and not str(args.get("departure_city") or "").strip():
        args["departure_city"] = "Москва"
    fallback_args = _sanitize_travel_dates(tool_name, plan.get("fallback_args") or {}) if isinstance(plan.get("fallback_args"), dict) and plan.get("fallback_args") else None
    if fallback_args and tool_name in ("search_tours", "search_hotels", "get_cheapest_travelata_tours") and not str(fallback_args.get("departure_city") or "").strip():
        fallback_args["departure_city"] = "Москва"
    if isinstance(args.get("hotels"), list) and len(args["hotels"]) > 6:
        logger.info(f"[TRAVEL-AGENT] Dropping overly long hotels list ({len(args['hotels'])}) to avoid empty MCP response")
        args.pop("hotels", None)
    if fallback_args and isinstance(fallback_args.get("hotels"), list) and len(fallback_args["hotels"]) > 6:
        fallback_args.pop("hotels", None)

    soft_criteria = [str(x).strip() for x in (plan.get("soft_criteria") or []) if str(x).strip()] if isinstance(plan.get("soft_criteria"), list) else []
    target_hotels = [str(x).strip() for x in (plan.get("target_hotels") or []) if str(x).strip()][:5] if isinstance(plan.get("target_hotels"), list) else []
    logger.info(f"[TRAVEL-AGENT] Planned tool={tool_name} soft={soft_criteria} args={json.dumps(args, ensure_ascii=False)}")

    # Stage 2: Python Workers (0 LLM calls)
    initial_res = await mcp_http_client_singleton.call_tool(
        url,
        tool_name,
        args,
        api_token=api_token,
        timeout_s=timeout_s,
        extra_headers=extra_headers,
    )
    parsed_init = _extract_mcp_json(initial_res)
    has_items = bool(parsed_init.get("offers") or parsed_init.get("flights") or parsed_init.get("tickets") or parsed_init.get("activities") or parsed_init.get("results"))

    if not has_items and fallback_args:
        logger.info(f"[TRAVEL-AGENT] Primary returned empty, retrying fallback_args={json.dumps(fallback_args, ensure_ascii=False)}")
        fb_res = await mcp_http_client_singleton.call_tool(
            url,
            tool_name,
            fallback_args,
            api_token=api_token,
            timeout_s=timeout_s,
            extra_headers=extra_headers,
        )
        fb_parsed = _extract_mcp_json(fb_res)
        if fb_parsed.get("offers") or fb_parsed.get("flights") or fb_parsed.get("tickets") or fb_parsed.get("activities") or fb_parsed.get("results"):
            initial_res = fb_res
            args = fallback_args

    # Stage 3: Expert Aggregation & Telegram HTML card (1 big LLM call)
    card_html = ""
    if tool_name == "search_tours" and isinstance(initial_res, dict) and initial_res.get("status") == "ok":
        pipe_res = await run_expert_tour_pipeline(
            mcp_client=mcp_http_client_singleton,
            url=url,
            api_token=api_token,
            extra_headers=extra_headers,
            timeout_s=timeout_s,
            clean_args=args,
            initial_res=initial_res,
            user_query=query,
            options=options,
            big_model_pool=big_model_pool_singleton,
            strict_direct=strict_direct,
            soft_criteria=soft_criteria,
            target_hotels=target_hotels,
            on_progress=on_progress,
        )
        if pipe_res and pipe_res.get("card_html"):
            card_html = pipe_res["card_html"]

    if not card_html:
        if tool_name == "search_tours" and strict_direct:
            return {
                "status": "error",
                "error": "Не удалось сформировать подборку с прямыми рейсами, попробуйте повторить запрос.",
            }
        raw_json = json.dumps(_extract_mcp_json(initial_res), ensure_ascii=False)
        card_prompt = (
            f"Ты опытный персональный турагент. Запрос пользователя: {query}\n"
            f"Инструмент: `{tool_name}`, параметры: {json.dumps(args, ensure_ascii=False)}\n\n"
            f"Сформируй компактную, красивую карточку строго в формате **Telegram HTML**:\n"
            f"1. Разрешены ТОЛЬКО теги: <b>, <i>, <a href=\"URL\">, <code>. НЕ используй Markdown. Символ & экранируй как &amp;.\n"
            f"2. Все цены пиши СТРОГО ЦИФРАМИ (например: <b>61 215 ₽</b>).\n"
            f"3. Выбери 4–6 лучших вариантов со ссылками (если URL есть в данных).\n"
            f"4. Заголовок: ✈️ <b>Подборка: {query}</b>\n"
            f"5. В конце: 💡 <b>Сводка:</b> 1–2 предложения.\n\n"
            f"ДАННЫЕ:\n{raw_json[:120000]}"
        )
        big_res = await big_model_pool_singleton.run_text_task(card_prompt, options)
        if big_res.get("success") and (big_res.get("text") or "").strip():
            card_html = big_res["text"].strip()
            if card_html.startswith("```"):
                card_html = card_html.split("\n", 1)[-1]
                if card_html.endswith("```"):
                    card_html = card_html[:-3].strip()

    if not card_html:
        return {"status": "error", "error": "Не удалось сформировать подборку путешествий."}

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
                        "query": query,
                        "is_cian": False,
                        "is_travel": True,
                        "strict_direct": strict_direct,
                        "price_max": args.get("price_max"),
                        "travel_criteria": json.dumps(args, ensure_ascii=False)[:400],
                        "summary": plain_summary[:500],
                    },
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
            logger.warning(f"[TRAVEL-AGENT] Telegram send failed: {tg_ex}")

    try:
        db.save_rich_result(
            kind="travel",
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
            f"Подробная карточка с проверенными рейсами, ценами цифрами и кликабельными ссылками УЖЕ отправлена в {tg_dest_label}. "
            "НЕ перечисляй весь список и НЕ читай ссылки. Кратко (1–2 предложения) назови лучший вариант и главную цену."
            if tg_sent
            else "Кратко озвучь лучшие варианты и цены из summary."
        ),
    }
