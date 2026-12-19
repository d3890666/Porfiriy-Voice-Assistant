"""Pixel Watch 2 / Wear OS (`ru.porfiriy.watch`) WebSocket channel adapter."""
import asyncio
import datetime
import collections
import contextlib
import json
import os
import logging
import re
import math
import time
from typing import Optional
import websockets
from websockets.exceptions import ConnectionClosed

from audio_utils import (
    calculate_pcm_rms,
    rms_to_dbfs,
    pcm16_to_wav,
)
from config import (
    DEFAULT_GEMINI_MODEL,
    get_options,
    get_active_api_key,
)
from prompt_builder import build_system_prompt
from text_formatter import format_reply_text
from db import db_singleton
from gemini_client import (
    GeminiProxyClient,
    build_function_response_with_media,
    send_live_media_via_client_content,
)
from google.genai import types


# Dynamic runtime lookup via `main` / `AppContext` so both DI and test monkeypatches on `main.*` work transparently.
def _main_mod():
    import sys
    return sys.modules.get("main") or sys.modules.get("__main__")


async def handle_watch_client(websocket, client_mac: str, reg_data: dict):
    _m = _main_mod()
    device_manager = getattr(_m, 'device_manager', None)
    ha_api_singleton = getattr(_m, 'ha_api_singleton', None)
    db_singleton = getattr(_m, 'db_singleton', None)
    phrase_manager = getattr(_m, 'phrase_manager', None)
    tool_executor = getattr(_m, 'tool_executor', None)
    get_options = getattr(_m, 'get_options', None)
    GeminiProxyClient = getattr(_m, 'GeminiProxyClient', None)
    logger = getattr(_m, 'logger', logging.getLogger('Porfiriy.WS'))
    audio_logger = getattr(_m, 'audio_logger', logging.getLogger('Porfiriy.Audio'))
    tool_logger = getattr(_m, 'tool_logger', logging.getLogger('Porfiriy.Tools'))
    """
    Обрабатывает WebSocket-подключение умных часов (Pixel Watch 2 / Wear OS):
    - On-demand сессия: открывается при нажатии кнопки/запуске экрана на часах.
    - Принимает поток 16kHz PCM с микрофона часов и передает строго в Gemini Live API.
    - Аудиоответы отбрасываются; транскрипция ответа стримится на часы в реальном времени (`text_delta`).
    - Поддерживает привязку к пользователю (`user_id`), продолжение диалога (`new_turn`)
      и отправку ответа в Telegram (`send_to_tg`).
    """
    from db import db_singleton
    from plugins.telegram_bot import TelegramBotPlugin

    ha_api = ha_api_singleton
    send_lock = asyncio.Lock()

    async def _send_json(payload: dict):
        try:
            async with send_lock:
                await websocket.send(json.dumps(payload, ensure_ascii=False))
        except Exception:
            pass

    def _resolve_watch_user():
        dev_cfg = device_manager.get_device_config(client_mac)
        uid = (dev_cfg.get("user_id") or reg_data.get("user_id") or "").strip()
        user_obj = db_singleton.get_user(uid) if uid else None
        fam_tg = (db_singleton.get_family_channels().get("telegram_chat") or "").strip()
        has_tg = bool((user_obj and user_obj.get("telegram_chat_id")) or fam_tg)
        return uid, user_obj, has_tg

    uid, user_obj, has_tg = _resolve_watch_user()
    apk_info = device_manager.get_watch_apk_info()
    dev_now = device_manager.get_device(client_mac) or {}
    await _send_json({
        "type": "ready",
        "mac": client_mac,
        "user_id": uid,
        "user_name": (user_obj.get("name") if user_obj else ""),
        "has_telegram": has_tg,
        "probe": bool(reg_data.get("probe")),
        "target_version": apk_info.get("target_version", ""),
        "apk_available": bool(apk_info.get("available")),
        "apk_size": int(apk_info.get("size", 0)),
        "has_update": bool(dev_now.get("has_update")),
    })

    last_reply_text = ""

    async def _handle_send_to_tg(data: dict):
        tg_text = (data.get("text") or last_reply_text or "").strip()
        tg_title = (data.get("title") or "⌚ Порфирий (Часы)").strip()
        cur_uid, cur_user, _ = _resolve_watch_user()
        target = cur_uid or "family"
        if not tg_text:
            await _send_json({"type": "tg_sent", "ok": False, "recipient": target, "error": "Пустой текст ответа"})
            return
        try:
            prov = db_singleton.get_provider("builtin.telegram_bot", mask_secrets=False)
            res = await TelegramBotPlugin.send_message(
                db=db_singleton,
                provider=prov,
                ha_api=ha_api,
                target=target,
                text=tg_text,
                title=tg_title,
            )
            ok = res.get("status") == "ok"
            await _send_json({
                "type": "tg_sent",
                "ok": ok,
                "recipient": res.get("target") or (cur_user.get("name") if cur_user else target),
                "error": res.get("error", ""),
            })
        except Exception as e_tg:
            logger.error(f"[WATCH-WS] send_to_tg failed for {client_mac}: {e_tg}")
            await _send_json({"type": "tg_sent", "ok": False, "recipient": target, "error": str(e_tg)})

    async def _stream_watch_apk():
        info = device_manager.get_watch_apk_info()
        apk_path = info.get("path")
        if not info.get("available") or not apk_path or not os.path.exists(apk_path):
            await _send_json({"type": "apk_error", "message": "APK не найден на сервере"})
            return
        total_size = int(info["size"])
        sha256 = info.get("sha256", "")
        target_ver = info.get("target_version", "")
        logger.info(f"[WATCH-OTA] Streaming porfiriy-watch.apk v{target_ver} ({total_size} bytes) to {client_mac}")
        device_manager.update_device_runtime(client_mac, {"ota_status": "flashing", "ota_progress": 0})
        await _send_json({
            "type": "apk_start",
            "version": target_ver,
            "size": total_size,
            "sha256": sha256,
        })
        sent = 0
        last_pct = 0
        try:
            with open(apk_path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    async with send_lock:
                        await websocket.send(chunk)
                    sent += len(chunk)
                    pct = int((sent / max(1, total_size)) * 100)
                    if pct >= last_pct + 5 or sent == total_size:
                        last_pct = pct
                        device_manager.update_device_runtime(client_mac, {"ota_status": "flashing", "ota_progress": pct})
                    await asyncio.sleep(0.002)
            await _send_json({"type": "apk_end", "size": sent, "sha256": sha256})
            device_manager.update_device_runtime(client_mac, {"ota_status": None, "ota_progress": 100})
            logger.info(f"[WATCH-OTA] Finished streaming APK ({sent}/{total_size} bytes) to {client_mac}")
        except Exception as e_apk:
            logger.error(f"[WATCH-OTA] APK stream failed for {client_mac}: {e_apk}")
            device_manager.update_device_runtime(client_mac, {"ota_status": "error", "ota_progress": 0})
            await _send_json({"type": "apk_error", "message": f"Ошибка передачи APK: {e_apk}"})

    if reg_data.get("probe"):
        try:
            async for message in websocket:
                if isinstance(message, str):
                    try:
                        data = json.loads(message)
                    except Exception:
                        continue
                    mtype = data.get("type")
                    if mtype == "ping":
                        await _send_json({"type": "pong"})
                    elif mtype == "send_to_tg":
                        await _handle_send_to_tg(data)
                        break
                    elif mtype == "download_apk":
                        await _stream_watch_apk()
                        break
        except Exception:
            pass
        finally:
            device_manager.set_device_offline(client_mac, ws=websocket)
        return

    session_active = False
    turn_active = True
    is_tool_pending = False
    audio_queue: asyncio.Queue = asyncio.Queue()
    gemini_task: Optional[asyncio.Task] = None
    thinking_watchdog_task: Optional[asyncio.Task] = None
    utterance_chunks: list[bytes] = []
    active_session_ref: list = [None]
    active_send_lock_ref: list = [None]
    _WATCH_CTRL_TAG_RE = re.compile(r"(?:<[^>]{1,40}>|\{[^}]{1,40}\})")
    watch_turn_meta = {
        "responding": False,
        "first_chunk_ts": 0.0,
        "last_chunk_ts": 0.0,
        "chunks": 0,
        "had_raw_output": False,
    }

    def _reset_watch_turn_meta():
        watch_turn_meta["responding"] = False
        watch_turn_meta["first_chunk_ts"] = 0.0
        watch_turn_meta["last_chunk_ts"] = 0.0
        watch_turn_meta["chunks"] = 0
        watch_turn_meta["had_raw_output"] = False

    def _cancel_thinking_watchdog():
        nonlocal thinking_watchdog_task
        if thinking_watchdog_task and not thinking_watchdog_task.done():
            thinking_watchdog_task.cancel()
        thinking_watchdog_task = None

    def _start_thinking_watchdog(timeout_s: float = 15.0, eos_pcm: bytes = b""):
        nonlocal thinking_watchdog_task
        _cancel_thinking_watchdog()

        async def _watchdog():
            nonlocal turn_active
            try:
                stage1_s = min(4.0, timeout_s)
                await asyncio.sleep(stage1_s)
                if turn_active and not is_tool_pending and not watch_turn_meta["responding"] and eos_pcm:
                    sess = active_session_ref[0]
                    slock = active_send_lock_ref[0]
                    if sess is not None and slock is not None:
                        try:
                            wav_bytes = pcm16_to_wav(eos_pcm, sample_rate=16000)
                            async with slock:
                                await sess.send_client_content(
                                    turns=[types.Content(role="user", parts=[types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav")])],
                                    turn_complete=True,
                                )
                            logger.info(f"[WATCH-WS] No reply in {stage1_s:.1f}s after EOS for {client_mac} — sent atomic WAV fallback ({len(wav_bytes)} bytes)")
                        except Exception as e_wav:
                            logger.warning(f"[WATCH-WS] Atomic WAV fallback failed for {client_mac}: {e_wav}")
                rem_s = max(4.0, timeout_s - stage1_s)
                await asyncio.sleep(rem_s)
                if turn_active and not is_tool_pending and not watch_turn_meta["responding"]:
                    logger.warning(f"[WATCH-WS] Thinking watchdog ({timeout_s}s) triggered for {client_mac} — no response from Gemini.")
                    turn_active = False
                    device_manager.set_device_state(client_mac, "idle")
                    await _send_json({"type": "error", "message": "Не расслышал, попробуй ещё раз"})
                    await _send_json({"type": "state", "state": "idle"})
            except asyncio.CancelledError:
                pass

        thinking_watchdog_task = asyncio.create_task(_watchdog())
    conversation_history: list[tuple[str, str]] = []
    try:
        recent_watch = db_singleton.get_recent_dialogue(channel="watch", scope_id=client_mac, limit=6, ttl_seconds=600)
        pending_wu = ""
        for wm in recent_watch:
            if wm.get("role") == "user":
                pending_wu = wm.get("text") or ""
            else:
                conversation_history.append((pending_wu, wm.get("text") or ""))
                pending_wu = ""
    except Exception:
        pass

    device_manager.set_device_state(client_mac, "listening")
    await _send_json({"type": "state", "state": "listening"})

    async def _run_watch_gemini_session():
        nonlocal session_active, turn_active, is_tool_pending, last_reply_text
        options = get_options()
        api_key_str = (options.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", "")).strip()
        api_key = get_active_api_key(api_key_str)
        if not api_key:
            logger.error(f"[WATCH-WS] Gemini API key is empty for {client_mac}")
            await _send_json({"type": "error", "message": "Gemini API key не настроен на сервере"})
            return

        dev = device_manager.get_device(client_mac)
        area_name = device_manager.get_device_area(client_mac)
        cur_uid, cur_user, _ = _resolve_watch_user()

        ctx_lines = [
            "### HARDWARE & WATCH CONTEXT:",
            "- Device Type: Pixel Watch 2 (Wear OS personal smartwatch).",
            "- Output Mode: Text-only display on a small round AMOLED screen. Do NOT use markdown tables, ASCII art, or bullet clutter. Write crisp, natural Russian (1-4 concise sentences unless user asks for details).",
        ]
        if cur_user:
            ctx_lines.append(
                f"- CURRENT SPEAKER (FIXED BY WATCH BINDING): {cur_user.get('name')} "
                f"(user_id='{cur_user.get('id')}', gender='{cur_user.get('gender', 'unknown')}'). "
                f"Always address them directly by name and use matching grammatical gender without guessing."
            )
        if conversation_history:
            ctx_lines.append("### RECENT WATCH DIALOGUE CONTEXT:")
            for q_txt, a_txt in conversation_history[-4:]:
                if q_txt:
                    ctx_lines.append(f"- User: {q_txt}")
                if a_txt:
                    ctx_lines.append(f"- Porfiriy: {a_txt}")

        full_prompt = await build_system_prompt(
            options,
            ha_api,
            dev=dev,
            area_name=area_name,
            mode="satellite",
            extra_context="\n".join(ctx_lines),
        )

        vad_silence = int(options.get("vad_silence_duration_ms", 600))
        watch_primary_model = options.get("gemini_model", DEFAULT_GEMINI_MODEL)
        watch_fallback_model = str(options.get("gemini_fallback_model") or "").strip()

        def _make_watch_gemini(model_id: str) -> GeminiProxyClient:
            return GeminiProxyClient(
                api_key=api_key,
                system_prompt=full_prompt,
                ha_api=ha_api,
                voice_name=options.get("voice_name", "Charon"),
                model=model_id,
                enable_google_search=options.get("enable_google_search", True),
                vad_silence_duration_ms=vad_silence,
                response_modalities=["AUDIO"],
                manual_vad=True,
            )

        session_active = True
        logger.info(f"[WATCH-WS] Connecting Gemini Live ({watch_primary_model}) for {client_mac} (user={cur_uid or 'auto'})")

        async def _connect_watch_session(model_id: str):
            gemini_client = _make_watch_gemini(model_id)
            async with gemini_client.connect() as session:
                gemini_send_lock = asyncio.Lock()
                active_session_ref[0] = session
                active_send_lock_ref[0] = gemini_send_lock

                async def _mic_sender():
                    try:
                        while session_active:
                            item = await audio_queue.get()
                            if item is None:
                                break
                            if isinstance(item, tuple) and len(item) == 2 and item[0] == "__WAV__":
                                wav_bytes = pcm16_to_wav(item[1], sample_rate=16000)
                                async with gemini_send_lock:
                                    await session.send_client_content(
                                        turns=[types.Content(role="user", parts=[types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav")])],
                                        turn_complete=True,
                                    )
                                logger.info(f"[WATCH-WS] Sent atomic WAV turn_complete=True ({len(wav_bytes)} bytes) for {client_mac}")
                                continue
                            if item == "__EOS__":
                                async with gemini_send_lock:
                                    try:
                                        await session.send_realtime_input(audio_stream_end=True)
                                    except TypeError:
                                        vad_ms = int(options.get("vad_silence_duration_ms", 600))
                                        needed_chunks = max(24, int((vad_ms + 300) * 32 / 1024) + 1)
                                        silence_chunk = b"\x00" * 1024
                                        for _ in range(needed_chunks):
                                            await session.send_realtime_input(
                                                audio=types.Blob(data=silence_chunk, mime_type="audio/pcm;rate=16000")
                                            )
                                            await asyncio.sleep(0.01)
                                logger.info(f"[WATCH-WS] Sent audio_stream_end to Gemini for {client_mac}")
                                continue
                            if is_tool_pending or not turn_active:
                                continue
                            # Сырые чанки не стримим в реальном времени — они уходят атомарным WAV по end_of_speech
                    except asyncio.CancelledError:
                        pass
                    except Exception as e_tx:
                        logger.debug(f"[WATCH-WS] Mic sender ended for {client_mac}: {e_tx}")

                async def _gemini_receiver():
                    nonlocal turn_active, is_tool_pending, last_reply_text
                    input_parts: list[str] = []
                    output_parts: list[str] = []
                    responding_sent = False
                    waiting_for_tool_reply = False
                    turn_state = {
                        "tool_executed": False,
                        "playback_changed": False,
                        "volume_changed": False,
                        "simple_smarthome_executed": False,
                    }
                    # Антидубль подтверждений («Исполнено.» несколько раз за одну команду)
                    last_ack_ts = 0.0
                    _ACK_WORDS = {"исполнено", "зафиксировано", "скорректировано", "замкнуто", "разомкнуто",
                                  "стабилизировано", "откалибровано", "санкционировано", "штатно", "запланировано"}

                    while session_active:
                        async for response in session.receive():
                            if response.tool_call:
                                _cancel_thinking_watchdog()
                                is_tool_pending = True
                                device_manager.set_device_state(client_mac, "thinking")
                                await _send_json({"type": "state", "state": "thinking"})

                                async def _watch_progress(msg: str):
                                    if msg:
                                        await _send_json({"type": "tool_call", "name": "progress", "label": msg})

                                async def _watch_on_tool_call(t_name: str, _t_args: dict):
                                    await _send_json({"type": "tool_call", "name": t_name})

                                from kernel import porfiriy_kernel_singleton
                                calls = list(response.tool_call.function_calls or [])
                                if calls:
                                    await porfiriy_kernel_singleton.execute_live_tool_batch(
                                        session,
                                        calls,
                                        options,
                                        tool_executor=tool_executor,
                                        device=device_manager.get_device(client_mac),
                                        turn_state=turn_state,
                                        on_progress=_watch_progress,
                                        on_tool_call=_watch_on_tool_call,
                                        send_lock=gemini_send_lock,
                                        tag="WATCH-WS",
                                    )
                                    waiting_for_tool_reply = True
                                is_tool_pending = False
                                continue

                            sc = response.server_content
                            if not sc:
                                continue

                            if getattr(sc, "input_transcription", None) and getattr(sc.input_transcription, "text", None):
                                in_txt = sc.input_transcription.text
                                input_parts.append(in_txt)
                                await _send_json({"type": "input_transcript", "text": "".join(input_parts).strip()})
                                if turn_active and not responding_sent:
                                    device_manager.set_device_state(client_mac, "thinking")
                                    await _send_json({"type": "state", "state": "thinking"})

                            if getattr(sc, "output_transcription", None) and getattr(sc.output_transcription, "text", None):
                                waiting_for_tool_reply = False
                                out_txt = sc.output_transcription.text
                                watch_turn_meta["had_raw_output"] = True
                                clean_delta = _WATCH_CTRL_TAG_RE.sub("", out_txt)
                                if clean_delta.strip() or (responding_sent and clean_delta):
                                    _cancel_thinking_watchdog()
                                    if not responding_sent:
                                        responding_sent = True
                                        watch_turn_meta["responding"] = True
                                        device_manager.set_device_state(client_mac, "speaking")
                                        await _send_json({"type": "state", "state": "responding"})
                                    output_parts.append(clean_delta)
                                    await _send_json({"type": "text_delta", "text": clean_delta})

                            if sc.model_turn:
                                has_audio = any(getattr(p, "inline_data", None) and p.inline_data.data for p in (sc.model_turn.parts or []))
                                has_text = any(getattr(p, "text", None) and not getattr(p, "thought", False) for p in (sc.model_turn.parts or []))
                                if has_audio or has_text:
                                    waiting_for_tool_reply = False
                                # Аудио-байты намеренно не отправляем на часы, но обновляем статус
                                if has_audio and not responding_sent:
                                    responding_sent = True
                                    watch_turn_meta["responding"] = True
                                    device_manager.set_device_state(client_mac, "speaking")
                                    await _send_json({"type": "state", "state": "responding"})

                            in_progress = "IN_PROGRESS" in str(getattr(sc, "interaction_status", "") or "").upper()
                            is_turn_done = bool(getattr(sc, "turn_complete", False) and not in_progress and not waiting_for_tool_reply)
                            if is_turn_done:
                                waiting_for_tool_reply = False
                                full_reply = _WATCH_CTRL_TAG_RE.sub("", "".join(output_parts)).strip()
                                full_input = _WATCH_CTRL_TAG_RE.sub("", "".join(input_parts)).strip()
                                if not full_reply and not full_input and not turn_state.get("tool_executed"):
                                    if watch_turn_meta.get("had_raw_output"):
                                        _cancel_thinking_watchdog()
                                        logger.info(f"[WATCH-WS] Suppressed control-only reply for {client_mac}")
                                        turn_active = False
                                        responding_sent = False
                                        _reset_watch_turn_meta()
                                        input_parts.clear()
                                        output_parts.clear()
                                        device_manager.set_device_state(client_mac, "idle")
                                        await _send_json({"type": "error", "message": "Не расслышал, попробуй ещё раз"})
                                        await _send_json({"type": "state", "state": "idle"})
                                        continue
                                    responding_sent = False
                                    watch_turn_meta["responding"] = False
                                    output_parts.clear()
                                    continue
                                _cancel_thinking_watchdog()
                                if not full_reply and turn_state.get("tool_executed"):
                                    full_reply = "Исполнено."
                                elif full_reply:
                                    full_reply = await format_reply_text(full_reply, options)
                                if utterance_chunks:
                                    device_manager.save_last_utterance(client_mac, b"".join(utterance_chunks))
                                    utterance_chunks.clear()
                                _now_ack = time.monotonic()
                                _is_ack = full_reply.strip().rstrip(".!").strip().lower() in _ACK_WORDS
                                _dup_ack = bool(_is_ack and not full_input and (_now_ack - last_ack_ts) < 8.0)
                                if _is_ack:
                                    last_ack_ts = _now_ack
                                if _dup_ack:
                                    logger.info(f"[WATCH-WS] Duplicate ack suppressed for {client_mac}: '{full_reply}'")
                                    full_reply = ""
                                else:
                                    last_reply_text = full_reply
                                if full_input or full_reply:
                                    conversation_history.append((full_input, full_reply))
                                    if len(conversation_history) > 6:
                                        del conversation_history[:-6]
                                    if full_input:
                                        db_singleton.save_dialogue_message(
                                            channel="watch",
                                            scope_id=client_mac,
                                            role="user",
                                            sender_name=(cur_user.get("name") if cur_user else ""),
                                            text=full_input,
                                        )
                                    if full_reply:
                                        db_singleton.save_dialogue_message(
                                            channel="watch",
                                            scope_id=client_mac,
                                            role="model",
                                            sender_name="Порфирий",
                                            text=full_reply,
                                        )
                                device_manager.update_device_runtime(client_mac, {
                                    "last_reply_text": full_reply,
                                    "last_reply_at": time.time(),
                                })
                                turn_active = False
                                responding_sent = False
                                _reset_watch_turn_meta()
                                input_parts.clear()
                                output_parts.clear()
                                for k in turn_state:
                                    turn_state[k] = False
                                device_manager.set_device_state(client_mac, "idle")
                                if not _dup_ack:
                                    await _send_json({"type": "turn_complete", "text": full_reply})
                                await _send_json({"type": "state", "state": "idle"})
                                logger.info(f"[WATCH-WS] Turn complete for {client_mac}: '{full_reply[:80]}'")

                sender_t = asyncio.create_task(_mic_sender())
                recv_t = asyncio.create_task(_gemini_receiver())
                try:
                    await asyncio.gather(sender_t, recv_t)
                finally:
                    active_session_ref[0] = None
                    active_send_lock_ref[0] = None
                    for t in (sender_t, recv_t):
                        if not t.done():
                            t.cancel()
        try:
            try:
                await _connect_watch_session(watch_primary_model)
            except Exception as e_watch_pri:
                is_idle_close = (not turn_active) or ("inactivity" in str(e_watch_pri).lower())
                if is_idle_close:
                    logger.info(f"[WATCH-WS] Idle Gemini session closed for {client_mac}: {e_watch_pri}")
                    return
                if watch_fallback_model and watch_fallback_model != watch_primary_model:
                    logger.warning(f"[WATCH-WS] [LIVE-FALLBACK] Switching to {watch_fallback_model}: {e_watch_pri}")
                    await _connect_watch_session(watch_fallback_model)
                else:
                    raise
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"[WATCH-WS] Gemini session ended for {client_mac}: {e}")
            if turn_active:
                await _send_json({"type": "error", "message": f"Сбой сессии Gemini: {e}"})
        finally:
            session_active = False
            is_tool_pending = False

    gemini_task = asyncio.create_task(_run_watch_gemini_session())

    try:
        async for message in websocket:
            if isinstance(message, bytes):
                if turn_active:
                    now_ch = time.monotonic()
                    if watch_turn_meta["first_chunk_ts"] == 0.0:
                        watch_turn_meta["first_chunk_ts"] = now_ch
                    watch_turn_meta["last_chunk_ts"] = now_ch
                    watch_turn_meta["chunks"] += 1
                    if len(utterance_chunks) < 300:
                        utterance_chunks.append(message)
                    audio_queue.put_nowait(message)
                    raw_rms = calculate_pcm_rms(message)
                    device_manager.update_ww_score(client_mac, 0.0, peak_score=0.0, rms_dbfs=rms_to_dbfs(raw_rms))
            elif isinstance(message, str):
                try:
                    data = json.loads(message)
                except Exception:
                    continue
                mtype = data.get("type")
                if mtype == "end_of_speech":
                    if turn_active:
                        eos_pcm = b"".join(utterance_chunks)
                        now_eos = time.monotonic()
                        t0_ch = watch_turn_meta["first_chunk_ts"]
                        t1_ch = watch_turn_meta["last_chunk_ts"]
                        span_s = (t1_ch - t0_ch) if (t0_ch > 0.0 and t1_ch >= t0_ch) else 0.0
                        tail_s = (now_eos - t1_ch) if t1_ch > 0.0 else -1.0
                        logger.info(
                            f"[WATCH-WS] Manual end_of_speech from {client_mac} "
                            f"(chunks={watch_turn_meta['chunks']}, bytes={len(eos_pcm)}, span={span_s:.2f}s, tail={tail_s:.2f}s)"
                        )
                        if eos_pcm:
                            device_manager.save_last_utterance(client_mac, eos_pcm)
                        watch_turn_meta["responding"] = False
                        watch_turn_meta["had_raw_output"] = False
                        device_manager.set_device_state(client_mac, "thinking")
                        await _send_json({"type": "state", "state": "thinking"})
                        if eos_pcm:
                            audio_queue.put_nowait(("__WAV__", eos_pcm))
                        else:
                            audio_queue.put_nowait("__EOS__")
                        _start_thinking_watchdog(15.0, eos_pcm=b"")
                elif mtype == "cancel":
                    logger.info(f"[WATCH-WS] Turn cancelled by {client_mac}")
                    _cancel_thinking_watchdog()
                    turn_active = False
                    is_tool_pending = False
                    _reset_watch_turn_meta()
                    utterance_chunks.clear()
                    while not audio_queue.empty():
                        try:
                            audio_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    device_manager.set_device_state(client_mac, "idle")
                    await _send_json({"type": "state", "state": "idle"})
                elif mtype == "new_turn":
                    logger.info(f"[WATCH-WS] Starting new_turn for {client_mac}")
                    _cancel_thinking_watchdog()
                    utterance_chunks.clear()
                    turn_active = True
                    is_tool_pending = False
                    _reset_watch_turn_meta()
                    while not audio_queue.empty():
                        try:
                            audio_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    device_manager.set_device_state(client_mac, "listening")
                    await _send_json({"type": "state", "state": "listening"})
                    if not session_active or not gemini_task or gemini_task.done():
                        gemini_task = asyncio.create_task(_run_watch_gemini_session())
                elif mtype == "send_to_tg":
                    await _handle_send_to_tg(data)
                elif mtype == "download_apk":
                    _cancel_thinking_watchdog()
                    turn_active = False
                    await _stream_watch_apk()
                elif mtype == "ping":
                    await _send_json({"type": "pong"})
                elif mtype == "heartbeat":
                    device_manager.update_heartbeat(
                        client_mac,
                        rssi=int(data.get("rssi", -40)),
                        uptime=int(data.get("uptime", 0)),
                        state=data.get("state"),
                    )
    except ConnectionClosed:
        logger.info(f"[WATCH-WS] {client_mac} disconnected.")
    except Exception as e:
        logger.error(f"[WATCH-WS] Error for {client_mac}: {e}")
    finally:
        _cancel_thinking_watchdog()
        session_active = False
        turn_active = False
        audio_queue.put_nowait(None)
        if gemini_task and not gemini_task.done():
            gemini_task.cancel()
        device_manager.set_device_offline(client_mac, ws=websocket)
