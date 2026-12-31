"""Telegram Bot Gateway Channel Adapter (`TelegramBotGateway`).

Routes:
1. Slash `/commands` and inline menu callbacks directly in pure Python (0 model calls).
2. Special attachments/URLs through `TelegramContentHookRegistry` (e.g., forwarded voice STT, future social video downloaders).
3. All conversational turns (text, voice, photos, video notes, videos, reply threads) through the unified 2-model `PorfiriyKernel.run_turn` (Gemini Live WebSocket + `CapabilityRegistry` + `BigModelPool`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiohttp

from audio_utils import pcm16_to_wav
from channels.telegram.content_hooks import (
    TelegramContentHookRegistry,
    TelegramHookContext,
    extract_forward_author,
    is_forwarded_message,
    telegram_content_hooks_singleton,
    transcribe_forwarded_voice,
)
from channels.telegram.menus_and_commands import TelegramMenusAndTransportMixin, _resolve_db
from config import get_active_api_key
from db import db_singleton as _default_db_singleton
from kernel import PorfiriyKernel, TurnRequest
from prompt_builder import build_system_prompt
from text_formatter import format_reply_text
from tg_actions import action_manager
from tg_approvals import approval_manager

logger = logging.getLogger("tg_gateway")


class TelegramBotGateway(TelegramMenusAndTransportMixin):
    """Two-way Telegram Bot long-polling channel adapter backed by `PorfiriyKernel`."""

    def __init__(
        self,
        ha_api: Any,
        tool_executor: Any,
        options_callback: Callable[[], Dict[str, Any]],
        device_manager: Any = None,
        content_hooks: Optional[TelegramContentHookRegistry] = None,
        kernel: Optional[PorfiriyKernel] = None,
    ):
        self.ha_api = ha_api
        self.tool_executor = tool_executor
        self.options_callback = options_callback
        self.device_manager = device_manager
        self.content_hooks = content_hooks or telegram_content_hooks_singleton
        self.kernel = kernel or PorfiriyKernel(
            ha_api=ha_api,
            tool_executor=tool_executor,
            options_callback=options_callback,
        )
        self._offset: int = 0
        self._dialogue_history: Dict[str, Dict[str, Any]] = {}
        self._chat_locks: Dict[str, asyncio.Lock] = {}
        self._running: bool = False
        self._actively_polling: bool = False
        self._consecutive_409: int = 0

    @property
    def is_actively_polling(self) -> bool:
        return bool(self._running and self._actively_polling)

    def _get_chat_lock(self, chat_id: str) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_id] = lock
        return lock

    @staticmethod
    def is_forwarded_message(msg: Dict[str, Any]) -> bool:
        return is_forwarded_message(msg)

    @staticmethod
    def _extract_forward_author(msg: Dict[str, Any]) -> str:
        return extract_forward_author(msg)

    async def _transcribe_forwarded_voice(
        self,
        http_sess: aiohttp.ClientSession,
        bot_token: str,
        chat_id: str,
        wav_bytes: bytes,
        msg: Dict[str, Any],
        options: Dict[str, Any],
        api_key: str,
    ) -> None:
        await transcribe_forwarded_voice(self, http_sess, bot_token, chat_id, wav_bytes, msg, options, api_key)

    @staticmethod
    def get_allowed_chats(db: Any = None) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
        db_obj = db if db is not None else _resolve_db()
        allowed: Dict[str, Dict[str, Any]] = {}
        sender_map: Dict[str, Dict[str, Any]] = {}

        for u in db_obj.list_users(active_only=True):
            tg_id = str(u.get("telegram_chat_id") or "").strip()
            if tg_id:
                allowed[tg_id] = {
                    "user_id": u["id"],
                    "user_name": u["name"],
                    "gender": u.get("gender", "unknown"),
                    "is_family": False,
                }
                sender_map[tg_id] = {
                    "user_id": u["id"],
                    "user_name": u["name"],
                    "gender": u.get("gender", "unknown"),
                }

        fam_chat = str(db_obj.get_family_channels().get("telegram_chat") or "").strip()
        if fam_chat:
            allowed[fam_chat] = {
                "user_id": None,
                "user_name": "Общий чат дома",
                "gender": "unknown",
                "is_family": True,
            }
        return allowed, sender_map

    def _get_history_for_chat(self, chat_id: str, ttl_s: float = 600.0) -> List[Tuple[str, str]]:
        msgs = _resolve_db().get_recent_dialogue(channel="tg", scope_id=str(chat_id), limit=6, ttl_seconds=int(ttl_s))
        pairs: List[Tuple[str, str]] = []
        pending_u = ""
        for m in msgs:
            if m.get("role") == "user":
                pending_u = m.get("text") or ""
            else:
                pairs.append((pending_u, m.get("text") or ""))
                pending_u = ""
        return pairs[-4:]

    def _save_turn(self, chat_id: str, user_text: str, reply_text: str) -> None:
        if not chat_id:
            return
        db = _resolve_db()
        if user_text:
            db.save_dialogue_message(channel="tg", scope_id=str(chat_id), role="user", text=user_text)
        if reply_text:
            db.save_dialogue_message(
                channel="tg", scope_id=str(chat_id), role="model", sender_name="Порфирий", text=reply_text
            )

    async def start(self) -> None:
        self._running = True
        logger.info("[TG-GW] Telegram Bot Gateway task started.")
        logged_active = False
        backoff_s = 2.0
        consecutive_net_errors = 0

        while self._running:
            try:
                db = _resolve_db()
                prov = db.get_provider("builtin.telegram_bot", mask_secrets=False)
                cfg = (prov or {}).get("config") or {}
                bot_token = (cfg.get("bot_token") or "").strip()
                polling_enabled = bool(cfg.get("polling_enabled", True))

                if not prov or not prov.get("enabled") or not bot_token or not polling_enabled:
                    self._actively_polling = False
                    logged_active = False
                    backoff_s = 2.0
                    self._consecutive_409 = 0
                    await asyncio.sleep(5)
                    continue

                try:
                    from cluster_manager import cluster_manager_singleton
                    if not cluster_manager_singleton.should_poll_telegram():
                        self._actively_polling = False
                        logged_active = False
                        self._consecutive_409 = 0
                        await asyncio.sleep(2.5)
                        continue
                except Exception:
                    pass

                self._actively_polling = True
                if not logged_active:
                    logger.info("[TG-GW] Telegram long-polling started.")
                    asyncio.create_task(self._register_bot_commands(bot_token))
                    logged_active = True

                url = f"https://api.telegram.org/bot{bot_token}/getUpdates"
                params = {
                    "timeout": 25,
                    "offset": self._offset,
                    "allowed_updates": json.dumps(["message", "callback_query"]),
                }
                connector = aiohttp.TCPConnector(family=socket.AF_INET)
                async with aiohttp.ClientSession(connector=connector) as session:
                    async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=35)) as resp:
                        if resp.status == 409:
                            self._consecutive_409 += 1
                            if self._consecutive_409 == 1:
                                logger.warning(
                                    "[TG-GW] HTTP 409 Conflict (#1): этот же bot_token временно использовался другим polling-клиентом — пауза 15с."
                                )
                            elif self._consecutive_409 == 2:
                                logger.error(
                                    "[TG-GW] HTTP 409 Conflict: этот же bot_token уже используется другим polling-клиентом."
                                )
                            await asyncio.sleep(15)
                            continue
                        body: Any = None
                        raw_text = ""
                        try:
                            body = await resp.json(content_type=None)
                        except Exception:
                            try:
                                raw_text = (await resp.text())[:200].replace("\n", " ").strip()
                            except Exception:
                                raw_text = ""
                        if resp.status != 200 or not isinstance(body, dict) or not body.get("ok"):
                            err_detail = body if body is not None else (raw_text or "<empty body>")
                            if resp.status in (500, 502, 503, 504):
                                consecutive_net_errors += 1
                                if consecutive_net_errors <= 2:
                                    logger.debug(
                                        f"[TG-GW] getUpdates transient HTTP {resp.status} "
                                        f"(#{consecutive_net_errors}): {err_detail}"
                                    )
                                else:
                                    logger.warning(
                                        f"[TG-GW] getUpdates transient HTTP {resp.status} "
                                        f"(#{consecutive_net_errors}): {err_detail}"
                                    )
                            else:
                                logger.warning(f"[TG-GW] getUpdates failed ({resp.status}): {err_detail}")
                            if resp.status == 429 and isinstance(body, dict):
                                retry_after = (body.get("parameters") or {}).get("retry_after")
                                wait_s = min(60.0, float(retry_after or backoff_s))
                            else:
                                wait_s = backoff_s
                            backoff_s = min(60.0, backoff_s * 2.0)
                            await asyncio.sleep(wait_s)
                            continue

                        if consecutive_net_errors > 0:
                            logger.info(f"[TG-GW] Connection restored after {consecutive_net_errors} error(s).")
                            consecutive_net_errors = 0
                        if self._consecutive_409 > 0:
                            logger.info(
                                f"[TG-GW] Polling conflict resolved after {self._consecutive_409} HTTP 409 response(s)."
                            )
                            self._consecutive_409 = 0
                        backoff_s = 2.0
                        for upd in body.get("result") or []:
                            uid = int(upd.get("update_id") or 0)
                            if uid >= self._offset:
                                self._offset = uid + 1
                            msg = upd.get("message")
                            if isinstance(msg, dict):
                                asyncio.create_task(self._dispatch_message(bot_token, cfg, msg))
                            cb = upd.get("callback_query")
                            if isinstance(cb, dict):
                                cb_data = str(cb.get("data") or "")
                                if cb_data.startswith(("menu:", "sched:", "cluster:", "quiet:")):
                                    asyncio.create_task(self._handle_menu_callback(bot_token, cb))
                                elif cb_data.startswith("act:"):
                                    asyncio.create_task(action_manager.handle_callback(bot_token, cb, ha_api=self.ha_api))
                                else:
                                    asyncio.create_task(approval_manager.handle_callback(bot_token, cb))

            except asyncio.CancelledError:
                break
            except (asyncio.TimeoutError, TimeoutError):
                logger.debug("[TG-GW] Long-polling timeout, reconnecting...")
                await asyncio.sleep(1.0)
            except Exception as exc:
                if consecutive_net_errors == 0:
                    logger.warning(f"[TG-GW] Polling error ({type(exc).__name__}): {exc}")
                else:
                    logger.debug(f"[TG-GW] Polling error #{consecutive_net_errors + 1} ({type(exc).__name__}): {exc}")
                consecutive_net_errors += 1
                await asyncio.sleep(backoff_s)
                backoff_s = min(60.0, backoff_s * 2.0)

    async def handle_forwarded_peer_message(self, msg: Dict[str, Any]) -> None:
        prov = _resolve_db().get_provider("builtin.telegram_bot", mask_secrets=False)
        cfg = (prov or {}).get("config") or {}
        bot_token = (cfg.get("bot_token") or "").strip()
        if not bot_token or not isinstance(msg, dict):
            return
        await self._dispatch_message(bot_token, cfg, msg, from_peer=True)

    async def _dispatch_message(
        self, bot_token: str, cfg: Dict[str, Any], msg: Dict[str, Any], *, from_peer: bool = False
    ) -> None:
        msg_date = int(msg.get("date") or 0)
        if msg_date and (time.time() - msg_date > 300):
            return

        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "").strip()
        if not chat_id:
            return

        db = _resolve_db()
        migrate_to = msg.get("migrate_to_chat_id")
        if migrate_to:
            new_chat_id = str(migrate_to).strip()
            fam_chat = str(db.get_family_channels().get("telegram_chat") or "").strip()
            if new_chat_id and fam_chat == chat_id:
                try:
                    db.set_family_channel("telegram_chat", new_chat_id)
                    logger.info(f"[TG-GW] Auto-migrated family group chat_id: {chat_id} -> {new_chat_id}")
                except Exception as e_mig:
                    logger.warning(f"[TG-GW] Failed to auto-migrate family chat_id: {e_mig}")
            return

        from_obj = msg.get("from") or {}
        if from_obj.get("is_bot"):
            return

        allowed, sender_map = self.get_allowed_chats(db)
        chat_meta = allowed.get(chat_id)
        if not chat_meta:
            logger.info(f"[TG-GW] Ignored message from unauthorized chat_id={chat_id}")
            return

        sender_tg_id = str(from_obj.get("id") or "").strip()
        sender_info = sender_map.get(sender_tg_id)
        if sender_info:
            speaker_id = sender_info["user_id"]
            speaker_name = sender_info["user_name"]
        else:
            speaker_id = chat_meta.get("user_id")
            speaker_name = from_obj.get("first_name") or chat_meta.get("user_name") or chat_id

        if not from_peer:
            raw_txt = (msg.get("text") or "").strip()
            is_global_cmd = raw_txt.startswith(
                (
                    "/start",
                    "/menu",
                    "/home",
                    "/digest",
                    "/quiet",
                    "/homelab",
                    "/backup",
                    "/jobs",
                    "/schedule",
                    "/memory",
                    "/status",
                )
            )
            if not is_global_cmd:
                try:
                    from cluster_manager import cluster_manager_singleton
                    u_home = cluster_manager_singleton.get_user_active_home(speaker_id)
                    if u_home == cluster_manager_singleton.peer_site_id and cluster_manager_singleton.is_peer_online():
                        if await cluster_manager_singleton.forward_tg_message_to_peer(msg):
                            logger.info(f"[TG-GW] Forwarded message from {speaker_name} to peer '{u_home}'")
                            return
                except Exception:
                    pass

        async with self._get_chat_lock(chat_id):
            await self._process_message(bot_token, cfg, msg, chat_id, chat_meta, speaker_id, speaker_name)

    async def _process_message(
        self,
        bot_token: str,
        cfg: Dict[str, Any],
        msg: Dict[str, Any],
        chat_id: str,
        chat_meta: Dict[str, Any],
        speaker_id: Optional[str],
        speaker_name: str,
    ) -> None:
        text_in = (msg.get("text") or msg.get("caption") or "").strip()
        voice_obj = msg.get("voice") or msg.get("audio")
        is_voice = isinstance(voice_obj, dict) and bool(voice_obj.get("file_id"))

        photo_list = msg.get("photo")
        doc_obj = msg.get("document")
        is_img_doc = (
            isinstance(doc_obj, dict)
            and bool(doc_obj.get("file_id"))
            and str(doc_obj.get("mime_type") or "").lower().startswith("image/")
        )
        video_note_obj = msg.get("video_note")
        video_obj = msg.get("video")
        has_photo = (isinstance(photo_list, list) and len(photo_list) > 0) or is_img_doc
        has_video_note = isinstance(video_note_obj, dict) and bool(video_note_obj.get("file_id"))
        has_video = (
            isinstance(video_obj, dict)
            and bool(video_obj.get("file_id"))
            and int(video_obj.get("file_size") or 0) <= 20 * 1024 * 1024
        )

        reply_obj = msg.get("reply_to_message")
        reply_photo_fid = None
        if not (has_photo or has_video_note or has_video) and isinstance(reply_obj, dict):
            rp_list = reply_obj.get("photo")
            rp_doc = reply_obj.get("document")
            if isinstance(rp_list, list) and len(rp_list) > 0:
                reply_photo_fid = rp_list[-1].get("file_id")
            elif isinstance(rp_doc, dict) and str(rp_doc.get("mime_type") or "").lower().startswith("image/"):
                reply_photo_fid = rp_doc.get("file_id")

        if not text_in and not is_voice and not has_photo and not has_video_note and not has_video:
            return

        options = self.options_callback() if self.options_callback else {}
        api_key = get_active_api_key(options.get("gemini_api_key", ""))
        db = _resolve_db()

        async with aiohttp.ClientSession() as http_sess:
            # 1. Pure-code slash commands work immediately with 0 LLM calls (even without API key!)
            if not is_voice and not (has_photo or has_video_note or has_video):
                if await self.try_handle_slash_command(http_sess, bot_token, chat_id, text_in, speaker_id):
                    return

            if not api_key:
                await self._send_tg_text(http_sess, bot_token, chat_id, "Не настроен API-ключ Gemini в аддоне Порфирий.")
                return

            wav_bytes: Optional[bytes] = None
            image_frames: List[bytes] = []
            media_kind = (
                "voice"
                if is_voice
                else ("video" if (has_video_note or has_video) else ("photo" if (has_photo or reply_photo_fid) else "text"))
            )

            if has_photo or reply_photo_fid:
                from media_utils import resize_image_jpeg
                await self._send_chat_action(http_sess, bot_token, chat_id, "typing")
                fid = (
                    photo_list[-1].get("file_id")
                    if (isinstance(photo_list, list) and len(photo_list) > 0)
                    else (doc_obj.get("file_id") if is_img_doc else reply_photo_fid)
                )
                raw_img = await self._download_tg_file(http_sess, bot_token, fid) if fid else None
                if raw_img:
                    image_frames.append(await resize_image_jpeg(raw_img, max_dim=1024, quality=4))
                elif not text_in:
                    await self._send_tg_text(http_sess, bot_token, chat_id, "Не удалось скачать фото из Telegram.")
                    return

            if has_video_note or has_video:
                from media_utils import extract_video_frames_and_audio
                await self._send_chat_action(http_sess, bot_token, chat_id, "typing")
                vfid = video_note_obj["file_id"] if has_video_note else video_obj["file_id"]
                raw_vid = await self._download_tg_file(http_sess, bot_token, vfid)
                if not raw_vid:
                    await self._send_tg_text(http_sess, bot_token, chat_id, "Не удалось скачать видео из Telegram.")
                    return
                v_frames, v_wav = await extract_video_frames_and_audio(raw_vid, max_frames=8, max_dim=768)
                image_frames.extend(v_frames)
                if v_wav and not wav_bytes:
                    wav_bytes = v_wav
                if not image_frames and not wav_bytes:
                    await self._send_tg_text(http_sess, bot_token, chat_id, "Не удалось разобрать видео (ffmpeg).")
                    return

            if is_voice:
                await self._send_chat_action(http_sess, bot_token, chat_id, "record_voice")
                raw_audio = await self._download_tg_file(http_sess, bot_token, voice_obj["file_id"])
                if not raw_audio:
                    await self._send_tg_text(http_sess, bot_token, chat_id, "Не удалось скачать голосовое сообщение из Telegram.")
                    return
                raw_pcm = await self._run_ffmpeg(
                    ["-y", "-i", "pipe:0", "-ar", "16000", "-ac", "1", "-f", "s16le", "pipe:1"],
                    raw_audio,
                )
                if not raw_pcm:
                    await self._send_tg_text(http_sess, bot_token, chat_id, "Не удалось декодировать голосовое сообщение (ffmpeg).")
                    return
                wav_bytes = pcm16_to_wav(raw_pcm, sample_rate=16000)

            # 2. Pre-turn Content / Attachment Hook Pipeline (forwarded voice transcription, social URL downloaders, etc.)
            hook_ctx = TelegramHookContext(
                gateway=self,
                http_sess=http_sess,
                bot_token=bot_token,
                chat_id=chat_id,
                msg=msg,
                chat_meta=chat_meta,
                speaker_id=speaker_id,
                speaker_name=speaker_name,
                text_in=text_in,
                is_voice=is_voice,
                wav_bytes=wav_bytes,
                image_frames=image_frames,
                options=options,
                api_key=api_key,
            )
            if await self.content_hooks.try_handle(hook_ctx):
                return

            if not is_voice and not (has_photo or has_video_note or has_video):
                await self._send_chat_action(http_sess, bot_token, chat_id, "typing")

            logger.info(
                f"[TG-GW] Incoming {media_kind} from {speaker_name} (chat_id={chat_id}): "
                f"'{text_in[:100] if text_in else f'<{media_kind}>'}'"
            )

            incoming_msg_id = msg.get("message_id")
            reply_parent_id: Optional[int] = (
                int(reply_obj["message_id"])
                if isinstance(reply_obj, dict) and reply_obj.get("message_id") is not None
                else None
            )
            is_reply_mode = reply_parent_id is not None

            # Прямое продолжение ветки агента agy по Reply на его отчёт в Telegram
            if reply_parent_id is not None and text_in and not (is_voice or has_photo or has_video_note or has_video):
                try:
                    from agy_agent_client import (
                        AgyAgentClient,
                        agy_agent_client_singleton,
                        agy_availability_cache,
                        agy_job_watcher_singleton,
                        lookup_agy_thread,
                    )
                    agy_thr = lookup_agy_thread(db, reply_parent_id)
                    if agy_thr:
                        ag_pid = str(agy_thr.get("provider_id") or "")
                        ag_prov = db.get_provider(ag_pid, mask_secrets=False)
                        if ag_prov and ag_prov.get("enabled") and agy_availability_cache.is_available(ag_pid):
                            ag_cfg = AgyAgentClient._cfg_from_provider(ag_prov)
                            opts_now = self.options_callback() if self.options_callback else {}
                            thr_workdir = str(agy_thr.get("workdir") or ag_cfg["workdir"]).strip() or ag_cfg["workdir"]
                            sub = await agy_agent_client_singleton.submit_job(
                                ag_cfg["url"],
                                prompt=text_in,
                                mode="research",
                                model=ag_cfg["model"],
                                fallback_model=ag_cfg.get("fallback_model", "claude-sonnet-5-5-medium"),
                                min_quota_pct=int(ag_cfg.get("min_quota_pct", 5)),
                                conversation_id=str(agy_thr["conversation_id"]),
                                timeout_s=ag_cfg["timeout_s"],
                                workdir=thr_workdir,
                                origin_site=str(opts_now.get("cluster_site_id") or "").strip(),
                                api_token=ag_cfg["api_token"],
                            )
                            if sub.get("success") and sub.get("job_id"):
                                agy_availability_cache.mark_available(ag_pid)
                                agy_job_watcher_singleton.register_job(
                                    str(sub["job_id"]),
                                    provider_id=ag_pid,
                                    provider_title=str(ag_prov.get("title") or ag_pid),
                                    prompt=text_in,
                                    mode="research",
                                    tg_target=str(chat_id),
                                    timeout_s=ag_cfg["timeout_s"],
                                    conversation_id=str(agy_thr["conversation_id"]),
                                    reply_to_msg_id=int(incoming_msg_id) if incoming_msg_id is not None else None,
                                    workdir=thr_workdir,
                                )
                                await self._send_tg_text(
                                    http_sess,
                                    bot_token,
                                    chat_id,
                                    f"🤖 Продолжаю ветку агента ({sub['job_id']})…",
                                    reply_to_message_id=int(incoming_msg_id) if incoming_msg_id is not None else None,
                                )
                                return
                            elif sub.get("quota_exhausted") or sub.get("unreachable"):
                                agy_availability_cache.mark_unavailable(ag_pid, str(sub.get("error") or ""), retry_after_s=300.0)
                except Exception as exc_thr:
                    logger.warning(f"[TG-GW] agy thread resume skipped: {exc_thr}")

            thread_msgs: List[Dict[str, Any]] = []
            if reply_parent_id is not None:
                thread_msgs = db.get_reply_thread(
                    scope_id=chat_id, start_msg_id=reply_parent_id, channel="tg", max_depth=24, ttl_days=14
                )
                if not thread_msgs and isinstance(reply_obj, dict):
                    raw_parent_txt = (reply_obj.get("text") or reply_obj.get("caption") or "").strip()
                    from_r = reply_obj.get("from") or {}
                    r_role = "model" if from_r.get("is_bot") else "user"
                    r_name = (
                        "Порфирий"
                        if r_role == "model"
                        else (from_r.get("first_name") or from_r.get("username") or "Пользователь")
                    )
                    if not raw_parent_txt and isinstance(reply_obj.get("voice") or reply_obj.get("audio"), dict):
                        raw_parent_txt = "[Голосовое сообщение]"
                    if raw_parent_txt:
                        thread_msgs = [{"role": r_role, "sender_name": r_name, "text": raw_parent_txt[:2000]}]
                        db.save_dialogue_message(
                            channel="tg",
                            scope_id=chat_id,
                            external_msg_id=reply_parent_id,
                            role=r_role,
                            sender_name=r_name,
                            text=raw_parent_txt[:2000],
                        )
            else:
                thread_msgs = db.get_recent_dialogue(channel="tg", scope_id=chat_id, limit=12, ttl_seconds=1800)

            chat_desc = (
                f"Shared family Telegram group chat (chat_id='{chat_id}')"
                if chat_meta.get("is_family")
                else f"Personal Telegram chat with {chat_meta.get('user_name')} (user_id='{chat_meta.get('user_id')}', chat_id='{chat_id}')"
            )
            thread_directive = (
                "- REPLY THREAD CONTINUATION: The user explicitly replied to an earlier message branch "
                "(provided in conversation history). Continue that exact branch directly and answer in its context."
                if is_reply_mode
                else "- DIALOGUE CONTINUITY: Recent turns from this chat may appear in conversation history. "
                "If the user switches to a completely different topic, answer the new request directly without forcing old context."
            )
            extra_context = (
                f"### CHANNEL CONTEXT (TELEGRAM):\n"
                f"- Source: {chat_desc}.\n"
                f"- Active Speaker / Sender: {speaker_name} (user_id='{speaker_id or 'family'}').\n"
                f"- RESPONSE ROUTING RULE: Your reply is automatically delivered back into this SAME Telegram chat ({chat_id}). "
                f"DO NOT call `send_to_telegram` to reply to the sender in this chat. "
                f"Call `send_to_telegram` ONLY if the user explicitly asks to forward/send something to a DIFFERENT recipient or chat "
                f"(e.g., 'отправь Свете', 'скинь в общий чат').\n"
                f"{thread_directive}\n"
                f"- Execute any smart home, music, timer, memory, list, or plugin requests normally just as if spoken to a smart speaker."
            )
            try:
                from cluster_manager import cluster_manager_singleton
                u_home = cluster_manager_singleton.get_user_active_home(speaker_id)
                if u_home != cluster_manager_singleton.site_id:
                    extra_context += (
                        f"\n- RESIDENT ACTIVE HOME: {speaker_name} is currently at '{cluster_manager_singleton.peer_site_title}' ({u_home}), "
                        f"while this server is '{cluster_manager_singleton.site_title}' ({cluster_manager_singleton.site_id}). "
                        f"For smart-home commands without a house qualifier, route via `delegate_to_home(home='{u_home}', ...)` instead of toggling local devices."
                    )
            except Exception:
                pass

            dev_ctx = {
                "mac": f"tg_{chat_id}",
                "name": f"Telegram ({speaker_name})",
                "area_name": "",
                "tg_msg_id": int(incoming_msg_id) if incoming_msg_id is not None else None,
                "tg_reply_parent_id": reply_parent_id,
            }
            effective_text = text_in
            if not effective_text and image_frames and not wav_bytes:
                effective_text = "Опиши кратко, что на изображении или видео, и предложи, чем помочь."

            sent_to_same_chat = False
            status_msg_id: Optional[int] = None

            async def _on_progress(progress_text: str) -> None:
                nonlocal status_msg_id
                if status_msg_id is None:
                    status_msg_id = await self._send_tg_text(http_sess, bot_token, chat_id, progress_text)

            def _should_terminate_after_tool(
                tool_name: str, call_args: Dict[str, Any], res: Any, total_calls: int
            ) -> bool:
                nonlocal sent_to_same_chat
                if tool_name == "send_to_telegram" and isinstance(res, dict) and str(res.get("chat_id") or "") == chat_id:
                    sent_to_same_chat = True
                if tool_name == "inspect_camera" and isinstance(res, dict) and res.get("tg_sent") and not call_args.get("question"):
                    sent_to_same_chat = True
                    return True
                if (
                    not is_voice
                    and total_calls == 1
                    and isinstance(res, dict)
                    and (
                        (tool_name == "yandex_maps_find_place" and res.get("card_sent_in_same_chat") and len(text_in) <= 75)
                        or (tool_name == "web_search" and res.get("card_sent_in_same_chat"))
                        or (
                            tool_name
                            in (
                                "compare_prices",
                                "cian_search",
                                "cian_card",
                                "digest_run",
                                "homelab_diagnose_internet",
                            )
                            and (res.get("card_sent_in_same_chat") or res.get("sent_to_telegram"))
                        )
                    )
                ):
                    sent_to_same_chat = True
                    return True
                return False

            reply_voice = bool(cfg.get("reply_voice_to_voice", True))
            turn_req = TurnRequest(
                channel="telegram",
                user_text=effective_text,
                audio_wav_bytes=wav_bytes,
                media_parts=[("image/jpeg", img_b) for img_b in image_frames],
                history_messages=thread_msgs,
                history_include_sender=bool(chat_meta.get("is_family")),
                history_fallback_header="### REPLIED THREAD CONTEXT:" if is_reply_mode else "### RECENT TELEGRAM DIALOGUE:",
                compact_plugins=False,
                enable_google_search=None,
                device=dev_ctx,
                speaker_user_id=speaker_id,
                speaker_name=speaker_name,
                speaker_verified=True,
                extra_context=extra_context,
                apply_russian_itn=True,
                collect_audio_pcm=bool(is_voice and reply_voice),
                on_progress=_on_progress,
                should_terminate_after_tool=_should_terminate_after_tool,
            )

            # 3. Unified 2-Model Execution through PorfiriyKernel
            self.kernel.configure(ha_api=self.ha_api, tool_executor=self.tool_executor, options_callback=self.options_callback)
            turn_res = await self.kernel.run_turn(turn_req, options=options)
            await self._delete_tg_msg(http_sess, bot_token, chat_id, status_msg_id)

            if turn_res.status == "quota_exceeded":
                await self._send_tg_text(
                    http_sess,
                    bot_token,
                    chat_id,
                    "Превышена квота Gemini API — проверьте биллинг и лимиты или повторите запрос позже.",
                )
                return

            reply_text = turn_res.reply_text
            if (turn_res.status != "ok" or (not reply_text and not turn_res.tool_executed)) and image_frames:
                try:
                    from big_models import big_model_pool_singleton
                    sys_prompt = await build_system_prompt(
                        options, self.ha_api, dev=dev_ctx, mode="satellite", extra_context=extra_context
                    )
                    vres = await big_model_pool_singleton.run_vision_task(
                        effective_text or "Опиши изображение.",
                        image_frames,
                        options,
                        system_instruction=sys_prompt,
                    )
                    if vres.get("success"):
                        reply_text = await format_reply_text(vres["text"], options)
                        turn_res.status = "ok"
                except Exception as e_vis:
                    logger.warning(f"[TG-GW] Vision fallback failed: {e_vis}")

            if turn_res.status != "ok":
                await self._send_tg_text(http_sess, bot_token, chat_id, f"Ошибка обработки запроса: {turn_res.error}")
                return

            user_history_text = (
                text_in
                or turn_res.input_transcript
                or ("[Изображение/Видео]" if image_frames else "[Голосовое сообщение]")
            ).strip()

            db.save_dialogue_message(
                channel="tg",
                scope_id=chat_id,
                external_msg_id=int(incoming_msg_id) if incoming_msg_id is not None else None,
                reply_to_msg_id=reply_parent_id,
                role="user",
                sender_name=speaker_name,
                text=user_history_text,
            )

            if (sent_to_same_chat or turn_res.early_terminated) and not reply_text:
                return

            if not reply_text and turn_res.tool_executed:
                reply_text = "Готово."
            elif not reply_text:
                reply_text = "Не расслышал запрос, повторите ещё раз."

            logger.info(
                f"[TG-GW] Turn done chat_id={chat_id} reply={is_reply_mode} hist={len(thread_msgs)} "
                f"tool_executed={turn_res.tool_executed} | in='{user_history_text[:140]}' | out='{reply_text[:180]}'"
            )

            reply_out_id: Optional[int] = (
                int(incoming_msg_id)
                if incoming_msg_id is not None and (is_reply_mode or chat_meta.get("is_family"))
                else None
            )
            sent_bot_msg_id: Optional[int] = None

            if is_voice and reply_voice and turn_res.audio_pcm_24k:
                ogg_out = await self._run_ffmpeg(
                    [
                        "-y",
                        "-f",
                        "s16le",
                        "-ar",
                        "24000",
                        "-ac",
                        "1",
                        "-i",
                        "pipe:0",
                        "-ac",
                        "2",
                        "-c:a",
                        "libopus",
                        "-b:a",
                        "48k",
                        "-f",
                        "ogg",
                        "pipe:1",
                    ],
                    turn_res.audio_pcm_24k,
                )
                if ogg_out:
                    sent_bot_msg_id = await self._send_tg_voice(
                        http_sess,
                        bot_token,
                        chat_id,
                        ogg_out,
                        caption=reply_text,
                        reply_to_message_id=reply_out_id,
                    )

            if sent_bot_msg_id is None:
                sent_bot_msg_id = await self._send_tg_text(
                    http_sess,
                    bot_token,
                    chat_id,
                    reply_text,
                    reply_to_message_id=reply_out_id,
                )

            db.save_dialogue_message(
                channel="tg",
                scope_id=chat_id,
                external_msg_id=sent_bot_msg_id,
                reply_to_msg_id=int(incoming_msg_id) if incoming_msg_id is not None else None,
                role="model",
                sender_name="Порфирий",
                text=reply_text,
            )
