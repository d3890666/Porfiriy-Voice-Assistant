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
    scale_pcm16,
    measure_speech_dbfs,
    compute_ambient_gain,
    compute_earcon_volume,
    compute_response_voice_gain,
    pcm16_to_wav,
    get_earcon_pcm,
    SUCCESS_CHIME,
    ERROR_CHIME,
)
from quiet_mode import quiet_mode_singleton
from config import (
    DEFAULT_GEMINI_MODEL,
    get_options,
    save_options,
    get_active_api_key,
    get_available_models,
    refresh_available_models,
)
from net_utils import get_local_addon_base_url
from prompt_builder import build_live_history_turns, build_system_prompt, format_dialogue_context_block
from text_formatter import format_reply_text
from db import db_singleton
from tool_executor import ToolExecutor

from ha_api import HomeAssistantAPI
from gemini_client import (
    GeminiProxyClient,
    build_function_response_with_media,
    send_live_media_via_client_content,
)
from google.genai import types
from phrase_manager import PhraseManager
from device_manager import DeviceManager
from mqtt_discovery import MQTTDiscoveryManager
from presence_proxy import presence_proxy_singleton
from web_server import WebServer
from wakeword_engine import WakeWordEngine
from telegram_gateway import TelegramBotGateway

phrase_manager = PhraseManager()
device_manager = DeviceManager()
ha_api_singleton = HomeAssistantAPI()
tool_executor = ToolExecutor(ha_api_singleton, device_manager=device_manager)

# Серверный детектор вейкворда (один на весь процесс)
_WW_MODEL_PATH = "porfiriy.onnx"
_WW_DEFAULT_THRESHOLD = 0.94
ww_engine: Optional[WakeWordEngine] = None  # инициализируется в main()

import logging.handlers
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
LOG_DIR = "/data/logs" if os.path.exists("/data") else os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(LOG_DIR, exist_ok=True)
_file_log_handler = logging.handlers.TimedRotatingFileHandler(
    os.path.join(LOG_DIR, "porfiriy.log"),
    when="midnight",
    interval=1,
    backupCount=7,
    encoding="utf-8",
)
_file_log_handler.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
logging.getLogger().addHandler(_file_log_handler)
logger = logging.getLogger("server")
audio_logger = logging.getLogger("audio")
tool_logger = logging.getLogger("tools")

