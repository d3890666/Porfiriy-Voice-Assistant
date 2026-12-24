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


def _build_leveltravel_direct_url(offer: Dict[str, Any], strict_direct: bool) -> str:
    """Build a direct Level.Travel hotel URL with `&offer_flight=direct_flight` when possible."""
    if not strict_direct or not isinstance(offer, dict):
        return ""
    oid = str(offer.get("offer_id") or "").strip()
    if not oid.startswith("leveltravel:"):
        return ""
    import re as _re
    tail = oid[len("leveltravel:"):]
    if ":" not in tail:
        return ""
    after_b64 = tail.split(":", 1)[1]
    if "?" in after_b64:
        hotel_id, qs = after_b64.split("?", 1)
    else:
        hotel_id, qs = after_b64, ""
    hotel_id = hotel_id.strip()
    if not hotel_id.isdigit():
        return ""
    slug = _re.sub(r"[^A-Za-z0-9]+", "_", str(offer.get("hotel") or "")).strip("_")
    path = f"{hotel_id}-{slug}" if slug else hotel_id
    if qs:
        if "offer_flight=" not in qs:
            qs = f"{qs}&offer_flight=direct_flight"
        return f"https://level.travel/hotels/{path}?{qs}"
    return f"https://level.travel/hotels/{path}?offer_flight=direct_flight"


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


_HOTEL_FILLER_TOKENS = {
    "hotel", "resort", "spa", "beach", "bay", "by", "the", "and",
    "egypt", "hurghada", "sharm", "el", "sheikh", "adults", "only",
}


def _normalize_hotel_tokens(name: str) -> set[str]:
    import re as _re
    s = (name or "").lower().replace("pickalbatros", "albatros")
    s = _re.sub(r"[^a-z0-9а-яё]+", " ", s)
    toks = [t for t in s.split() if len(t) >= 2 and not t.isdigit()]
    distinct = {t for t in toks if t not in _HOTEL_FILLER_TOKENS}
    return distinct if distinct else set(toks)


def _fuzzy_match_hotel(hotel_name: str, keywords: List[str]) -> Optional[str]:
    if not hotel_name or not keywords:
        return None
    h_norm = hotel_name.lower().replace("pickalbatros", "albatros")
    h_toks = _normalize_hotel_tokens(hotel_name)
    for kw in keywords:
        kw_s = str(kw or "").strip()
        if not kw_s:
            continue
        kw_norm = kw_s.lower().replace("pickalbatros", "albatros")
        if kw_norm in h_norm:
            return kw_s
        kw_toks = _normalize_hotel_tokens(kw_s)
        if not kw_toks:
            continue
        overlap = kw_toks & h_toks
        if len(overlap) == len(kw_toks) or (len(kw_toks) >= 2 and len(overlap) >= 2):
            return kw_s
    return None


