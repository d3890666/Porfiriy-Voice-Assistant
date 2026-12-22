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

def _format_fact_html(topic: str, answer: str, items: List[Dict[str, str]]) -> str:
    """Форматирует результат обычного веб-поиска в безопасный Telegram HTML со ссылками."""
    parts = [f"🔍 <b>{_html.escape(topic)}</b>", "", _html.escape(answer)]
    links: List[str] = []
    for item in (items or [])[:3]:
        link = str(item.get("link") or "").strip()
        title = str(item.get("title") or link).strip()
        if link.startswith("http://") or link.startswith("https://"):
            links.append(f"• <a href=\"{_html.escape(link, quote=True)}\">{_html.escape(title[:90])}</a>")
    if links:
        parts.append("")
        parts.append("🔗 <b>Источники:</b>")
        parts.extend(links)
    return "\n".join(parts).strip()


async def handle_search_bigmodel_dialogue(call: ToolExecutionCall) -> Dict[str, Any]:
    self = call.executor
    name = call.name
    args = call.args
    options = call.options
    dev = call.dev
    turn_state = call.turn_state
    on_feedback = call.on_feedback
    target_default_player = call.target_default_player
    user_query = call.user_query
    on_progress = call.on_progress
    on_media = call.on_media
    if name == "web_search":
        try:
            from big_models import big_model_pool_singleton
            from db import db_singleton
            from serper_search import serper_search_singleton
        except ImportError:
            from .big_models import big_model_pool_singleton
            from .db import db_singleton
            from .serper_search import serper_search_singleton

        q_txt = str(args.get("query") or "").strip()
        if not q_txt:
            return {"status": "error", "error": "Укажите поисковый запрос query"}

        mode = str(args.get("mode") or "fact").strip().lower()
        if mode not in ("fact", "recipe", "cocktail"):
            mode = "fact"
        if mode == "recipe" and "коктейл" in q_txt.lower():
            mode = "cocktail"

        mac = (dev or {}).get("mac", "")
        serper_key = str(options.get("serper_api_key") or "").strip()
        pref_model = str(options.get("web_search_model") or "").strip()

        if mode in ("recipe", "cocktail"):
            if on_progress:
                try:
                    msg = "🍸 Ищу рецепт коктейля..." if mode == "cocktail" else "🍽️ Ищу точный рецепт..."
                    await on_progress(msg)
                except Exception:
                    pass

            serper_res: Dict[str, Any] = {}
            items: List[Dict[str, str]] = []
            if serper_key:
                if mode == "cocktail":
                    serper_res = await serper_search_singleton.search(f"site:edim.tv {q_txt}", serper_key, num=5)
                    if not (serper_res.get("success") and serper_res.get("items")):
                        serper_res = await serper_search_singleton.search(q_txt, serper_key, num=5)
                else:
                    serper_res = await serper_search_singleton.search(q_txt, serper_key, num=5)
                if serper_res.get("success"):
                    items = serper_res.get("items") or []

            page_text = ""
            source_url = ""
            source_title = ""
            for it in items[:2]:
                link = str(it.get("link") or "").strip()
                if not link:
                    continue
                fetched = await serper_search_singleton.fetch_page_text(link, max_chars=8000, timeout_s=6.0)
                if len(fetched) >= 400:
                    page_text = fetched
                    source_url = link
                    source_title = str(it.get("title") or "").strip()
                    break
            if not source_url and items:
                source_url = str(items[0].get("link") or "").strip()
                source_title = str(items[0].get("title") or "").strip()

            icon = "🍸" if mode == "cocktail" else "🍽️"
            src_line = f'\nИсточник (уже найденный URL): {source_url} ({source_title})' if source_url else ""
            snippets_txt = serper_res.get("answer") or ""
            has_serper_data = bool(page_text or snippets_txt)

            card_prompt = (
                f"Запрос пользователя: {q_txt}\n"
                f"Собери и оформи точный рецепт строго в формате **Telegram HTML**.\n"
                f"ПРАВИЛА:\n"
                f"1. Разрешены ТОЛЬКО теги Telegram HTML: <b>, <i>, <a href=\"URL\">, <code>. "
                f"НЕ используй Markdown (**, ##, []()), списки <ul>/<li> и <br>. Символ & экранируй как &amp;.\n"
                f"2. Заголовок: {icon} <b>Рецепт: ...</b>\n"
                f"3. Обязательно укажи точные ингредиенты с цифрами и единицами измерения (50 мл, 200 г, 1 ч.л., температура, время) — НЕ сокращай граммовки!\n"
                f"4. Шаги приготовления пронумеруй (1., 2., 3. ...).\n"
                f"5. При желании в конце добавь короткий совет по подаче/украшению.\n"
                f"6. Если есть URL источника, добавь внизу строку: 🔗 <a href=\"{source_url or 'URL'}\">Источник</a>.{src_line}\n\n"
                + (f"СНИППЕТЫ ПОИСКА:\n{snippets_txt}\n\n" if snippets_txt else "")
                + (f"ТЕКСТ СТРАНИЦЫ:\n{page_text}" if page_text else "Найди точный рецепт через Google Поиск (для коктейлей приоритетно ориентируйся на edim.tv).")
            )
            big_res = await big_model_pool_singleton.run_text_task(
                card_prompt,
                options,
                enable_google_search=not has_serper_data,
                preferred_model=pref_model,
            )
            if not big_res.get("success") or not (big_res.get("text") or "").strip():
                return {"status": "error", "error": big_res.get("error") or "Не удалось получить рецепт"}

            card_html = big_res["text"].strip()
            if card_html.startswith("```"):
                card_html = card_html.split("\n", 1)[-1]
                if card_html.endswith("```"):
                    card_html = card_html[:-3].strip()

            plain_summary = _re.sub(r"<[^>]+>", "", card_html)
            try:
                db_singleton.save_rich_result(
                    kind="recipe",
                    topic=q_txt,
                    query=q_txt,
                    html_text=card_html,
                    plain_text=plain_summary,
                    device_mac=mac,
                )
            except Exception as cache_ex:
                tool_logger.warning(f"Failed to cache recipe rich result: {cache_ex}")

            tg_target = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else "family"
            tg_dest_label = "этот Telegram-чат" if mac.startswith("tg_") else "общий семейный Telegram-чат"
            tg_sent = False
            try:
                try:
                    from plugins.telegram_bot import TelegramBotPlugin
                except ImportError:
                    from .plugins.telegram_bot import TelegramBotPlugin
                tg_prov = db_singleton.get_provider("builtin.telegram_bot", mask_secrets=False)
                if tg_prov and tg_prov.get("enabled"):
                    tg_res = await TelegramBotPlugin.send_message(
                        db=db_singleton,
                        provider=tg_prov,
                        ha_api=self.ha_api,
                        target=tg_target,
                        text=card_html,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                    tg_sent = tg_res.get("status") == "ok"
                    if not tg_sent:
                        tool_logger.warning(f"Recipe Telegram send failed ({tg_target}): {tg_res.get('error')}")
            except Exception as tg_ex:
                tool_logger.warning(f"Recipe Telegram send exception: {tg_ex}")

            if turn_state is not None:
                turn_state["tool_executed"] = True
            return {
                "status": "ok",
                "mode": mode,
                "source_url": source_url,
                "sent_to_telegram": tg_sent,
                "card_sent_in_same_chat": bool(tg_sent and mac.startswith("tg_")),
                "telegram_target": tg_dest_label,
                "instruction": (
                    f"Полный оформленный рецепт со всеми точными граммовками и шагами УЖЕ отправлен в {tg_dest_label}. "
                    "НЕ зачитывай всю простыню целиком и НЕ читай ссылки. Кратко (2–3 предложения) назови ключевые ингредиенты/пропорции "
                    f"и главную суть приготовления, и сообщи, что подробный рецепт с граммовками отправлен в {tg_dest_label}."
                    if tg_sent
                    else "Озвучь рецепт с точными ингредиентами, граммовками и шагами из summary."
                ),
                "summary": plain_summary[:2500],
            }

        # Обычный веб-поиск фактов, новостей, погоды (в ТГ автоматически НЕ отправляем, но кэшируем на 3 дня)
        if on_progress:
            try:
                await on_progress("🔍 Ищу актуальную информацию в интернете...")
            except Exception:
                pass

        if serper_key:
            serper_res = await serper_search_singleton.search(q_txt, serper_key, num=8)
            if serper_res.get("success") and serper_res.get("answer"):
                tool_logger.info(
                    f"Web search via serper.dev completed in {serper_res.get('latency_ms')} ms "
                    f"({serper_res.get('results_count', 0)} results, answer_box={serper_res.get('has_answer_box')})"
                )
                items = serper_res.get("items") or []
                raw_snippets = serper_res["answer"]
                today_str = datetime.datetime.now().strftime("%Y-%m-%d (%d.%m.%Y)")
                answer_txt = f"[Актуальная дата: {today_str}]\n{raw_snippets}"
                verified_by = ""

                # Умный слой фактчекинга: для нетривиальных запросов (без быстрого answerBox)
                # прогоняем 8 сниппетов через пул текстовых моделей для сверки дат, статусов и противоречий
                if not serper_res.get("has_answer_box") and options.get("big_models_enabled"):
                    verify_prompt = (
                        f"Текущая дата: {today_str}.\n"
                        f"Запрос пользователя: {q_txt}\n\n"
                        f"Ниже 8 результатов поиска Google с датами и доменами.\n"
                        f"Задача (строгий фактчек и синтез):\n"
                        f"1. Сопоставь ВСЕ источники относительно текущей даты ({today_str}).\n"
                        f"2. Актуальность — ключевое свойство факта: если старый источник пишет одно (например, ранний срок или закрытие), "
                        f"а более свежий или официальный — продление, перенос, обновление или иной статус, приоритет у актуального; "
                        f"если есть реальное противоречие — явно отметь его.\n"
                        f"3. Дай сжатую, точную, проверенную выжимку на русском языке: ключевые факты, точные даты, цифры, адреса, цены, режим работы и актуальный статус.\n"
                        f"4. Без воды, без приветствий и без выдумок — опирайся строго на факты из выдачи.\n"
                        f"5. Если в выдаче нет релевантной информации о запрошенном имени/бренде и запрос похож на ослышку/искажённое иностранное имя, кратко укажи вероятное правильное написание (в т.ч. на латинице), чтобы ассистент мог повторить поиск.\n\n"
                        f"РЕЗУЛЬТАТЫ ПОИСКА:\n{raw_snippets[:12000]}"
                    )
                    try:
                        v_res = await asyncio.wait_for(
                            big_model_pool_singleton.run_text_task(
                                verify_prompt,
                                options,
                                enable_google_search=False,
                                preferred_model=pref_model,
                                timeout_s=6.0,
                            ),
                            timeout=8.0,
                        )
                        if v_res.get("success") and (v_res.get("text") or "").strip():
                            answer_txt = v_res["text"].strip()
                            verified_by = str(v_res.get("model") or "big_model_pool")
                            tool_logger.info(
                                f"Web search fact-checked via {verified_by} ({len(answer_txt)} chars)"
                            )
                    except Exception as v_ex:
                        tool_logger.warning(f"Web search fact-check skipped (using raw Serper): {v_ex}")

                try:
                    db_singleton.save_rich_result(
                        kind="web_search",
                        topic=q_txt,
                        query=q_txt,
                        html_text=_format_fact_html(q_txt, answer_txt, items),
                        plain_text=answer_txt,
                        device_mac=mac,
                    )
                except Exception as cache_ex:
                    tool_logger.warning(f"Failed to cache serper rich result: {cache_ex}")
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                out_payload: Dict[str, Any] = {
                    "status": "ok",
                    "provider": "serper.dev",
                    "latency_ms": serper_res.get("latency_ms"),
                    "today": today_str,
                    "answer": answer_txt,
                }
                if verified_by:
                    out_payload["verified_by"] = verified_by
                return out_payload
            tool_logger.warning(
                f"Serper.dev failed ({serper_res.get('error')}), falling back to web_search_model / BigModelPool"
            )

        search_prompt = (
            f"Найди актуальную информацию в интернете и дай точный, краткий ответ на русском языке "
            f"(с датами, цифрами и фактами без воды):\n{q_txt}"
        )
        big_res = await big_model_pool_singleton.run_text_task(
            search_prompt,
            options,
            enable_google_search=True,
            preferred_model=pref_model,
        )
        if turn_state is not None:
            turn_state["tool_executed"] = True
        if big_res.get("success"):
            answer_txt = big_res["text"]
            try:
                db_singleton.save_rich_result(
                    kind="web_search",
                    topic=q_txt,
                    query=q_txt,
                    html_text=_format_fact_html(q_txt, answer_txt, []),
                    plain_text=answer_txt,
                    device_mac=mac,
                )
            except Exception as cache_ex:
                tool_logger.warning(f"Failed to cache fallback web_search rich result: {cache_ex}")
            return {"status": "ok", "model": big_res["model"], "answer": answer_txt}
        return {"status": "error", "error": big_res.get("error") or "Web search failed"}

    if name == "travel_search":
        q = str(args.get("query") or user_query or "").strip()
        if not q:
            return {"status": "error", "error": "Пустой запрос для поиска путешествий."}
        if on_progress:
            try:
                await on_progress("✈️ Запускаю подбор туров и билетов...")
            except Exception:
                pass
        from travel_pipeline import run_travel_agent
        _db = getattr(self, "db", None)
        if _db is None:
            try:
                from db import db_singleton
                _db = db_singleton
            except Exception:
                _db = None
        speaker = str(((turn_state or {}).get("speaker") or {}).get("user_id") or "")
        res = await run_travel_agent(
            query=q,
            db=_db,
            ha_api=self.ha_api,
            options=options,
            dev=dev,
            speaker=speaker,
            on_progress=on_progress,
        )
        if turn_state is not None:
            turn_state["tool_executed"] = True
            if isinstance(res, dict) and res.get("card_sent_in_same_chat"):
                turn_state["card_sent_in_same_chat"] = True
        if on_feedback:
            await on_feedback("success" if (isinstance(res, dict) and res.get("status") == "ok") else "error", True)
        return res

    if name == "shop_search":
        q = str(args.get("query") or user_query or "").strip()
        if not q:
            return {"status": "error", "error": "Пустой запрос для поиска товара."}
        if on_progress:
            try:
                await on_progress("🛒 Запускаю умный поиск по маркетплейсам...")
            except Exception:
                pass
        from shop_pipeline import run_shop_agent
        _db = getattr(self, "db", None)
        if _db is None:
            try:
                from db import db_singleton
                _db = db_singleton
            except Exception:
                _db = None
        speaker = str(((turn_state or {}).get("speaker") or {}).get("user_id") or "")
        res = await run_shop_agent(
            query=q,
            db=_db,
            ha_api=self.ha_api,
            options=options,
            dev=dev,
            speaker=speaker,
            on_progress=on_progress,
        )
        if turn_state is not None:
            turn_state["tool_executed"] = True
            if isinstance(res, dict) and res.get("card_sent_in_same_chat"):
                turn_state["card_sent_in_same_chat"] = True
        if on_feedback:
            await on_feedback("success" if (isinstance(res, dict) and res.get("status") == "ok") else "error", True)
        return res

    if name == "smart_mcp_search":
        pid = str(args.get("provider_id") or "").strip()
        q = str(args.get("query") or user_query or "").strip()
        if not pid or not q:
            return {"status": "error", "error": "Не указан provider_id или query для умного поиска."}
        if on_progress:
            try:
                await on_progress(f"🧭 Запускаю умный поиск ({pid})...")
            except Exception:
                pass
        from smart_search_engine import run_smart_search
        _db = getattr(self, "db", None)
        if _db is None:
            try:
                from db import db_singleton
                _db = db_singleton
            except Exception:
                _db = None
        speaker = str(((turn_state or {}).get("speaker") or {}).get("user_id") or "")
        res = await run_smart_search(
            provider_id=pid,
            query=q,
            db=_db,
            ha_api=self.ha_api,
            options=options,
            dev=dev,
            speaker=speaker,
            on_progress=on_progress,
        )
        if turn_state is not None:
            turn_state["tool_executed"] = True
            if isinstance(res, dict) and res.get("card_sent_in_same_chat"):
                turn_state["card_sent_in_same_chat"] = True
        if on_feedback:
            await on_feedback("success" if (isinstance(res, dict) and res.get("status") == "ok") else "error", True)
        return res

    if name == "realty_search":
        q = str(args.get("query") or user_query or "").strip()
        if not q:
            return {"status": "error", "error": "Пустой запрос для поиска недвижимости."}
        if on_progress:
            try:
                await on_progress("🏠 Запускаю подбор недвижимости на Циан...")
            except Exception:
                pass
        from cian_pipeline import run_cian_agent
        _db = getattr(self, "db", None)
        if _db is None:
            try:
                from db import db_singleton
                _db = db_singleton
            except Exception:
                _db = None
        speaker = str(((turn_state or {}).get("speaker") or {}).get("user_id") or "")
        res = await run_cian_agent(
            query=q,
            db=_db,
            ha_api=self.ha_api,
            options=options,
            dev=dev,
            speaker=speaker,
            on_progress=on_progress,
        )
        if turn_state is not None:
            turn_state["tool_executed"] = True
            if isinstance(res, dict) and res.get("card_sent_in_same_chat"):
                turn_state["card_sent_in_same_chat"] = True
        if on_feedback:
            await on_feedback("success" if (isinstance(res, dict) and res.get("status") == "ok") else "error", True)
        return res

    if name == "personal_search":
        q = str(args.get("query") or user_query or "").strip()
        if not q:
            return {"status": "error", "error": "Пустой запрос для поиска по почте и мессенджерам."}
        if on_progress:
            try:
                await on_progress("🔎 Ищу по почте, Telegram и MAX...")
            except Exception:
                pass
        from personal_search_pipeline import run_personal_search_agent
        _db = getattr(self, "db", None)
        if _db is None:
            try:
                from db import db_singleton
                _db = db_singleton
            except Exception:
                _db = None
        speaker = str(((turn_state or {}).get("speaker") or {}).get("user_id") or "")
        res = await run_personal_search_agent(
            query=q,
            owner=str(args.get("owner") or "").strip(),
            db=_db,
            ha_api=self.ha_api,
            options=options,
            dev=dev,
            speaker=speaker,
            on_progress=on_progress,
        )
        if turn_state is not None:
            turn_state["tool_executed"] = True
        if on_feedback:
            await on_feedback("success" if (isinstance(res, dict) and res.get("status") == "ok") else "error", True)
        return res

    if name == "ask_big_model":
        try:
            from big_models import big_model_pool_singleton
        except ImportError:
            from .big_models import big_model_pool_singleton
        if on_progress:
            try:
                await on_progress("🔍 Передаю сложную задачу большой модели, скоро вернусь...")
            except Exception:
                pass
        task_txt = str(args.get("task") or "").strip()
        ctx_txt = str(args.get("context") or "").strip()
        full_prompt = f"{task_txt}\n\nКонтекст:\n{ctx_txt}" if ctx_txt else task_txt
        big_res = await big_model_pool_singleton.run_text_task(full_prompt, options)
        if turn_state is not None:
            turn_state["tool_executed"] = True
        if big_res.get("success"):
            return {"status": "ok", "model": big_res["model"], "answer": big_res["text"]}
        return {"status": "error", "error": big_res.get("error") or "Big model pool failed"}

    if name == "refresh_big_models_pool":
        try:
            from big_models import big_model_pool_singleton
            from config import refresh_available_models, save_options
        except ImportError:
            from .big_models import big_model_pool_singleton
            from .config import refresh_available_models, save_options
        if on_progress:
            try:
                await on_progress("🔄 Обновляю и тестирую пул больших моделей...")
            except Exception:
                pass
        strat = str(args.get("strategy") or "balanced").strip().lower()
        try:
            max_m = max(1, min(10, int(args.get("max_models") or 8)))
        except (ValueError, TypeError):
            max_m = 8
        models = await refresh_available_models()
        res = await big_model_pool_singleton.auto_discover_and_build_pool(
            options,
            available_models=models,
            strategy=strat,
            max_models=max_m,
        )
        if res.get("pool"):
            updated = dict(options)
            updated["big_models_pool"] = res["pool"]
            updated["big_models_enabled"] = True
            save_options(updated)
            names_str = ", ".join(m["model"].replace("models/", "") for m in res["pool"])
            summary = f"Пул обновлён ({len(res['pool'])} шт. в round-robin, стратегия {res['strategy']}): {names_str}."
            res["summary"] = summary
        if turn_state is not None:
            turn_state["tool_executed"] = True
        return res

    if name == "set_dialogue_mode":
        mode_val = str(args.get("mode") or "").strip().lower()
        if mode_val not in ("conversation", "clarify_once", "end"):
            return {"status": "error", "error": "Invalid dialogue mode"}
        if turn_state is not None:
            turn_state["dialogue_mode_cmd"] = mode_val
        return {"status": "ok", "dialogue_mode": mode_val}