async def handle_client(websocket):
    options = get_options()
    if options.get("debug_mode"):
        logger.setLevel(logging.DEBUG)
        tool_logger.setLevel(logging.DEBUG)
        logger.debug("Debug mode enabled. Maximum logging activated.")
        
    if options.get("debug_audio", False):
        audio_logger.setLevel(logging.DEBUG)
    else:
        audio_logger.setLevel(logging.INFO)
        
    remote_ip = websocket.remote_address[0] if websocket.remote_address else "unknown"
    client_mac = f"esp32_{remote_ip.replace('.', '_')}"
    logger.info(f"Client connected from {websocket.remote_address} (session id: {client_mac})")

    # --- Быстрая проверка типа устройства ДО открытия Gemini-сессии ---
    # Ждём первое сообщение. Если это register с device_type="pc_streamer" —
    # маршрутизируем в handle_pc_streamer (серверный вейкворд), иначе идём дальше.
    try:
        first_msg = await asyncio.wait_for(websocket.recv(), timeout=10.0)
    except (asyncio.TimeoutError, ConnectionClosed):
        logger.info(f"Client {client_mac} disconnected before sending register message.")
        return

    first_data = None
    if isinstance(first_msg, str):
        try:
            first_data = json.loads(first_msg)
        except Exception:
            pass

    if first_data and first_data.get("type") == "register":
        client_mac = first_data.get("mac", client_mac).lower()
        device_type = first_data.get("device_type", "esp32")
        if device_type == "yandex_station" and client_mac not in device_manager.devices:
            reg_ip = (first_data.get("ip") or "").strip()
            if not reg_ip and websocket.remote_address:
                reg_ip = str(websocket.remote_address[0])
            for existing_mac, existing_dev in list(device_manager.devices.items()):
                if existing_dev.get("device_type") == "yandex_station":
                    ex_ip = (existing_dev.get("ip") or existing_dev.get("config", {}).get("ip") or "").strip()
                    if reg_ip and ex_ip == reg_ip:
                        logger.info(f"[YANDEX-WS] Matched station IP {reg_ip} to existing device '{existing_mac}' (instead of '{client_mac}')")
                        client_mac = existing_mac
                        first_data["mac"] = existing_mac
                        first_data["name"] = existing_dev.get("name", first_data.get("name"))
                        break
        if device_type == "wear_os":
            existing_dev = device_manager.get_device(client_mac)
            expected_key = ((existing_dev or {}).get("config") or {}).get("api_key", "").strip()
            provided_key = str(first_data.get("api_key") or "").strip()
            if expected_key and provided_key != expected_key:
                logger.warning(f"[WATCH-WS] Rejected {client_mac} from {remote_ip}: invalid api_key.")
                try:
                    await websocket.send(json.dumps({"type": "error", "message": "Неверный токен (API key)"}))
                    await websocket.close(code=4001, reason="Invalid API key")
                except Exception:
                    pass
                return
            if not first_data.get("ip"):
                first_data["ip"] = remote_ip
        device_manager.register_device(client_mac, first_data, ws=websocket)
        if device_type == "pc_streamer":
            logger.info(f"[STREAMER] Routing {client_mac} to server-side wake word handler.")
            await handle_pc_streamer(websocket, client_mac, first_data)
            return
        elif device_type == "yandex_station":
            logger.info(f"[YANDEX-WS] Routing {client_mac} to Yandex Station audio streamer.")
            await handle_yandex_station_streamer(websocket, client_mac, first_data)
            return
        elif device_type == "wear_os":
            logger.info(f"[WATCH-WS] Routing {client_mac} to Wear OS watch handler.")
            await handle_watch_client(websocket, client_mac, first_data)
            return
    elif isinstance(first_msg, bytes):
        # Редкий случай: клиент сразу льёт байты (старый debug_client)
        pass  # обработаем ниже вместе с остальными

    ha_api = ha_api_singleton
    
    # Проверяем, привязана ли уже эта колонка к комнате в HA
    area_name = await ha_api.get_device_area_name(client_mac)
    if area_name:
        device_manager.set_device_area(client_mac, area_name)
        logger.info(f"Connected device {client_mac} belongs to area: '{area_name}'")
    
    # 1. Формируем системный промпт и контекст устройств
    full_prompt = await build_system_prompt(options, ha_api, area_name=area_name, mode="satellite")
    logger.info(f"Built system prompt ({len(full_prompt)} chars) for {client_mac}.")
    
    api_key_str = (options.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", "")).strip()
    api_key = get_active_api_key(api_key_str)
    
    if not api_key:
        logger.error("🛑 [CONFIG ERROR] Gemini API key is empty! Пожалуйста, откройте Web UI Порфирия (вкладка 'Мозг & Личность') и сохраните ваш API-ключ Gemini.")
        try:
            await websocket.send(json.dumps({
                "type": "error",
                "message": "Gemini API key is not configured. Please open Porfiriy Web UI."
            }))
        except Exception:
            pass
        return

    esp_primary_model = options.get("gemini_model", DEFAULT_GEMINI_MODEL)
    esp_fallback_model = str(options.get("gemini_fallback_model") or "").strip()
    esp_models = [esp_primary_model] + (
        [esp_fallback_model] if esp_fallback_model and esp_fallback_model != esp_primary_model else []
    )
    esp_conn_stack = contextlib.AsyncExitStack()

    try:
        session = None
        await esp_conn_stack.__aenter__()
        for idx_m, m_id in enumerate(esp_models):
            gemini_client = GeminiProxyClient(
                api_key=api_key,
                system_prompt=full_prompt,
                ha_api=ha_api,
                voice_name=options.get("voice_name", "Zephyr"),
                model=m_id,
                enable_google_search=options.get("enable_google_search", True),
                vad_silence_duration_ms=options.get("vad_silence_duration_ms", 600),
            )
            logger.info(f"Connecting to Gemini Live API using model: {gemini_client.model}")
            try:
                session = await esp_conn_stack.enter_async_context(gemini_client.connect())
                break
            except Exception as e_conn:
                if idx_m + 1 < len(esp_models):
                    logger.warning(f"[ESP32] [LIVE-FALLBACK] {m_id} connect failed ({e_conn}), switching to {esp_models[idx_m + 1]}")
                else:
                    raise

        async with asyncio.TaskGroup() as tg:
            
            session_state = {
                "is_gemini_speaking": False,
                "first_audio_received": False,
                "first_audio_sent": False,
                "is_tool_pending": False,
                "is_thinking": False,
                "thinking_watchdog_task": None,
                "ducked_media_players": {},
                "area_name": area_name
            }

            def start_thinking_watchdog():
                if session_state.get("thinking_watchdog_task"):
                    session_state["thinking_watchdog_task"].cancel()
                session_state["is_thinking"] = True

                async def _watchdog():
                    try:
                        thinking_delay = float(options.get("thinking_timeout_s", 2.5))
                        await asyncio.sleep(thinking_delay)
                        if session_state.get("is_thinking") and not session_state.get("first_audio_sent"):
                            phrase = phrase_manager.get_phrase("thinking")
                            if phrase:
                                logger.info(f"Thinking timeout > {thinking_delay}s: playing dynamic Porfiriy filler phrase...")
                                speaker_vol = float(device_manager.get_device_config(client_mac).get("speaker_volume", 0.5))
                                await phrase_manager.play_phrase(
                                    websocket, 
                                    phrase, 
                                    volume=speaker_vol,
                                    cancel_check=lambda: session_state.get("first_audio_sent", False)
                                )
                    except asyncio.CancelledError:
                        pass
                    except Exception as ex:
                        logger.error(f"Error playing thinking phrase: {ex}")

                session_state["thinking_watchdog_task"] = asyncio.create_task(_watchdog())

            def cancel_thinking_watchdog():
                session_state["is_thinking"] = False
                task = session_state.get("thinking_watchdog_task")
                if task and not task.done():
                    task.cancel()
                    session_state["thinking_watchdog_task"] = None
            gemini_send_lock = asyncio.Lock()

            async def duck_media():
                """Приглушить громкость активных медиаплееров в Home Assistant."""
                # 1. Проверяем индивидуальную настройку конкретной вызванной колонки
                dev_cfg = device_manager.get_device_config(client_mac)
                if not dev_cfg.get("enable_ducking", True):
                    logger.info(f"[DUCKING] Ducking disabled for device {client_mac}, skipping.")
                    return

                # 2. Проверяем глобальный режим дакинга
                mode = options.get("ducking_mode", "same_area")
                if options.get("enable_media_ducking") is False or mode == "disabled":
                    return

                try:
                    factor = float(options.get("ducking_volume_factor", 0.25))
                    playing_players = await ha_api.get_playing_media_players()
                    if not playing_players:
                        return

                    target_players = []

                    if mode == "same_area":
                        calling_area = device_manager.get_device_area(client_mac)
                        if not calling_area and ha_api:
                            calling_area = await ha_api.get_device_area_name(client_mac)

                        if calling_area:
                            player_areas = await ha_api.get_media_player_areas()
                            for p in playing_players:
                                eid = p.get("entity_id")
                                p_area = player_areas.get(eid)
                                if p_area and p_area.strip().lower() == calling_area.strip().lower():
                                    target_players.append(p)
                            logger.info(f"[DUCKING] Area matching for '{calling_area}': {len(target_players)}/{len(playing_players)} players matched.")
                        else:
                            # Если комната колонки не определена, глушим все играющие плееры
                            logger.info(f"[DUCKING] Device {client_mac} has no area assigned. Falling back to all playing players.")
                            target_players = playing_players
                    else:
                        # mode == "all"
                        target_players = playing_players

                    for p in target_players:
                        eid = p.get("entity_id")
                        if eid and eid not in session_state["ducked_media_players"]:
                            curr_vol = p.get("attributes", {}).get("volume_level")
                            if curr_vol is not None:
                                session_state["ducked_media_players"][eid] = curr_vol
                                target_vol = max(0.05, round(curr_vol * factor, 2))
                                logger.info(f"[DUCKING] Ducking {eid} from {curr_vol} to {target_vol}")
                                await ha_api.call_service("media_player", "volume_set", {
                                    "entity_id": eid,
                                    "volume_level": target_vol
                                })
                except Exception as e:
                    logger.error(f"[DUCKING] Error ducking media: {e}")

            async def unduck_media():
                """Восстановить исходную громкость медиаплееров."""
                if not session_state.get("ducked_media_players"):
                    return
                try:
                    for eid, orig_vol in list(session_state["ducked_media_players"].items()):
                        logger.info(f"[DUCKING] Restoring {eid} volume back to {orig_vol}")
                        await ha_api.call_service("media_player", "volume_set", {
                            "entity_id": eid,
                            "volume_level": orig_vol
                        })
                    session_state["ducked_media_players"].clear()
                except Exception as e:
                    logger.error(f"[DUCKING] Error restoring media volume: {e}")
            
            async def receive_from_client():
                """Слушает входящие аудио-чанки (PCM) от WebSocket клиента (ПК/ESP32) и шлет их в Gemini."""
                nonlocal client_mac
                try:
                    async for message in websocket:
                        if isinstance(message, bytes):
                            # Проверяем, активен ли режим отладки/теста микрофона для этой колонки
                            if client_mac and device_manager.is_mic_test_active(client_mac):
                                device_manager.append_mic_test_chunk(client_mac, message)
                                if time.time() >= device_manager.get_mic_test_end_time(client_mac):
                                    device_manager.finish_mic_test(client_mac)
                                continue

                            if session_state.get("is_tool_pending"):
                                # КРИТИЧНО: Нельзя отправлять аудио, пока выполняется Tool Call, иначе сервер Gemini закроет соединение с ошибкой 1008
                                continue
                                
                            # Если для устройства включен серверный вейкворд и колонка в покое — проверяем вейкворд через openWakeWord
                            dev_cfg = device_manager.get_device_config(client_mac)
                            if dev_cfg.get("wake_word_mode") == "server":
                                dev_obj = device_manager.get_device(client_mac) or {}
                                if dev_obj.get("state") == "idle" and not session_state.get("is_gemini_speaking") and not session_state.get("is_thinking"):
                                    if time.time() < session_state.get("cooldown_until", 0.0):
                                        continue
                                    if ww_engine and ww_engine.is_ready:
                                        dev_thresh = dev_cfg.get("ww_threshold")
                                        active_thresh = float(dev_thresh) if dev_thresh is not None else ww_engine.threshold
                                        score, peak, rms = ww_engine.process_chunk(message, client_mac, custom_threshold=active_thresh)
                                        device_manager.update_ww_score(client_mac, score, peak_score=peak, rms_dbfs=rms)
                                        if ww_engine.is_triggered(client_mac):
                                            preroll = ww_engine.consume_preroll(client_mac)
                                            ww_engine.reset(client_mac)
                                            device_manager.update_ww_score(client_mac, 0.0, peak_score=0.0, rms_dbfs=rms)
                                            logger.info(f"[WW-SERVER] Server-side wake word triggered for {client_mac} (score={score:.3f}, peak={peak:.3f})")
                                            session_state["utterance_buffer"] = collections.deque(maxlen=150)
                                            device_manager.set_device_state(client_mac, "listening")
                                            cancel_thinking_watchdog()
                                            if getattr(device_manager, "media_manager", None):
                                                asyncio.create_task(device_manager.media_manager.get_player(client_mac).pause())
                                            session_state["is_gemini_speaking"] = False
                                            session_state["is_tool_pending"] = False
                                            session_state["first_audio_sent"] = False
                                            session_state["first_audio_received"] = False
                                            await duck_media()
                                            try:
                                                await websocket.send(json.dumps({"type": "listen"}))
                                            except Exception:
                                                pass
                                            if preroll:
                                                async with gemini_send_lock:
                                                    await session.send_realtime_input(
                                                        audio=types.Blob(data=preroll, mime_type="audio/pcm;rate=16000")
                                                    )
                                    continue

                            is_speaking = session_state.get("is_gemini_speaking", False)
                            barge_in_enabled = options.get("enable_barge_in", True)
                            
                            if is_speaking:
                                if not barge_in_enabled:
                                    # Игнорируем микрофон пока говорит ассистент, если перебивание выключено
                                    continue
                                
                                # Серверный шлюз Barge-in с адаптивным фильтром эха динамика
                                rms = calculate_pcm_rms(message)
                                baseline = session_state.get("echo_baseline_rms", 300.0)
                                # Плавно подтягиваем базовый уровень эха динамика
                                session_state["echo_baseline_rms"] = baseline * 0.90 + rms * 0.10
                                
                                # Голос человека должен превышать адаптивное эхо и минимальный порог
                                dev_obj = device_manager.get_device(client_mac) or {}
                                dev_cfg = dev_obj.get("config", {})
                                indiv_rms = dev_cfg.get("barge_in_threshold_rms")
                                if indiv_rms is not None and str(indiv_rms).isdigit() and int(indiv_rms) > 0:
                                    base_thresh = float(indiv_rms)
                                else:
                                    base_thresh = float(options.get("barge_in_threshold_rms", 600))
                                barge_thresh = max(base_thresh, baseline * 2.2)
                                
                                barge_buf = session_state.setdefault("barge_in_buffer", collections.deque(maxlen=6))
                                barge_buf.append(message)
                                
                                now = time.time()
                                if rms >= barge_thresh and (now - session_state.get("last_barge_in_time", 0.0) > 1.2):
                                    session_state["last_barge_in_time"] = now
                                    logger.info(f"[BARGE-IN] User speech detected during playback (RMS: {rms:.0f} >= {barge_thresh:.0f})! Interrupting Gemini & Client speaker.")
                                    if getattr(device_manager, "media_manager", None):
                                        asyncio.create_task(device_manager.media_manager.get_player(client_mac).pause())
                                    
                                    # 1. Мгновенно глушим динамик на клиенте (ESP32/PC)
                                    await websocket.send(json.dumps({"type": "interrupted"}))
                                    
                                    # 2. Переводим состояние в listening
                                    session_state["is_gemini_speaking"] = False
                                    session_state["first_audio_sent"] = False
                                    cancel_thinking_watchdog()
                                    device_manager.set_device_state(client_mac, "listening")
                                    
                                    # 3. Отправляем в Gemini буфер предзаписи + текущий чанк
                                    async with gemini_send_lock:
                                        while barge_buf:
                                            pre_chunk = barge_buf.popleft()
                                            await session.send_realtime_input(
                                                audio=types.Blob(
                                                    data=pre_chunk,
                                                    mime_type="audio/pcm;rate=16000"
                                                )
                                            )
                                    continue
                                else:
                                    # Шлюз закрыт (звучит эхо динамика или тишина) - не шлем в Gemini чтобы не прервать речь
                                    continue
                                
                            utt_buf = session_state.setdefault("utterance_buffer", collections.deque(maxlen=150))
                            utt_buf.append(message)

                            if not session_state.get("first_audio_received"):
                                logger.info(f"Started receiving audio stream from microphone ({client_mac})...")
                                session_state["first_audio_received"] = True
                                device_manager.set_device_state(client_mac, "listening")
                                
                            audio_logger.debug(f"Received {len(message)} bytes audio chunk from WS Client, sending to Gemini")
                            async with gemini_send_lock:
                                await session.send_realtime_input(
                                    audio=types.Blob(
                                        data=message,
                                        mime_type="audio/pcm;rate=16000"
                                    )
                                )
                        elif isinstance(message, str):
                            # Обработка текстовых сообщений
                            try:
                                data = json.loads(message)
                                msg_type = data.get("type")
                                
                                if msg_type == "mic_test_complete":
                                    logger.info(f"[MIC-TEST] Received mic_test_complete from {client_mac}")
                                    if client_mac:
                                        device_manager.finish_mic_test(client_mac)
                                    continue
                                elif msg_type == "register":
                                    client_mac = data.get("mac", client_mac).lower()
                                    device_manager.register_device(client_mac, data, ws=websocket)
                                    area = await ha_api.get_device_area_name(client_mac)
                                    if area:
                                        device_manager.set_device_area(client_mac, area)
                                        session_state["area_name"] = area
                                        logger.info(f"Resolved room for {client_mac}: '{area}'")
                                elif msg_type == "heartbeat":
                                    device_manager.update_heartbeat(
                                        client_mac,
                                        rssi=data.get("rssi", -60),
                                        uptime=data.get("uptime", 0),
                                        state=data.get("state")
                                    )
                                elif "text" in data:
                                    logger.info(f"Received text input from WS Client ({client_mac}): {data['text']}")
                                    async with gemini_send_lock:
                                        await session.send_client_content(
                                            turns=[types.Content(parts=[types.Part(text=data['text'])])],
                                            turn_complete=True
                                        )
                                elif msg_type == "wake_word_detected":
                                    logger.info(f"Wake word received from {client_mac}. Resetting session state.")
                                    session_state["utterance_buffer"] = collections.deque(maxlen=150)
                                    device_manager.set_device_state(client_mac, "listening")
                                    cancel_thinking_watchdog()
                                    if getattr(device_manager, "media_manager", None):
                                        asyncio.create_task(device_manager.media_manager.get_player(client_mac).pause())
                                    session_state["is_gemini_speaking"] = False
                                    session_state["is_tool_pending"] = False
                                    session_state["first_audio_sent"] = False
                                    session_state["first_audio_received"] = False
                                    await duck_media()
                                    
                                    # Инжектируем контекст комнаты вызова в Gemini
                                    if session_state.get("area_name"):
                                        room_name = session_state["area_name"]
                                        room_ctx = (
                                            f"[КОНТЕКСТ ВЫЗОВА]: Тебя вызвали из комнаты: «{room_name}». "
                                            f"Если запрос касается устройств без явного указания комнаты (например 'включи свет' или 'закрой шторы'), "
                                            f"приоритетно управляй устройствами именно в комнате «{room_name}»."
                                        )
                                        try:
                                            async with gemini_send_lock:
                                                await session.send_client_content(
                                                    turns=[types.Content(parts=[types.Part(text=room_ctx)], role="user")],
                                                    turn_complete=False
                                                )
                                            logger.info(f"Injected room context to Gemini: '{room_name}'")
                                        except Exception as e_ctx:
                                            logger.warning(f"Could not inject room context: {e_ctx}")
                                            
                                elif msg_type == "interrupted":
                                    logger.info("Interrupted signal received from ESP32. Stopping playback.")
                                    if getattr(device_manager, "media_manager", None):
                                        asyncio.create_task(device_manager.media_manager.get_player(client_mac).stop())
                                    session_state["is_gemini_speaking"] = False
                                    session_state["is_tool_pending"] = False
                                    session_state["first_audio_sent"] = False
                                    session_state["first_audio_received"] = False
                                elif msg_type == "end_of_speech":
                                    if client_mac and session_state.get("utterance_buffer"):
                                        device_manager.save_last_utterance(client_mac, b"".join(session_state["utterance_buffer"]))
                                    device_manager.set_device_state(client_mac, "thinking")
                                    vad_ms = options.get("vad_silence_duration_ms", 600)
                                    needed_chunks = max(28, int((vad_ms + 300) * 32 / 1024) + 1)
                                    logger.info(f"Received end_of_speech from ESP32. Sending {needed_chunks} silence chunks (~{needed_chunks*32}ms) to trigger Gemini VAD.")
                                    silence_chunk = b"\x00" * 1024
                                    async with gemini_send_lock:
                                        for _ in range(needed_chunks):
                                            await session.send_realtime_input(
                                                audio=types.Blob(
                                                    data=silence_chunk,
                                                    mime_type="audio/pcm;rate=16000"
                                                )
                                            )
                                    await websocket.send(json.dumps({"type": "thinking"}))
                                    start_thinking_watchdog()
                                elif msg_type == "timeout":
                                    logger.info("Received timeout from ESP32. Returning client to sleep.")
                                    device_manager.set_device_state(client_mac, "idle")
                                    cancel_thinking_watchdog()
                                    session_state["is_gemini_speaking"] = False
                                    session_state["is_tool_pending"] = False
                                    session_state["first_audio_sent"] = False
                                    # При таймауте ожидания команды тихо засыпаем без спонтанных реплик
                                    await websocket.send(json.dumps({"type": "sleep"}))
                                    await unduck_media()
                            except Exception as e:
                                logger.error(f"Error parsing text message: {e}")
                except ConnectionClosed:
                    logger.info("Client disconnected (WS read)")
                except Exception as e:
                    logger.error(f"Error reading WS client: {e}")

            async def receive_from_gemini():
                """Слушает ответы от Gemini, пересылает аудио клиенту и исполняет Tool Calls (HA)."""
                try:
                    while True:
                        async for response in session.receive():
                            audio_logger.debug("Received event from Gemini")
                        
                            # Обработка аудио потока от модели
                            if response.server_content and response.server_content.model_turn:
                                session_state["is_gemini_speaking"] = True
                                for part in response.server_content.model_turn.parts:
                                    if part.inline_data and part.inline_data.data:
                                        if not session_state.get("first_audio_sent"):
                                            logger.info("Started receiving audio stream from Gemini (Speaker active)...")
                                            session_state["first_audio_sent"] = True
                                            cancel_thinking_watchdog()
                                            device_manager.set_device_state(client_mac, "speaking")
                                            await websocket.send(json.dumps({"type": "speaking"}))
                                        
                                        # Масштабируем звук на сервере согласно настроенной громкости колонки и тихому режиму
                                        _esp_cfg = device_manager.get_device_config(client_mac)
                                        _esp_quiet = quiet_mode_singleton.is_active(options)
                                        speaker_vol = compute_response_voice_gain(-28.0, _esp_cfg, options, _esp_quiet)
                                        pcm_audio = scale_pcm16(part.inline_data.data, speaker_vol)
                                        audio_logger.debug(f"Sending {len(pcm_audio)} bytes audio chunk from Gemini to WS Client (scaled to {speaker_vol*100:.0f}%)")
                                    
                                        dev_cfg = device_manager.get_device_config(client_mac)
                                        out_mode = dev_cfg.get("audio_output_mode", "stream")
                                        resp_player = dev_cfg.get("response_player")

                                        if out_mode == "external_player" and resp_player and resp_player != "auto":
                                            session_state.setdefault("external_audio_chunks", []).append(pcm_audio)
                                        else:
                                            # Чанкуем аудио на сервере, чтобы ESP32 не падала от нехватки памяти
                                            CHUNK_SIZE = 4096
                                            for i in range(0, len(pcm_audio), CHUNK_SIZE):
                                                chunk = pcm_audio[i:i+CHUNK_SIZE]
                                                await websocket.send(chunk)
                                    
                            # Обработка транскрипции и состояния
                            content = response.server_content
                            if content:
                                if getattr(content, "turn_complete", False):
                                    logger.info("Gemini finished turn. Sending SLEEP command to client.")
                                    cancel_thinking_watchdog()
                                    session_state["is_gemini_speaking"] = False
                                    # Сбрасываем флаг отправки аудио для следующего ответа
                                    session_state["first_audio_sent"] = False
                                    session_state["cooldown_until"] = time.time() + 2.0
                                    if ww_engine:
                                        ww_engine.reset(client_mac)
                                    device_manager.set_device_state(client_mac, "idle")

                                    # Если настроен внешний плеер — воспроизводим WAV на медиаплеере Home Assistant
                                    dev_cfg = device_manager.get_device_config(client_mac)
                                    out_mode = dev_cfg.get("audio_output_mode", "stream")
                                    resp_player = dev_cfg.get("response_player")
                                    ext_chunks = session_state.get("external_audio_chunks", [])
                                    if out_mode == "external_player" and resp_player and resp_player != "auto" and ext_chunks:
                                        raw_pcm = b"".join(ext_chunks)
                                        wav_bytes = pcm16_to_wav(raw_pcm, sample_rate=24000)
                                        device_manager.save_response_wav(client_mac, wav_bytes)
                                        wav_url = f"{get_local_addon_base_url()}/api/virtual/{client_mac}/response.wav"
                                        logger.info(f"Routing Gemini response to external player {resp_player}: {wav_url}")
                                        asyncio.create_task(ha_api.call_service("media_player", "play_media", {
                                            "entity_id": resp_player,
                                            "media_content_id": wav_url,
                                            "media_content_type": "music"
                                        }))
                                        session_state["external_audio_chunks"] = []
                                        # Шлем легкий earcon на само устройство о завершении
                                        try:
                                            _esp_q = quiet_mode_singleton.is_active(options)
                                            _esp_base = compute_response_voice_gain(-28.0, dev_cfg, options, _esp_q)
                                            _esp_chime = compute_earcon_volume(_esp_base, dev_cfg, options, _esp_q)
                                            if _esp_chime > 0.0:
                                                await websocket.send(scale_pcm16(SUCCESS_CHIME, _esp_chime))
                                        except Exception:
                                            pass

                                    # Отправляем команду на засыпание (чтобы колонка снова ждала вейкворд)
                                    await websocket.send(json.dumps({"type": "sleep"}))
                                
                                # Обработка прерывания
                                if getattr(content, "interrupted", False):
                                    logger.info("Gemini Interrupted by User (Barge-in)!")
                                    session_state["is_gemini_speaking"] = False
                                    session_state["first_audio_sent"] = False
                                    cancel_thinking_watchdog()
                                    device_manager.set_device_state(client_mac, "listening")
                                    await websocket.send(json.dumps({"type": "interrupted"}))
                                
                                if getattr(content, "input_transcription", None):
                                    logger.info(f"User Speech Recognized: {content.input_transcription.text}")
                                    if not session_state.get("is_gemini_speaking"):
                                        await websocket.send(json.dumps({"type": "thinking"}))
                                if getattr(content, "output_transcription", None):
                                    logger.info(f"Gemini Speech: {content.output_transcription.text}")
                                    
                                # Логируем текст ответа Gemini напрямую
                                if getattr(response.server_content.model_turn, "parts", None):
                                    for part in response.server_content.model_turn.parts:
                                        if getattr(part, "text", None):
                                            logger.info(f"Gemini says: {part.text}")
                        
                            # Обработка вызовов функций (Home Assistant / Music Assistant)
                            if response.tool_call:
                                session_state["is_tool_pending"] = True
                                cancel_thinking_watchdog()
                                await websocket.send(json.dumps({"type": "thinking"}))
                                tool_logger.info(f"RAW Tool Call from Gemini: {response.tool_call}")
                                function_responses = []
                                _esp_cfg_t = device_manager.get_device_config(client_mac)
                                _esp_q_t = quiet_mode_singleton.is_active(options)
                                speaker_vol = compute_response_voice_gain(-28.0, _esp_cfg_t, options, _esp_q_t)
                                chime_vol_t = compute_earcon_volume(speaker_vol, _esp_cfg_t, options, _esp_q_t)

                                async def _esp_tool_feedback(kind: str, has_data: bool):
                                    if kind == "error":
                                        phrase = phrase_manager.get_phrase("device_error")
                                        if phrase:
                                            await phrase_manager.play_phrase(websocket, phrase, volume=speaker_vol)
                                        elif chime_vol_t > 0.0:
                                            await websocket.send(scale_pcm16(ERROR_CHIME, chime_vol_t))
                                    elif not has_data and chime_vol_t > 0.0:
                                        await websocket.send(scale_pcm16(SUCCESS_CHIME, chime_vol_t))

                                for fc in response.tool_call.function_calls:
                                    safe_result = await tool_executor.execute(
                                        fc.name,
                                        dict(fc.args) if fc.args else {},
                                        options,
                                        dev=device_manager.get_device(client_mac),
                                        on_feedback=_esp_tool_feedback,
                                        on_progress=None,
                                    )
                                    function_responses.append(types.FunctionResponse(
                                        name=fc.name,
                                        id=fc.id,
                                        response=safe_result,
                                    ))

                                if function_responses:
                                    tool_logger.info(f"Sending Tool Responses: {function_responses}")
                                    async with gemini_send_lock:
                                        await session.send_tool_response(function_responses=function_responses)
                                    session_state["is_tool_pending"] = False
                                    session_state["is_gemini_speaking"] = False
                                    session_state["first_audio_sent"] = False
                                    start_thinking_watchdog()
                                    
                except asyncio.CancelledError:
                    pass
                except ConnectionClosed:
                    logger.info("Client disconnected (Gemini read)")
                except Exception as e:
                    logger.error(f"Error receiving from Gemini: {e}")
                    cancel_thinking_watchdog()
                    # Произносим фразу ТОЛЬКО если пользователь прямо сейчас ждал ответа (был в активном диалоге)!
                    # В режиме покоя (IDLE) при обрыве или тайм-ауте сессии Google колонка обязана молчать!
                    if session_state.get("is_thinking") or session_state.get("is_gemini_speaking"):
                        phrase = phrase_manager.get_phrase("network_error")
                        if phrase:
                            logger.info("Playing dynamic network_error phrase (active user conversation interrupted)...")
                            try:
                                speaker_vol = float(device_manager.get_device_config(client_mac).get("speaker_volume", 0.5))
                                await phrase_manager.play_phrase(websocket, phrase, volume=speaker_vol)
                            except Exception:
                                pass
                    else:
                        logger.info("Gemini Live session disconnected while idle. Staying completely silent.")
                    try:
                        await websocket.send(json.dumps({"type": "sleep"}))
                    except Exception:
                        pass
                    await unduck_media()

            async def _force_wake_esp():
                logger.info(f"[ESP32] ⚡ Force wake triggered via Web UI for {client_mac}")
                session_state["utterance_buffer"] = collections.deque(maxlen=150)
                device_manager.set_device_state(client_mac, "listening")
                cancel_thinking_watchdog()
                session_state["is_gemini_speaking"] = False
                session_state["is_tool_pending"] = False
                session_state["first_audio_sent"] = False
                session_state["first_audio_received"] = False
                await duck_media()
                try:
                    await websocket.send(json.dumps({"type": "listen"}))
                except Exception:
                    pass
                if session_state.get("area_name"):
                    room_name = session_state["area_name"]
                    room_ctx = (
                        f"[КОНТЕКСТ ВЫЗОВА]: Тебя вызвали из комнаты: «{room_name}». "
                        f"Если запрос касается устройств без явного указания комнаты (например 'включи свет' или 'закрой шторы'), "
                        f"приоритетно управляй устройствами именно в комнате «{room_name}»."
                    )
                    try:
                        async with gemini_send_lock:
                            await session.send_client_content(
                                turns=[types.Content(parts=[types.Part(text=room_ctx)], role="user")],
                                turn_complete=False
                            )
                    except Exception:
                        pass
                return True

            device_manager.register_wake_handler(client_mac, _force_wake_esp)

            # Запускаем задачи параллельно
            tg.create_task(receive_from_client())
            tg.create_task(receive_from_gemini())
            
    except Exception as e:
        logger.error(f"Gemini Session Setup Error: {e}")
        try:
            await websocket.send(json.dumps({"type": "sleep"}))
        except Exception:
            pass
        await websocket.close()
    finally:
        try:
            await esp_conn_stack.aclose()
        except Exception:
            pass
        device_manager.unregister_wake_handler(client_mac, _force_wake_esp)
        device_manager.set_device_offline(client_mac, ws=websocket)

async def handle_pc_streamer(websocket, client_mac: str, reg_data: dict):
    """
    Обрабатывает подключение pc_streamer клиента:
    - Непрерывно принимает PCM 16 kHz
    - Детектирует вейкворд через WakeWordEngine (openWakeWord ONNX)
    - При срабатывании — открывает сессию Gemini, собирает ответ
    - Ответ сохраняется как WAV и передаётся на HA media_player
    """
    options = get_options()
    ha_api = ha_api_singleton
    dev_config = device_manager.get_device_config(client_mac)
    response_player = dev_config.get("response_player") or options.get("default_media_player", "auto")
    area_name = reg_data.get("area_name") or device_manager.get_device_area(client_mac)
    ww_threshold = float(dev_config.get("ww_threshold", _WW_DEFAULT_THRESHOLD))

    logger.info(f"[STREAMER] {client_mac} listening. response_player={response_player}, threshold={ww_threshold}")
    device_manager.set_device_state(client_mac, "listening")

    # Буфер и очередь для стриминга аудио во время активной сессии Gemini
    session_active = False
    streamer_state = "idle"  # "idle", "listening", "thinking", "speaking"
    user_has_spoken = False
    last_speech_time = 0.0
    session_start_time = 0.0
    last_session_end_time = 0.0
    cooldown_seconds = 2.0
    audio_queue: Optional[asyncio.Queue] = None
    gemini_audio_buf: list = []

    async def _run_gemini_session(preroll: bytes):
        """Открывает Gemini Live сессию, в реальном времени стримит микрофон и воспроизводит ответ."""
        nonlocal session_active, audio_queue, streamer_state, user_has_spoken, last_speech_time, session_start_time
        session_active = True
        streamer_state = "listening"
        user_has_spoken = False
        session_start_time = time.time()
        last_speech_time = session_start_time
        device_manager.set_device_state(client_mac, "listening")

        api_key_str = (options.get("gemini_api_key") or "").strip()
        api_key = get_active_api_key(api_key_str)
        if not api_key:
            logger.error("[STREAMER] Gemini API key missing, cannot start session.")
            session_active = False
            audio_queue = None
            return

        # Формируем системный промпт
        full_prompt = await build_system_prompt(options, ha_api, area_name=area_name, mode="satellite")

        vad_silence = int(options.get("vad_silence_duration_ms", 600))
        gemini_client = GeminiProxyClient(
            api_key=api_key,
            system_prompt=full_prompt,
            ha_api=ha_api,
            voice_name=options.get("voice_name", "Charon"),
            model=options.get("gemini_model", DEFAULT_GEMINI_MODEL),
            enable_google_search=options.get("enable_google_search", True),
            vad_silence_duration_ms=vad_silence
        )

        pcm_response_chunks = []
        gemini_is_speaking = False

        async def _stream_mic_to_gemini(session):
            """Непрерывно перекачивает аудио из очереди микрофона в Gemini Live."""
            try:
                # 1. Отправляем pre-roll (звук до вейкворда)
                if preroll:
                    await session.send_realtime_input(
                        audio=types.Blob(data=preroll, mime_type="audio/pcm;rate=16000")
                    )
                # 2. Непрерывно пересылаем входящие куски голоса пользователя
                while session_active:
                    chunk = await audio_queue.get()
                    if chunk is None:
                        break
                    # Если Gemini в данный момент воспроизводит речь, не отправляем звук микрофона
                    # в сокет Gemini Live, чтобы не вызывать ложное самоперебивание (AEC/Barge-in lock)
                    if gemini_is_speaking:
                        continue
                    await session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                    )
            except asyncio.CancelledError:
                pass
            except Exception as e_stream:
                logger.debug(f"[STREAMER] Mic streaming worker note for {client_mac}: {e_stream}")

        async def _receive_from_gemini(session):
            nonlocal gemini_is_speaking, streamer_state, last_session_end_time
            """Принимает аудиоответ от Gemini до наступления turn_complete."""
            async for response in session.receive():
                if response.server_content and response.server_content.model_turn:
                    gemini_is_speaking = True
                    streamer_state = "speaking"
                    device_manager.set_device_state(client_mac, "speaking")
                    current_cfg = device_manager.get_device_config(client_mac)
                    active_vol = compute_response_voice_gain(-28.0, current_cfg, options, quiet_mode_singleton.is_active(options))
                    active_out_mode = current_cfg.get("audio_output_mode", "stream")
                    for part in response.server_content.model_turn.parts:
                        if part.inline_data and part.inline_data.data:
                            scaled_chunk = scale_pcm16(part.inline_data.data, active_vol)
                            pcm_response_chunks.append(scaled_chunk)
                            if active_out_mode == "stream":
                                try:
                                    await websocket.send(scaled_chunk)
                                except Exception:
                                    pass
                if response.tool_call:
                    logger.info(f"[STREAMER] RAW Tool Call from Gemini: {response.tool_call}")
                    function_responses = []
                    current_cfg = device_manager.get_device_config(client_mac)
                    _st_q = quiet_mode_singleton.is_active(options)
                    _st_base = compute_response_voice_gain(-28.0, current_cfg, options, _st_q)
                    active_vol = compute_earcon_volume(_st_base, current_cfg, options, _st_q)

                    async def _streamer_tool_feedback(kind: str, has_data: bool):
                        try:
                            if active_vol <= 0.0:
                                return
                            if kind == "error":
                                await websocket.send(scale_pcm16(ERROR_CHIME, active_vol))
                            elif not has_data:
                                await websocket.send(scale_pcm16(SUCCESS_CHIME, active_vol))
                        except Exception:
                            pass

                    for fc in response.tool_call.function_calls:
                        safe_result = await tool_executor.execute(
                            fc.name,
                            dict(fc.args) if fc.args else {},
                            options,
                            dev=device_manager.get_device(client_mac),
                            on_feedback=_streamer_tool_feedback,
                        )
                        function_responses.append(types.FunctionResponse(
                            name=fc.name,
                            id=fc.id,
                            response=safe_result,
                        ))
                    if function_responses:
                        logger.info(f"[STREAMER] Sending Tool Responses: {function_responses}")
                        await session.send_tool_response(function_responses=function_responses)
                if response.server_content and getattr(response.server_content, "turn_complete", False):
                    gemini_is_speaking = False
                    streamer_state = "idle"
                    last_session_end_time = time.time()
                    if ww_engine:
                        ww_engine.reset(client_mac)
                    logger.info(f"[STREAMER] Gemini turn complete for {client_mac}.")
                    current_cfg = device_manager.get_device_config(client_mac)
                    active_out_mode = current_cfg.get("audio_output_mode", "stream")
                    if active_out_mode == "stream":
                        try:
                            await websocket.send(json.dumps({"type": "sleep"}))
                        except Exception:
                            pass
                    break

        sender_task = None
        try:
            async with gemini_client.connect() as session:
                sender_task = asyncio.create_task(_stream_mic_to_gemini(session))
                # Ограничиваем сессию таймаутом 35 секунд на случай молчания
                await asyncio.wait_for(_receive_from_gemini(session), timeout=35.0)
        except asyncio.TimeoutError:
            logger.info(f"[STREAMER] Gemini session completed by silence timeout for {client_mac}.")
        except Exception as e:
            logger.error(f"[STREAMER] Gemini session error for {client_mac}: {e}")
        finally:
            session_active = False
            streamer_state = "idle"
            last_session_end_time = time.time()
            if ww_engine:
                ww_engine.reset(client_mac)
            if audio_queue:
                audio_queue.put_nowait(None)
            if sender_task and not sender_task.done():
                sender_task.cancel()
            audio_queue = None
            device_manager.set_device_state(client_mac, "idle")

        if not pcm_response_chunks:
            logger.warning(f"[STREAMER] No audio received from Gemini for {client_mac}.")
            return

        # Упаковываем PCM в WAV и кэшируем (для Web UI и внешнего плеера)
        raw_pcm = b"".join(pcm_response_chunks)
        wav_bytes = pcm16_to_wav(raw_pcm, sample_rate=24000)
        device_manager.save_response_wav(client_mac, wav_bytes)

        # Сохраняем голосовую реплику пользователя для кнопки «💬 Реплика»
        if preroll or gemini_audio_buf:
            device_manager.save_last_utterance(client_mac, preroll + b"".join(gemini_audio_buf))
            gemini_audio_buf.clear()

        current_cfg = device_manager.get_device_config(client_mac)
        out_mode = current_cfg.get("audio_output_mode", "stream")
        if out_mode == "external_player":
            resp_p = current_cfg.get("response_player") or response_player
            player = resp_p if resp_p and resp_p != "auto" else None
            if not player:
                logger.warning(f"[STREAMER] No response_player configured for {client_mac}. Set it in device settings.")
                return

            wav_url = f"{get_local_addon_base_url()}/api/virtual/{client_mac}/response.wav"
            logger.info(f"[STREAMER] Playing response on {player}: {wav_url}")
            try:
                await ha_api.call_service("media_player", "play_media", {
                    "entity_id": player,
                    "media_content_id": wav_url,
                    "media_content_type": "music"
                })
                # Сигнал готовности на стример
                try:
                    _st_q2 = quiet_mode_singleton.is_active(options)
                    _st_base2 = compute_response_voice_gain(-28.0, current_cfg, options, _st_q2)
                    active_vol = compute_earcon_volume(_st_base2, current_cfg, options, _st_q2)
                    if active_vol > 0.0:
                        await websocket.send(scale_pcm16(SUCCESS_CHIME, active_vol))
                except Exception:
                    pass
            except Exception as e:
                logger.error(f"[STREAMER] Failed to play media on {player}: {e}")

    async def _force_wake_streamer():
        nonlocal session_active, audio_queue, streamer_state, user_has_spoken, last_speech_time, session_start_time
        if session_active:
            logger.info(f"[STREAMER] Session already active for {client_mac}, ignoring duplicate force wake.")
            return True
        logger.info(f"[STREAMER] ⚡ Force wake triggered via Web UI for {client_mac}")
        try:
            await websocket.send(json.dumps({"type": "listen"}))
        except Exception:
            pass
        try:
            _fw_cfg = device_manager.get_device_config(client_mac)
            _fw_q = quiet_mode_singleton.is_active(options)
            _fw_base = compute_ambient_gain(None, _fw_cfg, options, _fw_q)
            _fw_vol = compute_earcon_volume(_fw_base, _fw_cfg, options, _fw_q)
            if _fw_vol > 0.0:
                await websocket.send(scale_pcm16(SUCCESS_CHIME, _fw_vol))
        except Exception:
            pass
        gemini_audio_buf.clear()
        audio_queue = asyncio.Queue()
        asyncio.create_task(_run_gemini_session(b""))
        return True

    device_manager.register_wake_handler(client_mac, _force_wake_streamer)

    try:
        async for message in websocket:
            if isinstance(message, bytes):
                # Проверяем, активен ли режим отладки/теста микрофона для этого устройства
                if device_manager.is_mic_test_active(client_mac):
                    device_manager.append_mic_test_chunk(client_mac, message)
                    if time.time() >= device_manager.get_mic_test_end_time(client_mac):
                        device_manager.finish_mic_test(client_mac)
                    continue

                # Если сессия диалога с Gemini активна — энергетический VAD конца речи
                if session_active:
                    dev_cfg = device_manager.get_device_config(client_mac)
                    sil_thresh = float(dev_cfg.get("silence_threshold_energy", 180))
                    sil_timeout = float(dev_cfg.get("silence_timeout_ms", 700)) / 1000.0
                    listen_to = float(dev_cfg.get("listen_timeout_s", 6))
                    raw_rms = calculate_pcm_rms(message)

                    if streamer_state == "listening":
                        now = time.time()
                        if raw_rms >= sil_thresh:
                            user_has_spoken = True
                            last_speech_time = now
                            if audio_queue is not None:
                                audio_queue.put_nowait(message)
                                gemini_audio_buf.append(message)
                        else:
                            if user_has_spoken:
                                if now - last_speech_time > sil_timeout:
                                    logger.info(f"[STREAMER] End of speech detected for {client_mac} (silence > {sil_timeout*1000:.0f}ms). Switching to THINKING.")
                                    streamer_state = "thinking"
                                    device_manager.set_device_state(client_mac, "thinking")
                                    try:
                                        await websocket.send(json.dumps({"type": "thinking"}))
                                    except Exception:
                                        pass
                                    if audio_queue is not None:
                                        silence_chunk = b"\x00" * 1024
                                        for _ in range(28):
                                            audio_queue.put_nowait(silence_chunk)
                                else:
                                    if audio_queue is not None:
                                        audio_queue.put_nowait(message)
                                        gemini_audio_buf.append(message)
                            else:
                                if now - session_start_time > listen_to:
                                    logger.info(f"[STREAMER] Listen timeout ({listen_to}s) with no speech for {client_mac}. Going to sleep.")
                                    session_active = False
                                    streamer_state = "idle"
                                    last_session_end_time = now
                                    if ww_engine:
                                        ww_engine.reset(client_mac)
                                    device_manager.set_device_state(client_mac, "idle")
                                    if audio_queue:
                                        audio_queue.put_nowait(None)
                                    audio_queue = None
                                    try:
                                        await websocket.send(json.dumps({"type": "sleep"}))
                                    except Exception:
                                        pass
                                else:
                                    if audio_queue is not None:
                                        audio_queue.put_nowait(message)
                                        gemini_audio_buf.append(message)

                    calc_dbfs = float(round(20.0 * math.log10(max(1.0, raw_rms) / 32768.0), 1))
                    device_manager.update_ww_score(client_mac, 0.0, peak_score=0.0, rms_dbfs=calc_dbfs)

                # Прогоняем PCM через вейкворд (когда нет активной сессии и прошел кулдаун)
                now = time.time()
                is_cooldown = (now - last_session_end_time < cooldown_seconds)
                if not session_active and not is_cooldown and ww_engine and ww_engine.is_ready:
                    dev_cfg = device_manager.get_device_config(client_mac)
                    dev_thresh = dev_cfg.get("ww_threshold")
                    active_thresh = float(dev_thresh) if dev_thresh is not None else ww_engine.threshold
                    score, peak, rms = ww_engine.process_chunk(message, client_mac, custom_threshold=active_thresh)
                    device_manager.update_ww_score(client_mac, score, peak_score=peak, rms_dbfs=rms)

                    if ww_engine.is_triggered(client_mac):
                        preroll = ww_engine.consume_preroll(client_mac)
                        # Сбрасываем внутренний буфер и скор нейросети во избежание залипания
                        ww_engine.reset(client_mac)
                        device_manager.update_ww_score(client_mac, 0.0, peak_score=0.0, rms_dbfs=rms)
                        # Отправляем звуковой сигнал chime клиенту
                        try:
                            _ww_q = quiet_mode_singleton.is_active(options)
                            _ww_base = compute_ambient_gain(None, dev_cfg, options, _ww_q)
                            _ww_vol = compute_earcon_volume(_ww_base, dev_cfg, options, _ww_q)
                            if _ww_vol > 0.0:
                                await websocket.send(scale_pcm16(SUCCESS_CHIME, _ww_vol))
                        except Exception:
                            pass
                        gemini_audio_buf.clear()
                        audio_queue = asyncio.Queue()
                        asyncio.create_task(_run_gemini_session(preroll))
                elif not session_active:
                    # Резервный расчет громкости микрофона (гарантирует живую шкалу даже если модель не загружена)
                    raw_rms = calculate_pcm_rms(message)
                    calc_dbfs = float(round(20.0 * math.log10(max(1.0, raw_rms) / 32768.0), 1))
                    device_manager.update_ww_score(client_mac, 0.0, peak_score=0.0, rms_dbfs=calc_dbfs)

            elif isinstance(message, str):
                try:
                    data = json.loads(message)
                    msg_type = data.get("type")
                    if msg_type == "heartbeat":
                        device_manager.update_heartbeat(
                            client_mac,
                            rssi=data.get("rssi", 0),
                            uptime=data.get("uptime", 0),
                            state=data.get("state")
                        )
                    elif msg_type == "update_config":
                        # Клиент может обновить ww_threshold и response_player на лету
                        cfg = data.get("config", {})
                        if "ww_threshold" in cfg:
                            ww_threshold = float(cfg["ww_threshold"])
                            await device_manager.update_device_config(client_mac, {"ww_threshold": ww_threshold})
                        if "response_player" in cfg:
                            response_player = cfg["response_player"]
                            await device_manager.update_device_config(client_mac, {"response_player": response_player})
                except Exception as e:
                    logger.debug(f"[STREAMER] Text message parse error: {e}")

    except ConnectionClosed:
        logger.info(f"[STREAMER] {client_mac} disconnected.")
    except Exception as e:
        logger.error(f"[STREAMER] Unexpected error for {client_mac}: {e}")
    finally:
        device_manager.unregister_wake_handler(client_mac)
        if ww_engine:
            ww_engine.reset(client_mac)
        device_manager.set_device_offline(client_mac, ws=websocket)


