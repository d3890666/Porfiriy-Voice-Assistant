from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional

try:
    from ..big_models import big_model_pool_singleton
    from ..db import PorfiriyDB
    from ..plugin_registry import PorfiriyPlugin
    from .mail_imap import MailImapPlugin
    from .telegram_bot import TelegramBotPlugin
    from .telegram_userbot import TelegramUserbotPlugin
except ImportError:
    from big_models import big_model_pool_singleton
    from db import PorfiriyDB
    from plugin_registry import PorfiriyPlugin
    from plugins.mail_imap import MailImapPlugin
    from plugins.telegram_bot import TelegramBotPlugin
    from plugins.telegram_userbot import TelegramUserbotPlugin

logger = logging.getLogger("plugins.digest")

CURSORS_KV_KEY = "digest_cursors"


class DigestPlugin(PorfiriyPlugin):
    """Плагин умного дайджеста новых сообщений из Telegram-каналов и важной почты с курсорами прочитанного."""

    provider_id = "builtin.digest"

    def get_tool_specs(self, db: PorfiriyDB, provider: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            {
                "name": "digest_run",
                "description": (
                    "Собрать умный дайджест только новых (непрочитанных по курсору) сообщений из отслеживаемых "
                    "Telegram-каналов и важной почты, сформировать HTML-карточку для Telegram и короткую голосовую сводку."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scope": {
                            "type": "string",
                            "enum": ["all", "telegram", "mail", "max"],
                            "description": "Источник: 'all' (по умолчанию), 'telegram', 'mail' или 'max'.",
                        },
                        "hours_back": {
                            "type": "integer",
                            "description": "Глубина поиска писем в часах (по умолчанию 24).",
                        },
                        "channels": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Опциональный список Telegram-каналов/чатов (переопределяет настройки).",
                        },
                        "mark_read": {
                            "type": "boolean",
                            "description": "Обновить курсоры прочитанного после успешного дайджеста (по умолчанию true).",
                        },
                        "send_to_telegram": {
                            "type": "boolean",
                            "description": "Отправить оформленную карточку в Telegram (по умолчанию true).",
                        },
                    },
                },
            },
            {
                "name": "digest_configure",
                "description": (
                    "Управление списком отслеживаемых Telegram-каналов для дайджеста или сброс курсоров прочитанного."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["get", "add_channel", "remove_channel", "reset_cursors"],
                            "description": "Действие: get, add_channel, remove_channel или reset_cursors.",
                        },
                        "channel": {
                            "type": "string",
                            "description": "Название или @username канала/чата для add_channel / remove_channel.",
                        },
                        "source": {
                            "type": "string",
                            "enum": ["telegram", "max"],
                            "description": "Мессенджер (по умолчанию 'telegram').",
                        },
                    },
                    "required": ["action"],
                },
            },
        ]

    def get_prompt_snippet(self, db: PorfiriyDB, provider: Dict[str, Any], options: Dict[str, Any]) -> str:
        cfg = provider.get("config") or {}
        channels = cfg.get("tg_channels") or []
        ch_str = ", ".join(str(c) for c in channels[:10]) if channels else "не заданы"
        return (
            "### DIGEST (builtin.digest):\n"
            f"- Отслеживаемые Telegram-каналы: {ch_str}.\n"
            "- На запросы «что важного в каналах/почте», «сделай дайджест», «что нового за день» вызывай `digest_run`.\n"
            "- На «добавь/убери канал в дайджест» или «сбрось прочитанное в дайджесте» вызывай `digest_configure`.\n"
            "- Если `digest_run` уже отправил карточку в Telegram (`sent_to_telegram=true`), озвучь только краткую `voice_summary` (1–3 предложения) без перечисления ссылок."
        )

    @staticmethod
    def _load_cursors(db: Any) -> Dict[str, Any]:
        raw = db.get_kv(CURSORS_KV_KEY, "")
        if not raw:
            return {"tg": {}, "mail": [], "max": {}}
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                data.setdefault("tg", {})
                data.setdefault("mail", [])
                data.setdefault("max", {})
                return data
        except Exception:
            pass
        return {"tg": {}, "mail": [], "max": {}}

    @staticmethod
    def _save_cursors(db: Any, cursors: Dict[str, Any]) -> None:
        # Ограничиваем список виденных mail_uid последними 300 записями
        mail_seen = list(cursors.get("mail") or [])
        if len(mail_seen) > 300:
            cursors["mail"] = mail_seen[-300:]
        db.set_kv(CURSORS_KV_KEY, json.dumps(cursors, ensure_ascii=False))

    async def execute_tool(self, tool_name: str, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
        db = ctx.get("db")
        prov = ctx.get("provider") or {}
        cfg = dict(prov.get("config") or {})
        opts = ctx.get("options") or {}

        if tool_name == "digest_configure":
            action = str(args.get("action") or "get").strip().lower()
            channel = str(args.get("channel") or "").strip()
            source = str(args.get("source") or "telegram").strip().lower()
            cfg_key = "max_channels" if source == "max" else "tg_channels"
            channels = [str(c).strip() for c in (cfg.get(cfg_key) or []) if str(c).strip()]

            if action == "get":
                return {"status": "ok", "tg_channels": cfg.get("tg_channels") or [], "max_channels": cfg.get("max_channels") or [], "config": cfg}
            if action == "reset_cursors":
                db.set_kv(CURSORS_KV_KEY, json.dumps({"tg": {}, "mail": [], "max": {}}))
                return {"status": "ok", "message": "Курсоры прочитанного сброшены."}
            if action == "add_channel":
                if not channel:
                    return {"status": "error", "error": "Укажите название или @username канала."}
                tg_owner = str(cfg.get("tg_owner") or "denis").strip()
                resolved_name = channel
                if source == "telegram":
                    ub_prov = db.get_provider("builtin.telegram_userbot", mask_secrets=False)
                    if ub_prov and ub_prov.get("enabled"):
                        try:
                            chk = await TelegramUserbotPlugin().resolve_chat(db, ub_prov, channel, owner=tg_owner)
                            if not chk.get("found"):
                                return {
                                    "status": "not_found",
                                    "error": f"Канал/чат '{channel}' не найден в Telegram.",
                                    "suggestions": chk.get("suggestions") or [],
                                }
                            resolved_name = str(chk.get("title") or channel).strip() or channel
                        except Exception as e_chk:
                            logger.warning(f"[DIGEST] Telegram resolve_chat({channel}) skipped: {e_chk}")
                elif source == "max":
                    max_prov = db.get_provider("builtin.max_userbot", mask_secrets=False)
                    if max_prov and max_prov.get("enabled"):
                        try:
                            try:
                                from .max_userbot import MaxUserbotPlugin
                            except ImportError:
                                from plugins.max_userbot import MaxUserbotPlugin
                            chk = await MaxUserbotPlugin().resolve_chat(db, channel, owner=tg_owner, ctx={**ctx, "provider": max_prov})
                            if not chk.get("found"):
                                return {
                                    "status": "not_found",
                                    "error": f"Чат '{channel}' не найден в MAX.",
                                    "available_chats": chk.get("available_chats") or [],
                                }
                            resolved_name = str(chk.get("title") or channel).strip() or channel
                        except Exception as e_chk:
                            logger.warning(f"[DIGEST] MAX resolve_chat({channel}) skipped: {e_chk}")

                if not any(c.lower() == resolved_name.lower() for c in channels):
                    channels.append(resolved_name)
                    cfg[cfg_key] = channels
                    db.upsert_provider(
                        provider_id=self.provider_id,
                        kind="builtin",
                        title=prov.get("title") or "Дайджест (Telegram + Почта)",
                        description=prov.get("description") or "",
                        enabled=bool(prov.get("enabled", True)),
                        config=cfg,
                    )
                return {"status": "ok", cfg_key: channels, "added": resolved_name}
            if action == "remove_channel":
                new_channels = [c for c in channels if c.lower() != channel.lower()]
                cfg[cfg_key] = new_channels
                db.upsert_provider(
                    provider_id=self.provider_id,
                    kind="builtin",
                    title=prov.get("title") or "Дайджест (Telegram + Почта)",
                    description=prov.get("description") or "",
                    enabled=bool(prov.get("enabled", True)),
                    config=cfg,
                )
                return {"status": "ok", cfg_key: new_channels, "removed": channel}
            return {"status": "error", "error": f"Неизвестное действие: {action}"}

        if tool_name == "digest_run":
            scope = str(args.get("scope") or "all").strip().lower()
            hours_back = max(1, min(168, int(args.get("hours_back") or cfg.get("default_hours_back") or 24)))
            mark_read = bool(args.get("mark_read", True))
            send_tg = bool(args.get("send_to_telegram", cfg.get("auto_send_telegram", True)))
            max_items = max(3, min(30, int(cfg.get("max_items_per_source") or 15)))
            max_chars = max(500, min(8000, int(cfg.get("max_chars_per_source") or 3500)))

            cursors = self._load_cursors(db)
            tg_cursors: Dict[str, int] = dict(cursors.get("tg") or {})
            mail_seen: List[str] = list(cursors.get("mail") or [])
            mail_seen_set = set(mail_seen)

            collected_tg: List[Dict[str, Any]] = []
            collected_mail: List[Dict[str, Any]] = []

            # 1. Сбор Telegram-каналов
            if scope in ("all", "telegram"):
                ub_prov = db.get_provider("builtin.telegram_userbot", mask_secrets=False)
                channels_list = args.get("channels")
                if not isinstance(channels_list, list) or not channels_list:
                    channels_list = cfg.get("tg_channels") or []
                tg_owner = str(cfg.get("tg_owner") or "denis").strip()

                if ub_prov and ub_prov.get("enabled") and channels_list:
                    ub_plugin = TelegramUserbotPlugin()
                    ub_ctx = {**ctx, "provider": ub_prov}
                    for ch in channels_list:
                        ch_name = str(ch).strip()
                        if not ch_name:
                            continue
                        try:
                            res = await ub_plugin.execute_tool(
                                "tg_read_messages",
                                {"chat_query": ch_name, "days": max(1, (hours_back + 23) // 24), "limit": max_items, "owner": tg_owner},
                                ub_ctx,
                            )
                        except Exception as e_tg:
                            logger.warning(f"[DIGEST] tg_read_messages({ch_name}) failed: {e_tg}")
                            continue
                        if not isinstance(res, dict) or res.get("status") != "ok":
                            logger.warning(f"[DIGEST] tg_read_messages({ch_name}) returned: {res.get('status') if isinstance(res, dict) else res} ({res.get('error') if isinstance(res, dict) else ''})")
                            continue
                        msgs = res.get("messages") or []
                        last_id = int(tg_cursors.get(ch_name) or 0)
                        max_id = last_id
                        fresh_lines: List[str] = []
                        total_len = 0
                        for m in msgs:
                            mid = int(m.get("id") or 0)
                            if mid and mid <= last_id:
                                continue
                            if mid > max_id:
                                max_id = mid
                            txt = str(m.get("text") or m.get("message") or "").strip()
                            if not txt:
                                continue
                            sender = str(m.get("sender") or m.get("from") or "").strip()
                            line = f"[{m.get('date', '')}] {sender}: {txt}"
                            if total_len + len(line) > max_chars:
                                break
                            fresh_lines.append(line)
                            total_len += len(line)
                        if fresh_lines:
                            collected_tg.append({"channel": ch_name, "items": fresh_lines, "count": len(fresh_lines)})
                        if max_id > last_id:
                            tg_cursors[ch_name] = max_id

            # 2. Сбор важной почты
            if scope in ("all", "mail"):
                mail_prov = db.get_provider("builtin.mail_imap", mask_secrets=False)
                if mail_prov and mail_prov.get("enabled"):
                    mail_owner = str(cfg.get("mail_owner") or "denis").strip()
                    mail_query = str(cfg.get("mail_query") or "").strip()
                    exclude_kw = [str(k).lower() for k in (cfg.get("mail_exclude_keywords") or []) if str(k).strip()]
                    mail_plugin = MailImapPlugin()
                    mail_ctx = {**ctx, "provider": mail_prov}
                    try:
                        if mail_query:
                            m_res = await mail_plugin.execute_tool(
                                "mail_search",
                                {
                                    "owner": mail_owner,
                                    "query": mail_query,
                                    "days": max(1, (hours_back + 23) // 24),
                                    "limit": max_items,
                                },
                                mail_ctx,
                            )
                        else:
                            m_res = await mail_plugin.execute_tool(
                                "mail_list_recent",
                                {
                                    "owner": mail_owner,
                                    "days": max(1, (hours_back + 23) // 24),
                                    "limit": max_items,
                                },
                                mail_ctx,
                            )
                    except Exception as e_mail:
                        logger.warning(f"[DIGEST] mail fetch failed: {e_mail}")
                        m_res = {}

                    if isinstance(m_res, dict) and m_res.get("status") == "ok":
                        emails = list(m_res.get("results") or m_res.get("messages") or m_res.get("emails") or [])
                        if not emails and isinstance(m_res.get("mailboxes"), list):
                            for mb in m_res["mailboxes"]:
                                if isinstance(mb, dict):
                                    emails.extend(mb.get("messages") or [])
                        for em in emails:
                            uid = str(em.get("uid") or em.get("id") or f"{em.get('subject','')}:{em.get('date','')}").strip()
                            if uid in mail_seen_set:
                                continue
                            subj = str(em.get("subject") or "").strip()
                            frm = str(em.get("from") or em.get("sender") or "").strip()
                            hay = f"{subj} {frm}".lower()
                            if any(kw in hay for kw in exclude_kw):
                                mail_seen.append(uid)
                                mail_seen_set.add(uid)
                                continue
                            snippet = str(em.get("snippet") or em.get("text") or "").strip()[:400]
                            collected_mail.append({"uid": uid, "from": frm, "subject": subj, "date": em.get("date", ""), "snippet": snippet})
                            mail_seen.append(uid)
                            mail_seen_set.add(uid)

            # 2.5. Сбор MAX-каналов
            max_cursors: Dict[str, int] = dict(cursors.get("max") or {})
            collected_max: List[Dict[str, Any]] = []
            if scope in ("all", "max"):
                max_prov = db.get_provider("builtin.max_userbot", mask_secrets=False)
                max_channels = cfg.get("max_channels") or []
                tg_owner = str(cfg.get("tg_owner") or "denis").strip()
                if max_prov and max_prov.get("enabled") and max_channels:
                    try:
                        try:
                            from .max_userbot import MaxUserbotPlugin
                        except ImportError:
                            from plugins.max_userbot import MaxUserbotPlugin
                        max_plugin = MaxUserbotPlugin()
                        max_ctx = {**ctx, "provider": max_prov}
                        for ch in max_channels:
                            ch_name = str(ch).strip()
                            if not ch_name:
                                continue
                            try:
                                res = await max_plugin.execute_tool(
                                    "max_read_messages",
                                    {"chat": ch_name, "limit": max_items, "owner": tg_owner, "include_images": False},
                                    max_ctx,
                                )
                            except Exception as e_mx:
                                logger.warning(f"[DIGEST] max_read_messages({ch_name}) failed: {e_mx}")
                                continue
                            if not isinstance(res, dict) or res.get("status") != "ok":
                                logger.warning(f"[DIGEST] max_read_messages({ch_name}) returned: {res.get('status') if isinstance(res, dict) else res} ({res.get('error') if isinstance(res, dict) else ''})")
                                continue
                            msgs = res.get("messages") or []
                            last_id = int(max_cursors.get(ch_name) or 0)
                            max_id = last_id
                            fresh_lines: List[str] = []
                            total_len = 0
                            for m in msgs:
                                mid = int(m.get("id") or 0)
                                if mid and mid <= last_id:
                                    continue
                                if mid > max_id:
                                    max_id = mid
                                txt = str(m.get("text") or "").strip()
                                if not txt:
                                    continue
                                line = f"[{m.get('date', '')}] {m.get('sender', '')}: {txt}"
                                if total_len + len(line) > max_chars:
                                    break
                                fresh_lines.append(line)
                                total_len += len(line)
                            if fresh_lines:
                                collected_max.append({"channel": ch_name, "items": fresh_lines, "count": len(fresh_lines)})
                            if max_id > last_id:
                                max_cursors[ch_name] = max_id
                    except Exception as e_mx_init:
                        logger.warning(f"[DIGEST] MAX collection failed: {e_mx_init}")

            total_new = sum(x["count"] for x in collected_tg) + len(collected_mail) + sum(x["count"] for x in collected_max)
            logger.info(f"[DIGEST] Collected: tg={sum(x['count'] for x in collected_tg)}, max={sum(x['count'] for x in collected_max)}, mail={len(collected_mail)}")
            if total_new == 0:
                return {
                    "status": "ok",
                    "has_new": False,
                    "new_count": 0,
                    "sent_to_telegram": False,
                    "voice_summary": "Новых важных сообщений в каналах и почте нет.",
                }

            # 3. Один вызов BigModelPool для выжимки
            bundle = {"telegram": collected_tg, "max": collected_max, "mail": collected_mail}
            llm_prompt = (
                "Ты — Порфирий. Сделай компактный, полезный дайджест новых сообщений.\n"
                "ВАЖНО: в групповых чатах бывают тёзки пользователя. Пиши «вы писали / отправляли» ТОЛЬКО если отправитель явно помечен «(ВЫ)»; во всех остальных случаях (включая «другой участник, НЕ вы») это писал другой человек, а не пользователь.\n"
                "Верни СТРОГО один JSON-объект без markdown-блоков:\n"
                "{\n"
                '  "card_html": "Текст в формате Telegram HTML (разрешены ТОЛЬКО <b>, <i>, <a href=\\"URL\\">, <code>). '
                'Сгруппируй по разделам: 🔴 <b>Важное</b>, 📬 <b>Почта</b>, 📰 <b>Каналы</b>, 💬 <b>MAX</b> (пропускай пустые разделы).",\n'
                '  "voice_summary": "Краткая сводка на русском (2-3 предложения) для озвучки на колонке.",\n'
                '  "highlights": ["пункт 1", "пункт 2"]\n'
                "}\n\n"
                f"ДАННЫЕ ({total_new} новых):\n{json.dumps(bundle, ensure_ascii=False)[:40000]}"
            )
            big_res = await big_model_pool_singleton.run_text_task(llm_prompt, opts)
            if not big_res.get("success"):
                return {"status": "error", "error": big_res.get("error") or "BigModelPool failed"}

            raw_txt = (big_res.get("text") or "").strip()
            if raw_txt.startswith("```"):
                raw_txt = raw_txt.split("\n", 1)[-1]
                if raw_txt.endswith("```"):
                    raw_txt = raw_txt[:-3].strip()

            card_html = ""
            voice_summary = ""
            try:
                parsed = json.loads(raw_txt)
                if isinstance(parsed, dict):
                    card_html = str(parsed.get("card_html") or "").strip()
                    voice_summary = str(parsed.get("voice_summary") or "").strip()
            except Exception:
                m_obj = re.search(r"\{[\s\S]*\}", raw_txt)
                if m_obj:
                    try:
                        parsed = json.loads(m_obj.group(0))
                        card_html = str(parsed.get("card_html") or "").strip()
                        voice_summary = str(parsed.get("voice_summary") or "").strip()
                    except Exception:
                        pass

            if not card_html:
                card_html = f"📰 <b>Дайджест ({total_new} новых)</b>\n\n{raw_txt[:3500]}"
            if not voice_summary:
                voice_summary = re.sub(r"<[^>]+>", "", card_html)[:300]

            # 4. Отправка в Telegram с Action Cards
            tg_sent = False
            if send_tg:
                dev = ctx.get("dev") or {}
                mac = str(dev.get("mac") or "")
                tg_target = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else str(cfg.get("tg_owner") or "denis")
                tg_prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
                if tg_prov and tg_prov.get("enabled"):
                    kb = None
                    plain_sum = re.sub(r"<[^>]+>", "", card_html)
                    try:
                        try:
                            from ..tg_actions import action_manager
                        except ImportError:
                            from tg_actions import action_manager
                        kb = action_manager.build_keyboard(
                            [[
                                {"text": "📌 В память", "action_type": "save_memory", "payload": {"title": "Дайджест", "content": plain_sum[:600]}},
                                {"text": "⏰ Напомнить через 3 ч", "action_type": "remind_later", "payload": {"text": voice_summary[:200], "delay_seconds": 10800}},
                            ]],
                            owner_user_id=str(cfg.get("tg_owner") or "denis"),
                            chat_id=tg_target,
                            db=db,
                        )
                    except Exception:
                        pass
                    s_res = await TelegramBotPlugin.send_message(
                        db=db,
                        provider=tg_prov,
                        ha_api=ctx.get("ha_api"),
                        target=tg_target,
                        text=card_html,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                        reply_markup=kb,
                    )
                    tg_sent = s_res.get("status") == "ok"
                    try:
                        db.save_rich_result(
                            kind="digest",
                            topic="Дайджест",
                            query=scope,
                            html_text=card_html,
                            plain_text=plain_sum,
                            device_mac=mac,
                        )
                    except Exception:
                        pass

            # 5. Обновляем курсоры только после успеха
            if mark_read:
                cursors["tg"] = tg_cursors
                cursors["max"] = max_cursors
                cursors["mail"] = mail_seen
                self._save_cursors(db, cursors)

            return {
                "status": "ok",
                "has_new": True,
                "new_count": total_new,
                "sent_to_telegram": tg_sent,
                "voice_summary": voice_summary,
                "message_html": card_html,
                "message_voice": voice_summary,
            }

        return {"status": "error", "error": f"Unknown tool: {tool_name}"}
