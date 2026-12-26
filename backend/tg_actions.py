from __future__ import annotations

import datetime
import logging
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp

try:
    from .db import db_singleton
except ImportError:
    from db import db_singleton

logger = logging.getLogger("tg_actions")

ActionHandler = Callable[[Dict[str, Any], Dict[str, Any]], Awaitable[str]]


class TelegramActionManager:
    """
    Менеджер персистентных интерактивных кнопок под Telegram-карточками (TTL 72 ч в SQLite).
    Переживает перезапуски контейнера и позволяет любому плагину регистрировать свои обработчики.
    """

    def __init__(self) -> None:
        self._handlers: Dict[str, ActionHandler] = {}
        self.register_handler("watch_price", self._handle_watch_price)
        self.register_handler("save_memory", self._handle_save_memory)
        self.register_handler("add_todo", self._handle_add_todo)
        self.register_handler("remind_later", self._handle_remind_later)
        self.register_handler("extract_recipe", self._handle_extract_recipe)
        self.register_handler("wizard_toggle", self._handle_wizard_toggle)
        self.register_handler("wizard_run", self._handle_wizard_run)
        self.register_handler("agy_watch_prepare", self._handle_agy_watch_prepare)
        self.register_handler("agy_watch_select", self._handle_agy_watch_select)
        self.register_handler("agy_watch_confirm", self._handle_agy_watch_confirm)
        self.register_handler("agy_watch_cancel", self._handle_agy_watch_cancel)
        self.register_handler("agy_followup", self._handle_agy_followup)

    def register_handler(self, action_type: str, handler: ActionHandler) -> None:
        key = (action_type or "").strip()
        if key:
            self._handlers[key] = handler

    def build_keyboard(
        self,
        rows: List[List[Dict[str, Any]]],
        *,
        owner_user_id: str = "family",
        chat_id: str = "",
        ttl_hours: int = 72,
        db: Any = db_singleton,
    ) -> Dict[str, Any]:
        kb_rows: List[List[Dict[str, Any]]] = []
        for row in rows or []:
            kb_row: List[Dict[str, Any]] = []
            for btn in row or []:
                text = str(btn.get("text") or "").strip()
                if not text:
                    continue
                if btn.get("url"):
                    kb_row.append({"text": text, "url": str(btn["url"]).strip()})
                    continue
                action_type = str(btn.get("action_type") or "").strip()
                if not action_type:
                    continue
                action_id = uuid.uuid4().hex[:10]
                payload = dict(btn.get("payload") or {})
                db.create_tg_card_action(
                    action_id=action_id,
                    action_type=action_type,
                    payload=payload,
                    owner_user_id=owner_user_id or "family",
                    chat_id=str(chat_id or ""),
                    ttl_hours=ttl_hours,
                )
                kb_row.append({"text": text, "callback_data": f"act:{action_id}"})
            if kb_row:
                kb_rows.append(kb_row)
        return {"inline_keyboard": kb_rows}

    async def _handle_watch_price(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        try:
            from .scheduler import scheduler_singleton
        except ImportError:
            from scheduler import scheduler_singleton

        query = str(payload.get("query") or "товар").strip()
        is_cian = bool(payload.get("is_cian"))
        is_travel = bool(payload.get("is_travel"))
        strict_direct = bool(payload.get("strict_direct"))
        travel_criteria = str(payload.get("travel_criteria") or "").strip()
        owner = str((ctx.get("item") or {}).get("owner_user_id") or "family").strip() or "family"
        if is_travel:
            allowed_tools = ["travel_search"]
            direct_note = (
                " Строгое условие: ТОЛЬКО прямой перелёт, включённый в цену (или конструктор: прямой рейс + отель отдельно). "
                "НЕ уведомляй о пересадочных турах с доплатой за прямой рейс."
                if strict_direct
                else ""
            )
            crit_note = f" Критерии: {travel_criteria}." if travel_criteria else ""
            prompt = (
                f"Проверь актуальную цену через `travel_search` по запросу '{query}'.{crit_note}{direct_note} "
                f"Сравни с прошлым состоянием (state_json) и уведоми в Telegram ТОЛЬКО если цена заметно снизилась или появился выгодный вариант."
            )
            title = f"Тур: {query[:60]}"
        else:
            allowed_tools = ["realty_search"] if is_cian else ["shop_search"]
            prompt = (
                f"Проверь актуальную цену по запросу '{query}'. "
                f"Сравни с прошлым состоянием (state_json) и уведоми в Telegram ТОЛЬКО если цена заметно снизилась или появился выгодный вариант."
            )
            title = f"Цена: {query[:60]}"
        notify_ch = f"tg_{owner}" if owner != "family" else "tg_family"
        existing_id = None
        prefix = "Тур:" if is_travel else "Цена:"
        try:
            import re as _re
            new_kws = {w for w in _re.findall(r"[a-zа-яё0-9]+", query.lower()) if len(w) >= 4}
            for ex in scheduler_singleton.db.list_scheduled_jobs(enabled_only=True):
                if (ex.get("owner_user_id") or "family") != owner:
                    continue
                if (ex.get("action") or {}).get("type") != "ai_prompt":
                    continue
                ex_title = str(ex.get("title") or "")
                if not ex_title.startswith(prefix):
                    continue
                ex_kws = {w for w in _re.findall(r"[a-zа-яё0-9]+", ex_title.lower()) if len(w) >= 4}
                if len(new_kws & ex_kws) >= 2:
                    existing_id = ex["id"]
                    break
        except Exception:
            existing_id = None
        await scheduler_singleton.create_job(
            job_id=existing_id,
            title=title,
            trigger={"type": "interval", "every_minutes": 360, "jitter_minutes": 30},
            action={"type": "ai_prompt", "prompt": prompt, "allowed_tools": allowed_tools},
            owner_user_id=owner,
            notify_channel=notify_ch,
            quiet_hours="23:00-08:00",
            one_shot=False,
        )
        return "Радар цены обновлён (проверка раз в 6 ч)" if existing_id else "Радар цены создан (проверка раз в 6 ч)"

    async def _handle_wizard_toggle(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        try:
            from .search_wizard import handle_wizard_toggle
        except ImportError:
            from search_wizard import handle_wizard_toggle
        return await handle_wizard_toggle(payload, ctx)

    async def _handle_wizard_run(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        try:
            from .search_wizard import handle_wizard_run
        except ImportError:
            from search_wizard import handle_wizard_run
        return await handle_wizard_run(payload, ctx)

    async def _handle_extract_recipe(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        import re as _re
        video_url = str(payload.get("video_url") or "").strip()
        if not video_url:
            return "Не найдена ссылка на видео."
        try:
            from .config import get_options
        except ImportError:
            from config import get_options
        try:
            from .channels.telegram.video_downloader_hook import extract_recipe_from_video
        except ImportError:
            from channels.telegram.video_downloader_hook import extract_recipe_from_video

        res = await extract_recipe_from_video(
            video_url=video_url,
            title=str(payload.get("title") or ""),
            description=str(payload.get("description") or ""),
            duration_s=float(payload.get("duration") or 0.0),
            options=get_options(),
        )
        if res.get("status") != "ok" or not res.get("html"):
            return str(res.get("error") or "Не удалось извлечь рецепт.")

        item = ctx.get("item") or {}
        chat_id = str(item.get("chat_id") or "").strip()
        owner = str(item.get("owner_user_id") or "family").strip() or "family"
        plain = _re.sub(r"<[^>]+>", "", res["html"])
        mem_kb = self.build_keyboard(
            [[{
                "text": "🍳 В рецепты",
                "action_type": "save_memory",
                "payload": {
                    "kind": "recipe",
                    "title": (res.get("title") or "Рецепт из видео")[:100],
                    "content": plain[:4000],
                },
            }]],
            owner_user_id=owner,
            chat_id=chat_id,
        )
        try:
            try:
                from .plugins.telegram_bot import TelegramBotPlugin
            except ImportError:
                from plugins.telegram_bot import TelegramBotPlugin
            tg_prov = db_singleton.get_provider("builtin.telegram_bot", mask_secrets=False)
            if tg_prov and tg_prov.get("enabled") and chat_id:
                await TelegramBotPlugin.send_message(
                    db=db_singleton,
                    provider=tg_prov,
                    ha_api=None,
                    target=chat_id,
                    text=res["html"],
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=mem_kb,
                )
        except Exception as send_ex:
            logger.warning(f"[TG-ACTION] extract_recipe send failed: {send_ex}")
            return "Рецепт готов, но не удалось отправить в чат."
        src_note = "из описания" if res.get("source") == "description" else "из видео"
        return f"Рецепт отправлен ({src_note})!"

    async def _handle_save_memory(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        db = ctx.get("db") or db_singleton
        owner = str((ctx.get("item") or {}).get("owner_user_id") or "family").strip() or "family"
        kind = str(payload.get("kind") or "fact").strip().lower()
        if kind not in ("fact", "note", "preference", "playbook", "recipe"):
            kind = "fact"
        title = str(payload.get("title") or "").strip()[:120]
        content = str(payload.get("content") or title).strip()
        tags = str(payload.get("tags") or "").strip()
        if not content:
            return "Нечего сохранять"
        db.add_memory_item(
            kind=kind,
            content=content,
            title=title,
            tags=tags,
            owner_user_id=None if owner == "family" else owner,
        )
        return "Рецепт сохранён (общая память с дачей)" if kind == "recipe" else "Сохранено в память"

    async def _handle_add_todo(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        db = ctx.get("db") or db_singleton
        owner = str((ctx.get("item") or {}).get("owner_user_id") or "family").strip() or "family"
        list_name = str(payload.get("list_name") or "дела").strip()
        content = str(payload.get("content") or payload.get("title") or "").strip()
        if not content:
            return "Пустой пункт"
        db.add_memory_item(
            kind="list_item",
            list_name=list_name,
            content=content,
            owner_user_id=None if owner == "family" else owner,
        )
        return f"Добавлено в список «{list_name}»"

    async def _handle_remind_later(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        try:
            from .scheduler import scheduler_singleton
        except ImportError:
            from scheduler import scheduler_singleton

        owner = str((ctx.get("item") or {}).get("owner_user_id") or "family").strip() or "family"
        chat_id = str(ctx.get("chat_id") or "").strip()
        target = chat_id or owner
        delay_s = max(60, int(payload.get("delay_seconds") or 10800))
        text = str(payload.get("text") or payload.get("title") or "Напоминание").strip()
        await scheduler_singleton.create_job(
            title=f"Напоминание: {text[:50]}",
            trigger={"type": "once", "delay_seconds": delay_s},
            action={"type": "direct_tool", "tool": "send_to_telegram", "args": {"target": target, "text": f"⏰ {text}"}},
            owner_user_id=owner,
            one_shot=True,
        )
        return "Напоминание поставлено"

    async def handle_callback(self, bot_token: str, cb: Dict[str, Any], *, ha_api: Any = None) -> None:
        cb_id = str(cb.get("id") or "")
        data_str = str(cb.get("data") or "")
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "")
        message_id = msg.get("message_id")
        from_id = str((cb.get("from") or {}).get("id") or "")

        if not data_str.startswith("act:"):
            return
        action_id = data_str.split(":", 1)[1].strip()

        allowed_ids = {
            str(u.get("telegram_chat_id") or "").strip()
            for u in db_singleton.list_users(active_only=True)
            if u.get("telegram_chat_id")
        }
        fam_chat = str(db_singleton.get_family_channels().get("telegram_chat") or "").strip()
        if fam_chat:
            allowed_ids.add(fam_chat)

        if from_id not in allowed_ids and chat_id not in allowed_ids:
            await self._answer_cb(bot_token, cb_id, "Нет доступа", show_alert=True)
            return

        item = db_singleton.get_tg_card_action(action_id)
        if not item:
            await self._answer_cb(bot_token, cb_id, "Кнопка устарела", show_alert=False)
            return

        exp_raw = str(item.get("expires_at") or "")
        if exp_raw:
            try:
                exp_dt = datetime.datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
                if datetime.datetime.now(datetime.timezone.utc) > exp_dt:
                    await self._answer_cb(bot_token, cb_id, "Срок действия кнопки истёк", show_alert=False)
                    return
            except Exception:
                pass

        if item.get("status") != "active":
            await self._answer_cb(bot_token, cb_id, "Уже выполнено", show_alert=False)
            return

        handler = self._handlers.get(item.get("action_type") or "")
        if not handler:
            await self._answer_cb(bot_token, cb_id, "Неизвестное действие", show_alert=False)
            return

        try:
            result_text = await handler(
                item.get("payload") or {},
                {
                    "item": item,
                    "chat_id": chat_id,
                    "from_id": from_id,
                    "ha_api": ha_api,
                    "db": db_singleton,
                    "bot_token": bot_token,
                    "message_id": message_id,
                },
            )
            if (item.get("payload") or {}).get("one_shot", True):
                db_singleton.mark_tg_card_action_done(action_id)
            await self._answer_cb(bot_token, cb_id, (result_text or "")[:180], show_alert=False)
            if result_text and chat_id:
                await self._send_reply(bot_token, chat_id, f"✅ {result_text}", reply_to_message_id=message_id)
        except Exception as e:
            logger.error(f"[TG-ACTION] {action_id} ({item.get('action_type')}) failed: {e}")
            await self._answer_cb(bot_token, cb_id, f"Ошибка: {str(e)[:120]}", show_alert=True)

    @staticmethod
    async def _answer_cb(bot_token: str, cb_id: str, text: str = "", show_alert: bool = False) -> None:
        if not cb_id:
            return
        url = f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery"
        try:
            async with aiohttp.ClientSession() as sess:
                await sess.post(
                    url,
                    json={"callback_query_id": cb_id, "text": text, "show_alert": show_alert},
                    timeout=aiohttp.ClientTimeout(total=10),
                )
        except Exception:
            pass

    @staticmethod
    async def _send_reply(
        bot_token: str,
        chat_id: str,
        text: str,
        *,
        reply_to_message_id: Optional[int] = None,
    ) -> None:
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        payload: Dict[str, Any] = {"chat_id": chat_id, "text": text[:4000]}
        if reply_to_message_id:
            payload["reply_to_message_id"] = int(reply_to_message_id)
        try:
            async with aiohttp.ClientSession() as sess:
                await sess.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10))
        except Exception:
            pass

    async def _handle_agy_watch_cancel(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        return "Отслеживание отменено."

    async def _handle_agy_followup(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        try:
            from .agy_agent_client import AgyAgentClient, agy_agent_client_singleton, agy_job_watcher_singleton, resolve_default_agy_provider
        except ImportError:
            from agy_agent_client import AgyAgentClient, agy_agent_client_singleton, agy_job_watcher_singleton, resolve_default_agy_provider
        db = ctx.get("db") or db_singleton
        chat_id = str(ctx.get("chat_id") or "denis")
        prov = resolve_default_agy_provider(db, str(payload.get("provider_id") or ""))
        if not prov:
            return "Активный агент agy не найден."
        cfg = AgyAgentClient._cfg_from_provider(prov)
        prompt = str(payload.get("prompt") or "").strip()
        conv_id = str(payload.get("conversation_id") or "").strip()
        workdir = str(payload.get("workdir") or cfg["workdir"]).strip() or cfg["workdir"]
        mode = str(payload.get("mode") or "research").strip().lower()
        if mode not in ("research", "plan", "code"):
            mode = "research"
        if not prompt:
            return "Пустая задача для продолжения."
        sub = await agy_agent_client_singleton.submit_job(
            cfg["url"],
            prompt=prompt,
            mode=mode,
            model=cfg["model_balanced"],
            fallback_model=cfg["fallback_model"],
            min_quota_pct=cfg["min_quota_pct"],
            conversation_id=conv_id,
            timeout_s=cfg["timeout_s"],
            workdir=workdir,
            api_token=cfg["api_token"],
        )
        if not sub.get("success") or not sub.get("job_id"):
            return f"Не удалось запустить агента: {sub.get('error')}"
        jid = str(sub["job_id"])
        status_msg_id = None
        tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
        if tg_prov and tg_prov.get("enabled"):
            try:
                try:
                    from .plugins.telegram_bot import TelegramBotPlugin
                except ImportError:
                    from plugins.telegram_bot import TelegramBotPlugin
                badge = "🔧 <b>Исправление запущено</b>" if mode == "code" else "🚀 <b>Агент agy запущен</b>"
                b_res = await TelegramBotPlugin.send_message(
                    db=db,
                    provider=tg_prov,
                    ha_api=ctx.get("ha_api"),
                    target=chat_id,
                    text=f"{badge} (<code>{jid}</code>)",
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                if isinstance(b_res, dict) and b_res.get("status") == "ok":
                    status_msg_id = b_res.get("message_id")
            except Exception:
                pass
        agy_job_watcher_singleton.register_job(
            jid,
            provider_id=prov["id"],
            provider_title=str(prov.get("title") or prov["id"]),
            prompt=prompt,
            mode=mode,
            tg_target=chat_id,
            timeout_s=cfg["timeout_s"],
            conversation_id=conv_id,
            reply_to_msg_id=ctx.get("message_id"),
            status_msg_id=status_msg_id,
            workdir=workdir,
        )
        return f"🤖 Продолжаю ветку агента ({jid})…"

    async def _handle_agy_watch_prepare(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        """Asks agy (fast model, same conversation) to self-package 1-3 concrete tracking candidates."""
        import asyncio as _asyncio
        import json as _json
        import re as _re
        try:
            from .agy_agent_client import AgyAgentClient, agy_agent_client_singleton, resolve_default_agy_provider
        except ImportError:
            from agy_agent_client import AgyAgentClient, agy_agent_client_singleton, resolve_default_agy_provider
        db = ctx.get("db") or db_singleton
        bot_token = str(ctx.get("bot_token") or "")
        chat_id = str(ctx.get("chat_id") or "")
        msg_id = ctx.get("message_id")
        prov = resolve_default_agy_provider(db, str(payload.get("provider_id") or ""))
        if not prov:
            return "Активный агент agy не найден."
        cfg = AgyAgentClient._cfg_from_provider(prov)
        conv_id = str(payload.get("conversation_id") or "").strip()
        pack_prompt = (
            "Упакуй свои находки из этой беседы в 1-3 КОНКРЕТНЫХ варианта для быстрого ежедневного отслеживания цены. "
            "НЕ вызывай никакие инструменты/MCP, используй только уже найденные данные. "
            "Верни СТРОГО валидный JSON-массив (без markdown-обёртки и пояснений): "
            '[{"title":"Короткое название (даты/отель/товар)","baseline_price":"например ~209 055 ₽",'
            '"category":"travel|shop|realty|custom","recommended_engine":"porfiriy_econom|agy_fast",'
            '"self_prompt":"Короткая точная инструкция для тебя самого (ID отеля/товара, даты, рейсы, ссылка, макс. 1-3 вызова MCP)"}]'
        )
        sub = await agy_agent_client_singleton.submit_job(
            cfg["url"],
            prompt=pack_prompt,
            mode="research",
            model=cfg["model_fast"],
            fallback_model=cfg["fallback_model"],
            min_quota_pct=cfg["min_quota_pct"],
            conversation_id=conv_id,
            timeout_s=90,
            workdir=cfg["workdir"],
            api_token=cfg["api_token"],
        )
        if not sub.get("success") or not sub.get("job_id"):
            return f"Не удалось упаковать варианты: {sub.get('error')}"
        jid = str(sub["job_id"])
        job_res: Dict[str, Any] = {}
        for _ in range(30):
            await _asyncio.sleep(2.5)
            r = await agy_agent_client_singleton.get_job(cfg["url"], jid, api_token=cfg["api_token"], timeout_s=8.0)
            j = r.get("job") if isinstance(r.get("job"), dict) else {}
            if j.get("status") in ("done", "error", "cancelled"):
                job_res = j
                break
        if job_res.get("status") != "done":
            return f"Упаковка не завершилась ({job_res.get('error') or 'таймаут'})."
        raw_out = str(job_res.get("result_text") or "").strip()
        m_arr = _re.search(r"\[.*\]", raw_out, flags=_re.DOTALL)
        candidates: List[Dict[str, Any]] = []
        if m_arr:
            try:
                parsed = _json.loads(m_arr.group(0))
                if isinstance(parsed, list):
                    candidates = [c for c in parsed[:3] if isinstance(c, dict) and c.get("title")]
            except Exception:
                candidates = []
        if not candidates:
            return "Агент не смог выделить конкретные варианты для отслеживания."

        lines = ["🔔 <b>Выберите конкретный вариант для отслеживания:</b>", ""]
        kb_rows: List[List[Dict[str, Any]]] = []
        owner = str((ctx.get("item") or {}).get("owner_user_id") or "denis")
        for idx, c in enumerate(candidates, 1):
            t = str(c.get("title") or "").strip()
            bp = str(c.get("baseline_price") or "").strip()
            lines.append(f"{idx}. <b>{t}</b>" + (f" — {bp}" if bp else ""))
            kb_rows.append([{
                "text": f"{idx}️⃣ {t[:42]}",
                "action_type": "agy_watch_select",
                "payload": {
                    "provider_id": prov["id"],
                    "title": t[:80],
                    "baseline_price": bp[:60],
                    "category": str(c.get("category") or "travel"),
                    "recommended_engine": str(c.get("recommended_engine") or "agy_fast"),
                    "self_prompt": str(c.get("self_prompt") or t)[:900],
                },
            }])
        kb_rows.append([{"text": "❌ Отмена", "action_type": "agy_watch_cancel", "payload": {}}])
        kb = self.build_keyboard(kb_rows, owner_user_id=owner, chat_id=chat_id, db=db)
        if bot_token and chat_id:
            url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
            async with aiohttp.ClientSession() as sess:
                await sess.post(url, json={
                    "chat_id": chat_id,
                    "text": "\n".join(lines),
                    "parse_mode": "HTML",
                    "reply_markup": kb,
                    "reply_to_message_id": int(msg_id) if msg_id else None,
                }, timeout=aiohttp.ClientTimeout(total=10))
        return ""

    async def _handle_agy_watch_select(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        db = ctx.get("db") or db_singleton
        bot_token = str(ctx.get("bot_token") or "")
        chat_id = str(ctx.get("chat_id") or "")
        msg_id = ctx.get("message_id")
        owner = str((ctx.get("item") or {}).get("owner_user_id") or "denis")
        title = str(payload.get("title") or "Объект")
        bp = str(payload.get("baseline_price") or "не указана")
        sp = str(payload.get("self_prompt") or "")
        txt = (
            f"🔔 <b>Подтвердите отслеживание:</b>\n"
            f"• <b>Что:</b> {title}\n"
            f"• <b>Базовая цена:</b> {bp}\n"
            f"• <b>Инструкция проверки:</b> <i>{sp[:400]}</i>\n\n"
            f"Выберите режим:"
        )
        kb = self.build_keyboard([
            [{"text": "✅ Эконом: Порфирий (0% agy, 2×/день)", "action_type": "agy_watch_confirm", "payload": {**payload, "engine": "porfiriy_econom"}}],
            [{"text": "⚡ Быстрый agy (Hydrogen, 1×/день)", "action_type": "agy_watch_confirm", "payload": {**payload, "engine": "agy_fast"}}],
            [{"text": "❌ Отмена", "action_type": "agy_watch_cancel", "payload": {}}],
        ], owner_user_id=owner, chat_id=chat_id, db=db)
        if bot_token and chat_id:
            url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
            async with aiohttp.ClientSession() as sess:
                await sess.post(url, json={
                    "chat_id": chat_id,
                    "text": txt,
                    "parse_mode": "HTML",
                    "reply_markup": kb,
                    "reply_to_message_id": int(msg_id) if msg_id else None,
                }, timeout=aiohttp.ClientTimeout(total=10))
        return ""

    async def _handle_agy_watch_confirm(self, payload: Dict[str, Any], ctx: Dict[str, Any]) -> str:
        try:
            from .scheduler import scheduler_singleton
        except ImportError:
            from scheduler import scheduler_singleton
        title = str(payload.get("title") or "Объект").strip()
        bp = str(payload.get("baseline_price") or "").strip()
        cat = str(payload.get("category") or "travel").strip().lower()
        sp = str(payload.get("self_prompt") or title).strip()
        engine = str(payload.get("engine") or "agy_fast").strip().lower()
        owner = str((ctx.get("item") or {}).get("owner_user_id") or "denis").strip() or "denis"
        notify_ch = f"tg_{owner}" if owner != "family" else "tg_family"
        if engine == "porfiriy_econom":
            tool_map = {"travel": "travel_search", "realty": "realty_search", "shop": "shop_search"}
            allowed = [tool_map.get(cat, "travel_search")]
            every_min = 720
            prompt = (
                f"Проверь актуальную цену: {sp}. Базовая цена: {bp or 'неизвестна'}. "
                f"Уведоми в Telegram ТОЛЬКО если цена заметно снизилась или появился более выгодный вариант."
            )
            label = "Порфирий (эконом, 2×/день)"
        else:
            allowed = ["agent_run_task"]
            every_min = 1440
            prompt = (
                f"Вызови `agent_run_task` с mode='research', complexity='fast' и prompt: "
                f"\"Быстрая проверка цены (максимум 1-3 вызова MCP, чистая сессия). {sp}. "
                f"Базовая цена: {bp or 'неизвестна'}. Если цена НЕ снизилась существенно — кратко напиши 'без изменений'.\""
            )
            label = "Быстрый agy (Hydrogen, 1×/день)"
        await scheduler_singleton.create_job(
            title=f"Радар: {title[:60]}",
            trigger={"type": "interval", "every_minutes": every_min, "jitter_minutes": 30},
            action={"type": "ai_prompt", "prompt": prompt, "allowed_tools": allowed},
            owner_user_id=owner,
            notify_channel=notify_ch,
            quiet_hours="23:00-08:00",
            one_shot=False,
        )
        return f"Радар создан: «{title[:60]}» • {label}."


action_manager = TelegramActionManager()