async def handle_yandex_station_streamer(websocket, client_mac: str, reg_data: dict):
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
    device_manager.set_device_state(client_mac, "idle")
    try:
        _sync_cfg = dict(device_manager.get_device_config(client_mac) or {})
        if _sync_cfg:
            await websocket.send(json.dumps({"type": "set_config", "config": _sync_cfg}))
            logger.info(
                f"[YANDEX-WS] Synced full server config to {client_mac} on connect "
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
            "- Speech Directive: Output strictly spoken, natural Russian. 1-2 concise spoken sentences."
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
        turn_voice_gain = 1.0
        turn_discarded_silent = False
        session_active = True
        gemini_is_speaking = False
        gemini_responded = False
        device_manager.set_device_state(client_mac, "listening")
        await _send_json({"type": "state", "state": "listening"})

        # Опциональный мягкий сигнал активации «слушаю» (отключается или приглушается в тихом режиме)
        wake_preset = options.get("earcon_wake_preset", "soft_chime")
        if wake_preset and wake_preset != "none" and not (quiet_active and options.get("quiet_mode_mute_wake_earcon", True)):
            dev_cfg_init = device_manager.get_device_config(client_mac)
            pre_gain = compute_ambient_gain(last_ambient_dbfs, dev_cfg_init, options, quiet_active)
            wake_vol = compute_earcon_volume(pre_gain, dev_cfg_init, options, quiet_active, base_mult=0.65)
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
                                    logger.info(f"[YANDEX-WS] Tool Call from Gemini: {response.tool_call}")
                                    device_manager.set_device_state(client_mac, "thinking")
                                    await _send_json({"type": "state", "state": "thinking"})
                                    function_responses = []
                                    station_media_holder = {"data": None}
                                    station_fallback_media = []

                                    async def _station_on_media(frames_list, ref_list):
                                        station_media_holder["data"] = (list(frames_list or []), list(ref_list or []))
                                        return True

                                    for fc in response.tool_call.function_calls:
                                        if (
                                            fc.name in ("web_search", "ask_big_model", "compare_prices", "cian_search", "cian_card", "mail_search", "inspect_camera")
                                            or fc.name.startswith(("yandex_maps_", "kinowatch_", "search_"))
                                        ):
                                            await _stop_thinking_filler()
                                            asyncio.create_task(_play_thinking_filler_now())
                                        station_media_holder["data"] = None
                                        tool_res = await tool_executor.execute(
                                            fc.name,
                                            dict(fc.args) if fc.args else {},
                                            options,
                                            dev=device_manager.get_device(client_mac),
                                            turn_state=turn_state,
                                            on_progress=None,
                                            on_media=_station_on_media,
                                        )
                                        _sm = station_media_holder["data"]
                                        if _sm:
                                            fr, attached = build_function_response_with_media(
                                                fc.id, fc.name, tool_res, _sm[0], _sm[1]
                                            )
                                            if attached:
                                                logger.info(
                                                    f"[YANDEX-WS] Attached {len(_sm[0])} frame(s) + {len(_sm[1])} ref(s) "
                                                    f"into FunctionResponse.parts for {fc.name}"
                                                )
                                                station_fallback_media.append((_sm[0], _sm[1]))
                                            else:
                                                await send_live_media_via_client_content(
                                                    session, _sm[0], _sm[1], tag="YANDEX-WS"
                                                )
                                            function_responses.append(fr)
                                        else:
                                            function_responses.append(types.FunctionResponse(
                                                name=fc.name,
                                                id=fc.id,
                                                response=tool_res,
                                            ))
                                    try:
                                        await session.send_tool_response(function_responses=function_responses)
                                    except Exception as e_tr:
                                        if station_fallback_media:
                                            logger.warning(f"[YANDEX-WS] FunctionResponse.parts rejected ({e_tr}), falling back to send_client_content")
                                            for _f_list, _r_list in station_fallback_media:
                                                await send_live_media_via_client_content(session, _f_list, _r_list, tag="YANDEX-WS")
                                            plain_resps = [
                                                types.FunctionResponse(id=fr.id, name=fr.name, response=fr.response)
                                                for fr in function_responses
                                            ]
                                            await session.send_tool_response(function_responses=plain_resps)
                                        else:
                                            raise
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
                vol = turn_voice_gain if turn_voice_gain > 0.0 else 0.8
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
                if not no_eos_timed_out:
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
                            },
                        )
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