def _parse_direct_flights(raw_flights_list: List[Any], adults: int) -> List[Dict[str, Any]]:
    import datetime as _dt
    parsed: List[Dict[str, Any]] = []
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

        parsed.append({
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
    return parsed


def _sort_direct_flights(flights: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not flights:
        return []
    cheapest = min(x["flight_total"] for x in flights)
    return sorted(
        flights,
        key=lambda x: (
            0 if x["flight_total"] <= cheapest * 1.10 else 1,
            -x["stay_hours"],
            -x["conv_score"],
            x["flight_total"],
        ),
    )


def _strip_code_fence(text: str) -> str:
    s = (text or "").strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[-1]
        if s.endswith("```"):
            s = s[:-3].strip()
    return s


async def _run_travel_react_loop(
    *,
    query: str,
    hist_text: str,
    today_str: str,
    strict_direct: bool,
    mcp_client: Any,
    url: str,
    api_token: str,
    extra_headers: Optional[Dict[str, str]],
    timeout_s: float,
    options: Dict[str, Any],
    big_model_pool: Any,
    on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    """Iterative ReAct travel agent (up to 5 steps) with 5 clean Python tool wrappers."""
    import datetime as _dt
    import re as _re
    import time as _time

    max_steps = 5
    deadline = _time.monotonic() + 140.0
    state: Dict[str, Any] = {
        "direct_flights": [],
        "has_direct_packages": False,
        "non_tour_used": False,
    }
    scratchpad_parts: List[str] = []

    def _merge_flights(new_flights: List[Dict[str, Any]]) -> None:
        seen = {
            (f.get("airline"), f.get("flight_number"), f.get("departure_at"), f.get("flight_total"))
            for f in state["direct_flights"]
        }
        for nf in new_flights:
            key = (nf.get("airline"), nf.get("flight_number"), nf.get("departure_at"), nf.get("flight_total"))
            if key not in seen:
                seen.add(key)
                state["direct_flights"].append(nf)
        state["direct_flights"] = _sort_direct_flights(state["direct_flights"])

    async def _tool_web_research(targs: Dict[str, Any]) -> Dict[str, Any]:
        raw_qs = targs.get("queries")
        if isinstance(raw_qs, str):
            queries = [raw_qs.strip()]
        elif isinstance(raw_qs, list):
            queries = [str(x).strip() for x in raw_qs if str(x).strip()][:3]
        else:
            queries = []
        serper_key = str((options or {}).get("serper_api_key") or "").strip()
        if not serper_key or not queries:
            return {"tool": "web_research", "results": [], "note": "serper_api_key not set or empty queries"}
        try:
            from .serper_search import SerperSearchClient
        except ImportError:
            from serper_search import SerperSearchClient
        client = SerperSearchClient()
        try:
            async def _one(q: str) -> Dict[str, Any]:
                try:
                    res = await client.search(q, serper_key, num=6, timeout_s=6.0)
                    ans = str(res.get("answer") or res.get("text") or "").strip() if isinstance(res, dict) else str(res or "")
                    return {"query": q, "answer": ans[:2500]}
                except Exception as ex:
                    return {"query": q, "error": str(ex)[:200]}
            out = await asyncio.gather(*[_one(q) for q in queries])
            logger.info(f"[TRAVEL-REACT] web_research: {len(queries)} queries done")
            return {"tool": "web_research", "results": list(out)}
        finally:
            try:
                await client.close()
            except Exception:
                pass

    async def _tool_find_direct_flights(targs: Dict[str, Any]) -> Dict[str, Any]:
        origin = str(targs.get("origin") or "Москва").strip()
        dest_raw = str(targs.get("destination") or "").strip()
        dest = _resolve_flight_destination(dest_raw, dest_raw, query) or dest_raw
        adults = int(targs.get("adults") or 2)
        nights = int(targs.get("nights") or 6)
        raw_dates = targs.get("depart_dates") or targs.get("depart_date")
        if isinstance(raw_dates, str):
            dates = [raw_dates.strip()]
        elif isinstance(raw_dates, list):
            dates = [str(x).strip() for x in raw_dates if str(x).strip()][:3]
        else:
            dates = []
        if not dates:
            return {"tool": "find_direct_flights", "error": "depart_date is required"}

        async def _one_date(d_in: str) -> List[Dict[str, Any]]:
            fixed = _sanitize_travel_dates("search_flights", {"depart_date": d_in}).get("depart_date") or d_in
            ret_date = ""
            if len(fixed) >= 10:
                try:
                    ret_date = (_dt.date.fromisoformat(fixed[:10]) + _dt.timedelta(days=nights)).isoformat()
                except ValueError:
                    ret_date = ""
            f_args: Dict[str, Any] = {
                "origin": origin,
                "destination": dest,
                "depart_date": fixed,
                "adults": adults,
                "direct": True,
                "limit": 10,
            }
            if ret_date:
                f_args["return_date"] = ret_date
            try:
                r = await asyncio.wait_for(
                    mcp_client.call_tool(url, "search_flights", f_args, api_token=api_token, timeout_s=min(25.0, timeout_s), extra_headers=extra_headers),
                    timeout=26.0,
                )
                data = _extract_mcp_json(r)
                raw_fl = (data.get("flights") or data.get("results") or data.get("offers") or []) if isinstance(data, dict) else []
                return _parse_direct_flights(raw_fl, adults)
            except Exception as ef:
                logger.warning(f"[TRAVEL-REACT] find_direct_flights({fixed}) failed: {ef}")
                return []

        batches = await asyncio.gather(*[_one_date(d) for d in dates])
        found: List[Dict[str, Any]] = []
        for b in batches:
            found.extend(b)
        _merge_flights(found)
        return {
            "tool": "find_direct_flights",
            "origin": origin,
            "destination": dest,
            "found_direct_count": len(found),
            "top_direct_flights": state["direct_flights"][:6],
        }

    async def _tool_find_hotels_with_direct(targs: Dict[str, Any]) -> Dict[str, Any]:
        adults = int(targs.get("adults") or 2)
        nights_min = int(targs.get("nights_min") or targs.get("nights") or 6)
        nights_max = int(targs.get("nights_max") or nights_min)
        country = str(targs.get("country") or "").strip()
        resort = str(targs.get("resort") or "").strip()
        date_from = str(targs.get("date_from") or "").strip()
        date_to = str(targs.get("date_to") or date_from).strip()
        meal = str(targs.get("meal") or "").strip()
        stars_min = targs.get("stars_min")
        price_max = float(targs.get("price_max") or 0)
        ignore_budget = bool(targs.get("ignore_budget"))
        hotel_keywords = [str(x).strip() for x in (targs.get("hotel_keywords") or []) if str(x).strip()]
        try:
            lim = max(40, min(100, int(targs.get("limit") or 100)))
        except (TypeError, ValueError):
            lim = 100

        h_args: Dict[str, Any] = {
            "departure_city": "Москва",
            "nights_min": nights_min,
            "nights_max": nights_max,
            "adults": adults,
            "limit": lim,
        }
        if country:
            h_args["country"] = country
        if resort:
            h_args["resort"] = resort
        if date_from:
            h_args["date_from"] = date_from
        if date_to:
            h_args["date_to"] = date_to
        if meal:
            h_args["meal"] = meal
        if stars_min is not None:
            h_args["stars_min"] = stars_min
        h_args = _sanitize_travel_dates("search_hotels", h_args)
        h_args["limit"] = lim

        if strict_direct and not state["direct_flights"] and h_args.get("date_from"):
            await _tool_find_direct_flights({
                "origin": "Москва",
                "destination": resort or country,
                "depart_date": h_args["date_from"],
                "nights": nights_min,
                "adults": adults,
            })

        try:
            r = await asyncio.wait_for(
                mcp_client.call_tool(url, "search_hotels", h_args, api_token=api_token, timeout_s=min(45.0, timeout_s), extra_headers=extra_headers),
                timeout=46.0,
            )
            data = _extract_mcp_json(r)
            raw_hotels = (data.get("offers") or data.get("hotels") or data.get("results") or []) if isinstance(data, dict) else []
        except Exception as eh:
            logger.warning(f"[TRAVEL-REACT] find_hotels_with_direct failed: {eh}")
            raw_hotels = []

        # Deduplicate by hotel name keeping cheapest
        by_name: Dict[str, Dict[str, Any]] = {}
        for h in raw_hotels:
            if not isinstance(h, dict):
                continue
            nm = str(h.get("hotel") or "").strip()
            if not nm:
                continue
            try:
                hp = int(round(float(h.get("price") or 0)))
            except (TypeError, ValueError):
                continue
            if hp <= 0:
                continue
            key = nm.lower()
            if key not in by_name or hp < int(round(float(by_name[key].get("price") or 0))):
                by_name[key] = h

        matched_kws: List[str] = []
        missing_kws: List[str] = []
        if hotel_keywords:
            for kw in hotel_keywords:
                if any(_fuzzy_match_hotel(str(h.get("hotel") or ""), [kw]) for h in by_name.values()):
                    matched_kws.append(kw)
                else:
                    missing_kws.append(kw)
            if missing_kws:
                async def _kw_probe(kw: str) -> List[Dict[str, Any]]:
                    out_items: List[Dict[str, Any]] = []
                    variants = [kw]
                    norm_kw = _re.sub(r"(?i)pickalbatros", "Albatros", kw)
                    if norm_kw != kw:
                        variants.append(norm_kw)
                    resorts_to_try = [h_args.get("resort")]
                    if isinstance(h_args.get("resort"), str) and ":" in h_args["resort"]:
                        resorts_to_try.append(h_args["resort"].split(":", 1)[0].strip())
                    for vk in variants:
                        for rs in resorts_to_try:
                            pa = dict(h_args)
                            if rs:
                                pa["resort"] = rs
                            pa["hotels"] = [vk]
                            pa["limit"] = 10
                            try:
                                pr = await asyncio.wait_for(
                                    mcp_client.call_tool(url, "search_hotels", pa, api_token=api_token, timeout_s=20.0, extra_headers=extra_headers),
                                    timeout=21.0,
                                )
                                pd = _extract_mcp_json(pr)
                                got = (pd.get("offers") or pd.get("hotels") or pd.get("results") or []) if isinstance(pd, dict) else []
                                out_items.extend(got)
                                if got:
                                    return out_items
                            except Exception:
                                pass
                    return out_items
                probe_batches = await asyncio.gather(*[_kw_probe(kw) for kw in missing_kws[:3]])
                for pb in probe_batches:
                    for h in pb:
                        if not isinstance(h, dict):
                            continue
                        nm = str(h.get("hotel") or "").strip()
                        if nm and nm.lower() not in by_name:
                            by_name[nm.lower()] = h
                matched_kws = [kw for kw in hotel_keywords if any(_fuzzy_match_hotel(str(h.get("hotel") or ""), [kw]) for h in by_name.values())]
                missing_kws = [kw for kw in hotel_keywords if kw not in matched_kws]

        best_f = state["direct_flights"][0] if state["direct_flights"] else None
        in_budget: List[Dict[str, Any]] = []
        above_budget: List[Dict[str, Any]] = []
        for h in by_name.values():
            nm = str(h.get("hotel") or "").strip()
            try:
                hp = int(round(float(h.get("price") or 0)))
            except (TypeError, ValueError):
                continue
            if hp <= 0:
                continue
            mkw = _fuzzy_match_hotel(nm, hotel_keywords) if hotel_keywords else None
            if hotel_keywords and not mkw:
                continue
            combo_total = (best_f["flight_total"] + hp) if best_f else hp
            item = {
                "hotel": nm,
                "stars": h.get("stars"),
                "rating": h.get("rating"),
                "beach_line": h.get("beach_line"),
                "beach_distance_m": h.get("beach_distance_m"),
                "meal": h.get("meal") or "",
                "check_in": h.get("check_in") or h_args.get("date_from") or "",
                "nights": h.get("nights") or nights_min,
                "hotel_price": hp,
                "hotel_url": h.get("url") or "",
                "combo_total": combo_total,
            }
            if mkw:
                item["matched_keyword"] = mkw
            if price_max > 0 and not ignore_budget and combo_total > price_max:
                above_budget.append(item)
            else:
                in_budget.append(item)

        in_budget.sort(
            key=lambda c: (
                float(c.get("stars") or 0),
                float(c.get("rating") or 0),
                -(float(c.get("beach_distance_m")) if c.get("beach_distance_m") is not None else 5000.0),
                -float(c.get("combo_total") or 0),
            ),
            reverse=True,
        )
        above_budget.sort(key=lambda c: float(c.get("combo_total") or 0))
        show_above = ignore_budget or bool(hotel_keywords) or not in_budget
        return {
            "tool": "find_hotels_with_direct",
            "resort": resort or country,
            "total_hotels_scanned": len(by_name),
            "matched_keywords": matched_kws,
            "missing_keywords": missing_kws,
            "best_direct_flight": best_f,
            "in_budget": in_budget[:25],
            "above_budget": above_budget[:10] if show_above else [],
        }

    async def _tool_check_package_tours(targs: Dict[str, Any]) -> Dict[str, Any]:
        c_args = _sanitize_travel_dates("search_tours", dict(targs))
        hotel_keywords = [str(x).strip() for x in (c_args.pop("hotel_keywords", None) or []) if str(x).strip()]
        c_args.setdefault("departure_city", "Москва")
        c_args.setdefault("limit", 20)
        try:
            res = await asyncio.wait_for(
                mcp_client.call_tool(url, "search_tours", c_args, api_token=api_token, timeout_s=min(40.0, timeout_s), extra_headers=extra_headers),
                timeout=41.0,
            )
            data = _extract_mcp_json(res)
            offers = list(data.get("offers") or []) if isinstance(data.get("offers"), list) else []
        except Exception as ep:
            return {"tool": "check_package_tours", "error": str(ep)[:200], "offers": []}

        seen_h: set[str] = set()
        uniq: List[Dict[str, Any]] = []
        for off in offers:
            if not isinstance(off, dict) or not off.get("offer_id"):
                continue
            hk = str(off.get("hotel") or "").strip().lower()
            if hk and hk not in seen_h:
                seen_h.add(hk)
                uniq.append(off)
        if hotel_keywords:
            filtered = [o for o in uniq if _fuzzy_match_hotel(str(o.get("hotel") or ""), hotel_keywords)]
            if not filtered:
                norm_kws = [_re.sub(r"(?i)pickalbatros", "Albatros", kw) for kw in hotel_keywords[:3]]
                pa = dict(c_args)
                pa["hotels"] = norm_kws
                pa["limit"] = 10
                try:
                    pr = await asyncio.wait_for(
                        mcp_client.call_tool(url, "search_tours", pa, api_token=api_token, timeout_s=min(30.0, timeout_s), extra_headers=extra_headers),
                        timeout=31.0,
                    )
                    pd = _extract_mcp_json(pr)
                    p_offs = list(pd.get("offers") or []) if isinstance(pd.get("offers"), list) else []
                    filtered = [o for o in p_offs if isinstance(o, dict) and o.get("offer_id")]
                except Exception:
                    filtered = []
            uniq = filtered
        uniq = uniq[:8]
        sem = asyncio.Semaphore(5)

        async def _det(off: Dict[str, Any]) -> Dict[str, Any]:
            async with sem:
                try:
                    dr = await asyncio.wait_for(
                        mcp_client.call_tool(url, "get_tour_details", {"offer_id": str(off["offer_id"])}, api_token=api_token, timeout_s=15.0, extra_headers=extra_headers),
                        timeout=16.0,
                    )
                    summary = _summarize_tour_details(off, _extract_mcp_json(dr))
                except Exception:
                    summary = _summarize_tour_details(off, {})
                direct_lt_url = _build_leveltravel_direct_url(off, strict_direct)
                if direct_lt_url:
                    summary["url"] = direct_lt_url
                return summary

        detailed = await asyncio.gather(*[_det(o) for o in uniq])
        if strict_direct:
            direct_offers = [d for d in detailed if d.get("default_route_is_direct")]
            unverified_charter_offers = [
                d for d in detailed
                if not d.get("default_route_is_direct") and int(d.get("routes_count") or 0) == 0
            ]
            if direct_offers or unverified_charter_offers:
                state["has_direct_packages"] = True
            return {
                "tool": "check_package_tours",
                "direct_count": len(direct_offers),
                "offers": direct_offers,
                "unverified_charter_offers": unverified_charter_offers,
                "note": (
                    "У unverified_charter_offers (Level.Travel / чартеры Biblio Globus, ANEX, Coral и т.д.) API не отдаёт детали рейса — "
                    "на пляжных направлениях это часто прямой чартер, показывай их отдельно с честной пометкой «чартерный пакет — проверьте прямой рейс на сайте»."
                ),
            }
        return {"tool": "check_package_tours", "count": len(detailed), "offers": detailed}

    async def _tool_other(targs: Dict[str, Any]) -> Dict[str, Any]:
        tn = str(targs.get("tool_name") or "").strip()
        if tn not in ("search_flights", "search_train_tickets", "search_activities"):
            return {"tool": "other_travel_tool", "error": f"unsupported tool {tn}"}
        state["non_tour_used"] = True
        clean = _sanitize_travel_dates(tn, targs.get("args") or {})
        try:
            r = await asyncio.wait_for(
                mcp_client.call_tool(url, tn, clean, api_token=api_token, timeout_s=min(30.0, timeout_s), extra_headers=extra_headers),
                timeout=31.0,
            )
            return {"tool": tn, "data": _extract_mcp_json(r)}
        except Exception as eo:
            return {"tool": tn, "error": str(eo)[:200]}

    tool_dispatch = {
        "web_research": _tool_web_research,
        "find_direct_flights": _tool_find_direct_flights,
        "find_hotels_with_direct": _tool_find_hotels_with_direct,
        "check_package_tours": _tool_check_package_tours,
        "other_travel_tool": _tool_other,
    }

    card_html = ""
    for step in range(1, max_steps + 1):
        if _time.monotonic() >= deadline:
            break
        scratch_txt = "\n\n".join(scratchpad_parts)[-60000:] if scratchpad_parts else "(пока пусто)"
        step_prompt = (
            f"Ты опытный турагент-исследователь (ReAct-цикл, шаг {step} из {max_steps}).\n"
            f"Сегодня: {today_str}.\n"
            f"STRICT_DIRECT={strict_direct} (если True — пересадочные туры ПОЛНОСТЬЮ запрещены!).\n\n"
            f"История треда:\n{hist_text}\n\n"
            f"Текущий запрос пользователя: {query}\n\n"
            f"ДОСТУПНЫЕ ИНСТРУМЕНТЫ (можно вызвать 1–3 параллельно за шаг):\n"
            f"1. `web_research`: {{\"queries\": [\"...\"]}} — поиск в Google (Serper) до 3 запросов за шаг (списки новых отелей 2022–2026, проверка года постройки/реновации, бухты, подогрев бассейнов).\n"
            f"2. `find_direct_flights`: {{\"origin\": \"Москва\", \"destination\": \"Хургада\", \"depart_dates\": [\"YYYY-MM-DD\"], \"nights\": 6, \"adults\": 2}} — прямые рейсы туда-обратно.\n"
            f"3. `find_hotels_with_direct`: {{\"country\": \"Египет\", \"resort\": \"Хургада\", \"date_from\": \"YYYY-MM-DD\", \"date_to\": \"YYYY-MM-DD\", \"nights_min\": 6, \"nights_max\": 6, \"adults\": 2, \"meal\": \"AI\", \"stars_min\": 5, \"price_max\": 200000, \"hotel_keywords\": [], \"ignore_budget\": false, \"limit\": 100}} — сканирует до 100 отелей, делает мягкий fuzzy-поиск по `hotel_keywords` и складывает с лучшим прямым рейсом.\n"
            f"4. `check_package_tours`: {{departure_city, country, resort, date_from, date_to, nights_min, nights_max, adults, meal, stars_min, price_max, hotel_keywords: []}} — готовые пакетные туры (передавай `hotel_keywords`, если пользователь назвал конкретный отель!).\n"
            f"5. `other_travel_tool`: {{\"tool_name\": \"search_flights\"|\"search_train_tickets\"|\"search_activities\", \"args\": {{...}}}}.\n\n"
            f"ПРАВИЛА:\n"
            f"- `date_to` это ПОСЛЕДНЯЯ ДАТА ВЫЛЕТА (если возврат до 08.03 и 6 ночей -> `date_to=\"2027-03-02\"`).\n"
            f"- Если пользователь просит «новые / свежие / недавно построенные отели» — СНАЧАЛА через `web_research` найди реальные новинки и/или проверь годы постройки/реновации найденных в бюджете отелей. Если в узкой бухте (Макади Бэй) мало свежих отелей — расширяй `resort` на `\"Хургада\"` (лимит 100).\n"
            f"- Если пользователь дал конкретный список отелей — передай их в `hotel_keywords` и ставь `ignore_budget: true`, чтобы показать реальные прямые цены даже выше старого бюджета (честно помечая, что выше бюджета).\n"
            f"- Если `check_package_tours` вернул `unverified_charter_offers` (например, Level.Travel / Biblio Globus дешевле DIY-комбинации) — обязательно покажи их отдельным блоком рядом с проверенными прямыми DIY-комбинациями с честной пометкой <i>(чартерный пакет, проверьте галочку «Прямой перелёт» на сайте)</i>.\n"
            f"- НИКОГДА не выдумывай цены, ссылки, рейсы или годы постройки.\n"
            f"- Формат финальной карточки — СТРОГО **Telegram HTML** (только `<b>`, `<i>`, `<a href=\"URL\">`, `<code>`; без Markdown; `&` как `&amp;`; цены строго цифрами).\n\n"
            f"РЕЗУЛЬТАТЫ ПРЕДЫДУЩИХ ШАГОВ:\n{scratch_txt}\n\n"
            f"Верни СТРОГО валидный JSON без markdown:\n"
            f"- Чтобы вызвать инструменты: {{\"action\": \"call_tools\", \"status\": \"короткий статус\", \"calls\": [{{\"tool\": \"...\", \"args\": {{...}}}}]}}\n"
            f"- Когда данных достаточно для честного ответа: {{\"action\": \"final\", \"card_html\": \"...\"}}"
        )
        llm_res = await big_model_pool.run_text_task(step_prompt, options, enable_google_search=False)
        if not (llm_res.get("success") and (llm_res.get("text") or "").strip()):
            break
        raw_txt = _strip_code_fence(llm_res["text"])
        try:
            decision = json.loads(raw_txt)
        except Exception:
            m = _re.search(r"\{.*\}", raw_txt, _re.S)
            if not m:
                break
            try:
                decision = json.loads(m.group(0))
            except Exception:
                break
        if not isinstance(decision, dict):
            break

        action = str(decision.get("action") or "").strip().lower()
        if action == "final" and (decision.get("card_html") or "").strip():
            if not scratchpad_parts:
                scratchpad_parts.append(
                    "ОШИБКА: ты ещё не вызвал ни одного инструмента! "
                    "ОБЯЗАТЕЛЬНО вызови `find_hotels_with_direct` и/или `check_package_tours` сейчас."
                )
                continue
            card_html = _strip_code_fence(str(decision["card_html"]))
            break

        calls = decision.get("calls") if isinstance(decision.get("calls"), list) else []
        calls = [c for c in calls if isinstance(c, dict) and str(c.get("tool") or "").strip() in tool_dispatch][:3]
        if not calls:
            break

        status_msg = str(decision.get("status") or "Ищу и проверяю варианты...").strip()
        if on_progress:
            try:
                await on_progress(f"🧭 Шаг {step}/{max_steps}: {status_msg}")
            except Exception:
                pass
        logger.info(f"[TRAVEL-REACT] Step {step}: tools={[c.get('tool') for c in calls]} status='{status_msg}'")

        results = await asyncio.gather(*[tool_dispatch[str(c["tool"])](c.get("args") or {}) for c in calls])
        scratchpad_parts.append(
            f"### Шаг {step}\n" + json.dumps(list(results), ensure_ascii=False)[:22000]
        )

    if not card_html and scratchpad_parts:
        synth_prompt = (
            f"Сформируй итоговую честную карточку строго в формате **Telegram HTML** (только `<b>`, `<i>`, `<a href=\"URL\">`, `<code>`, без Markdown, `&` как `&amp;`, цены строго цифрами) "
            f"по запросу: {query}\nSTRICT_DIRECT={strict_direct} (не упоминай пересадки если True).\n"
            f"Используй ТОЛЬКО реальные данные ниже:\n" + "\n\n".join(scratchpad_parts)[-60000:]
        )
        synth_res = await big_model_pool.run_text_task(synth_prompt, options, enable_google_search=False)
        if synth_res.get("success") and (synth_res.get("text") or "").strip():
            card_html = _strip_code_fence(synth_res["text"])

    if strict_direct and not state["direct_flights"] and not state["has_direct_packages"] and not state["non_tour_used"]:
        return {
            "card_html": (
                f"✈️ <b>Прямых вариантов не нашлось</b>\n"
                f"По запросу «{query}» не удалось найти подходящие прямые рейсы.\n\n"
                f"💡 Попробуйте сдвинуть даты или напишите, чтобы я поискал варианты с пересадками."
            ),
            "offers_count": 0,
        }

    return {"card_html": card_html}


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

    q_low_agent = (query or "").lower()
    allow_transfers = (
        "без пересад" not in q_low_agent
        and any(tok in q_low_agent for tok in ("с пересадк", "можно пересад", "любой рейс", "с любым перел", "необязательно прям", "пересадки ок"))
    )
    strict_direct = not allow_transfers
    args: Dict[str, Any] = {}

    react_res = await _run_travel_react_loop(
        query=query,
        hist_text=hist_text,
        today_str=today_str,
        strict_direct=strict_direct,
        mcp_client=mcp_http_client_singleton,
        url=url,
        api_token=api_token,
        extra_headers=extra_headers,
        timeout_s=timeout_s,
        options=options,
        big_model_pool=big_model_pool_singleton,
        on_progress=on_progress,
    )
    card_html = str((react_res or {}).get("card_html") or "").strip()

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
