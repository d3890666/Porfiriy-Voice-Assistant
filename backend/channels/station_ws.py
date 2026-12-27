"""Native Yandex Station 2 (`porfiriy_stationd`) WebSocket audio channel adapter."""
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
    scale_pcm16,
    measure_speech_dbfs,
    compute_ambient_gain,
    compute_earcon_volume,
    compute_response_voice_gain,
    pcm16_to_wav,
    get_earcon_pcm,
)
from quiet_mode import quiet_mode_singleton
from config import (
    DEFAULT_GEMINI_MODEL,
    get_options,
    get_active_api_key,
)
from prompt_builder import build_live_history_turns, build_system_prompt, format_dialogue_context_block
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


async def handle_yandex_station_streamer(websocket, client_mac: str, reg_data: dict):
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
    Обрабатывает нативное WebSocket-подключение Яндекс Станции 2 (`porfiriy-stationd`):
    - В режиме покоя (`idle`) локальный openWakeWord на Станции слушает микрофон,
      а по WebSocket приходят только heartbeat и телеметрия (`ww_telemetry`) для мини-отладки в UI.
    - При локальной сработке вейкворда (`wake_word_detected`) открывается сессия Gemini Live API
      (`bidiGenerateContent`), принимается pre-roll + живой 16 kHz PCM голос.
    - Ответ 24 kHz PCM (либо короткий earcon: щелчок громкости / «тудун» умного дома)
      стримится обратно на Станцию для воспроизведения через ALSA `default` (`Master`).
    - Синхронизирует состояния (`idle`/`listening`/`thinking`/`speaking`) для LED-панели Станции.
    """
    import base64

    ha_api = ha_api_singleton
    dev_config = device_manager.get_device_config(client_mac)
    area_name = reg_data.get("area_name") or device_manager.get_device_area(client_mac)
    speaker_ip = reg_data.get("ip") or dev_config.get("ip") or ""

    logger.info(f"[YANDEX-WS] {client_mac} connected (porfiriy-stationd). ip={speaker_ip}")
    try:
        from station_health_watcher import station_health_watcher_singleton
        station_health_watcher_singleton.on_station_connected(client_mac, speaker_ip, name=reg_data.get("name") or "")
    except Exception:
        pass
    device_manager.set_device_state(client_mac, "idle")
    try:
        _sync_cfg = dict(device_manager.get_device_config(client_mac) or {})
        if _sync_cfg:
            await websocket.send(json.dumps({"type": "set_config", "config": _sync_cfg}))
            await websocket.send(json.dumps({"type": "set_volume", "level": 0.95}))
            logger.info(
                f"[YANDEX-WS] Synced full server config + fixed ALSA Music=95% to {client_mac} on connect "
                f"(thr={_sync_cfg.get('ww_threshold')}, pdm={_sync_cfg.get('pdm_gain')}, gain={_sync_cfg.get('mic_gain')})"
            )
    except Exception as e_sync:
        logger.warning(f"[YANDEX-WS] Failed to sync config on connect for {client_mac}: {e_sync}")

    session_active = False
    session_seq = 0
    audio_queue: Optional[asyncio.Queue] = None
    gemini_is_speaking = False
    utterance_chunks: list[bytes] = []
    utterance_saved = False
    session_task: Optional[asyncio.Task] = None
    eos_watchdog_task: Optional[asyncio.Task] = None
    no_eos_watchdog_task: Optional[asyncio.Task] = None
    gemini_responded = False
    no_eos_timed_out = False
    turn_eos_sent = False
    active_capture_id: Optional[str] = None
    active_capture_transcript: list[str] = []
    last_wake_ts: float = 0.0

    from ww_capture import ww_capture_store

    def _flush_utterance():
        nonlocal utterance_saved
        if not utterance_saved and utterance_chunks:
            utterance_saved = True
            device_manager.save_last_utterance(client_mac, b"".join(utterance_chunks))

    def _cancel_eos_watchdog():
        nonlocal eos_watchdog_task
        if eos_watchdog_task and not eos_watchdog_task.done():
            eos_watchdog_task.cancel()
        eos_watchdog_task = None

    def _cancel_no_eos_watchdog():
        nonlocal no_eos_watchdog_task
        if no_eos_watchdog_task and not no_eos_watchdog_task.done():
            no_eos_watchdog_task.cancel()
        no_eos_watchdog_task = None

    def _start_no_eos_watchdog(expected_sid: int):
        nonlocal no_eos_watchdog_task, no_eos_timed_out
        _cancel_no_eos_watchdog()
        dev_cfg_w = device_manager.get_device_config(client_mac)
        wait_s = max(30.0, float(dev_cfg_w.get("max_utterance_s", 20)) + 10.0)

        async def _no_eos_guard():
            nonlocal no_eos_timed_out
            try:
                await asyncio.sleep(wait_s)
                if (
                    expected_sid == session_seq
                    and session_active
                    and not gemini_responded
                    and session_task
                    and not session_task.done()
                ):
                    no_eos_timed_out = True
                    logger.warning(
                        f"[YANDEX-WS] No end_of_speech within {wait_s:.0f}s for {client_mac}; closing stalled session."
                    )
                    session_task.cancel()
            except asyncio.CancelledError:
                pass

        no_eos_watchdog_task = asyncio.create_task(_no_eos_guard())

    async def _send_json(payload: dict):
        try:
            await websocket.send(json.dumps(payload))
        except Exception:
            pass

    import contextlib
    import hashlib
    try:
        from presence_proxy import presence_proxy_singleton as _presence_proxy
    except ImportError:
        _presence_proxy = None
    _WARM_TTL_S = 240.0
    warm_lock = asyncio.Lock()
    warm_state: Dict[str, Any] = {
        "stack": None,
        "session": None,
        "prompt_hash": "",
        "model": "",
        "created_at": 0.0,
    }
    warm_task: Optional[asyncio.Task] = None
    warm_keeper_task: Optional[asyncio.Task] = None

    last_ambient_dbfs: Optional[float] = None

    def _should_keep_warm(opts_w: dict) -> bool:
        if quiet_mode_singleton and quiet_mode_singleton.is_active(opts_w):
            return False
        if _presence_proxy is not None and not _presence_proxy.is_anyone_home():
            return False
        return True

    async def _close_warm_session() -> None:
        async with warm_lock:
            st = warm_state.get("stack")
            warm_state["stack"] = None
            warm_state["session"] = None
            warm_state["prompt_hash"] = ""
            warm_state["model"] = ""
            warm_state["created_at"] = 0.0
            if st is not None:
                try:
                    await st.aclose()
                except Exception:
                    pass

    _DIALOGUE_INVITE_PHRASES = (
        "давай обсудим",
        "помоги разобраться",
        "давай поговорим",
        "давай поболтаем",
        "пообщаемся",
        "режим диалога",
        "не отключайся",
        "слушай дальше",
        "посоветуй пошагово",
    )
    _DIALOGUE_END_PHRASES = (
        "спасибо, всё",
        "спасибо всё",
        "на этом всё",
        "ладно, всё",
        "всё, спасибо",
        "хватит",
        "отбой",
        "заканчивай",
        "можешь отключаться",
        "выключайся",
        "умолкни",
        "до свидания",
        "спокойной ночи",
    )


    def _resolve_follow_up_mode(dev_cfg: Optional[dict]) -> str:
        cfg = dev_cfg or {}
        mode = str(cfg.get("follow_up_mode") or "").strip().lower()
        if mode in ("off", "invite", "always"):
            return mode
        if cfg.get("follow_up_enabled"):
            return "always"
        return "invite"


    def _build_station_ctx(has_history: bool = False, follow_up_mode: str = "invite") -> str:
        continuity_note = (
            "\n- Conversation Continuity: Prior turns from the last 5 minutes may appear in history. "
            "If the user continues that topic, answer seamlessly; if the user switches to a completely unrelated topic, answer the new request directly without forcing old context."
            if has_history
            else ""
        )
        invite_note = (
            "\n- Dialogue Mode (INVITE): After answering a standalone question or command, end cleanly WITHOUT asking chatty follow-up questions "
            "('Хотите узнать подробнее?', 'Чем ещё помочь?'). Call set_dialogue_mode(mode='conversation') ONLY if the user explicitly invites an ongoing discussion or multi-step help. "
            "Call set_dialogue_mode(mode='clarify_once') ONLY if you genuinely did not understand or need a specific missing detail to act. "
            "Call set_dialogue_mode(mode='end') when the user ends the dialogue."
            if follow_up_mode == "invite"
            else ""
        )
        return (
            "### HARDWARE & SATELLITE CONTEXT:\n"
            "- Device Type: Yandex Station 2 (Native Local openWakeWord + WebSocket Live Audio Stream).\n"
            "- Acoustic Input: Real-time 16kHz PCM stream directly from Station microphones (after DC-blocker & AEC).\n"
            "- Speech Directive: Output strictly spoken, natural Russian without markdown, bullets, or emojis."
            f"{continuity_note}"
            f"{invite_note}"
        )

    async def _prewarm_session(delay_s: float = 0.8) -> None:
        if delay_s > 0:
            await asyncio.sleep(delay_s)
        if session_active:
            return
        try:
            opts_w = get_options()
            if not _should_keep_warm(opts_w):
                await _close_warm_session()
                return
            api_key_w = get_active_api_key((opts_w.get("gemini_api_key") or "").strip())
            if not api_key_w:
                return
            dev_w = device_manager.get_device(client_mac)
            area_w = (dev_w or {}).get("area_name")
            fu_mode_w = _resolve_follow_up_mode(device_manager.get_device_config(client_mac))
            prompt_w = await build_system_prompt(
                opts_w, ha_api_singleton, dev=dev_w, area_name=area_w,
                mode="satellite", extra_context=_build_station_ctx(False, follow_up_mode=fu_mode_w),
                include_timestamp=False, compact_plugins=True,
            )
            p_hash = hashlib.sha256(prompt_w.encode("utf-8", "ignore")).hexdigest()[:16]
            model_w = str(opts_w.get("gemini_model") or DEFAULT_GEMINI_MODEL)
            async with warm_lock:
                if (
                    warm_state.get("session") is not None
                    and warm_state.get("prompt_hash") == p_hash
                    and warm_state.get("model") == model_w
                    and (time.monotonic() - float(warm_state.get("created_at") or 0.0)) < (_WARM_TTL_S - 30.0)
                ):
                    return
            await _close_warm_session()
            if session_active:
                return
            t0_w = time.monotonic()
            gc_w = GeminiProxyClient(
                api_key=api_key_w,
                system_prompt=prompt_w,
                ha_api=ha_api_singleton,
                voice_name=opts_w.get("voice_name", "Charon"),
                model=model_w,
                enable_google_search=opts_w.get("enable_google_search", True),
                vad_silence_duration_ms=int(opts_w.get("vad_silence_duration_ms", 600)),
                response_modalities=["AUDIO"],
                manual_vad=True,
            )
            stack_w = contextlib.AsyncExitStack()
            sess_w = await stack_w.enter_async_context(gc_w.connect())
            async with warm_lock:
                if session_active:
                    try:
                        await stack_w.aclose()
                    except Exception:
                        pass
                    return
                warm_state["stack"] = stack_w
                warm_state["session"] = sess_w
                warm_state["prompt_hash"] = p_hash
                warm_state["model"] = model_w
                warm_state["created_at"] = time.monotonic()
            logger.info(
                f"[YANDEX-WS] Pre-warmed Gemini Live session ready for {client_mac} "
                f"(prompt_chars={len(prompt_w)}, connect={time.monotonic() - t0_w:.2f}s)"
            )
        except asyncio.CancelledError:
            pass
        except Exception as e_w:
            logger.debug(f"[YANDEX-WS] Pre-warm skipped for {client_mac}: {e_w}")

    def _schedule_prewarm(delay_s: float = 0.8) -> None:
        nonlocal warm_task
        if warm_task and not warm_task.done():
            warm_task.cancel()
        warm_task = asyncio.create_task(_prewarm_session(delay_s))

    async def _warm_keeper_loop() -> None:
        try:
            while True:
                await asyncio.sleep(60.0)
                if session_active:
                    continue
                opts_k = get_options()
                if not _should_keep_warm(opts_k):
                    if warm_state.get("session") is not None:
                        await _close_warm_session()
                        logger.info(f"[YANDEX-WS] Closed warm session for {client_mac} (night quiet mode or nobody home)")
                    continue
                age = time.monotonic() - float(warm_state.get("created_at") or 0.0)
                if warm_state.get("session") is None or age >= (_WARM_TTL_S - 45.0):
                    await _prewarm_session(delay_s=0.0)
        except asyncio.CancelledError:
            pass
        except Exception as e_wk:
            logger.debug(f"[YANDEX-WS] Warm keeper loop note for {client_mac}: {e_wk}")

    # Сразу отправляем Станции актуальный конфиг (openWakeWord + DSP + LED + ночной порог если активен тихий режим)
    try:
        opts_init = get_options()
        init_cfg = dict(device_manager.get_device_config(client_mac))
        init_cfg["earcon_wake_preset"] = opts_init.get("earcon_wake_preset", "soft_chime")
        init_cfg["ww_threshold"] = quiet_mode_singleton.get_effective_ww_threshold(init_cfg, opts_init)
        await _send_json({"type": "set_config", "config": init_cfg})
        quiet_mode_singleton.record_pushed_threshold(client_mac, init_cfg["ww_threshold"])
    except Exception:
        pass
    _schedule_prewarm(0.8)
    warm_keeper_task = asyncio.create_task(_warm_keeper_loop())

    async def _run_gemini_session(my_sid: int):
        nonlocal session_active, audio_queue, gemini_is_speaking, gemini_responded
        options = get_options()
        quiet_active = quiet_mode_singleton.is_active(options)
        dev_cfg_init = device_manager.get_device_config(client_mac)
        turn_voice_gain = compute_ambient_gain(last_ambient_dbfs, dev_cfg_init, options, quiet_active)
        turn_discarded_silent = False
        session_active = True
        gemini_is_speaking = False
        gemini_responded = False
        device_manager.set_device_state(client_mac, "listening")
        await _send_json({"type": "state", "state": "listening"})

        # Опциональный мягкий сигнал активации «слушаю» (отключается или приглушается в тихом режиме)
        wake_preset = options.get("earcon_wake_preset", "soft_chime")
        if wake_preset and wake_preset != "none" and not (quiet_active and options.get("quiet_mode_mute_wake_earcon", True)):
            wake_vol = compute_earcon_volume(turn_voice_gain, dev_cfg_init, options, quiet_active, base_mult=0.65)
            if wake_vol > 0.0:
                wake_pcm = get_earcon_pcm("wake", wake_preset, sample_rate=24000, volume=wake_vol)
                if wake_pcm:
                    try:
                        await websocket.send(wake_pcm)
                    except Exception:
                        pass

        api_key_str = (options.get("gemini_api_key") or "").strip()
        api_key = get_active_api_key(api_key_str)
        if not api_key:
            logger.error("[YANDEX-WS] Gemini API key missing, cannot start session.")
            session_active = False
            device_manager.set_device_state(client_mac, "idle")
            await _send_json({"type": "state", "state": "idle"})
            _schedule_prewarm(1.0)
            return

        recent_voice_msgs = db_singleton.get_recent_dialogue(
            channel="station",
            scope_id=client_mac,
            limit=6,
            ttl_seconds=300,
        )
        fu_mode_cur = _resolve_follow_up_mode(device_manager.get_device_config(client_mac))
        station_ctx = _build_station_ctx(bool(recent_voice_msgs), follow_up_mode=fu_mode_cur)
        t_start = time.monotonic()
        full_prompt = await build_system_prompt(
            options,
            ha_api,
            dev=device_manager.get_device(client_mac),
            area_name=area_name,
            mode="satellite",
            extra_context=station_ctx,
            include_timestamp=False,
            compact_plugins=True,
        )
        t_prompt = time.monotonic() - t_start

        vad_silence = int(options.get("vad_silence_duration_ms", 600))
        primary_model = options.get("gemini_model", DEFAULT_GEMINI_MODEL)
        fallback_model = str(options.get("gemini_fallback_model") or "").strip()

        def _make_station_gemini(
            prompt_str: str,
            model_override: Optional[str] = None,
            thinking_level: Optional[str] = None,
        ) -> GeminiProxyClient:
            return GeminiProxyClient(
                api_key=api_key,
                system_prompt=prompt_str,
                ha_api=ha_api,
                voice_name=options.get("voice_name", "Charon"),
                model=model_override or primary_model,
                enable_google_search=options.get("enable_google_search", True),
                vad_silence_duration_ms=vad_silence,
                response_modalities=["AUDIO"],
                manual_vad=True,
                thinking_level=thinking_level,
            )

        pcm_response_chunks = []
        turn_state = {
            "tool_executed": False,
            "playback_changed": False,
            "volume_changed": False,
            "simple_smarthome_executed": False,
            "earcon_played": False,
            "speaker": None,
            "dialogue_mode_cmd": None,
        }

        def _persist_station_turn(u_txt: str, b_txt: str, is_eph: bool, suppressed: bool) -> None:
            if suppressed or "[silence]" in (b_txt or "").lower():
                return
            clean_u = (u_txt or "").strip()
            clean_b = (b_txt or "").strip()
            if not clean_b and is_eph:
                clean_b = "[Команда умного дома]"
            if clean_u:
                db_singleton.save_dialogue_message(
                    channel="station",
                    scope_id=client_mac,
                    role="user",
                    text=clean_u,
                    is_ephemeral=is_eph,
                )
            if clean_b:
                db_singleton.save_dialogue_message(
                    channel="station",
                    scope_id=client_mac,
                    role="model",
                    sender_name="Порфирий",
                    text=clean_b,
                    is_ephemeral=is_eph,
                )

        thinking_filler_task: Optional[asyncio.Task] = None
        thinking_filler_started = False
        thinking_filler_played = False

        async def _play_thinking_filler_now() -> None:
            nonlocal thinking_filler_played
            if (
                thinking_filler_played
                or not session_active
                or gemini_is_speaking
                or turn_state.get("earcon_played")
                or quiet_active
                or turn_voice_gain <= 0.0
                or turn_discarded_silent
            ):
                return
            phrase = phrase_manager.get_phrase("thinking")
            if phrase:
                thinking_filler_played = True
                await phrase_manager.play_phrase(
                    websocket,
                    phrase,
                    volume=turn_voice_gain,
                    cancel_check=lambda: (
                        gemini_is_speaking
                        or not session_active
                        or bool(turn_state.get("earcon_played"))
                    ),
                    send_speaking_event=False,
                )

        def _start_thinking_filler() -> None:
            nonlocal thinking_filler_task, thinking_filler_started
            if thinking_filler_started or thinking_filler_played:
                return
            thinking_filler_started = True
            delay_s = float(options.get("thinking_timeout_s", 2.5) or 2.5)
            if delay_s <= 0:
                return

            async def _filler():
                try:
                    await asyncio.sleep(delay_s)
                    if not thinking_filler_played and session_active and not gemini_is_speaking and not turn_state.get("earcon_played") and not quiet_active and turn_voice_gain > 0.0 and not turn_discarded_silent:
                        logger.info(
                            f"[YANDEX-WS] Response wait > {delay_s:.1f}s ({client_mac}): playing thinking filler..."
                        )
                        await _play_thinking_filler_now()
                except asyncio.CancelledError:
                    pass
                except Exception as ex_f:
                    logger.debug(f"[YANDEX-WS] Thinking filler error: {ex_f}")

            thinking_filler_task = asyncio.create_task(_filler())

        async def _stop_thinking_filler() -> None:
            nonlocal thinking_filler_task
            t = thinking_filler_task
            thinking_filler_task = None
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass

        async def _run_single_attempt(
            replay_chunks: Optional[list[bytes]] = None,
            use_native_turns: bool = True,
            model_override: Optional[str] = None,
        ) -> bool:
            """Выполняет сессию Gemini Live (1 ход + до 4 follow-up ходов, если Порфирий задал вопрос)."""
            nonlocal gemini_is_speaking, gemini_responded, utterance_saved, turn_voice_gain, turn_discarded_silent, thinking_filler_started, thinking_filler_played
            attempt_responded = False

            eff_prompt = full_prompt
            if not use_native_turns and recent_voice_msgs:
                fb_hist = format_dialogue_context_block(
                    recent_voice_msgs,
                    header="### RECENT VOICE CONVERSATION (last 5 min):",
                )
                if fb_hist:
                    eff_prompt = f"{full_prompt}\n\n{fb_hist}"

            t_conn = time.monotonic()
            tag = "[RETRY] " if replay_chunks is not None else ""
            cur_model = str(model_override or options.get("gemini_model") or DEFAULT_GEMINI_MODEL)
            cur_hash = hashlib.sha256(eff_prompt.encode("utf-8", "ignore")).hexdigest()[:16]
            warm_stack_used = None
            warm_sess_used = None
            if replay_chunks is None and model_override is None and use_native_turns:
                async with warm_lock:
                    if (
                        warm_state.get("session") is not None
                        and warm_state.get("model") == cur_model
                        and warm_state.get("prompt_hash") == cur_hash
                        and (time.monotonic() - float(warm_state.get("created_at") or 0.0)) < _WARM_TTL_S
                    ):
                        warm_stack_used = warm_state["stack"]
                        warm_sess_used = warm_state["session"]
                        warm_state["stack"] = None
                        warm_state["session"] = None
                        warm_state["prompt_hash"] = ""
                        warm_state["model"] = ""
                        warm_state["created_at"] = 0.0

            sess_stack = contextlib.AsyncExitStack()
            try:
                if warm_sess_used is not None and warm_stack_used is not None:
                    session = warm_sess_used
                    sess_stack.push_async_callback(warm_stack_used.aclose)
                    conn_mode = "WARM"
                else:
                    gemini_client = _make_station_gemini(eff_prompt, model_override=model_override)
                    session = await sess_stack.enter_async_context(gemini_client.connect())
                    conn_mode = "COLD"
                q_backlog = len(replay_chunks) if replay_chunks is not None else (audio_queue.qsize() if audio_queue else 0)
                logger.info(
                    f"[YANDEX-WS] {tag}Gemini connected [{conn_mode}] for {client_mac} "
                    f"(prompt={t_prompt:.2f}s, prompt_chars={len(eff_prompt)}, connect={time.monotonic() - t_conn:.2f}s, backlog={q_backlog} chunks, hist={len(recent_voice_msgs)})"
                )

                active_model = cur_model
                active_thinking_level: Optional[str] = None
                dialogue_model = str(options.get("gemini_dialogue_model") or "").strip()
                dialogue_thinking_level = str(options.get("gemini_dialogue_thinking_level") or "low").strip().lower()
                if dialogue_thinking_level not in ("low", "medium", "high"):
                    dialogue_thinking_level = "low"
                switched_to_dialogue_model = False
                pending_handover_history: Optional[list] = None
                dialogue_conversation_active = False
                for turn_idx in range(20):
                    turn_responded = False
                    turn_should_follow_up = False
                    turn_discarded_silent = False
                    eos_sent_event = asyncio.Event()
                    turn_input_parts: list[str] = []
                    output_text_parts: list[str] = []
                    turn_eos_sent = False
                    quiet_audio_buf: list[bytes] = []
                    quiet_audio_flushed = False
                    quiet_suppressed = False
                    had_input_speech = False
                    for k in turn_state:
                        turn_state[k] = None if k in ("speaker", "dialogue_mode_cmd") else False

                    async def _stream_turn_audio():
                        nonlocal turn_voice_gain, turn_discarded_silent, pending_handover_history, turn_eos_sent
                        turn_pcm_parts: list[bytes] = []
                        try:
                            if replay_chunks is not None and turn_idx == 0:
                                turn_pcm_parts = [c for c in replay_chunks if c]
                            else:
                                dev_cfg_vp = device_manager.get_device_config(client_mac)
                                vp_cutoff_on = bool(dev_cfg_vp.get("eos_voiceprint_cutoff_enabled", False))
                                vp_singleton = None
                                if vp_cutoff_on:
                                    try:
                                        from voiceprint import voiceprint_singleton as _vp_s
                                        if _vp_s.has_enrolled_users() and _vp_s.is_model_ready():
                                            vp_singleton = _vp_s
                                    except Exception:
                                        vp_singleton = None
                                total_pcm_bytes = 0
                                vp_last_check_bytes = 0
                                vp_owner_confirmed = False
                                vp_owner_uid = ""
                                vp_foreign_streak = 0

                                while session_active:
                                    chunk = await audio_queue.get()
                                    if chunk is None:
                                        return
                                    if chunk == "__ACTIVITY_END__":
                                        break
                                    if gemini_is_speaking or not chunk:
                                        continue
                                    turn_pcm_parts.append(chunk)
                                    total_pcm_bytes += len(chunk)

                                    if vp_singleton is not None and total_pcm_bytes >= 32000 and (total_pcm_bytes - vp_last_check_bytes) >= 12800:
                                        vp_last_check_bytes = total_pcm_bytes
                                        if not vp_owner_confirmed:
                                            try:
                                                vp_h = await asyncio.to_thread(vp_singleton.identify, b"".join(turn_pcm_parts))
                                                if vp_h.get("confident") or float(vp_h.get("score") or 0.0) >= 0.42:
                                                    vp_owner_confirmed = True
                                                    vp_owner_uid = str(vp_h.get("user_id") or "")
                                            except Exception:
                                                pass
                                        elif total_pcm_bytes >= 51200:
                                            # Собираем хвост 1.0с (32000 байт @ 16кГц)
                                            tail_buf = bytearray()
                                            for c_part in reversed(turn_pcm_parts):
                                                tail_buf[:0] = c_part
                                                if len(tail_buf) >= 32000:
                                                    break
                                            tail_pcm = bytes(tail_buf[-32000:])
                                            if measure_speech_dbfs(tail_pcm, sample_rate=16000) >= -44.0:
                                                try:
                                                    vp_t = await asyncio.to_thread(vp_singleton.identify, tail_pcm)
                                                    t_score = float(vp_t.get("score") or 0.0)
                                                    t_reason = str(vp_t.get("reason") or "")
                                                    if (
                                                        t_reason not in ("no_profiles", "no_valid_profiles", "too_short_or_quiet")
                                                        and not vp_t.get("confident")
                                                        and t_score < 0.35
                                                    ):
                                                        vp_foreign_streak += 1
                                                    else:
                                                        vp_foreign_streak = 0
                                                except Exception:
                                                    vp_foreign_streak = 0

                                                if vp_foreign_streak >= 2:
                                                    # Обрезаем 0.8с чужого хвоста (сохраняя минимум 1.0с начала)
                                                    joined_pcm = b"".join(turn_pcm_parts)
                                                    trim_len = max(32000, len(joined_pcm) - 25600)
                                                    turn_pcm_parts = [joined_pcm[:trim_len]]
                                                    turn_eos_sent = True
                                                    logger.info(
                                                        f"[YANDEX-WS] Voiceprint TV cutoff triggered for {client_mac} "
                                                        f"(owner={vp_owner_uid}, tail_score={t_score:.3f}, trimmed=0.8s)"
                                                    )
                                                    _cancel_no_eos_watchdog()
                                                    device_manager.set_device_state(client_mac, "thinking")
                                                    await _send_json({"type": "force_eos"})
                                                    try:
                                                        opts_eos = get_options()
                                                        if opts_eos.get("earcon_eos_enabled", True) and not quiet_mode_singleton.is_active(opts_eos):
                                                            eos_speech_dbfs = measure_speech_dbfs(turn_pcm_parts[0], sample_rate=16000)
                                                            eos_base = compute_response_voice_gain(
                                                                eos_speech_dbfs, dev_cfg_vp, opts_eos, False, ambient_dbfs=last_ambient_dbfs
                                                            )
                                                            eos_vol = compute_earcon_volume(eos_base, dev_cfg_vp, opts_eos, False, base_mult=0.85)
                                                            eos_pcm = get_earcon_pcm(
                                                                "eos",
                                                                opts_eos.get("earcon_eos_preset", "google_done"),
                                                                sample_rate=24000,
                                                                volume=eos_vol,
                                                            )
                                                            if eos_pcm:
                                                                await websocket.send(eos_pcm)
                                                    except Exception:
                                                        pass
                                                    break

                            if not turn_pcm_parts:
                                return

                            raw_turn_pcm = b"".join(turn_pcm_parts)
                            dur_s = len(raw_turn_pcm) / 32000.0
                            speech_dbfs = measure_speech_dbfs(raw_turn_pcm, sample_rate=16000)
                            q_sil = float(options.get("quiet_mode_silence_dbfs", -42.0))
                            sil_limit = q_sil if quiet_active else min(-46.0, q_sil - 4.0)
                            if dur_s < 0.35 or speech_dbfs < sil_limit:
                                logger.info(
                                    f"[YANDEX-WS] Ignored silent/short utterance "
                                    f"(dur={dur_s:.2f}s, speech={speech_dbfs:.1f}dBFS < {sil_limit:.1f}dBFS, quiet={quiet_active})"
                                )
                                turn_discarded_silent = True
                                try:
                                    recv_task.cancel()
                                except Exception:
                                    pass
                                return

                            dev_cfg_now = device_manager.get_device_config(client_mac)
                            turn_voice_gain = compute_response_voice_gain(
                                speech_dbfs, dev_cfg_now, options, quiet_active, ambient_dbfs=last_ambient_dbfs
                            )
                            logger.info(
                                f"[YANDEX-WS] Voice gain: speech={speech_dbfs:.1f}dBFS "
                                f"adaptive={bool(dev_cfg_now.get('adaptive_volume_enabled'))}/{dev_cfg_now.get('adaptive_volume_mode', 'medium')} "
                                f"quiet={quiet_active} -> {turn_voice_gain:.2f}"
                            )

                            wav_turn = pcm16_to_wav(raw_turn_pcm, sample_rate=16000)
                            _ru_days = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
                            now_dt = datetime.datetime.now()
                            now_ts = f"{now_dt.strftime('%Y-%m-%d %H:%M:%S')} ({_ru_days[now_dt.weekday()]})"
                            cur_parts = [
                                types.Part.from_text(text=f"[Текущее местное время: {now_ts}]"),
                                types.Part.from_bytes(data=wav_turn, mime_type="audio/wav"),
                            ]
                            try:
                                from voiceprint import voiceprint_singleton
                                if voiceprint_singleton.has_enrolled_users() and voiceprint_singleton.is_model_ready():
                                    vp = await asyncio.to_thread(voiceprint_singleton.identify, raw_turn_pcm)
                                    if vp.get("confident") and vp.get("user_id"):
                                        u_obj = db_singleton.get_user(vp["user_id"])
                                        if u_obj:
                                            turn_state["speaker"] = {
                                                "user_id": u_obj["id"],
                                                "user_name": u_obj["name"],
                                                "gender": u_obj.get("gender", "unknown"),
                                                "score": vp.get("score", 0.0),
                                                "confident": True,
                                            }
                                            g_raw = str(u_obj.get("gender") or "unknown").lower()
                                            g_ru = "мужской род" if g_raw == "male" else ("женский род" if g_raw == "female" else "род не уточнён")
                                            try:
                                                from cluster_manager import cluster_manager_singleton
                                                cluster_manager_singleton.touch_user_presence(u_obj["id"], source="voiceprint")
                                            except Exception:
                                                pass
                                            cur_parts.insert(0, types.Part.from_text(
                                                text=f"[Спикер опознан по голосу: {u_obj['name']} ({g_ru}). Обращайся естественно по имени в нужном роде.]"
                                            ))
                                    if not turn_state.get("speaker"):
                                        turn_state["speaker"] = {"confident": False, "score": vp.get("score", 0.0)}
                                        cur_parts.insert(0, types.Part.from_text(
                                            text="[Спикер не опознан по голосу: общайся в полном фирменном стиле Порфирия (ирония, сарказм, обращения), только без угадывания имени и без мата.]"
                                        ))
                                    logger.info(f"[VOICEPRINT] Station speaker (WAV) for {client_mac}: {turn_state['speaker']}")
                                    if turn_idx > 0 and bool(dev_cfg_now.get("follow_up_voiceprint_filter", False)):
                                        vp_reason = str(vp.get("reason") or "")
                                        vp_score = float(vp.get("score") or 0.0)
                                        if (
                                            vp_reason not in ("no_profiles", "no_valid_profiles", "too_short_or_quiet")
                                            and not vp.get("confident")
                                            and vp_score < 0.50
                                        ):
                                            logger.info(
                                                f"[YANDEX-WS] Follow-up turn {turn_idx + 1} dropped by Voiceprint TV filter "
                                                f"(score={vp_score:.3f} < 0.50, dur={dur_s:.2f}s) ({client_mac})"
                                            )
                                            turn_discarded_silent = True
                                            try:
                                                recv_task.cancel()
                                            except Exception:
                                                pass
                                            return
                            except Exception as e_vp:
                                logger.debug(f"[VOICEPRINT] Station WAV identify note: {e_vp}")
                            cur_content = types.Content(
                                role="user",
                                parts=cur_parts,
                            )
                            if pending_handover_history is not None:
                                turns_payload = (
                                    build_live_history_turns(pending_handover_history, cur_content)
                                    if pending_handover_history
                                    else [cur_content]
                                )
                                pending_handover_history = None
                            elif turn_idx == 0 and use_native_turns and recent_voice_msgs:
                                turns_payload = build_live_history_turns(recent_voice_msgs, cur_content)
                            else:
                                turns_payload = [cur_content]
                            await session.send_client_content(
                                turns=turns_payload,
                                turn_complete=True,
                            )
                            eos_sent_event.set()
                            logger.info(
                                f"[YANDEX-WS] {tag}Sent atomic WAV turn_complete=True "
                                f"(turn={turn_idx + 1}, {len(wav_turn)} bytes, {dur_s:.2f}s, turns={len(turns_payload)}) ({client_mac})"
                            )
                        except asyncio.CancelledError:
                            pass
                        except Exception as e_stream:
                            logger.warning(f"[YANDEX-WS] Mic stream worker error for {client_mac}: {e_stream}")

                    async def _receive_turn():
                        nonlocal gemini_is_speaking, gemini_responded, attempt_responded, turn_responded, turn_should_follow_up, dialogue_conversation_active
                        nonlocal quiet_audio_flushed, quiet_suppressed, had_input_speech
                        rx_count = 0
                        waiting_for_tool_reply = False
                        turn_done = False
                        empty_tool_waits = 0
                        while not turn_done:
                            got_any = False
                            async for response in session.receive():
                                got_any = True
                                empty_tool_waits = 0
                                rx_count += 1
                                sc = response.server_content
                                if rx_count <= 6 or (sc and (getattr(sc, "turn_complete", False) or getattr(sc, "generation_complete", False))):
                                    sc_flags = []
                                    if sc:
                                        if getattr(sc, "model_turn", None):
                                            p_kinds = [
                                                ("audio" if getattr(p, "inline_data", None) else ("thought" if getattr(p, "thought", False) else ("text" if getattr(p, "text", None) else "other")))
                                                for p in (sc.model_turn.parts or [])
                                            ]
                                            sc_flags.append(f"model_turn({','.join(p_kinds)})")
                                        if getattr(sc, "turn_complete", False):
                                            sc_flags.append("turn_complete")
                                        if getattr(sc, "generation_complete", False):
                                            sc_flags.append("generation_complete")
                                        if getattr(sc, "input_transcription", None):
                                            sc_flags.append("in_tr")
                                        if getattr(sc, "output_transcription", None):
                                            sc_flags.append("out_tr")
                                    logger.info(
                                        f"[YANDEX-WS] T{turn_idx + 1}/RX#{rx_count}: "
                                        f"tool={bool(response.tool_call)} sc=[{','.join(sc_flags)}] "
                                        f"go_away={bool(getattr(response, 'go_away', None))}"
                                    )

                                if response.tool_call:
                                    gemini_responded = True
                                    attempt_responded = True
                                    turn_responded = True
                                    _cancel_eos_watchdog()
                                    _cancel_no_eos_watchdog()
                                    _flush_utterance()
                                    _fc_list = list(getattr(response.tool_call, "function_calls", None) or [])
                                    _fc_summary = ", ".join(
                                        f"{getattr(fc, 'name', '?')}({json.dumps(dict(getattr(fc, 'args', None) or {}), ensure_ascii=False, default=str)})"
                                        for fc in _fc_list
                                    )
                                    logger.info(f"[YANDEX-WS] Tool Call from Gemini: [{_fc_summary}]")
                                    device_manager.set_device_state(client_mac, "working")
                                    await _send_json({"type": "state", "state": "working"})

                                    async def _station_on_tool_call(t_name: str, _t_args: dict):
                                        if (
                                            t_name in ("web_search", "ask_big_model", "compare_prices", "cian_search", "cian_card", "mail_search", "inspect_camera")
                                            or t_name.startswith(("yandex_maps_", "kinowatch_", "search_"))
                                        ):
                                            await _stop_thinking_filler()
                                            asyncio.create_task(_play_thinking_filler_now())

                                    from kernel import porfiriy_kernel_singleton
                                    await porfiriy_kernel_singleton.execute_live_tool_batch(
                                        session,
                                        list(response.tool_call.function_calls or []),
                                        options,
                                        tool_executor=tool_executor,
                                        device=device_manager.get_device(client_mac),
                                        turn_state=turn_state,
                                        on_progress=None,
                                        on_tool_call=_station_on_tool_call,
                                        tag="YANDEX-WS",
                                    )
                                    device_manager.set_device_state(client_mac, "thinking")
                                    await _send_json({"type": "state", "state": "thinking"})
                                    waiting_for_tool_reply = True

                                    # Тихое подтверждение earcon для громкости и простого УД — сразу закрываем сессию (без follow-up)
                                    earcon_cat = None
                                    earcon_preset = None
                                    if turn_state.get("volume_changed") and options.get("earcon_volume_enabled", True):
                                        earcon_cat = "volume"
                                        earcon_preset = options.get("earcon_volume_preset", "alice_click")
                                    elif turn_state.get("simple_smarthome_executed") and options.get("earcon_smarthome_enabled", True):
                                        earcon_cat = "smarthome"
                                        earcon_preset = options.get("earcon_smarthome_preset", "marimba_tudun")

                                    if earcon_cat and earcon_preset:
                                        if turn_voice_gain <= 0.0:
                                            turn_state["earcon_played"] = True
                                            logger.info(f"[YANDEX-WS] Silent night execution ({earcon_cat}), volume=0")
                                            _persist_station_turn("".join(turn_input_parts), "", True, quiet_suppressed)
                                            gemini_is_speaking = False
                                            turn_should_follow_up = False
                                            await _send_json({"type": "turn_complete"})
                                            turn_done = True
                                            break
                                        dev_cfg_ear = device_manager.get_device_config(client_mac)
                                        earcon_vol = compute_earcon_volume(turn_voice_gain, dev_cfg_ear, options, quiet_active)
                                        earcon_pcm = get_earcon_pcm(earcon_cat, earcon_preset, sample_rate=24000, volume=earcon_vol)
                                        if earcon_pcm:
                                            gemini_is_speaking = True
                                            turn_state["earcon_played"] = True
                                            await _stop_thinking_filler()
                                            pcm_response_chunks.append(earcon_pcm)
                                            try:
                                                await websocket.send(earcon_pcm)
                                            except Exception:
                                                pass
                                            logger.info(f"[YANDEX-WS] Played earcon {earcon_cat}/{earcon_preset} (vol={turn_voice_gain:.2f}) instead of voice reply")
                                            _persist_station_turn("".join(turn_input_parts), "", True, quiet_suppressed)
                                            gemini_is_speaking = False
                                            turn_should_follow_up = False
                                            await _send_json({"type": "turn_complete"})
                                            turn_done = True
                                            break
                                    if turn_state.get("dialogue_mode_cmd") == "end" and (
                                        gemini_is_speaking or bool("".join(output_text_parts).strip())
                                    ):
                                        _persist_station_turn(
                                            "".join(turn_input_parts),
                                            "".join(output_text_parts).strip(),
                                            False,
                                            quiet_suppressed,
                                        )
                                        dialogue_conversation_active = False
                                        gemini_is_speaking = False
                                        turn_should_follow_up = False
                                        logger.info(
                                            f"[YANDEX-WS] Dialogue ended after spoken farewell; "
                                            f"closing turn without duplicate reply on {client_mac}."
                                        )
                                        await _send_json({"type": "turn_complete"})
                                        turn_done = True
                                        break
                                    continue

                                if sc:
                                    if getattr(sc, "input_transcription", None) and getattr(sc.input_transcription, "text", None):
                                        attempt_responded = True
                                        turn_responded = True
                                        in_txt = sc.input_transcription.text
                                        turn_input_parts.append(in_txt)
                                        if in_txt.strip():
                                            had_input_speech = True
                                        if active_capture_id and turn_idx == 0:
                                            active_capture_transcript.append(in_txt)
                                            ww_capture_store.update_outcome(
                                                active_capture_id,
                                                "speech",
                                                "".join(active_capture_transcript).strip(),
                                            )
                                        logger.info(f"[YANDEX-WS] User Speech Recognized ({client_mac}): {in_txt}")
                                    if getattr(sc, "output_transcription", None) and getattr(sc.output_transcription, "text", None):
                                        waiting_for_tool_reply = False
                                        out_txt = sc.output_transcription.text
                                        output_text_parts.append(out_txt)
                                        joined_low = "".join(output_text_parts).strip().lower()
                                        if "[silence]" in joined_low or (quiet_active and not had_input_speech and joined_low in ("pong", "pong.")):
                                            quiet_suppressed = True
                                            quiet_audio_buf.clear()
                                        logger.info(f"[YANDEX-WS] Gemini Speech ({client_mac}): {out_txt}")

                                if sc and sc.model_turn:
                                    parts_list = sc.model_turn.parts or []
                                    has_audio = any(getattr(p, "inline_data", None) and p.inline_data.data for p in parts_list)
                                    has_text = any(getattr(p, "text", None) and not getattr(p, "thought", False) for p in parts_list)
                                    if has_audio or has_text:
                                        waiting_for_tool_reply = False
                                    gemini_responded = True
                                    attempt_responded = True
                                    turn_responded = True
                                    _cancel_eos_watchdog()
                                    _cancel_no_eos_watchdog()
                                    _flush_utterance()
                                    if turn_voice_gain > 0.0 and not quiet_suppressed:
                                        for part in parts_list:
                                            if part.inline_data and part.inline_data.data:
                                                chunk = part.inline_data.data
                                                out_chunk = scale_pcm16(chunk, turn_voice_gain) if turn_voice_gain < 0.99 else chunk
                                                if quiet_active and not quiet_audio_flushed:
                                                    quiet_audio_buf.append(out_chunk)
                                                    joined_tr = "".join(output_text_parts).strip()
                                                    if (
                                                        (len(joined_tr) >= 10 and "[silence]" not in joined_tr.lower() and joined_tr.lower() not in ("pong", "pong."))
                                                        or (len(quiet_audio_buf) >= 10 and (had_input_speech or turn_state.get("tool_executed")))
                                                    ):
                                                        if not gemini_is_speaking:
                                                            gemini_is_speaking = True
                                                            await _stop_thinking_filler()
                                                            device_manager.set_device_state(client_mac, "speaking")
                                                            await _send_json({"type": "state", "state": "speaking"})
                                                        for b_ch in quiet_audio_buf:
                                                            pcm_response_chunks.append(b_ch)
                                                            try:
                                                                await websocket.send(b_ch)
                                                            except Exception:
                                                                pass
                                                        quiet_audio_buf.clear()
                                                        quiet_audio_flushed = True
                                                else:
                                                    if not gemini_is_speaking:
                                                        gemini_is_speaking = True
                                                        await _stop_thinking_filler()
                                                        device_manager.set_device_state(client_mac, "speaking")
                                                        await _send_json({"type": "state", "state": "speaking"})
                                                    pcm_response_chunks.append(out_chunk)
                                                    try:
                                                        await websocket.send(out_chunk)
                                                    except Exception:
                                                        pass

                                in_progress = bool(
                                    sc and "IN_PROGRESS" in str(getattr(sc, "interaction_status", "") or "").upper()
                                )
                                is_turn_done = bool(sc and getattr(sc, "turn_complete", False) and not in_progress and not waiting_for_tool_reply)
                                is_gen_done = bool(sc and getattr(sc, "generation_complete", False) and (gemini_is_speaking or bool(quiet_audio_buf)) and not in_progress and not waiting_for_tool_reply)
                                if is_turn_done or is_gen_done:
                                    full_reply = "".join(output_text_parts).strip()
                                    low_reply = full_reply.lower()
                                    if quiet_active and quiet_audio_buf and not quiet_audio_flushed:
                                        should_play_quiet = (
                                            not quiet_suppressed
                                            and "[silence]" not in low_reply
                                            and low_reply not in ("", "pong", "pong.")
                                            and (had_input_speech or turn_state.get("tool_executed"))
                                        )
                                        if should_play_quiet:
                                            if not gemini_is_speaking:
                                                gemini_is_speaking = True
                                                await _stop_thinking_filler()
                                                device_manager.set_device_state(client_mac, "speaking")
                                                await _send_json({"type": "state", "state": "speaking"})
                                            for b_ch in quiet_audio_buf:
                                                pcm_response_chunks.append(b_ch)
                                                try:
                                                    await websocket.send(b_ch)
                                                except Exception:
                                                    pass
                                            quiet_audio_flushed = True
                                        else:
                                            logger.info(f"[YANDEX-WS] Suppressed quiet-mode hallucination/noise reply: '{full_reply}'")
                                        quiet_audio_buf.clear()

                                    is_dismissal = any(
                                        kw in low_reply
                                        for kw in (
                                            "умолкаю", "замолкаю", "молчу", "до свидания",
                                            "спокойной ночи", "отключаюсь", "выключаюсь", "отбой",
                                        )
                                    )
                                    dev_cfg_now = device_manager.get_device_config(client_mac)
                                    follow_up_mode = _resolve_follow_up_mode(dev_cfg_now)
                                    user_txt_low = "".join(turn_input_parts).strip().lower()
                                    dm_cmd = turn_state.get("dialogue_mode_cmd")
                                    invite_hit = any(p in user_txt_low for p in _DIALOGUE_INVITE_PHRASES)
                                    user_dismissal = any(p in user_txt_low for p in _DIALOGUE_END_PHRASES)

                                    if is_dismissal or user_dismissal or dm_cmd == "end":
                                        dialogue_conversation_active = False
                                    elif dm_cmd == "conversation" or invite_hit:
                                        dialogue_conversation_active = True

                                    common_ok = (
                                        not turn_state.get("earcon_played")
                                        and bool(full_reply)
                                        and not quiet_suppressed
                                        and "[silence]" not in low_reply
                                        and not is_dismissal
                                        and not user_dismissal
                                        and dm_cmd != "end"
                                    )
                                    follow_up_reason = ""
                                    follow_up_timeout_s = 5.0
                                    if follow_up_mode == "always":
                                        wants_follow_up = common_ok and turn_idx < 4
                                        follow_up_reason = "always"
                                        follow_up_timeout_s = 5.0
                                    elif follow_up_mode == "invite":
                                        if dialogue_conversation_active:
                                            wants_follow_up = common_ok and turn_idx < 19
                                            follow_up_reason = "conversation"
                                            follow_up_timeout_s = 7.0
                                        elif dm_cmd == "clarify_once":
                                            wants_follow_up = common_ok and turn_idx < 4
                                            follow_up_reason = "clarify_once"
                                            follow_up_timeout_s = 5.5
                                        else:
                                            wants_follow_up = False
                                    else:
                                        wants_follow_up = False
                                    # Если нужен follow-up в той же сессии, дожидаемся реального turn_complete
                                    # (чтобы SDK корректно завершил генератор перед следующим ходом).
                                    if wants_follow_up and not is_turn_done:
                                        continue

                                    is_eph = bool(
                                        turn_state.get("earcon_played")
                                        or turn_state.get("simple_smarthome_executed")
                                        or turn_state.get("volume_changed")
                                    )
                                    _persist_station_turn("".join(turn_input_parts), full_reply, is_eph, quiet_suppressed)

                                    gemini_is_speaking = False
                                    if wants_follow_up:
                                        turn_should_follow_up = True
                                        logger.info(
                                            f"[YANDEX-WS] Voice reply finished ('{full_reply[-40:]}'); "
                                            f"opening {follow_up_timeout_s:.1f}s follow-up window ({follow_up_reason}) on {client_mac}."
                                        )
                                        await _send_json({"type": "follow_up", "timeout_s": follow_up_timeout_s})
                                    else:
                                        turn_should_follow_up = False
                                        logger.info(f"[YANDEX-WS] Gemini turn {turn_idx + 1} complete for {client_mac}.")
                                        await _send_json({"type": "turn_complete"})
                                    turn_done = True
                                    break
                            if not turn_done:
                                if not got_any:
                                    if waiting_for_tool_reply and empty_tool_waits < 3:
                                        empty_tool_waits += 1
                                        await asyncio.sleep(0.05)
                                        continue
                                    break
                                if not waiting_for_tool_reply:
                                    break

                    sender_task = asyncio.create_task(_stream_turn_audio())
                    recv_task = asyncio.create_task(_receive_turn())
                    stall_task = None

                    async def _stall_guard():
                        await eos_sent_event.wait()
                        if "extended-thinking" in (active_model or "").lower():
                            stall_timeout_s = {"low": 18.0, "medium": 25.0, "high": 35.0}.get(
                                active_thinking_level or "low", 18.0
                            )
                        else:
                            stall_timeout_s = 6.0 if (replay_chunks is None and turn_idx == 0) else 8.0
                        await asyncio.sleep(stall_timeout_s)
                        if not turn_responded and not recv_task.done():
                            logger.warning(f"[YANDEX-WS] {tag}Gemini stalled after ActivityEnd (T{turn_idx + 1}) for {client_mac}; aborting attempt.")
                            recv_task.cancel()

                    stall_task = asyncio.create_task(_stall_guard())
                    try:
                        await asyncio.wait_for(recv_task, timeout=90.0)
                    except asyncio.CancelledError:
                        if turn_discarded_silent:
                            return True
                        if not session_active or no_eos_timed_out:
                            raise
                        if not turn_responded and replay_chunks is None and turn_idx == 0:
                            return False
                        raise
                    finally:
                        if stall_task and not stall_task.done():
                            stall_task.cancel()
                        if sender_task and not sender_task.done():
                            sender_task.cancel()
                        if recv_task and not recv_task.done():
                            recv_task.cancel()

                    if turn_discarded_silent or not turn_should_follow_up:
                        break

                    # Готовим буфер для следующего хода (follow-up) в этой же сессии Gemini
                    await _stop_thinking_filler()
                    thinking_filler_started = False
                    thinking_filler_played = False
                    utterance_chunks.clear()
                    utterance_saved = False
                    gemini_is_speaking = False

                    if (
                        dialogue_conversation_active
                        and dialogue_model
                        and dialogue_model != active_model
                        and not switched_to_dialogue_model
                    ):
                        switched_to_dialogue_model = True
                        logger.info(
                            f"[YANDEX-WS] Handing over conversation to dialogue model '{dialogue_model}' "
                            f"(thinking={dialogue_thinking_level}) for {client_mac}..."
                        )
                        handover_msgs = db_singleton.get_recent_dialogue(
                            channel="station", scope_id=client_mac, limit=8, ttl_seconds=600
                        )
                        new_stack = contextlib.AsyncExitStack()
                        try:
                            dlg_client = _make_station_gemini(
                                eff_prompt,
                                model_override=dialogue_model,
                                thinking_level=dialogue_thinking_level,
                            )
                            new_session = await new_stack.enter_async_context(dlg_client.connect())
                            try:
                                await sess_stack.aclose()
                            except Exception:
                                pass
                            sess_stack = new_stack
                            session = new_session
                            active_model = dialogue_model
                            active_thinking_level = dialogue_thinking_level
                            pending_handover_history = handover_msgs
                            logger.info(
                                f"[YANDEX-WS] Handover to '{dialogue_model}' complete "
                                f"(history_turns={len(handover_msgs)}) for {client_mac}."
                            )
                        except Exception as e_ho:
                            try:
                                await new_stack.aclose()
                            except Exception:
                                pass
                            logger.warning(
                                f"[YANDEX-WS] Handover to '{dialogue_model}' failed ({e_ho}); "
                                f"continuing on '{active_model}'."
                            )
            finally:
                try:
                    await sess_stack.aclose()
                except Exception:
                    pass

            return attempt_responded

        async def _play_station_fallback_phrase(category: str = "network_error") -> None:
            if quiet_mode_singleton.is_active(options) or gemini_responded or turn_discarded_silent:
                return
            try:
                pcm = phrase_manager.get_phrase(category)
                if not pcm:
                    return
                dev_cfg_fb = device_manager.get_device_config(client_mac)
                vol = (
                    turn_voice_gain
                    if 0.0 < turn_voice_gain < 1.0
                    else compute_ambient_gain(
                        last_ambient_dbfs,
                        dev_cfg_fb,
                        options,
                        quiet_mode_singleton.is_active(options),
                    )
                )
                if vol <= 0.0:
                    return
                logger.info(f"[YANDEX-WS] Playing fallback phrase '{category}' (vol={vol:.2f}) for {client_mac}")
                await phrase_manager.play_phrase(websocket, pcm, volume=vol, send_speaking_event=True)
            except Exception as e_fb:
                logger.debug(f"[YANDEX-WS] Fallback phrase play failed for {client_mac}: {e_fb}")

        try:
            ok = False
            try:
                ok = await _run_single_attempt(replay_chunks=None, use_native_turns=True)
            except Exception as e_pri:
                if fallback_model and fallback_model != primary_model and not turn_discarded_silent and session_active:
                    logger.warning(f"[YANDEX-WS] [LIVE-FALLBACK] Switching to {fallback_model} after primary error: {e_pri}")
                    ok = await _run_single_attempt(
                        replay_chunks=list(utterance_chunks) if utterance_chunks else None,
                        use_native_turns=False,
                        model_override=fallback_model,
                    )
                else:
                    raise
            if my_sid != session_seq:
                return
            if turn_discarded_silent:
                await _send_json({"type": "turn_complete"})
            elif not ok and session_active and utterance_chunks and not no_eos_timed_out:
                logger.info(f"[YANDEX-WS] Retrying once with {len(utterance_chunks)} buffered chunks on {primary_model} for {client_mac}...")
                ok2 = await _run_single_attempt(
                    replay_chunks=list(utterance_chunks),
                    use_native_turns=False,
                    model_override=None,
                )
                if not ok2 and my_sid == session_seq:
                    await _play_station_fallback_phrase("network_error")
                    await _send_json({"type": "turn_complete"})
            elif not ok:
                if session_active and not no_eos_timed_out:
                    await _play_station_fallback_phrase("network_error")
                await _send_json({"type": "turn_complete"})
        except asyncio.CancelledError:
            logger.info(f"[YANDEX-WS] Session cancelled for {client_mac}.")
            if my_sid == session_seq:
                if session_active and not turn_discarded_silent and not gemini_responded and not no_eos_timed_out:
                    await _play_station_fallback_phrase("network_error")
                await _send_json({"type": "turn_complete"})
        except asyncio.TimeoutError:
            logger.info(f"[YANDEX-WS] Session timed out for {client_mac}.")
            if my_sid == session_seq:
                await _play_station_fallback_phrase("network_error")
                await _send_json({"type": "turn_complete"})
        except Exception as e:
            logger.error(f"[YANDEX-WS] Gemini session error for {client_mac}: {e}")
            if my_sid == session_seq:
                await _play_station_fallback_phrase("network_error")
                await _send_json({"type": "turn_complete"})
        finally:
            if my_sid == session_seq:
                if active_capture_id:
                    tr_joined = "".join(active_capture_transcript).strip()
                    if gemini_responded or tr_joined:
                        ww_capture_store.update_outcome(active_capture_id, "speech", tr_joined)
                    else:
                        ww_capture_store.update_outcome(active_capture_id, "listen_timeout", "")
                _cancel_eos_watchdog()
                _cancel_no_eos_watchdog()
                await _stop_thinking_filler()
                _flush_utterance()
                session_active = False
                gemini_is_speaking = False
                device_manager.set_device_state(client_mac, "idle")
                await _send_json({"type": "state", "state": "idle"})
                if audio_queue:
                    audio_queue.put_nowait(None)
                audio_queue = None

        if pcm_response_chunks:
            raw_pcm = b"".join(pcm_response_chunks)
            wav_bytes = pcm16_to_wav(raw_pcm, sample_rate=24000)
            device_manager.save_response_wav(client_mac, wav_bytes)

    try:
        async for message in websocket:
            if isinstance(message, bytes):
                if client_mac and device_manager.is_mic_test_active(client_mac):
                    device_manager.append_mic_test_chunk(client_mac, message)
                    if time.time() >= device_manager.get_mic_test_end_time(client_mac):
                        device_manager.finish_mic_test(client_mac)
                    continue
                if session_active and audio_queue is not None:
                    audio_queue.put_nowait(message)
                    if not gemini_is_speaking and len(utterance_chunks) < 200:
                        utterance_chunks.append(message)

            elif isinstance(message, str):
                try:
                    data = json.loads(message)
                    mtype = data.get("type")
                    if mtype == "wake_word_detected":
                        if data.get("noise_floor_dbfs") is not None:
                            try:
                                last_ambient_dbfs = float(data["noise_floor_dbfs"])
                            except (TypeError, ValueError):
                                pass
                        if not session_active:
                            logger.info(
                                f"[YANDEX-WS] Local wake word detected on {client_mac} "
                                f"(score={data.get('score')}, infer_ms={data.get('infer_ms')})"
                            )
                            session_seq += 1
                            session_active = True
                            gemini_is_speaking = False
                            gemini_responded = False
                            no_eos_timed_out = False
                            turn_eos_sent = False
                            utterance_chunks = []
                            utterance_saved = False
                            active_capture_id = None
                            active_capture_transcript = []
                            last_wake_ts = time.monotonic()
                            _cancel_eos_watchdog()
                            _start_no_eos_watchdog(session_seq)
                            audio_queue = asyncio.Queue()
                            session_task = asyncio.create_task(_run_gemini_session(session_seq))
                    elif mtype == "barge_in_wake":
                        if data.get("noise_floor_dbfs") is not None:
                            try:
                                last_ambient_dbfs = float(data["noise_floor_dbfs"])
                            except (TypeError, ValueError):
                                pass
                        logger.info(
                            f"[YANDEX-WS] Barge-in wake word on {client_mac} "
                            f"(score={data.get('score')}, infer_ms={data.get('infer_ms')}) — interrupting current turn!"
                        )
                        session_seq += 1
                        old_task = session_task
                        old_q = audio_queue
                        _cancel_eos_watchdog()
                        _start_no_eos_watchdog(session_seq)
                        session_active = True
                        gemini_is_speaking = False
                        gemini_responded = False
                        no_eos_timed_out = False
                        turn_eos_sent = False
                        utterance_chunks = []
                        utterance_saved = False
                        active_capture_id = None
                        active_capture_transcript = []
                        last_wake_ts = time.monotonic()
                        audio_queue = asyncio.Queue()
                        if old_q:
                            old_q.put_nowait(None)
                        if old_task and not old_task.done():
                            old_task.cancel()
                        session_task = asyncio.create_task(_run_gemini_session(session_seq))
                    elif mtype == "ww_trigger_clip":
                        wav_b64 = data.get("wav_b64", "")
                        if wav_b64:
                            try:
                                raw_wav = base64.b64decode(wav_b64)
                                dev_info = device_manager.get_device(client_mac) or {}
                                kind = str(data.get("kind") or "trigger")
                                rec = ww_capture_store.save_clip(
                                    mac=client_mac,
                                    device_name=dev_info.get("name") or client_mac,
                                    wav_bytes=raw_wav,
                                    score=float(data.get("score", 0.0)),
                                    threshold=float(data.get("threshold", 0.90)),
                                    capture_threshold=float(data.get("capture_threshold", 0.55)),
                                    rms_dbfs=float(data.get("rms_dbfs", -60.0)),
                                    model=str(data.get("model") or "porfiriy.onnx"),
                                    kind=kind,
                                    mode=str(data.get("mode") or "idle"),
                                )
                                if kind in ("trigger", "barge_in") and (session_active or (time.monotonic() - last_wake_ts) < 3.0):
                                    active_capture_id = rec["id"]
                                    tr_joined = "".join(active_capture_transcript).strip()
                                    if tr_joined:
                                        ww_capture_store.update_outcome(active_capture_id, "speech", tr_joined)
                            except Exception as e_cap:
                                logger.warning(f"[YANDEX-WS] Failed to save ww_trigger_clip: {e_cap}")
                    elif mtype == "end_of_speech":
                        if session_active and audio_queue is not None and not turn_eos_sent:
                            _flush_utterance()
                            device_manager.set_device_state(client_mac, "thinking")
                            await _send_json({"type": "state", "state": "thinking"})
                            try:
                                opts_eos = get_options()
                                if opts_eos.get("earcon_eos_enabled", True) and not quiet_mode_singleton.is_active(opts_eos):
                                    dev_cfg_eos = device_manager.get_device_config(client_mac)
                                    if utterance_chunks:
                                        eos_speech_dbfs = measure_speech_dbfs(b"".join(utterance_chunks), sample_rate=16000)
                                        eos_base = compute_response_voice_gain(
                                            eos_speech_dbfs, dev_cfg_eos, opts_eos, False, ambient_dbfs=last_ambient_dbfs
                                        )
                                    else:
                                        eos_base = compute_ambient_gain(last_ambient_dbfs, dev_cfg_eos, opts_eos, False)
                                    eos_vol = compute_earcon_volume(eos_base, dev_cfg_eos, opts_eos, False, base_mult=0.85)
                                    eos_pcm = get_earcon_pcm(
                                        "eos",
                                        opts_eos.get("earcon_eos_preset", "google_done"),
                                        sample_rate=24000,
                                        volume=eos_vol,
                                    )
                                    if eos_pcm:
                                        await websocket.send(eos_pcm)
                            except Exception:
                                pass
                            logger.info(f"[YANDEX-WS] Received end_of_speech from {client_mac}. Queuing ActivityEnd for Gemini.")
                            audio_queue.put_nowait("__ACTIVITY_END__")

                            # Защита от 45-секундного молчания, если Gemini не услышал речь
                            _cancel_no_eos_watchdog()
                            _cancel_eos_watchdog()

                            async def _eos_watchdog():
                                try:
                                    await asyncio.sleep(20.0)
                                    if session_active and not gemini_responded and session_task and not session_task.done():
                                        logger.warning(f"[YANDEX-WS] No response from Gemini within 20s after end_of_speech for {client_mac}; closing session.")
                                        session_task.cancel()
                                except asyncio.CancelledError:
                                    pass

                            eos_watchdog_task = asyncio.create_task(_eos_watchdog())
                    elif mtype == "listen_timeout":
                        logger.info(f"[YANDEX-WS] No speech timeout on {client_mac}; aborting pending Gemini session.")
                        try:
                            opts_to = get_options()
                            if opts_to.get("earcon_eos_enabled", True) and not quiet_mode_singleton.is_active(opts_to):
                                dev_cfg_to = device_manager.get_device_config(client_mac)
                                to_base = compute_ambient_gain(last_ambient_dbfs, dev_cfg_to, opts_to, False)
                                to_vol = compute_earcon_volume(to_base, dev_cfg_to, opts_to, False, base_mult=0.70)
                                to_pcm = get_earcon_pcm("timeout", "soft_fade", sample_rate=24000, volume=to_vol)
                                if to_pcm:
                                    await websocket.send(to_pcm)
                        except Exception:
                            pass
                        session_active = False
                        no_eos_timed_out = True
                        _cancel_eos_watchdog()
                        _cancel_no_eos_watchdog()
                        _flush_utterance()
                        if session_task and not session_task.done():
                            session_task.cancel()
                        else:
                            device_manager.set_device_state(client_mac, "idle")
                    elif mtype == "media_state":
                        device_manager.update_device_runtime(
                            client_mac,
                            {
                                "airplay_active": bool(data.get("airplay_active", False)),
                                "music_volume": data.get("music_volume"),
                                "airplay_meta": data.get("airplay_meta") if isinstance(data.get("airplay_meta"), dict) else {},
                            },
                        )
                        try:
                            from playback_watcher import playback_watcher_singleton
                            playback_watcher_singleton.update_from_station_media_state(
                                client_mac,
                                data,
                                device_manager=device_manager,
                                options=get_options(),
                            )
                        except Exception:
                            pass
                    elif mtype == "airplay_control_result":
                        try:
                            from playback_watcher import playback_watcher_singleton
                            playback_watcher_singleton.resolve_airplay_control_result(data.get("req_id"), data)
                        except Exception:
                            pass
                    elif mtype == "ww_telemetry":
                        if data.get("noise_floor_dbfs") is not None:
                            try:
                                last_ambient_dbfs = float(data["noise_floor_dbfs"])
                            except (TypeError, ValueError):
                                pass
                        device_manager.update_ww_score(
                            client_mac,
                            score=float(data.get("score", 0.0)),
                            peak_score=float(data.get("peak", 0.0)),
                            rms_dbfs=float(data.get("rms_dbfs", -60.0)),
                            infer_ms=float(data.get("infer_ms", 0.0)) if data.get("infer_ms") is not None else None,
                        )
                    elif mtype == "mic_dump_wav":
                        wav_b64 = data.get("wav_b64", "")
                        if wav_b64:
                            raw_wav = base64.b64decode(wav_b64)
                            device_manager.mic_test_results[client_mac.strip().lower()] = {
                                "status": "ready",
                                "wav": raw_wav,
                                "timestamp": time.time(),
                                "analysis": {"quality": "station_aec_dump", "duration_s": round(float(data.get("duration_s", 3.0)), 1)},
                            }
                            logger.info(f"[YANDEX-WS] Saved 3s AEC mic dump for {client_mac} ({len(raw_wav)} bytes)")
                    elif mtype == "heartbeat":
                        device_manager.update_heartbeat(
                            client_mac,
                            rssi=int(data.get("rssi", -40)),
                            uptime=int(data.get("uptime", 0)),
                            state=data.get("state", "idle"),
                        )
                except Exception as e_msg:
                    logger.debug(f"[YANDEX-WS] Text message parse note: {e_msg}")

    except ConnectionClosed:
        logger.info(f"[YANDEX-WS] {client_mac} disconnected.")
    except Exception as e:
        logger.error(f"[YANDEX-WS] Error for {client_mac}: {e}")
    finally:
        _cancel_eos_watchdog()
        if warm_keeper_task and not warm_keeper_task.done():
            warm_keeper_task.cancel()
        if warm_task and not warm_task.done():
            warm_task.cancel()
        await _close_warm_session()
        session_active = False
        if session_task and not session_task.done():
            session_task.cancel()
        if audio_queue:
            audio_queue.put_nowait(None)
        device_manager.set_device_offline(client_mac, ws=websocket)
        try:
            from station_health_watcher import station_health_watcher_singleton
            station_health_watcher_singleton.on_station_disconnected(client_mac, speaker_ip)
        except Exception:
            pass