async def handle_watch_client(websocket, client_mac: str, reg_data: dict):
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
                                function_responses = []

                                async def _watch_progress(msg: str):
                                    if msg:
                                        await _send_json({"type": "tool_call", "name": "progress", "label": msg})

                                watch_media_holder = {"data": None}
                                watch_fallback_media = []

                                async def _watch_on_media(frames_list, ref_list):
                                    watch_media_holder["data"] = (list(frames_list or []), list(ref_list or []))
                                    return True

                                for fc in response.tool_call.function_calls:
                                    await _send_json({"type": "tool_call", "name": fc.name})
                                    watch_media_holder["data"] = None
                                    tool_res = await tool_executor.execute(
                                        fc.name,
                                        dict(fc.args) if fc.args else {},
                                        options,
                                        dev=device_manager.get_device(client_mac),
                                        turn_state=turn_state,
                                        on_progress=_watch_progress,
                                        on_media=_watch_on_media,
                                    )
                                    _wm = watch_media_holder["data"]
                                    if _wm:
                                        fr, attached = build_function_response_with_media(
                                            fc.id, fc.name, tool_res, _wm[0], _wm[1]
                                        )
                                        if attached:
                                            logger.info(
                                                f"[WATCH-WS] Attached {len(_wm[0])} frame(s) + {len(_wm[1])} ref(s) "
                                                f"into FunctionResponse.parts for {fc.name}"
                                            )
                                            watch_fallback_media.append((_wm[0], _wm[1]))
                                        else:
                                            async with gemini_send_lock:
                                                await send_live_media_via_client_content(
                                                    session, _wm[0], _wm[1], tag="WATCH-WS"
                                                )
                                        function_responses.append(fr)
                                    else:
                                        function_responses.append(types.FunctionResponse(
                                            name=fc.name,
                                            id=fc.id,
                                            response=tool_res,
                                        ))

                                if function_responses:
                                    async with gemini_send_lock:
                                        try:
                                            await session.send_tool_response(function_responses=function_responses)
                                        except Exception as e_tr:
                                            if watch_fallback_media:
                                                logger.warning(f"[WATCH-WS] FunctionResponse.parts rejected ({e_tr}), falling back to send_client_content")
                                                for _f_list, _r_list in watch_fallback_media:
                                                    await send_live_media_via_client_content(session, _f_list, _r_list, tag="WATCH-WS")
                                                plain_resps = [
                                                    types.FunctionResponse(id=fr.id, name=fr.name, response=fr.response)
                                                    for fr in function_responses
                                                ]
                                                await session.send_tool_response(function_responses=plain_resps)
                                            else:
                                                raise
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


