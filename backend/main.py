"""Porfiriy Voice Assistant — Application Bootstrap & AppContext Wiring."""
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


from app_context import AppContext, set_app_context
from capabilities import capability_registry_singleton
from channels import handle_watch_client, handle_ws_connection, handle_yandex_station_streamer
from kernel import porfiriy_kernel_singleton

porfiriy_kernel_singleton.configure(ha_api=ha_api_singleton, tool_executor=tool_executor, options_callback=get_options)
handle_client = handle_ws_connection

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
    try:
        from agy_agent_client import agy_job_watcher_singleton
        asyncio.create_task(agy_job_watcher_singleton.restore_if_active(ha_api_singleton))
    except Exception as e_agy_res:
        logger.warning(f"Failed to restore AgyJobWatcher: {e_agy_res}")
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
    try:
        from station_health_watcher import station_health_watcher_singleton
        station_health_watcher_singleton.configure(device_manager=device_manager, db=db_singleton, ha_api=ha_api_singleton)
        asyncio.create_task(station_health_watcher_singleton.start())
    except Exception as e_sw:
        logger.warning(f"Failed to start StationHealthWatcher: {e_sw}")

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

    async def _on_presence_for_intercom(user, new_st, old_st):
        try:
            from intercom_watcher import intercom_watcher_singleton
            await intercom_watcher_singleton.on_user_presence_changed(
                user, new_st, old_st, presence_proxy_singleton, ha_api, get_options()
            )
        except Exception as e_ic_pr:
            logger.warning(f"[INTERCOM] Presence auto-watch error: {e_ic_pr}")

    presence_proxy_singleton.add_on_change_callback(_on_presence_for_intercom)
    asyncio.create_task(mqtt_manager.start())

    async def _init_presence_and_intercom():
        await presence_proxy_singleton.sync_all()
        try:
            from intercom_watcher import intercom_watcher_singleton
            await intercom_watcher_singleton.reconcile_auto_watch(
                presence_proxy_singleton, ha_api, get_options()
            )
        except Exception as e_ic_rec:
            logger.warning(f"[INTERCOM] Initial auto-watch reconcile error: {e_ic_rec}")

    asyncio.create_task(_init_presence_and_intercom())
    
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
    
    set_app_context(AppContext(
        db=db_singleton, ha_api=ha_api_singleton, device_manager=device_manager,
        phrase_manager=phrase_manager, capability_registry=capability_registry_singleton,
        tool_executor=tool_executor, kernel=porfiriy_kernel_singleton,
        scheduler=scheduler_singleton, quiet_mode=quiet_mode_singleton,
        presence_proxy=presence_proxy_singleton, mqtt_manager=mqtt_manager,
        telegram_gateway=telegram_gateway, web_server=web_server,
        get_options=get_options, save_options=save_options,
    ))

    # 4. Поднимаем WebSocket аудио-сервер (порт 8765)
    try:
        async with websockets.serve(handle_ws_connection, "0.0.0.0", port, ping_interval=30, ping_timeout=60):
            await asyncio.Future()  # run forever
    finally:
        mqtt_manager.stop()

if __name__ == "__main__":
    asyncio.run(main())
