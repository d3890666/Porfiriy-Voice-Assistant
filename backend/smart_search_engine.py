"""Universal ReAct Smart Search Engine for any MCP provider.

Provides a shared pipeline:
  Step 0 — Smart clarification wizard (`maybe_start_search_wizard`)
  Step 1..N — Iterative ReAct loop on BigModelPool (Serper-only `web_research` +
              auto-discovered MCP tools from `prov["cached_tools"]` minus `disabled_tools`)
  Final — Telegram HTML card with `🔔 Следить за ценой` & `📌 В память`, saved to `rich_results`.

All store-specific nuances live in the provider's Web UI config (`prompt_hint`,
`smart_search_enabled`, `smart_search_wizard`, `smart_search_max_steps`,
`smart_search_max_mcp_calls`). `backend/travel_pipeline.py` is intentionally untouched.
"""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import re as _re
import time as _time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from travel_pipeline import _extract_mcp_json, _strip_code_fence

logger = logging.getLogger("smart_search")


def _normalize_card_html(html: str) -> str:
    s = (html or "").strip()
    if not s:
        return s
    s = _re.sub(r"<br\s*/?>", "\n", s, flags=_re.IGNORECASE)
    s = s.replace("\\n", "\n")
    s = _re.sub(r"(?<!\n)\s+(?=(?:[2-9]|1\d)\.\s+(?:<a |<b>))", "\n\n", s)
    s = _re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _build_tool_catalog(
    prov: Dict[str, Any],
    tool_filter: Optional[Callable[[str], bool]] = None,
) -> tuple[List[str], str]:
    cfg = prov.get("config") or {}
    raw_disabled = cfg.get("disabled_tools") or []
    if isinstance(raw_disabled, str):
        raw_disabled = [x.strip() for x in raw_disabled.split(",") if x.strip()]
    disabled_set = {str(x).strip() for x in raw_disabled if str(x).strip()}

    raw_enabled = cfg.get("enabled_tools") or []
    if isinstance(raw_enabled, str):
        raw_enabled = [x.strip() for x in raw_enabled.split(",") if x.strip()]
    enabled_set = {str(x).strip() for x in raw_enabled if str(x).strip()} or None

    allowed_names: List[str] = []
    lines: List[str] = []
    for spec in prov.get("cached_tools") or []:
        if not isinstance(spec, dict):
            continue
        name = str(spec.get("name") or "").strip()
        if not name or name in disabled_set:
            continue
        if enabled_set is not None and name not in enabled_set:
            continue
        if tool_filter is not None and not tool_filter(name):
            continue
        if name in allowed_names:
            continue
        allowed_names.append(name)
        schema = spec.get("inputSchema") or spec.get("parameters") or {}
        props = schema.get("properties") if isinstance(schema, dict) else {}
        param_keys = list(props.keys()) if isinstance(props, dict) else []
        lines.append((name, param_keys, str(spec.get("description") or "").replace("\n", " ").strip()))

    compact = len(allowed_names) > 30
    formatted: List[str] = []
    for name, param_keys, raw_desc in lines:
        if compact:
            params = ", ".join(param_keys[:6])
            desc = raw_desc[:55]
        else:
            params = ", ".join(param_keys[:12])
            desc = raw_desc[:140]
        formatted.append(f"- `{name}`({params}): {desc}")

    catalog = "\n".join(formatted) if formatted else "(инструменты MCP не найдены)"
    return allowed_names, catalog