async def _memory_cleanup_loop():
    """Фоновая умная очистка памяти и списков каждые 6 часов."""
    await asyncio.sleep(60)
    while True:
        try:
            from db import db_singleton
            prov = db_singleton.get_provider("builtin.memory", mask_secrets=False)
            if prov and prov.get("enabled"):
                cfg = prov.get("config") or {}
                res = db_singleton.run_memory_cleanup(
                    auto_cleanup_days=int(cfg.get("auto_cleanup_days") or 30),
                    archive_days=int(cfg.get("archive_days") or 14),
                    max_active_items=int(cfg.get("max_active_items") or 500),
                )
                logger.info(f"[MEMORY] Scheduled smart cleanup: {res.get('summary')}")
            sched_res = db_singleton.cleanup_scheduler_data()
            if sched_res.get("deleted_jobs") or sched_res.get("deleted_runs"):
                logger.info(f"[SCHEDULER] Cleanup: {sched_res}")
            rich_del = db_singleton.cleanup_rich_results(ttl_hours=72, max_items=50)
            if rich_del:
                logger.info(f"[RICH_CACHE] Cleaned up {rich_del} expired rich results")
            dlg_del = db_singleton.cleanup_dialogue_messages(ttl_days=14, max_rows=5000)
            if dlg_del:
                logger.info(f"[DIALOGUE] Cleaned up {dlg_del} old dialogue messages")
        except Exception as e:
            logger.warning(f"[MEMORY] Cleanup loop error: {e}")
        await asyncio.sleep(6 * 3600)


