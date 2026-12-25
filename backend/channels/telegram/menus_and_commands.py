"""Pure-code Telegram slash commands, inline menus, and Bot API HTTP transport helpers.

All menus and commands execute directly in Python with 0 LLM / Gemini calls.
"""
from __future__ import annotations

import asyncio
import datetime
import html as _html
import json
import logging
import re
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from config import get_addon_version
from db import db_singleton as _default_db_singleton

logger = logging.getLogger("tg_gateway")


def _resolve_db():
    tg_mod = sys.modules.get("telegram_gateway")
    return getattr(tg_mod, "db_singleton", _default_db_singleton)


class TelegramMenusAndTransportMixin:
    """Pure-code Telegram menus, `/commands`, callback handlers, and HTTP helpers."""

    async def try_handle_slash_command(
        self,
        http_sess: aiohttp.ClientSession,
        bot_token: str,
        chat_id: str,
        text_in: str,
        speaker_id: Optional[str],
    ) -> bool:
        if not text_in.startswith("/"):
            return False
        cmd = text_in.split()[0].split("@")[0].lower()
        if cmd in ("/start", "/menu"):
            txt, kb = self._render_main_menu()
            await self._send_or_edit_html(http_sess, bot_token, chat_id, txt, reply_markup=kb)
            return True
        if cmd in ("/jobs", "/schedule"):
            txt, kb = self._render_jobs_menu()
            await self._send_or_edit_html(http_sess, bot_token, chat_id, txt, reply_markup=kb)
            return True
        if cmd == "/memory":
            txt, kb = self._render_memory_menu()
            await self._send_or_edit_html(http_sess, bot_token, chat_id, txt, reply_markup=kb)
            return True
        if cmd == "/status":
            txt, kb = self._render_status_menu()
            await self._send_or_edit_html(http_sess, bot_token, chat_id, txt, reply_markup=kb)
            return True
        if cmd == "/home":
            txt, kb = self._render_cluster_menu()
            await self._send_or_edit_html(http_sess, bot_token, chat_id, txt, reply_markup=kb)
            return True
        if cmd == "/quiet":
            txt, kb = self._render_quiet_menu()
            await self._send_or_edit_html(http_sess, bot_token, chat_id, txt, reply_markup=kb)
            return True
        if cmd == "/digest":
            await self._send_tg_text(http_sess, bot_token, chat_id, "📰 Собираю дайджест...")
            await self._run_digest_command(http_sess, bot_token, chat_id, speaker_id)
            return True
        if cmd == "/homelab":
            await self._send_tg_text(http_sess, bot_token, chat_id, "🛠️ Проверяю Homelab...")
            await self._run_homelab_command(http_sess, bot_token, chat_id, speaker_id)
            return True
        if cmd == "/backup":
            await self._send_tg_text(http_sess, bot_token, chat_id, "💾 Создаю горячий бэкап БД...")
            await self._run_backup_command(http_sess, bot_token, chat_id)
            return True
        return False


    @staticmethod
    async def _run_ffmpeg(args: List[str], input_bytes: bytes) -> Optional[bytes]:
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(input=input_bytes), timeout=25)
            if proc.returncode != 0:
                logger.warning(f"[TG-GW] ffmpeg exited {proc.returncode}: {stderr.decode(errors='ignore')[:300]}")
                return None
            return stdout
        except FileNotFoundError:
            logger.error("[TG-GW] ffmpeg binary not found in container!")
            return None
        except Exception as e:
            logger.warning(f"[TG-GW] ffmpeg error: {e}")
            return None

    async def _register_bot_commands(self, bot_token: str) -> None:
        """Регистрирует нативную кнопку Меню и список команд в Telegram."""
        commands = [
            {"command": "menu", "description": "📋 Главное меню Порфирия"},
            {"command": "home", "description": "🏠 Дома и кластер (Москва / Дача)"},
            {"command": "digest", "description": "📰 Дайджест (TG + Почта + MAX)"},
            {"command": "quiet", "description": "🌙 Тихий режим (Вкл / Выкл / Авто)"},
            {"command": "homelab", "description": "🛠️ Диагностика (Homelab)"},
            {"command": "backup", "description": "💾 Бэкап базы данных (.db.gz)"},
            {"command": "jobs", "description": "⏰ Планировщик и радары"},
            {"command": "memory", "description": "🧠 Память и списки"},
            {"command": "status", "description": "📊 Статус системы и колонок"},
        ]
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"https://api.telegram.org/bot{bot_token}/setMyCommands",
                    json={"commands": commands},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    body = await resp.json(content_type=None)
                    if resp.status != 200 or not body.get("ok"):
                        logger.warning(f"[TG-GW] setMyCommands failed: {body}")
                async with session.post(
                    f"https://api.telegram.org/bot{bot_token}/setChatMenuButton",
                    json={"menu_button": {"type": "commands"}},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp2:
                    body2 = await resp2.json(content_type=None)
                    if resp2.status != 200 or not body2.get("ok"):
                        logger.warning(f"[TG-GW] setChatMenuButton failed: {body2}")
                logger.info(f"[TG-GW] Registered bot commands menu ({len(commands)} commands)")
        except Exception as e:
            logger.warning(f"[TG-GW] Failed to register bot menu: {e}")

    async def _send_or_edit_html(
        self,
        session: aiohttp.ClientSession,
        bot_token: str,
        chat_id: str,
        text: str,
        *,
        reply_markup: Optional[Dict[str, Any]] = None,
        edit_message_id: Optional[int] = None,
    ) -> None:
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4090],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if edit_message_id:
            payload["message_id"] = int(edit_message_id)
            method = "editMessageText"
        else:
            method = "sendMessage"
        async with session.post(
            f"https://api.telegram.org/bot{bot_token}/{method}",
            json=payload,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status != 200:
                body = await resp.text()
                if "message is not modified" not in body.lower():
                    logger.warning(f"[TG-GW] {method} failed ({resp.status}): {body[:300]}")

    async def _answer_callback(self, session: aiohttp.ClientSession, bot_token: str, cb_id: str, text: str = "") -> None:
        try:
            payload: Dict[str, Any] = {"callback_query_id": cb_id}
            if text:
                payload["text"] = text[:180]
            await session.post(
                f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery",
                json=payload,
                timeout=aiohttp.ClientTimeout(total=8),
            )
        except Exception:
            pass

    async def _delete_message(
        self,
        session: aiohttp.ClientSession,
        bot_token: str,
        chat_id: str,
        message_id: int,
    ) -> None:
        try:
            await session.post(
                f"https://api.telegram.org/bot{bot_token}/deleteMessage",
                json={"chat_id": chat_id, "message_id": int(message_id)},
                timeout=aiohttp.ClientTimeout(total=8),
            )
        except Exception:
            pass

    @staticmethod
    def _render_main_menu() -> Tuple[str, Dict[str, Any]]:
        txt = (
            "🤖 <b>Порфирий — меню управления</b>\n\n"
            "Выберите раздел ниже или просто напишите/надиктуйте запрос в этот чат."
        )
        kb = {
            "inline_keyboard": [
                [
                    {"text": "🏠 Дома и кластер", "callback_data": "menu:cluster"},
                    {"text": "📊 Статус", "callback_data": "menu:status"},
                ],
                [
                    {"text": "⏰ Планировщик", "callback_data": "menu:jobs"},
                    {"text": "🧠 Память и списки", "callback_data": "menu:memory"},
                ],
                [
                    {"text": "📰 Дайджест", "callback_data": "menu:digest"},
                    {"text": "🌙 Тихий режим", "callback_data": "menu:quiet"},
                ],
                [
                    {"text": "🛠️ Диагностика", "callback_data": "menu:homelab"},
                    {"text": "💾 Бэкап БД", "callback_data": "menu:backup"},
                ],
                [{"text": "✖️ Скрыть", "callback_data": "menu:close"}],
            ]
        }
        return txt, kb

    @staticmethod
    def _render_jobs_menu() -> Tuple[str, Dict[str, Any]]:
        all_jobs = _resolve_db().list_scheduled_jobs()
        active_first = [j for j in all_jobs if j.get("status") not in ("completed", "missed", "cancelled")]
        recent_done = [j for j in all_jobs if j.get("status") in ("completed", "missed", "cancelled")][:3]
        shown = (active_first + recent_done)[:10]

        if not shown:
            txt = (
                "⏰ <b>Планировщик и радары</b>\n\n"
                "Пока нет ни одной задачи. Можно просто написать:\n"
                "• <i>«Через 10 минут напомни выключить духовку»</i>\n"
                "• <i>«Раз в 4 часа следи за ценой ... на Ozon»</i>\n"
                "• <i>«Каждый будний день в 8:30 шли сводку»</i>"
            )
            return txt, {
                "inline_keyboard": [[
                    {"text": "🔄 Обновить", "callback_data": "menu:jobs"},
                    {"text": "⬅️ Меню", "callback_data": "menu:home"},
                    {"text": "✖️ Скрыть", "callback_data": "menu:close"},
                ]]
            }

        st_icons = {
            "active": "🟢",
            "paused": "⏸",
            "paused_error": "⚠️",
            "error": "❌",
            "completed": "✅",
            "missed": "⏭",
        }
        lines = ["⏰ <b>Планировщик и радары</b>\n<i>Нажмите на задачу, чтобы открыть карточку и действия:</i>\n"]
        rows: List[List[Dict[str, str]]] = []
        local_tz = datetime.datetime.now().astimezone().tzinfo

        for idx, j in enumerate(shown, start=1):
            st = j.get("status") or "active"
            icon = st_icons.get(st, "•")
            raw_title = str(j.get("title") or j["id"]).strip()
            title_html = _html.escape(raw_title)
            when = str(j.get("cron_or_run_at") or "")
            nxt_txt = ""
            if j.get("next_run_at"):
                try:
                    dt = datetime.datetime.fromisoformat(j["next_run_at"]).astimezone(local_tz)
                    nxt_txt = dt.strftime("%d.%m %H:%M")
                except Exception:
                    nxt_txt = str(j["next_run_at"])[:16]
            sched_str = nxt_txt or _html.escape(when[:24])
            lines.append(f"<b>{idx}.</b> {icon} {title_html} — <i>{sched_str}</i>")

            jid = j["id"]
            short_title = raw_title[:38] + ("…" if len(raw_title) > 38 else "")
            rows.append([{"text": f"{icon} {short_title}", "callback_data": f"sched:view:{jid}"}])

        rows.append([
            {"text": "🔄 Обновить", "callback_data": "menu:jobs"},
            {"text": "⬅️ Меню", "callback_data": "menu:home"},
            {"text": "✖️ Скрыть", "callback_data": "menu:close"},
        ])
        return "\n".join(lines), {"inline_keyboard": rows}

    @staticmethod
    def _render_job_detail(jid: str) -> Tuple[str, Dict[str, Any]]:
        job = _resolve_db().get_scheduled_job(jid)
        if not job:
            return (
                "⏰ <b>Задача не найдена</b>\n\nВозможно, она уже удалена.",
                {
                    "inline_keyboard": [[
                        {"text": "⬅️ К списку", "callback_data": "menu:jobs"},
                        {"text": "✖️ Скрыть", "callback_data": "menu:close"},
                    ]]
                },
            )

        st_map = {
            "active": "🟢 Активна",
            "paused": "⏸ На паузе",
            "paused_error": "⚠️ Ошибка (пауза)",
            "error": "❌ Ошибка",
            "completed": "✅ Выполнена",
            "missed": "⏭ Пропущена",
            "cancelled": "🚫 Отменена",
        }
        st = job.get("status") or "active"
        st_label = st_map.get(st, st)
        title = _html.escape(str(job.get("title") or jid))
        local_tz = datetime.datetime.now().astimezone().tzinfo

        def _fmt_iso(val: Optional[str]) -> str:
            if not val:
                return ""
            try:
                return datetime.datetime.fromisoformat(val).astimezone(local_tz).strftime("%d.%m.%Y %H:%M:%S")
            except Exception:
                return str(val)[:19]

        lines = [
            f"📌 <b>{title}</b>",
            f"Статус: <b>{st_label}</b>",
            f"Тип: <code>{_html.escape(str(job.get('job_type') or ''))}</code>",
        ]
        cron_val = str(job.get("cron_or_run_at") or "").strip()
        if cron_val:
            lines.append(f"Расписание: <code>{_html.escape(cron_val)}</code>")
        nxt = _fmt_iso(job.get("next_run_at"))
        if nxt:
            lines.append(f"Следующий запуск: <b>{nxt}</b>")
        last_r = _fmt_iso(job.get("last_run_at"))
        if last_r:
            last_st = job.get("last_status") or ""
            lines.append(f"Последний запуск: {last_r}" + (f" ({_html.escape(last_st)})" if last_st else ""))

        owner = str(job.get("owner_user_id") or "").strip()
        notify_ch = str(job.get("notify_channel") or "").strip()
        quiet_h = str(job.get("quiet_hours") or "").strip()
        if owner or notify_ch:
            meta_bits = []
            if owner:
                meta_bits.append(f"Владелец: <code>{_html.escape(owner)}</code>")
            if notify_ch:
                meta_bits.append(f"Канал: <code>{_html.escape(notify_ch)}</code>")
            lines.append(" • ".join(meta_bits))
        if quiet_h:
            lines.append(f"Тихие часы: <code>{_html.escape(quiet_h)}</code>")

        act = job.get("action") or {}
        if act.get("type") == "ai_prompt":
            p_txt = _html.escape(str(act.get("prompt") or "")[:400])
            if p_txt:
                lines.append(f"\n📝 <b>Инструкция:</b>\n<i>{p_txt}</i>")
            tools_l = act.get("allowed_tools") or []
            if tools_l:
                lines.append(f"Инструменты: <code>{_html.escape(', '.join(str(t) for t in tools_l))}</code>")
        elif act.get("type") == "direct_tool":
            t_name = str(act.get("tool") or "")
            t_args = act.get("args") or {}
            lines.append(f"\n🔧 <b>Действие:</b> <code>{_html.escape(t_name)}</code>")
            if t_name == "send_to_telegram":
                tgt = _html.escape(str(t_args.get("target") or ""))
                msg_txt = _html.escape(str(t_args.get("text") or "")[:300])
                lines.append(f"Кому: <code>{tgt}</code>\nТекст: <i>«{msg_txt}»</i>")
            elif t_name == "call_ha_service":
                dom = _html.escape(str(t_args.get("domain") or ""))
                srv = _html.escape(str(t_args.get("service") or ""))
                ent = _html.escape(str(t_args.get("entity_id") or ""))
                lines.append(f"Сервис: <code>{dom}.{srv}</code> ({ent})")
            elif t_name == "alarm_chime":
                lbl = _html.escape(str(t_args.get("label") or ""))
                if lbl:
                    lines.append(f"Метка: <i>{lbl}</i>")

        if job.get("last_error"):
            lines.append(f"\n⚠️ <b>Последняя ошибка:</b>\n<code>{_html.escape(str(job['last_error'])[:250])}</code>")

        rows: List[List[Dict[str, str]]] = []
        if st in ("active", "paused", "paused_error", "error"):
            toggle_lbl = "⏸ На паузу" if job.get("enabled") else "▶ Включить"
            rows.append([
                {"text": "▶ Запустить сейчас", "callback_data": f"sched:run:{jid}"},
                {"text": toggle_lbl, "callback_data": f"sched:toggle:{jid}"},
            ])
            rows.append([{"text": "🗑️ Удалить задачу", "callback_data": f"sched:del:{jid}"}])
        else:
            rows.append([
                {"text": "▶ Повторить сейчас", "callback_data": f"sched:run:{jid}"},
                {"text": "🗑️ Удалить задачу", "callback_data": f"sched:del:{jid}"},
            ])
        rows.append([
            {"text": "⬅️ К списку", "callback_data": "menu:jobs"},
            {"text": "✖️ Скрыть", "callback_data": "menu:close"},
        ])
        return "\n".join(lines), {"inline_keyboard": rows}

    @staticmethod
    def _render_memory_menu() -> Tuple[str, Dict[str, Any]]:
        items = _resolve_db().search_memory(status="active", limit=15, touch_access=False)
        stats = _resolve_db().get_memory_stats()
        kind_icons = {"list_item": "🛒", "fact": "📌", "preference": "⭐", "note": "📝"}
        lines = [f"🧠 <b>Память и списки</b> (активных: {stats.get('active', 0)})\n"]
        if not items:
            lines.append("Активных записей пока нет.")
        else:
            for idx, it in enumerate(items, start=1):
                ic = kind_icons.get(it.get("kind"), "•")
                lbl = f"[{_html.escape(it['list_name'])}] " if it.get("list_name") else ""
                title = _html.escape(str(it.get("title") or "")[:40])
                content = _html.escape(str(it.get("content") or "")[:90])
                body = f"<b>{title}</b>: {content}" if title and title != content else content
                lines.append(f"{idx}. {ic} {lbl}{body}")
        kb = {
            "inline_keyboard": [[
                {"text": "🔄 Обновить", "callback_data": "menu:memory"},
                {"text": "⬅️ Меню", "callback_data": "menu:home"},
                {"text": "✖️ Скрыть", "callback_data": "menu:close"},
            ]]
        }
        return "\n".join(lines), kb

    def _render_status_menu(self) -> Tuple[str, Dict[str, Any]]:
        ver = get_addon_version()
        devs = self.device_manager.get_all_devices() if self.device_manager else []
        online_devs = [d for d in devs if d.get("online")]
        jobs = _resolve_db().list_scheduled_jobs()
        active_jobs = sum(1 for j in jobs if j.get("enabled") and j.get("status") == "active")
        err_jobs = sum(1 for j in jobs if j.get("status") in ("paused_error", "error"))
        provs = [p["title"] for p in _resolve_db().list_providers(mask_secrets=True, enabled_only=True)]

        lines = [
            f"📊 <b>Статус Порфирия v{_html.escape(ver)}</b>\n",
            f"🔊 Колонок онлайн: <b>{len(online_devs)} / {len(devs)}</b>",
        ]
        try:
            from cluster_manager import cluster_manager_singleton
            snap = cluster_manager_singleton.get_status_snapshot()
            peer_s = "🟢 на связи" if snap["peer_online"] else ("🔴 офлайн" if snap["peer_configured"] else "автономный")
            lines.insert(1, f"🏠 Дом: <b>{_html.escape(snap['site_title'])}</b> ({snap['active_role']}) • { _html.escape(snap['peer_site_title']) }: {peer_s}")
        except Exception:
            pass
        for d in devs[:8]:
            mark = "🟢" if d.get("online") else "⚪"
            lines.append(f"   {mark} {_html.escape(str(d.get('name') or d.get('mac')))}")
        lines.append(f"\n⏰ Задач в планировщике: <b>{active_jobs}</b> активных (ошибок: {err_jobs})")
        lines.append(f"🧩 Активные плагины ({len(provs)}): {_html.escape(', '.join(provs) or 'нет')}")
        kb = {
            "inline_keyboard": [[
                {"text": "🔄 Обновить", "callback_data": "menu:status"},
                {"text": "⬅️ Меню", "callback_data": "menu:home"},
                {"text": "✖️ Скрыть", "callback_data": "menu:close"},
            ]]
        }
        return "\n".join(lines), kb

    @staticmethod
    def _render_cluster_menu() -> Tuple[str, Dict[str, Any]]:
        from cluster_manager import cluster_manager_singleton
        snap = cluster_manager_singleton.get_status_snapshot()
        peer_s = "🟢 на связи" if snap["peer_online"] else ("🔴 не на связи" if snap["peer_configured"] else "не настроен")
        homes = snap.get("user_homes") or {}
        lines = [
            "🏠 <b>Дома и кластер</b>\n",
            f"• Текущий сервер: <b>{_html.escape(snap['site_title'])}</b> (<code>{snap['active_role']}</code>)",
            f"• Второй дом ({_html.escape(snap['peer_site_title'])}): {peer_s}",
        ]
        if snap.get("last_sync_at"):
            lines.append(f"• Последний синк: <code>{_html.escape(str(snap['last_sync_at'])[:19])}</code>")
        lines.append("\n<b>Где сейчас жильцы (для Telegram):</b>")
        for u in _resolve_db().list_users(active_only=True):
            uh = (homes.get(u["id"]) or {}).get("site_id") or snap["site_id"]
            h_title = snap["site_title"] if uh == snap["site_id"] else snap["peer_site_title"]
            lines.append(f"• {_html.escape(u['name'])}: <b>{_html.escape(h_title)}</b>")
        kb = {
            "inline_keyboard": [
                [
                    {"text": f"🏠 Я в {snap['site_title']}", "callback_data": f"cluster:me:{snap['site_id']}"},
                    {"text": f"🏡 Я на {snap['peer_site_title']}", "callback_data": f"cluster:me:{snap['peer_site_id']}"},
                ],
                [
                    {"text": f"👨‍👩‍👧 Все в {snap['site_title']}", "callback_data": f"cluster:all:{snap['site_id']}"},
                    {"text": f"👨‍👩‍👧 Все на {snap['peer_site_title']}", "callback_data": f"cluster:all:{snap['peer_site_id']}"},
                ],
                [{"text": "🔄 Синхронизировать сейчас", "callback_data": "cluster:sync"}],
                [
                    {"text": "⬅️ Меню", "callback_data": "menu:home"},
                    {"text": "✖️ Скрыть", "callback_data": "menu:close"},
                ],
            ]
        }
        return "\n".join(lines), kb

    def _render_quiet_menu(self) -> Tuple[str, Dict[str, Any]]:
        from quiet_mode import quiet_mode_singleton
        opts = self.options_callback() or {}
        active = bool(quiet_mode_singleton.is_active(opts))
        force = str(opts.get("quiet_mode_force") or "auto").lower()
        mode_lbl = {"on": "🌙 Принудительно ВКЛ", "off": "☀️ Принудительно ВЫКЛ"}.get(force, "🤖 Авто по расписанию")
        lines = [
            "🌙 <b>Ночной тихий режим</b>\n",
            f"• Сейчас: <b>{'АКТИВЕН' if active else 'НЕАКТИВЕН'}</b>",
            f"• Режим: <b>{mode_lbl}</b>",
            f"• Окно: <code>{_html.escape(str(opts.get('quiet_mode_start', '23:00')))} – {_html.escape(str(opts.get('quiet_mode_end', '08:00')))}</code>",
        ]
        kb = {
            "inline_keyboard": [
                [
                    {"text": "🌙 Вкл", "callback_data": "quiet:set:on"},
                    {"text": "☀️ Выкл", "callback_data": "quiet:set:off"},
                    {"text": "🤖 Авто", "callback_data": "quiet:set:auto"},
                ],
                [
                    {"text": "⬅️ Меню", "callback_data": "menu:home"},
                    {"text": "✖️ Скрыть", "callback_data": "menu:close"},
                ],
            ]
        }
        return "\n".join(lines), kb

    async def _send_tg_document(
        self,
        session: aiohttp.ClientSession,
        bot_token: str,
        chat_id: str,
        file_path: str,
        caption: str = "",
    ) -> bool:
        import os as _os
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        if caption:
            form.add_field("caption", caption[:1000])
        with open(file_path, "rb") as f:
            form.add_field("document", f.read(), filename=_os.path.basename(file_path), content_type="application/gzip")
        async with session.post(
            f"https://api.telegram.org/bot{bot_token}/sendDocument",
            data=form,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            return resp.status == 200

    async def _run_backup_command(self, session: Optional[aiohttp.ClientSession], bot_token: str, chat_id: str) -> None:
        own_sess = session is None
        sess = session or aiohttp.ClientSession()
        try:
            gz_path = _resolve_db().create_backup(keep_last=7)
            ok = await self._send_tg_document(sess, bot_token, chat_id, gz_path, caption="💾 Горячий бэкап БД Порфирия")
            if not ok:
                await self._send_tg_text(sess, bot_token, chat_id, "Не удалось отправить файл бэкапа в Telegram.")
        except Exception as e:
            await self._send_tg_text(sess, bot_token, chat_id, f"Ошибка создания бэкапа: {e}")
        finally:
            if own_sess:
                await sess.close()

    async def _run_digest_command(self, session: Optional[aiohttp.ClientSession], bot_token: str, chat_id: str, speaker_id: Optional[str]) -> None:
        own_sess = session is None
        sess = session or aiohttp.ClientSession()
        try:
            from plugin_registry import plugin_registry_singleton
            res = await plugin_registry_singleton.execute_tool(
                "digest_run",
                {"hours_back": 24},
                {
                    "db": _resolve_db(),
                    "ha_api": self.ha_api,
                    "options": self.options_callback(),
                    "speaker_user_id": speaker_id or "denis",
                    "device_mac": f"tg_{chat_id}",
                },
            )
            if not (isinstance(res, dict) and (res.get("sent_to_telegram") or res.get("card_sent_in_same_chat"))):
                summary = (res.get("summary") or res.get("message") or res.get("error") or "Дайджест выполнен.") if isinstance(res, dict) else str(res)
                await self._send_tg_text(sess, bot_token, chat_id, summary)
        except Exception as e:
            await self._send_tg_text(sess, bot_token, chat_id, f"Ошибка дайджеста: {e}")
        finally:
            if own_sess:
                await sess.close()

    async def _run_homelab_command(self, session: Optional[aiohttp.ClientSession], bot_token: str, chat_id: str, speaker_id: Optional[str]) -> None:
        own_sess = session is None
        sess = session or aiohttp.ClientSession()
        try:
            from plugin_registry import plugin_registry_singleton
            res = await plugin_registry_singleton.execute_tool(
                "homelab_status",
                {},
                {
                    "db": _resolve_db(),
                    "ha_api": self.ha_api,
                    "device_manager": self.device_manager,
                    "options": self.options_callback(),
                    "speaker_user_id": speaker_id or "denis",
                    "device_mac": f"tg_{chat_id}",
                },
            )
            summary = (res.get("summary") or json.dumps(res, ensure_ascii=False, indent=2)[:3500]) if isinstance(res, dict) else str(res)
            await self._send_tg_text(sess, bot_token, chat_id, f"🛠️ Диагностика Homelab:\n\n{summary}")
        except Exception as e:
            await self._send_tg_text(sess, bot_token, chat_id, f"Ошибка диагностики: {e}")
        finally:
            if own_sess:
                await sess.close()

    async def _handle_menu_callback(self, bot_token: str, cb: Dict[str, Any]) -> None:
        cb_id = str(cb.get("id") or "")
        data = str(cb.get("data") or "")
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
        msg_id = msg.get("message_id")
        if not chat_id or not msg_id:
            return
        allowed, _ = self.get_allowed_chats(_resolve_db())
        if chat_id not in allowed:
            return

        toast_txt = ""
        view = "jobs"
        detail_jid = ""
        try:
            async with aiohttp.ClientSession() as session:
                if data == "menu:close":
                    await self._answer_callback(session, bot_token, cb_id, "")
                    await self._delete_message(session, bot_token, chat_id, msg_id)
                    return
                if data == "menu:home":
                    view = "home"
                elif data == "menu:jobs":
                    view = "jobs"
                elif data == "menu:memory":
                    view = "memory"
                elif data == "menu:status":
                    view = "status"
                elif data == "menu:cluster":
                    view = "cluster"
                elif data == "menu:quiet":
                    view = "quiet"
                elif data == "menu:digest":
                    await self._answer_callback(session, bot_token, cb_id, "📰 Собираю дайджест...")
                    cb_id = ""
                    from_tg = str((cb.get("from") or {}).get("id") or "").strip()
                    _, smap = self.get_allowed_chats(_resolve_db())
                    sp_id = (smap.get(from_tg) or {}).get("user_id")
                    asyncio.create_task(self._run_digest_command(None, bot_token, chat_id, sp_id))
                    return
                elif data == "menu:homelab":
                    await self._answer_callback(session, bot_token, cb_id, "🛠️ Проверяю Homelab...")
                    cb_id = ""
                    from_tg = str((cb.get("from") or {}).get("id") or "").strip()
                    _, smap = self.get_allowed_chats(_resolve_db())
                    sp_id = (smap.get(from_tg) or {}).get("user_id")
                    asyncio.create_task(self._run_homelab_command(None, bot_token, chat_id, sp_id))
                    return
                elif data == "menu:backup":
                    await self._answer_callback(session, bot_token, cb_id, "💾 Готовлю бэкап БД...")
                    cb_id = ""
                    asyncio.create_task(self._run_backup_command(None, bot_token, chat_id))
                    return
                elif data.startswith("cluster:me:") or data.startswith("cluster:all:"):
                    from cluster_manager import cluster_manager_singleton
                    parts = data.split(":", 2)
                    scope_mode, target_site = parts[1], parts[2]
                    if scope_mode == "all":
                        uids = [u["id"] for u in _resolve_db().list_users(active_only=True)]
                    else:
                        from_tg = str((cb.get("from") or {}).get("id") or "").strip()
                        _, smap = self.get_allowed_chats(_resolve_db())
                        sp_id = (smap.get(from_tg) or {}).get("user_id")
                        uids = [sp_id] if sp_id else [u["id"] for u in _resolve_db().list_users(active_only=True)]
                    cluster_manager_singleton.set_user_active_home(uids, target_site, source="tg_menu")
                    toast_txt = f"Дом переключён: {target_site}"
                    view = "cluster"
                elif data == "cluster:sync":
                    from cluster_manager import cluster_manager_singleton
                    await self._answer_callback(session, bot_token, cb_id, "🔄 Синхронизирую...")
                    cb_id = ""
                    res = await cluster_manager_singleton.sync_with_peer()
                    toast_txt = "Синхронизация OK" if res.get("status") == "ok" else f"Статус: {res.get('status')}"
                    view = "cluster"
                elif data.startswith("quiet:set:"):
                    mode_val = data.split(":", 2)[2]
                    if mode_val in ("on", "off", "auto"):
                        from config import save_options
                        save_options({"quiet_mode_force": mode_val})
                        toast_txt = f"Тихий режим: {mode_val}"
                    view = "quiet"
                elif data.startswith("sched:view:"):
                    detail_jid = data.split(":", 2)[2]
                    view = "job_detail"
                elif data.startswith("sched:run:"):
                    detail_jid = data.split(":", 2)[2]
                    try:
                        from scheduler import scheduler_singleton
                    except ImportError:
                        from .scheduler import scheduler_singleton
                    await self._answer_callback(session, bot_token, cb_id, "▶ Запускаю задачу...")
                    cb_id = ""
                    res = await scheduler_singleton.run_job_now(detail_jid)
                    toast_txt = "Выполнено" if res.get("status") == "ok" else f"Ошибка: {res.get('error')}"
                    view = "job_detail"
                elif data.startswith("sched:toggle:"):
                    detail_jid = data.split(":", 2)[2]
                    job = _resolve_db().get_scheduled_job(detail_jid)
                    if job:
                        new_en = not bool(job.get("enabled"))
                        nxt = job.get("next_run_at")
                        if new_en and not nxt and (job.get("trigger") or {}).get("type") in ("interval", "cron"):
                            try:
                                from scheduler import scheduler_singleton
                            except ImportError:
                                from .scheduler import scheduler_singleton
                            nxt = scheduler_singleton._compute_following_run(job["trigger"])
                        _resolve_db().upsert_scheduled_job(
                            job_id=detail_jid,
                            job_type=job["job_type"],
                            title=job["title"],
                            owner_user_id=job["owner_user_id"],
                            cron_or_run_at=job["cron_or_run_at"],
                            trigger=job["trigger"],
                            action=job["action"],
                            notify_channel=job["notify_channel"],
                            quiet_hours=job["quiet_hours"],
                            one_shot=job["one_shot"],
                            enabled=new_en,
                            status="active" if new_en else "paused",
                            next_run_at=nxt,
                        )
                        toast_txt = "Включена" if new_en else "На паузе"
                    view = "job_detail"
                elif data.startswith("sched:del:"):
                    jid = data.split(":", 2)[2]
                    _resolve_db().delete_scheduled_job(jid)
                    toast_txt = "🗑️ Задача удалена"
                    view = "jobs"

                if cb_id:
                    await self._answer_callback(session, bot_token, cb_id, toast_txt)

                if view == "home":
                    txt, kb = self._render_main_menu()
                elif view == "memory":
                    txt, kb = self._render_memory_menu()
                elif view == "status":
                    txt, kb = self._render_status_menu()
                elif view == "cluster":
                    txt, kb = self._render_cluster_menu()
                elif view == "quiet":
                    txt, kb = self._render_quiet_menu()
                elif view == "job_detail":
                    txt, kb = self._render_job_detail(detail_jid)
                else:
                    txt, kb = self._render_jobs_menu()
                await self._send_or_edit_html(session, bot_token, chat_id, txt, reply_markup=kb, edit_message_id=msg_id)
        except Exception as e:
            logger.warning(f"[TG-GW] Menu callback error ({data}): {e}")

    async def _download_tg_file(self, session: aiohttp.ClientSession, bot_token: str, file_id: str) -> Optional[bytes]:
        async with session.get(
            f"https://api.telegram.org/bot{bot_token}/getFile",
            params={"file_id": file_id},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            info = await resp.json(content_type=None)
            if resp.status != 200 or not isinstance(info, dict) or not info.get("ok"):
                logger.warning(f"[TG-GW] getFile error: {info}")
                return None
            file_path = (info.get("result") or {}).get("file_path")
            if not file_path:
                return None

        async with session.get(
            f"https://api.telegram.org/file/bot{bot_token}/{file_path}",
            timeout=aiohttp.ClientTimeout(total=30),
        ) as f_resp:
            if f_resp.status != 200:
                logger.warning(f"[TG-GW] File download HTTP {f_resp.status}")
                return None
            return await f_resp.read()

    async def _send_chat_action(self, session: aiohttp.ClientSession, bot_token: str, chat_id: str, action: str) -> None:
        try:
            await session.post(
                f"https://api.telegram.org/bot{bot_token}/sendChatAction",
                json={"chat_id": chat_id, "action": action},
                timeout=aiohttp.ClientTimeout(total=5),
            )
        except Exception:
            pass

    async def _send_tg_text(
        self,
        session: aiohttp.ClientSession,
        bot_token: str,
        chat_id: str,
        text: str,
        *,
        reply_to_message_id: Optional[int] = None,
        parse_mode: Optional[str] = None,
    ) -> Optional[int]:
        clean = (text or "").strip()
        if not clean:
            return None
        last_msg_id: Optional[int] = None
        # Разбиваем слишком длинные ответы на части <= 4000 символов
        chunks = [clean[i : i + 4000] for i in range(0, len(clean), 4000)]
        for idx, chunk in enumerate(chunks):
            payload: Dict[str, Any] = {"chat_id": chat_id, "text": chunk}
            if parse_mode:
                payload["parse_mode"] = parse_mode
            if idx == 0 and reply_to_message_id:
                payload["reply_to_message_id"] = int(reply_to_message_id)
            async with session.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json=payload,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 400 and ("reply_to_message_id" in payload or "parse_mode" in payload):
                    payload.pop("reply_to_message_id", None)
                    if "parse_mode" in payload:
                        payload.pop("parse_mode", None)
                        payload["text"] = re.sub(r"<[^>]+>", "", chunk)
                    async with session.post(
                        f"https://api.telegram.org/bot{bot_token}/sendMessage",
                        json=payload,
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as resp2:
                        if resp2.status == 200:
                            try:
                                data2 = await resp2.json(content_type=None)
                                last_msg_id = (data2.get("result") or {}).get("message_id")
                            except Exception:
                                pass
                        else:
                            body2 = await resp2.text()
                            logger.warning(f"[TG-GW] sendMessage retry failed ({resp2.status}): {body2[:300]}")
                elif resp.status != 200:
                    body = await resp.text()
                    logger.warning(f"[TG-GW] sendMessage failed ({resp.status}): {body[:300]}")
                else:
                    try:
                        data = await resp.json(content_type=None)
                        last_msg_id = (data.get("result") or {}).get("message_id")
                    except Exception:
                        pass
        return last_msg_id

    async def _delete_tg_msg(self, session: aiohttp.ClientSession, bot_token: str, chat_id: str, msg_id: Optional[int]) -> None:
        if not msg_id:
            return
        try:
            await session.post(
                f"https://api.telegram.org/bot{bot_token}/deleteMessage",
                json={"chat_id": chat_id, "message_id": int(msg_id)},
                timeout=aiohttp.ClientTimeout(total=8),
            )
        except Exception:
            pass

    async def _send_tg_voice(
        self,
        session: aiohttp.ClientSession,
        bot_token: str,
        chat_id: str,
        ogg_bytes: bytes,
        caption: str = "",
        *,
        reply_to_message_id: Optional[int] = None,
    ) -> Optional[int]:
        def _make_form(with_reply: bool) -> aiohttp.FormData:
            form = aiohttp.FormData()
            form.add_field("chat_id", chat_id)
            form.add_field("voice", ogg_bytes, filename="reply.ogg", content_type="audio/ogg")
            if with_reply and reply_to_message_id:
                form.add_field("reply_to_message_id", str(int(reply_to_message_id)))
            if caption and len(caption) <= 950:
                form.add_field("caption", caption)
            return form

        sent_voice_id: Optional[int] = None
        async with session.post(
            f"https://api.telegram.org/bot{bot_token}/sendVoice",
            data=_make_form(True),
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            if resp.status == 400 and reply_to_message_id:
                async with session.post(
                    f"https://api.telegram.org/bot{bot_token}/sendVoice",
                    data=_make_form(False),
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp2:
                    if resp2.status != 200:
                        body2 = await resp2.text()
                        logger.warning(f"[TG-GW] sendVoice retry failed ({resp2.status}): {body2[:300]}")
                        return None
                    try:
                        d2 = await resp2.json(content_type=None)
                        sent_voice_id = (d2.get("result") or {}).get("message_id")
                    except Exception:
                        pass
            elif resp.status != 200:
                body = await resp.text()
                logger.warning(f"[TG-GW] sendVoice failed ({resp.status}): {body[:300]}")
                return None
            else:
                try:
                    d1 = await resp.json(content_type=None)
                    sent_voice_id = (d1.get("result") or {}).get("message_id")
                except Exception:
                    pass
        if caption and len(caption) > 950:
            last_txt_id = await self._send_tg_text(session, bot_token, chat_id, caption)
            return last_txt_id or sent_voice_id
        return sent_voice_id
