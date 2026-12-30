"""HTTP API & Ingress Web Server (`WebServer`).

Listens simultaneously on:
- `:8099` — Home Assistant Ingress UI & local admin HTTP API
- `:8000` — External P2P WireGuard Cluster sync/delegation, Wear OS APK OTA, and Station AirPlay callbacks

Domain route handlers are modularized in `backend/api/`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional

from aiohttp import web

from api import (
    DebugAndLegacyRoutesMixin,
    DevicesAndStationRoutesMixin,
    ProvidersAndPluginsRoutesMixin,
    SystemClusterSchedulesRoutesMixin,
    UsersAndBiometricsRoutesMixin,
)
from big_models import big_model_pool_singleton
from config import get_addon_version
from db import db_singleton
from mcp_client import mcp_http_client_singleton
from presence_proxy import presence_proxy_singleton
from quasar_manager import QuasarManager
from quiet_mode import quiet_mode_singleton
from scheduler import scheduler_singleton
from serper_search import serper_search_singleton
from station_ducking import StationDuckingManager
from ww_capture import ww_capture_store

logger = logging.getLogger("web_server")


class WebServer(
    DevicesAndStationRoutesMixin,
    UsersAndBiometricsRoutesMixin,
    ProvidersAndPluginsRoutesMixin,
    SystemClusterSchedulesRoutesMixin,
    DebugAndLegacyRoutesMixin,
):
    def __init__(self, device_manager, ha_api, options_callback, options_save_callback: Optional[Callable[[Dict[str, Any]], None]] = None, phrase_manager=None, models_callback: Optional[Callable[[], List[Dict[str, Any]]]] = None, refresh_models_callback=None, ww_engine_callback=None, ww_engine_sync_callback=None, port: int = 8099):
        self.device_manager = device_manager
        self.ha_api = ha_api
        self.options_callback = options_callback
        self.options_save_callback = options_save_callback
        self.phrase_manager = phrase_manager
        self.models_callback = models_callback
        self.refresh_models_callback = refresh_models_callback
        self.ww_engine_callback = ww_engine_callback  # () -> WakeWordEngine | None
        self.ww_engine_sync_callback = ww_engine_sync_callback  # (opts: dict) -> None
        self.port = port
        self.app = web.Application(client_max_size=64 * 1024 * 1024)
        self.sse_queues = set()
        self.static_dir = os.path.join(os.path.dirname(__file__), "static")
        
        # Подписываемся на события device_manager для SSE
        self.device_manager.add_subscriber(self._on_device_event)

        # Серверный авто-дакинг для Яндекс Станции через Home Assistant (AirPlay <-> Squeezelite)
        self.ducking_manager = StationDuckingManager(self.device_manager, self.ha_api)

        # Менеджер управления нативной Яндекс Станцией через SSH
        self.quasar_manager = QuasarManager()

        self._setup_routes()

    def _setup_routes(self):
        self.app.router.add_get("/", self.handle_index)
        self.app.router.add_get("/api/devices", self.handle_get_devices)
        self.app.router.add_post("/api/devices/yandex/add", self.handle_add_yandex_station)
        self.app.router.add_get("/api/quasar/config", self.handle_get_quasar_config)
        self.app.router.add_post("/api/quasar/config", self.handle_save_quasar_config)
        self.app.router.add_get("/api/quasar/version", self.handle_get_quasar_version)
        self.app.router.add_post("/api/quasar/update", self.handle_update_quasar)
        self.app.router.add_post("/api/quasar/squeezelite", self.handle_quasar_squeezelite)
        self.app.router.add_post("/api/quasar/airplay", self.handle_quasar_airplay)
        self.app.router.add_post("/api/station/alice_state", self.handle_station_alice_state)
        self.app.router.add_post("/api/station/airplay_state", self.handle_station_airplay_state)
        self.app.router.add_get("/api/quasar/extract-ha-keywords", self.handle_extract_ha_keywords)
        self.app.router.add_post("/api/quasar/test-route", self.handle_quasar_test_route)
        self.app.router.add_delete("/api/devices/{mac}", self.handle_delete_device)
        self.app.router.add_post("/api/devices/{mac}/config", self.handle_device_config)
        self.app.router.add_post("/api/devices/bulk_config", self.handle_bulk_config)
        self.app.router.add_post("/api/devices/{mac}/beep", self.handle_device_beep)
        self.app.router.add_post("/api/devices/{mac}/reboot", self.handle_device_reboot)
        self.app.router.add_post("/api/devices/{mac}/wake", self.handle_device_wake)
        self.app.router.add_post("/api/devices/{mac}/stop", self.handle_device_stop)
        self.app.router.add_get("/api/areas", self.handle_get_areas)
        self.app.router.add_get("/api/media_players", self.handle_get_media_players)
        self.app.router.add_get("/api/global", self.handle_get_global)
        self.app.router.add_post("/api/global", self.handle_set_global)
        self.app.router.add_get("/api/intercom_watch", self.handle_get_intercom_watch)
        self.app.router.add_post("/api/intercom_watch", self.handle_post_intercom_watch)
        self.app.router.add_post("/api/models/refresh", self.handle_refresh_models)
        self.app.router.add_post("/api/phrases/regenerate", self.handle_regenerate_phrases)
        self.app.router.add_get("/api/phrases/status", self.handle_phrases_status)
        self.app.router.add_get("/api/firmware/info", self.handle_firmware_info)
        self.app.router.add_get("/api/watch/apk/info", self.handle_watch_apk_info)
        self.app.router.add_get("/api/watch/apk/download", self.handle_watch_apk_download)
        self.app.router.add_post("/api/devices/{mac}/ota", self.handle_device_ota)
        self.app.router.add_post("/api/devices/bulk_ota", self.handle_bulk_ota)
        self.app.router.add_post("/api/devices/{mac}/mic_test/start", self.handle_mic_test_start)
        self.app.router.add_get("/api/devices/{mac}/mic_test/audio", self.handle_mic_test_audio)
        self.app.router.add_get("/api/devices/{mac}/mic_test/status", self.handle_mic_test_status)
        self.app.router.add_get("/api/devices/{mac}/last_utterance/audio", self.handle_last_utterance_audio)
        self.app.router.add_get("/api/devices/{mac}/last_utterance/status", self.handle_last_utterance_status)
        self.app.router.add_get("/api/events", self.handle_events)
        self.app.router.add_get("/api/ww_monitor", self.handle_ww_monitor)
        self.app.router.add_get("/api/ww_captures", self.handle_get_ww_captures)
        self.app.router.add_get("/api/ww_captures/archive", self.handle_download_ww_captures_archive)
        self.app.router.add_get("/api/ww_captures/clip/{filename}", self.handle_get_ww_capture_clip)
        self.app.router.add_delete("/api/ww_captures/clip/{filename}", self.handle_delete_ww_capture_clip)
        self.app.router.add_delete("/api/ww_captures", self.handle_clear_ww_captures)
        self.app.router.add_get("/static/{filename:.*}", self.handle_static)
        self.app.router.add_get("/assets/{filename:.*}", self.handle_static_asset)
        # Виртуальные стримеры (pc_streamer)
        self.app.router.add_get("/api/virtual/{mac}/response.wav", self.handle_virtual_response_wav)
        self.app.router.add_post("/api/virtual/upload_model", self.handle_upload_ww_model)
        self.app.router.add_patch("/api/devices/{mac}/streamer_config", self.handle_streamer_config)
        # Библиотека звуков (Earcons) и нативный режим Яндекс Станции (openWakeWord + LED)
        self.app.router.add_get("/api/earcons/catalog", self.handle_earcons_catalog)
        self.app.router.add_get("/api/earcons/preview/{category}/{preset}", self.handle_earcon_preview)
        self.app.router.add_post("/api/devices/{mac}/play_earcon", self.handle_device_play_earcon)
        self.app.router.add_get("/api/station/{mac}/native_status", self.handle_station_native_status)
        self.app.router.add_post("/api/station/{mac}/toggle_alice", self.handle_station_toggle_alice)
        self.app.router.add_post("/api/station/{mac}/stationd", self.handle_station_control_stationd)
        self.app.router.add_post("/api/station/{mac}/upload_model", self.handle_station_upload_model)
        self.app.router.add_post("/api/station/{mac}/dump_mic", self.handle_station_dump_mic)
        self.app.router.add_get("/api/station/{mac}/wifi", self.handle_station_wifi_get)
        self.app.router.add_post("/api/station/{mac}/wifi", self.handle_station_wifi_save)
        self.app.router.add_delete("/api/station/{mac}/wifi", self.handle_station_wifi_delete)
        # Пользователи, семейные каналы, плагины/MCP и аудит вызовов (Porfiriy 2.0)
        self.app.router.add_get("/api/users", self.handle_get_users)
        # Multi-Home Cluster (Москва <-> Дача)
        self.app.router.add_get("/api/cluster/status", self.handle_cluster_status)
        self.app.router.add_get("/api/cluster/ha_location", self.handle_cluster_ha_location)
        self.app.router.add_get("/api/backup/download", self.handle_backup_download)
        self.app.router.add_post("/api/backup/restore", self.handle_backup_restore)
        self.app.router.add_get("/api/system/self_check", self.handle_system_self_check)
        self.app.router.add_get("/api/activity/feed", self.handle_activity_feed)
        self.app.router.add_get("/api/big_models/status", self.handle_big_models_status)
        self.app.router.add_post("/api/big_models/unban", self.handle_big_models_unban)
        self.app.router.add_post("/api/big_models/auto_pick", self.handle_big_models_auto_pick)
        self.app.router.add_post("/api/cluster/sync_now", self.handle_cluster_sync_now)
        self.app.router.add_post("/api/cluster/set_user_home", self.handle_cluster_set_user_home)
        self.app.router.add_get("/api/cluster/health", self.handle_cluster_p2p_health)
        self.app.router.add_post("/api/cluster/sync", self.handle_cluster_p2p_sync)
        self.app.router.add_post("/api/cluster/delegate", self.handle_cluster_p2p_delegate)
        self.app.router.add_post("/api/cluster/tg_message", self.handle_cluster_p2p_tg_message)
        self.app.router.add_post("/api/users", self.handle_save_user)
        self.app.router.add_get("/api/ha/trackers", self.handle_get_ha_trackers)
        self.app.router.add_delete("/api/users/{user_id}", self.handle_delete_user)
        self.app.router.add_get("/api/users/{user_id}/photos", self.handle_get_user_photos)
        self.app.router.add_post("/api/users/{user_id}/photos", self.handle_upload_user_photo)
        self.app.router.add_get("/api/users/{user_id}/photos/{filename}", self.handle_get_user_photo_file)
        self.app.router.add_delete("/api/users/{user_id}/photos/{filename}", self.handle_delete_user_photo)
        self.app.router.add_get("/api/users/{user_id}/face", self.handle_get_user_face_profile)
        self.app.router.add_post("/api/users/{user_id}/face/scan", self.handle_scan_user_face)
        self.app.router.add_delete("/api/users/{user_id}/face", self.handle_delete_user_face_templates)
        self.app.router.add_get("/api/users/{user_id}/voice", self.handle_get_user_voice)
        self.app.router.add_post("/api/users/{user_id}/voice", self.handle_upload_user_voice)
        self.app.router.add_delete("/api/users/{user_id}/voice/{filename}", self.handle_delete_user_voice)
        self.app.router.add_post("/api/family/channels", self.handle_save_family_channels)
        self.app.router.add_get("/api/providers", self.handle_get_providers)
        self.app.router.add_post("/api/providers", self.handle_save_provider)
        self.app.router.add_post("/api/providers/{provider_id}/toggle", self.handle_toggle_provider)
        self.app.router.add_post("/api/providers/{provider_id}/sync_tools", self.handle_sync_provider_tools)
        self.app.router.add_post("/api/providers/{provider_id}/sync_mcp", self.handle_sync_provider_mcp)
        self.app.router.add_get("/api/providers/{provider_id}/usage", self.handle_get_provider_usage)
        self.app.router.add_get("/api/providers/{provider_id}/models", self.handle_get_provider_models)
        self.app.router.add_get("/api/agent/jobs", self.handle_get_agent_jobs)
        self.app.router.add_post("/api/agent/jobs/{job_id}/cancel", self.handle_cancel_agent_job)
        self.app.router.add_get("/api/providers/{provider_id}/ma_players", self.handle_provider_ma_players)
        self.app.router.add_get("/api/scenarios", self.handle_get_scenarios)
        self.app.router.add_post("/api/scenarios", self.handle_save_scenario)
        self.app.router.add_delete("/api/scenarios/{scenario_id}", self.handle_delete_scenario)
        self.app.router.add_post("/api/providers/builtin.telegram_bot/test", self.handle_test_telegram_bot)
        self.app.router.add_post("/api/providers/builtin.telegram_userbot/accounts/{account_id}/auth/start", self.handle_tg_userbot_auth_start)
        self.app.router.add_post("/api/providers/builtin.telegram_userbot/accounts/{account_id}/auth/verify", self.handle_tg_userbot_auth_verify)
        self.app.router.add_post("/api/providers/builtin.max_userbot/accounts/{account_id}/auth/qr", self.handle_max_account_qr_start)
        self.app.router.add_get("/api/providers/builtin.max_userbot/accounts/{account_id}/auth/status", self.handle_max_account_auth_status)
        self.app.router.add_post("/api/providers/builtin.mail_imap/accounts/{account_id}/test", self.handle_mail_imap_test)
        self.app.router.add_post("/api/providers/builtin.keenetic/test", self.handle_test_keenetic)
        self.app.router.add_post("/api/providers/builtin.kinowatch/auth/start", self.handle_kinowatch_auth_start)
        self.app.router.add_post("/api/providers/builtin.kinowatch/auth/poll", self.handle_kinowatch_auth_poll)
        self.app.router.add_post("/api/providers/builtin.kinowatch/folders", self.handle_kinowatch_folders)
        self.app.router.add_post("/api/providers/builtin.yandex_maps/test", self.handle_test_yandex_maps)
        self.app.router.add_post("/api/providers/builtin.homelab/test", self.handle_test_homelab)
        self.app.router.add_post("/api/providers/{provider_id}/test", self.handle_test_provider)
        self.app.router.add_post("/api/providers/builtin.max_userbot/qr", self.handle_max_qr_auth)
        self.app.router.add_post("/api/providers/{provider_id}/accounts", self.handle_save_provider_account)
        self.app.router.add_delete("/api/providers/accounts/{account_id}", self.handle_delete_provider_account)
        self.app.router.add_delete("/api/providers/{provider_id}", self.handle_delete_provider)
        self.app.router.add_get("/api/tools/audit", self.handle_get_tools_audit)
        self.app.router.add_post("/api/big_models/test", self.handle_test_big_model)
        self.app.router.add_post("/api/web_search/test", self.handle_test_web_search)
        self.app.router.add_get("/api/memory", self.handle_get_memory)
        self.app.router.add_post("/api/memory", self.handle_add_memory)
        self.app.router.add_post("/api/memory/cleanup", self.handle_cleanup_memory)
        self.app.router.add_patch("/api/memory/{item_id}", self.handle_patch_memory)
        self.app.router.add_delete("/api/memory/{item_id}", self.handle_delete_memory)
        # Персистентный планировщик задач и радаров
        self.app.router.add_get("/api/schedules", self.handle_get_schedules)
        self.app.router.add_post("/api/schedules", self.handle_create_schedule)
        self.app.router.add_patch("/api/schedules/{job_id}", self.handle_patch_schedule)
        self.app.router.add_delete("/api/schedules/{job_id}", self.handle_delete_schedule)
        self.app.router.add_post("/api/schedules/{job_id}/toggle", self.handle_toggle_schedule)
        self.app.router.add_post("/api/schedules/{job_id}/run", self.handle_run_schedule)
        self.app.router.add_get("/api/schedules/{job_id}/runs", self.handle_get_schedule_runs)
        # Умный ночной тихий режим
        self.app.router.add_get("/api/quiet_mode/candidates", self.handle_get_quiet_candidates)
        self.app.router.add_get("/api/quiet_mode/status", self.handle_get_quiet_status)
        self.app.router.add_get("/api/logs", self.handle_get_logs)
        self.app.router.add_get("/api/logs/download", self.handle_download_logs)
        self.app.router.add_get("/api/camera/snapshot/{entity_id}", self.handle_camera_snapshot)
        self.app.router.add_post("/api/debug/turn", self.handle_debug_turn)

    def _on_device_event(self, event_type: str, device: Dict[str, Any]):
        """Рассылка SSE события всем открытым вкладкам веб-интерфейса."""
        msg = json.dumps({"event": event_type, "device": device})
        for q in list(self.sse_queues):
            try:
                q.put_nowait(msg)
            except Exception:
                pass

    async def handle_index(self, request):
        index_file = os.path.join(self.static_dir, "index.html")
        app_js_file = os.path.join(self.static_dir, "app.js")
        version = get_addon_version()
        if os.path.exists(index_file):
            with open(index_file, "r", encoding="utf-8") as f:
                content = f.read()

            # Динамически подставляем актуальную версию из config.yaml в шапку страницы
            content = re.sub(
                r'Голосовой алгоритмический следователь\s*•\s*(?:<span id="app-version">)?v[0-9.]+(?:</span>)?',
                f'Голосовой алгоритмический следователь • <span id="app-version">v{version}</span>',
                content
            )
            content = content.replace("{{VERSION}}", version)
            # Обновляем кэш-бастеры скриптов и стилей (?v=X.X.XX)
            content = re.sub(r'(\?v=)[0-9.]+', rf'\g<1>{version}', content)

            # Автоматически инлайним свежий app.js прямо в HTML для 100% защиты от кэширования в Ingress
            if os.path.exists(app_js_file):
                try:
                    with open(app_js_file, "r", encoding="utf-8") as fjs:
                        js_content = fjs.read()
                    content = re.sub(
                        r'<script\s+src=["\']static/app\.js.*?["\']></script>',
                        lambda _: f'<script>\n{js_content}\n</script>',
                        content
                    )
                except Exception as je:
                    logger.warning(f"Could not inline app.js: {je}")
            return web.Response(
                text=content,
                content_type="text/html",
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0"
                }
            )
        return web.Response(text="Porfiriy Web UI loading...", content_type="text/html")

    async def handle_static_asset(self, request):
        filename = request.match_info.get("filename", "")
        return await self._serve_static_rel(os.path.join("assets", filename))

    async def handle_static(self, request):
        filename = request.match_info.get("filename", "")
        return await self._serve_static_rel(filename)

    async def _serve_static_rel(self, rel_path: str):
        base_abs = os.path.abspath(self.static_dir)
        filepath = os.path.abspath(os.path.join(base_abs, rel_path))
        if os.path.commonpath([base_abs, filepath]) != base_abs:
            return web.Response(status=403, text="Forbidden")
        if os.path.exists(filepath) and os.path.isfile(filepath):
            if rel_path.endswith(".css"):
                content_type = "text/css"
            elif rel_path.endswith(".js") or rel_path.endswith(".mjs"):
                content_type = "application/javascript"
            elif rel_path.endswith(".svg"):
                content_type = "image/svg+xml"
            elif rel_path.endswith(".png"):
                content_type = "image/png"
            elif rel_path.endswith(".json"):
                content_type = "application/json"
            else:
                content_type = "application/octet-stream"
            with open(filepath, "rb") as f:
                body = f.read()
            return web.Response(
                body=body,
                content_type=content_type,
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0"
                }
            )
        return web.Response(status=404, text="Not Found")

    async def _on_ha_state_changed(self, entity_id: str, new_state: str, old_state: str):
        """
        Слушатель событий смены состояния сущностей в Home Assistant.
        Передаёт события в планировщик (ha_event триггеры) и отключает активный AirPlay при запуске Squeezelite.
        """
        try:
            await scheduler_singleton.on_ha_state_changed(entity_id, new_state, old_state)
        except Exception as e:
            logger.warning(f"[SCHEDULER] HA state hook error for {entity_id}: {e}")

        try:
            await quiet_mode_singleton.on_ha_state_changed(entity_id, new_state, old_state)
        except Exception as e:
            logger.warning(f"[QUIET] HA state hook error for {entity_id}: {e}")

        try:
            await presence_proxy_singleton.on_ha_state_changed(entity_id, new_state, old_state)
        except Exception as e:
            logger.warning(f"[PRESENCE] HA state hook error for {entity_id}: {e}")

    async def start(self):
        # Отключаем спам в системный журнал HA от периодического поллинга /api/ww_monitor
        runner = web.AppRunner(self.app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", self.port)
        await site.start()
        logger.info(f"Porfiriy Ingress Web Server running on http://0.0.0.0:{self.port}")

        # Запуск отдельного слушателя на внешнем порту для OpenAI API (по умолчанию 8000)
        opts = self.options_callback() if self.options_callback else {}
        openai_port = int(opts.get("openai_api_port", 8000))
        if openai_port and openai_port != self.port:
            try:
                site_openai = web.TCPSite(runner, "0.0.0.0", openai_port)
                await site_openai.start()
                logger.info(f"Porfiriy OpenAI API Gateway running on http://0.0.0.0:{openai_port}")
            except Exception as e:
                logger.error(f"Failed to start OpenAI API site on port {openai_port}: {e}")

        # Подписка на события Home Assistant (планировщик, прокси присутствия, ночной режим, AirPlay/Squeezelite)
        if self.ha_api:
            asyncio.create_task(
                self.ha_api.start_state_listener(
                    self._on_ha_state_changed,
                    on_connected=lambda: presence_proxy_singleton.sync_all(force_publish=True),
                )
            )