def sync_ww_engine(opts: dict) -> None:
    """Создаёт, обновляет или выгружает серверный WakeWordEngine согласно настройкам."""
    global ww_engine
    enabled = bool(opts.get("ww_server_enabled", False))
    if not enabled:
        if ww_engine is not None:
            ww_engine = None
            logger.info("[WW] Server-side wake word engine unloaded (disabled in settings).")
        return

    model_path = str(opts.get("ww_server_model_path") or _WW_MODEL_PATH).strip() or _WW_MODEL_PATH
    thr = float(opts.get("ww_server_threshold", _WW_DEFAULT_THRESHOLD))
    vad_thr = float(opts.get("ww_server_vad_threshold", 0.35))
    patience = int(opts.get("ww_server_patience", 2))
    cap_on = bool(opts.get("ww_server_capture_enabled", False))
    cap_thr = float(opts.get("ww_server_capture_threshold", 0.55))

    if ww_engine is None:
        ww_engine = WakeWordEngine(
            model_path=model_path,
            threshold=thr,
            vad_threshold=vad_thr,
            patience=patience,
            capture_enabled=cap_on,
            capture_threshold=cap_thr,
        )
        if ww_engine.is_ready:
            logger.info(
                f"[WW] Server-side wake word engine ready (mode={ww_engine.backend_mode}, "
                f"threshold={thr}, vad={vad_thr}, patience={patience})."
            )
        else:
            logger.warning(f"[WW] Server-side wake word engine NOT ready: {ww_engine.last_error}")
    else:
        if model_path != ww_engine.model_path:
            ww_engine.reload_model(model_path)
        ww_engine.update_settings(
            threshold=thr,
            vad_threshold=vad_thr,
            patience=patience,
            capture_enabled=cap_on,
            capture_threshold=cap_thr,
        )