async def run_smart_search(
    *,
    provider_id: str,
    query: str,
    db: Any,
    ha_api: Any,
    options: Dict[str, Any],
    dev: Optional[Dict[str, Any]] = None,
    speaker: str = "",
    on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
    tool_filter: Optional[Callable[[str], bool]] = None,
    extra_rules: str = "",
    card_title_prefix: str = "🔎 Подборка",
    watch_payload_extra: Optional[Dict[str, Any]] = None,
    rich_kind: str = "smart_search",
    wizard_kind: str = "",
    default_max_steps: int = 4,
    default_max_mcp_calls: int = 8,
    arg_sanitizer: Optional[Callable[[str, Dict[str, Any], str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Universal ReAct smart search engine over any configured MCP provider."""
    try:
        from .mcp_client import mcp_http_client_singleton
        from .big_models import big_model_pool_singleton
    except ImportError:
        from mcp_client import mcp_http_client_singleton
        from big_models import big_model_pool_singleton

    prov = db.get_provider(provider_id, mask_secrets=False) if db else None
    if not prov or not prov.get("enabled"):
        return {"status": "error", "error": f"Провайдер {provider_id} не подключён или выключен."}
    cfg = prov.get("config") or {}
    url = str(cfg.get("url") or "").strip()
    api_token = str(cfg.get("api_token") or "").strip()
    extra_headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else None
    timeout_s = float(cfg.get("timeout_s") or 45.0)
    if not url:
        return {"status": "error", "error": f"Не указан URL для {provider_id}."}

    try:
        max_steps = max(1, min(6, int(cfg.get("smart_search_max_steps") or default_max_steps)))
    except (TypeError, ValueError):
        max_steps = default_max_steps
    try:
        max_mcp_calls = max(1, min(25, int(cfg.get("smart_search_max_mcp_calls") or default_max_mcp_calls)))
    except (TypeError, ValueError):
        max_mcp_calls = default_max_mcp_calls
    use_wizard = cfg.get("smart_search_wizard", True)
    if isinstance(use_wizard, str):
        use_wizard = use_wizard.strip().lower() not in ("false", "0", "no", "off")
    prompt_hint = str(cfg.get("prompt_hint") or "").strip()
    prov_title = str(prov.get("title") or provider_id).strip()

    mac = str((dev or {}).get("mac") or "").strip()
    channel = "tg" if mac.startswith("tg_") else "station"
    scope_id = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else mac
    hist_lines: List[str] = []
    last_user_msg = ""
    if db and scope_id:
        try:
            reply_pid = (dev or {}).get("tg_reply_parent_id")
            hist = []
            if channel == "tg" and reply_pid is not None:
                hist = db.get_reply_thread(
                    scope_id=scope_id, start_msg_id=int(reply_pid),
                    channel="tg", max_depth=24, ttl_days=14,
                )
            if not hist:
                hist = db.get_recent_dialogue(channel=channel, scope_id=scope_id, limit=12, ttl_seconds=3600)
            for h in hist:
                role = "Пользователь" if h.get("role") == "user" else "Ассистент"
                txt = str(h.get("text") or "").strip()
                if txt:
                    hist_lines.append(f"{role}: {txt[:600]}")
                    if h.get("role") == "user":
                        last_user_msg = txt
        except Exception:
            pass
    hist_text = "\n".join(hist_lines) if hist_lines else "(история пуста)"

    if use_wizard:
        try:
            from search_wizard import maybe_start_search_wizard
        except ImportError:
            from .search_wizard import maybe_start_search_wizard
        wiz_res = await maybe_start_search_wizard(
            kind=wizard_kind or f"smart:{provider_id}",
            query=query,
            hist_text=hist_text,
            db=db,
            ha_api=ha_api,
            options=options,
            dev=dev,
            speaker=speaker,
            extra_probe_info=prompt_hint[:1500],
        )
        if wiz_res:
            return wiz_res

    allowed_mcp_tools, tool_catalog = _build_tool_catalog(prov, tool_filter=tool_filter)
    allowed_set = set(allowed_mcp_tools)
    combined_user_q = f"{last_user_msg} {query}".strip()

    today = datetime.date.today()
    weekdays_ru = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
    today_str = f"{today.isoformat()} ({weekdays_ru[today.weekday()]})"

    async def _run_web_research(targs: Dict[str, Any]) -> Dict[str, Any]:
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
            logger.info(f"[SMART-SEARCH:{provider_id}] web_research: {len(queries)} queries done")
            return {"tool": "web_research", "results": list(out)}
        finally:
            try:
                await client.close()
            except Exception:
                pass

    mcp_calls_used = 0
    scratchpad_parts: List[str] = []
    deadline = _time.monotonic() + 420.0
    card_html = ""

    async def _run_llm_with_heartbeat(prompt_txt: str, base_status: str) -> Dict[str, Any]:
        hb_task: Optional[asyncio.Task] = None
        if on_progress:
            try:
                await on_progress(base_status)
            except Exception:
                pass
            t0 = _time.monotonic()

            async def _heartbeat() -> None:
                while True:
                    await asyncio.sleep(15.0)
                    elapsed = int(_time.monotonic() - t0)
                    try:
                        await on_progress(f"{base_status} ({elapsed} сек)")
                    except Exception:
                        pass

            hb_task = asyncio.create_task(_heartbeat())
        try:
            return await big_model_pool_singleton.run_text_task(
                prompt_txt,
                options,
                enable_google_search=False,
                timeout_s=150.0,
            )
        finally:
            if hb_task is not None:
                hb_task.cancel()
                try:
                    await hb_task
                except (asyncio.CancelledError, Exception):
                    pass

    async def _exec_mcp_tool(t_name: str, t_args: Dict[str, Any]) -> Dict[str, Any]:
        nonlocal mcp_calls_used
        if mcp_calls_used >= max_mcp_calls:
            return {"tool": t_name, "error": f"Достигнут лимит вызовов MCP ({max_mcp_calls}). Сформируй финальную карточку из собранных данных."}
        mcp_calls_used += 1
        call_args = dict(t_args or {})
        if arg_sanitizer is not None:
            try:
                call_args = arg_sanitizer(t_name, call_args, combined_user_q)
            except Exception as ex_s:
                logger.debug(f"[SMART-SEARCH:{provider_id}] arg_sanitizer failed: {ex_s}")
        try:
            call_to = min(35.0, timeout_s)
            r = await asyncio.wait_for(
                mcp_client_call(mcp_http_client_singleton, url, t_name, call_args, api_token, call_to, extra_headers),
                timeout=call_to + 1.0,
            )
            return {"tool": t_name, "args": call_args, "data": _extract_mcp_json(r)}
        except Exception as ex:
            logger.warning(f"[SMART-SEARCH:{provider_id}] MCP tool '{t_name}' failed: {ex}")
            return {"tool": t_name, "error": str(ex)[:200]}

    async def mcp_client_call(client: Any, u: str, tn: str, ta: Dict[str, Any], tok: str, to: float, hdrs: Any) -> Any:
        return await client.call_tool(u, tn, ta, api_token=tok, timeout_s=to, extra_headers=hdrs)

    hint_block = f"\nПРАВИЛА ПРОВАЙДЕРА ({prov_title}):\n{prompt_hint}\n" if prompt_hint else ""
    extra_block = f"\nДОПОЛНИТЕЛЬНЫЕ ПРАВИЛА:\n{extra_rules}\n" if extra_rules else ""
    card_format_rules = (
        f"ШАБЛОН ФИНАЛЬНОЙ КАРТОЧКИ (СТРОГО Telegram HTML: только <b>, <i>, <a href=\"URL\">, <code>; БЕЗ Markdown; & как &amp;; цены строго цифрами):\n"
        f"<b>{card_title_prefix}: {query[:80]}</b>\n\n"
        f"1. <a href=\"URL\">Короткое название</a> — <b>ЦЕНА ₽</b> (площадка, рейтинг/отзывы)\n"
        f"   <i>1 короткая строка: условия, срок, плюсы или подвохи</i>\n\n"
        f"2. <a href=\"URL\">Короткое название</a> — <b>ЦЕНА ₽</b> (площадка, рейтинг/отзывы)\n"
        f"   <i>1 короткая строка: условия, срок, плюсы или подвохи</i>\n\n"
        f"💡 <b>Вывод:</b> 1–2 предложения, что лучше взять и на что обратить внимание.\n\n"
        f"ОБЯЗАТЕЛЬНО:\n"
        f"- Делай название КАЖДОГО пункта кликабельной ссылкой <a href=\"URL\">...</a>, беря реальный URL из полей url/link/item_url/product_url в данных MCP (если URL отсутствует — пиши без тега <a>).\n"
        f"- Обязательно разделяй пункты пустой строкой (\\n\\n) для читаемости!\n"
    )

    for step in range(1, max_steps + 1):
        if _time.monotonic() >= deadline:
            break
        remaining_calls = max(0, max_mcp_calls - mcp_calls_used)
        scratch_txt = "\n\n".join(scratchpad_parts)[-55000:] if scratchpad_parts else "(пока пусто)"
        step_prompt = (
            f"Ты эксперт-агент умного поиска для «{prov_title}» (ReAct-цикл, шаг {step} из {max_steps}).\n"
            f"Сегодня: {today_str}.\n"
            f"Осталось вызовов MCP: {remaining_calls} из {max_mcp_calls} (экономим запросы!).\n\n"
            f"История треда:\n{hist_text}\n\n"
            f"Текущий запрос пользователя: {query}\n"
            f"{hint_block}{extra_block}\n"
            f"ДОСТУПНЫЕ ИНСТРУМЕНТЫ (можно вызвать 1–3 параллельно за шаг):\n"
            f"- `web_research`: {{\"queries\": [\"...\"]}} — поиск в Google (Serper) до 3 запросов за шаг (подбор лучших моделей/характеристик/обзоров/ЖК/отзывов).\n"
            f"{tool_catalog}\n\n"
            f"ОБЯЗАТЕЛЬНЫЕ ПРАВИЛА:\n"
            f"- Если запрос широкий или содержит качественные пожелания — сначала используй `web_research` (Serper), чтобы понять конкретные модели/критерии, затем пробивай их в MCP.\n"
            f"- НИКОГДА не выдумывай цены, ссылки, наличие или характеристики.\n"
            f"{card_format_rules}\n"
            f"РЕЗУЛЬТАТЫ ПРЕДЫДУЩИХ ШАГОВ:\n{scratch_txt}\n\n"
            f"Верни СТРОГО валидный JSON без markdown:\n"
            f"- Вызвать инструменты: {{\"action\": \"call_tools\", \"status\": \"короткий статус\", \"calls\": [{{\"tool\": \"...\", \"args\": {{...}}}}]}}\n"
            f"- Финальный ответ: {{\"action\": \"final\", \"card_html\": \"...\"}}"
        )
        llm_res = await _run_llm_with_heartbeat(
            step_prompt,
            f"🧠 Шаг {step}/{max_steps}: анализирую и планирую...",
        )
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
            card_html = _strip_code_fence(str(decision["card_html"]))
            break

        calls = decision.get("calls") if isinstance(decision.get("calls"), list) else []
        valid_calls = [
            c for c in calls
            if isinstance(c, dict)
            and (str(c.get("tool") or "").strip() == "web_research" or str(c.get("tool") or "").strip() in allowed_set)
        ][:3]
        if not valid_calls:
            break

        status_msg = str(decision.get("status") or "Ищу и проверяю варианты...").strip()
        if on_progress:
            try:
                await on_progress(f"🧭 Шаг {step}/{max_steps}: {status_msg}")
            except Exception:
                pass
        logger.info(f"[SMART-SEARCH:{provider_id}] Step {step}: tools={[c.get('tool') for c in valid_calls]} status='{status_msg}'")

        coros = [
            _run_web_research(c.get("args") or {})
            if str(c.get("tool")).strip() == "web_research"
            else _exec_mcp_tool(str(c.get("tool")).strip(), c.get("args") or {})
            for c in valid_calls
        ]
        results = await asyncio.gather(*coros)
        scratchpad_parts.append(
            f"### Шаг {step}\n" + json.dumps(list(results), ensure_ascii=False)[:22000]
        )

    if not card_html and scratchpad_parts:
        synth_prompt = (
            f"Сформируй итоговую честную карточку по запросу: {query}\n"
            f"{card_format_rules}\n"
            f"{hint_block}{extra_block}\n"
            f"Используй ТОЛЬКО реальные данные ниже:\n" + "\n\n".join(scratchpad_parts)[-55000:]
        )
        synth_res = await _run_llm_with_heartbeat(
            synth_prompt,
            "📝 Собираю итоговую подборку...",
        )
        if synth_res.get("success") and (synth_res.get("text") or "").strip():
            card_html = _strip_code_fence(synth_res["text"])

    if not card_html:
        return {"status": "error", "error": f"Не удалось сформировать подборку через {prov_title}."}

    card_html = _normalize_card_html(card_html)
    plain_summary = _re.sub(r"<[^>]+>", "", card_html)
    tg_target = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else "family"
    tg_sent = False
    tg_dest_label = "этот Telegram-чат" if mac.startswith("tg_") else "общий семейный Telegram-чат"

    watch_payload: Dict[str, Any] = {
        "query": query,
        "summary": plain_summary[:500],
    }
    if isinstance(watch_payload_extra, dict):
        watch_payload.update(watch_payload_extra)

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
                    "payload": watch_payload,
                },
                {
                    "text": "📌 В память",
                    "action_type": "save_memory",
                    "payload": {
                        "title": query[:100],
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
            logger.warning(f"[SMART-SEARCH:{provider_id}] Telegram send failed: {tg_ex}")

    try:
        db.save_rich_result(
            kind=rich_kind,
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
            f"Подробная карточка с ценами цифрами и кликабельными ссылками УЖЕ отправлена в {tg_dest_label}. "
            "НЕ перечисляй весь список и НЕ читай ссылки. Кратко (1–2 предложения) назови лучший вариант и главную цену."
            if tg_sent
            else "Кратко озвучь лучшие варианты и цены из summary."
        ),
    }
