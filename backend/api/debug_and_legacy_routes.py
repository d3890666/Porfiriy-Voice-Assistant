"""Unified `POST /api/debug/turn` entry into `PorfiriyKernel` + isolated legacy UI compatibility handlers (ESP32 OTA, Quasar Alice hijack, PC Streamer) to be removed when the new Web UI lands."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiohttp
from aiohttp import web

from api._deps import (
    get_big_models,
    get_db,
    get_mcp_client,
    get_presence_proxy,
    get_quiet_mode,
    get_scheduler,
    get_serper,
    get_ww_captures,
)
from audio_utils import (
    compute_ambient_gain,
    compute_earcon_volume,
    get_earcon_pcm,
    get_earcon_wav,
    list_earcon_presets,
)
from config import CANONICAL_PROMPTS, get_addon_version
from plugins.keenetic import KeeneticPlugin
from plugins.kinowatch import KinoWatchPlugin
from plugins.mail_imap import MailImapPlugin
from plugins.telegram_bot import TelegramBotPlugin
from plugins.telegram_userbot import TelegramUserbotPlugin
from plugins.yandex_maps import YandexMapsPlugin

logger = logging.getLogger("web_server")


class DebugAndLegacyRoutesMixin:
    async def handle_debug_turn(self, request: web.Request) -> web.Response:
        """POST /api/debug/turn — direct HTTP entry into `PorfiriyKernel.run_turn` (Gemini Live 2-model pipeline)."""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"status": "error", "error": "Invalid JSON body"}, status=400)

        user_text = str(body.get("text") or body.get("query") or "").strip()
        if not user_text:
            return web.json_response({"status": "error", "error": "Field 'text' is required"}, status=400)

        from kernel import PorfiriyKernel, TurnRequest, porfiriy_kernel_singleton
        from tool_executor import ToolExecutor

        opts = self.options_callback() if self.options_callback else {}
        kernel = porfiriy_kernel_singleton
        if not kernel.tool_executor:
            kernel = PorfiriyKernel(
                ha_api=self.ha_api,
                tool_executor=ToolExecutor(self.ha_api, device_manager=self.device_manager),
                options_callback=self.options_callback,
            )

        req = TurnRequest(
            channel="debug_http",
            user_text=user_text,
            area_name=str(body.get("area_name") or "").strip(),
            speaker_user_id=str(body.get("user_id") or "").strip() or None,
            speaker_name=str(body.get("user_name") or "").strip(),
            speaker_verified=bool(body.get("speaker_verified", True)),
            apply_russian_itn=bool(body.get("apply_russian_itn", True)),
        )
        res = await kernel.run_turn(req, options=opts)
        http_status = 200 if res.status == "ok" else 502
        return web.json_response(
            {
                "status": res.status,
                "reply_text": res.reply_text,
                "raw_reply_text": res.raw_reply_text,
                "tool_executed": res.tool_executed,
                "executed_tools": res.executed_tools,
                "model_used": res.model_used,
                "error": res.error,
            },
            status=http_status,
        )

    async def handle_firmware_info(self, request):
        info = self.device_manager.get_firmware_info()
        return web.json_response(info)

    async def handle_device_ota(self, request):
        mac = request.match_info["mac"]
        success = await self.device_manager.start_ota_update(mac)
        return web.json_response({"success": success})

    async def handle_bulk_ota(self, request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        target_macs = body.get("target_macs", ["all_outdated"])
        started = await self.device_manager.start_bulk_ota(target_macs)
        return web.json_response({"success": True, "started_count": len(started), "devices": started})

    async def handle_get_quasar_config(self, request: web.Request) -> web.Response:
        """GET /api/quasar/config?mac=...&ip=..."""
        mac = request.query.get("mac", "")
        ip_query = request.query.get("ip", "")
        ip, port = self._resolve_quasar_target(mac, ip_query)
        if not ip or ip == "---":
            return web.json_response({"success": False, "error": "IP-адрес колонки не найден"}, status=400)

        res = await self.quasar_manager.get_config(ip, port)
        status_code = 200 if res.get("success") else 400
        return web.json_response(res, status=status_code)

    async def handle_save_quasar_config(self, request: web.Request) -> web.Response:
        """POST /api/quasar/config"""
        try:
            body = await request.json()
            mac = body.get("mac", "")
            ip_body = body.get("ip", "")
            ip, port = self._resolve_quasar_target(mac, ip_body)
            if not ip or ip == "---":
                return web.json_response({"success": False, "error": "IP-адрес колонки не найден"}, status=400)

            res = await self.quasar_manager.save_config(ip, port, body)
            status_code = 200 if res.get("success") else 400
            return web.json_response(res, status=status_code)
        except Exception as e:
            logger.error(f"Error saving Quasar config: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=400)

    async def handle_extract_ha_keywords(self, request: web.Request) -> web.Response:
        """GET /api/quasar/extract-ha-keywords"""
        try:
            keywords = await self.ha_api.extract_smart_home_keywords()
            return web.json_response({
                "success": True,
                "keywords": keywords,
                "count": len(keywords)
            })
        except Exception as e:
            logger.error(f"Error extracting HA keywords: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_quasar_test_route(self, request: web.Request) -> web.Response:
        """POST /api/quasar/test-route"""
        try:
            body = await request.json()
            mac = body.get("mac", "")
            ip_body = body.get("ip", "")
            phrase = body.get("phrase", "").strip()
            if not phrase:
                return web.json_response({"success": False, "error": "Фраза не указана"}, status=400)

            ip, port = self._resolve_quasar_target(mac, ip_body)
            if not ip or ip == "---":
                return web.json_response({"success": False, "error": "IP-адрес колонки не найден"}, status=400)

            res = await self.quasar_manager.test_route(ip, port, phrase)
            status_code = 200 if res.get("success") else 400
            return web.json_response(res, status=status_code)
        except Exception as e:
            logger.error(f"Error testing route: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=400)

    async def handle_get_quasar_version(self, request: web.Request) -> web.Response:
        """GET /api/quasar/version?mac=...&ip=..."""
        mac = request.query.get("mac", "")
        ip_query = request.query.get("ip", "")
        ip, port = self._resolve_quasar_target(mac, ip_query)
        if not ip or ip == "---":
            bundled = self.quasar_manager.get_bundled_version_info()
            return web.json_response({
                "success": False,
                "error": "IP-адрес колонки не найден",
                "bundled_version": bundled.get("version", ""),
                "bundled_info": bundled
            })

        res = await self.quasar_manager.get_version_info(ip, port)
        if res.get("success") and mac:
            self._sync_quasar_device_metadata(
                mac,
                installed_version=res.get("installed_version", ""),
                target_version=res.get("bundled_version", ""),
                has_update=res.get("has_update", False),
                res=res,
            )
        status_code = 200 if res.get("success") else 400
        return web.json_response(res, status=status_code)

    async def handle_update_quasar(self, request: web.Request) -> web.Response:
        """POST /api/quasar/update"""
        try:
            body = await request.json()
            mac = body.get("mac", "")
            ip_body = body.get("ip", "")
            server_ip = body.get("server_ip") or None
            opts = self.options_callback() if self.options_callback else {}
            openai_port = int(opts.get("openai_api_port", 8000))

            ip, port = self._resolve_quasar_target(mac, ip_body)
            if not ip or ip == "---":
                return web.json_response({"success": False, "error": "IP-адрес колонки не найден"}, status=400)

            res = await self.quasar_manager.update_station(ip, port, server_ip=server_ip, openai_port=openai_port)
            if mac and res.get("success"):
                new_ver = res.get("version", "")
                self._sync_quasar_device_metadata(
                    mac,
                    ip=ip,
                    installed_version=new_ver,
                    target_version=new_ver,
                    has_update=False if new_ver else None,
                    res=res,
                )

            status_code = 200 if res.get("success") else 400
            return web.json_response(res, status=status_code)
        except Exception as e:
            logger.error(f"Error updating quasar: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=400)

    async def handle_station_alice_state(self, request: web.Request) -> web.Response:
        """
        Принимает событие состояния Алисы со Станции (listening / idle) для серверного авто-дакинга через HA.
        POST /api/station/alice_state {"state": "listening"}
        """
        try:
            body = await request.json()
            state = body.get("state", "")
            opts = self.options_callback() if self.options_callback else {}
            res = await self.ducking_manager.on_alice_state(request.remote or "", state, opts)
            return web.json_response(res)
        except Exception as e:
            logger.error(f"[SERVER DUCKING] Error in handle_station_alice_state: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_virtual_response_wav(self, request):
        """Отдаёт последний WAV-ответ Gemini для данного pc_streamer.
        Вызывается Home Assistant media_player.play_media."""
        mac = request.match_info.get("mac", "").strip().lower()
        wav = self.device_manager.get_response_wav(mac)
        if not wav:
            return web.Response(status=404, text=f"No response WAV for {mac}")
        return web.Response(
            body=wav,
            content_type="audio/wav",
            headers={
                "Content-Disposition": f'inline; filename="response_{mac}.wav"',
                "Cache-Control": "no-cache, no-store, must-revalidate"
            }
        )

    async def handle_upload_ww_model(self, request):
        """Загрузка нового .onnx файла вейкворда на сервер."""
        try:
            reader = await request.multipart()
            field = await reader.next()
            if not field or field.name != "model":
                return web.json_response({"success": False, "error": "Field 'model' not found"}, status=400)
            filename = field.filename or "porfiriy.onnx"
            if not filename.endswith(".onnx"):
                return web.json_response({"success": False, "error": "Only .onnx files allowed"}, status=400)

            # Сохраняем в /data/ (постоянное хранилище аддона)
            save_dir = "/data"
            if not os.path.exists(save_dir):
                save_dir = os.path.dirname(__file__)  # fallback для локальной разработки
            save_path = os.path.join(save_dir, filename)

            with open(save_path, "wb") as f:
                while True:
                    chunk = await field.read_chunk(8192)
                    if not chunk:
                        break
                    f.write(chunk)

            size = os.path.getsize(save_path)
            logger.info(f"[WW] Uploaded new model: '{save_path}' ({size} bytes)")

            # Сохраняем путь модели и перезагружаем движок, если серверный вейкворд включён
            if self.options_callback and self.options_save_callback:
                opts_up = dict(self.options_callback() or {})
                opts_up["ww_server_model_path"] = save_path
                self.options_save_callback(opts_up)
            if self.ww_engine_callback:
                engine = self.ww_engine_callback()
                if engine:
                    engine.reload_model(save_path)

            return web.json_response({"success": True, "path": save_path, "size": size})
        except Exception as e:
            logger.error(f"[WW] Upload model error: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_streamer_config(self, request):
        """Обновляет настройки pc_streamer: response_player, ww_threshold, area_name."""
        mac = request.match_info.get("mac", "").strip().lower()
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)

        allowed = {"response_player", "ww_threshold", "area_name", "speaker_volume", "audio_output_mode", "wake_word_mode"}
        cfg = {k: v for k, v in data.items() if k in allowed}

        if "response_player" in cfg and "audio_output_mode" not in cfg:
            # Если выбран плеер, переключаем вывод на внешний плеер HA, если сброшен («») — возвращаем stream (со звуком в динамики ПК)
            cfg["audio_output_mode"] = "external_player" if bool(cfg["response_player"]) else "stream"

        if "ww_threshold" in cfg:
            cfg["ww_threshold"] = float(cfg["ww_threshold"])
            # Обновляем порог в движке на лету
            if self.ww_engine_callback:
                engine = self.ww_engine_callback()
                if engine:
                    engine.set_threshold(cfg["ww_threshold"])

        success = await self.device_manager.update_device_config(mac, cfg)
        return web.json_response({"success": success})