async def main():
    port = 8765
    logger.info(f"Porfiriy Backend Server starting on ws://0.0.0.0:{port} ...")
    
    # Загружаем / генерируем динамический кэш фраз Порфирия
    options = get_options()
    phrase_manager.load_from_cache()
    asyncio.create_task(phrase_manager.initialize(options))
    
    # 0. Запуск динамического обнаружения доступных моделей Gemini, умной очистки памяти, планировщика и шлюза Telegram
    asyncio.create_task(refresh_available_models())
    asyncio.create_task(_memory_cleanup_loop())
    try:
        from big_models import big_model_pool_singleton
        big_model_pool_singleton.configure_db(db_singleton)
        asyncio.create_task(
            big_model_pool_singleton.start_periodic_health_check(
                get_options,
                refresh_models_cb=refresh_available_models,
                interval_s=4 * 3600,
            )
        )
    except Exception as e_bm_init:
        logger.warning(f"Failed to start BigModelPool periodic health check: {e_bm_init}")
    try:
        from voiceprint import voiceprint_singleton
        if voiceprint_singleton.has_enrolled_users() and not voiceprint_singleton.is_model_ready():
            asyncio.create_task(voiceprint_singleton.ensure_model())
    except Exception:
        pass
    from scheduler import scheduler_singleton
    scheduler_singleton.configure(
        ha_api=ha_api_singleton,
        tool_executor=tool_executor,
        device_manager=device_manager,
        options_callback=get_options,
    )
    asyncio.create_task(scheduler_singleton.start())
    try:
        from intercom_watcher import intercom_watcher_singleton
        asyncio.create_task(intercom_watcher_singleton.restore_if_active(ha_api_singleton, get_options()))
    except Exception as e_ic_res:
        logger.warning(f"Failed to restore IntercomWatcher: {e_ic_res}")
    telegram_gateway = TelegramBotGateway(ha_api_singleton, tool_executor, get_options, device_manager=device_manager)
    asyncio.create_task(telegram_gateway.start())
    try:
        from cluster_manager import cluster_manager_singleton
        cluster_manager_singleton.configure(
            db=db_singleton,
            ha_api=ha_api_singleton,
            tool_executor=tool_executor,
            options_callback=get_options,
            options_save_callback=save_options,
            telegram_gateway=telegram_gateway,
        )
        asyncio.create_task(cluster_manager_singleton.start())
    except Exception as e_cl:
        logger.warning(f"Failed to start ClusterManager: {e_cl}")

    # 1. Инициализация серверного WakeWordEngine (LiveKit v2 / openWakeWord ONNX)
    sync_ww_engine(options)

    # 2. Запуск MQTT Discovery Manager и менеджера тихого режима
    ha_api = ha_api_singleton
    quiet_mode_singleton.configure(
        ha_api=ha_api,
        device_manager=device_manager,
        options_callback=get_options,
    )
    asyncio.create_task(quiet_mode_singleton.start())
    mqtt_manager = MQTTDiscoveryManager(device_manager, options)
    presence_proxy_singleton.configure(db_singleton, ha_api, mqtt_manager)
    asyncio.create_task(mqtt_manager.start())
    asyncio.create_task(presence_proxy_singleton.sync_all())
    
    # 3. Запуск Ingress Web Server (порт 8099)
    web_server = WebServer(
        device_manager, 
        ha_api, 
        get_options, 
        options_save_callback=save_options, 
        phrase_manager=phrase_manager, 
        models_callback=get_available_models,
        refresh_models_callback=refresh_available_models,
        ww_engine_callback=lambda: ww_engine,
        ww_engine_sync_callback=sync_ww_engine,
        port=8099
    )
    asyncio.create_task(web_server.start())
    
    # 4. Поднимаем WebSocket аудио-сервер (порт 8765)
    try:
        async with websockets.serve(handle_client, "0.0.0.0", port, ping_interval=30, ping_timeout=60):
            await asyncio.Future()  # run forever
    finally:
        mqtt_manager.stop()

if __name__ == "__main__":
    asyncio.run(main())
