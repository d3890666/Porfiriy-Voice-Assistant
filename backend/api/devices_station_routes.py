"""Active Device Management, Wear OS Watch OTA, Earcons, Audio Diagnostics & Native Yandex Station Routes."""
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


class DevicesAndStationRoutesMixin:
    async def handle_get_devices(self, request):
        devices = self.device_manager.get_all_devices()
        opts = self.options_callback() if self.options_callback else {}
        states_by_id = {}
        if self.ha_api and any(d.get("device_type") == "yandex_station" for d in devices):
            try:
                all_states = await asyncio.wait_for(self.ha_api.get_states(), timeout=2.0)
                states_by_id = {s.get("entity_id"): s for s in all_states if s.get("entity_id")}
            except Exception:
                pass
        
        # Обновляем имя комнат, версию прошивки и текущую громкость плеера для Станций
        bundled_quasar_info = self.quasar_manager.get_bundled_version_info()
        bundled_quasar_ver = bundled_quasar_info.get("version", "")

        for d in devices:
            if not d.get("area_name") and self.ha_api:
                area_name = await self.ha_api.get_device_area_name(d["mac"])
                if area_name:
                    d["area_name"] = area_name
                    self.device_manager.set_device_area(d["mac"], area_name)
            if d.get("device_type") == "yandex_station":
                d["target_firmware"] = bundled_quasar_ver
                cfg = d.setdefault("config", {})
                installed_ver = d.get("firmware") or cfg.get("quasar_version") or ""
                d["firmware"] = installed_ver
                d["has_update"] = bool(not installed_ver or installed_ver != bundled_quasar_ver)
                    
        return web.json_response({"devices": devices})

    async def handle_delete_device(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        try:
            success = self.device_manager.delete_device(mac)
            if success:
                return web.json_response({"success": True, "mac": mac})
            return web.json_response({"success": False, "error": f"Device {mac} not found"}, status=404)
        except Exception as e:
            logger.error(f"Error deleting device {mac}: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_device_config(self, request):
        mac = request.match_info["mac"]
        try:
            data = await request.json()
            if "speaker_volume" in data:
                dev = self.device_manager.get_device(mac)
                if dev and dev.get("device_type") == "yandex_station":
                    vol_level = max(0.0, min(1.0, round(float(data["speaker_volume"]), 2)))
                    data["speaker_volume"] = vol_level
            success = await self.device_manager.update_device_config(mac, data)
            return web.json_response({"success": success})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=400)

    async def handle_bulk_config(self, request):
        try:
            body = await request.json()
            target_macs = body.get("target_macs", [])
            field_mask = body.get("fields", {})
            
            if not field_mask:
                return web.json_response({"success": False, "error": "No fields to update"}, status=400)
                
            results = await self.device_manager.bulk_update_config(target_macs, field_mask)
            return web.json_response({"success": True, "results": results})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=400)

    async def handle_device_beep(self, request):
        mac = request.match_info["mac"]
        success = await self.device_manager.send_command(mac, {"type": "beep"})
        return web.json_response({"success": success})

    async def handle_device_reboot(self, request):
        mac = request.match_info["mac"]
        success = await self.device_manager.send_command(mac, {"type": "reboot"})
        return web.json_response({"success": success})

    async def handle_device_wake(self, request):
        mac = request.match_info["mac"]
        success = await self.device_manager.trigger_wake(mac)
        return web.json_response({"success": success})

    async def handle_device_stop(self, request):
        mac = request.match_info["mac"]
        success = await self.device_manager.send_command(mac, {"type": "stop"})
        self.device_manager.set_device_state(mac, "idle")
        return web.json_response({"success": success})

    async def handle_watch_apk_info(self, request):
        info = self.device_manager.get_watch_apk_info()
        safe = {k: v for k, v in info.items() if k != "path"}
        return web.json_response(safe)

    async def handle_watch_apk_download(self, request):
        path = self.device_manager.get_watch_apk_path()
        if not path or not os.path.exists(path):
            return web.json_response({"error": "Watch APK not found on server"}, status=404)
        return web.FileResponse(
            path=path,
            headers={
                "Content-Type": "application/vnd.android.package-archive",
                "Content-Disposition": 'attachment; filename="porfiriy-watch.apk"',
                "Cache-Control": "no-cache",
            },
        )

    async def handle_get_areas(self, request):
        if self.ha_api:
            areas = await self.ha_api.get_areas()
            return web.json_response({"areas": areas})
        return web.json_response({"areas": []})

    async def handle_get_media_players(self, request):
        if self.ha_api:
            players = await self.ha_api.get_media_players()
            return web.json_response({"media_players": players})
        return web.json_response({"media_players": []})

    async def handle_mic_test_start(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        duration_s = 5.0
        try:
            body = await request.json()
            if "duration_s" in body:
                duration_s = float(body["duration_s"])
        except Exception:
            pass
            
        success = await self.device_manager.start_mic_test(mac, duration_s)
        if success:
            return web.json_response({"status": "recording", "mac": mac, "duration_s": duration_s})
        return web.json_response({"status": "error", "message": "Колонка офлайн или не подключена к WebSocket"}, status=400)

    async def handle_mic_test_audio(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        result = self.device_manager.get_mic_test_result(mac)
        if not result or not result.get("wav"):
            return web.Response(text="Запись теста микрофона отсутствует", status=404)
            
        return web.Response(
            body=result["wav"],
            content_type="audio/wav",
            headers={
                "Content-Disposition": f'inline; filename="mic_test_{mac}.wav"',
                "Cache-Control": "no-cache, no-store, must-revalidate"
            }
        )

    async def handle_mic_test_status(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        is_active = self.device_manager.is_mic_test_active(mac)
        result = self.device_manager.get_mic_test_result(mac)
        stats = result.get("stats") if result else None
        return web.json_response({
            "mac": mac,
            "is_recording": is_active,
            "has_recording": result is not None and bool(result.get("wav")),
            "stats": stats
        })

    async def handle_last_utterance_audio(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        result = self.device_manager.get_last_utterance_result(mac)
        if not result or not result.get("wav"):
            return web.Response(text="Запись последней реплики отсутствует", status=404)
            
        return web.Response(
            body=result["wav"],
            content_type="audio/wav",
            headers={
                "Content-Disposition": f'inline; filename="utterance_{mac}.wav"',
                "Cache-Control": "no-cache, no-store, must-revalidate"
            }
        )

    async def handle_last_utterance_status(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        result = self.device_manager.get_last_utterance_result(mac)
        stats = result.get("stats") if result else None
        return web.json_response({
            "mac": mac,
            "has_recording": result is not None and bool(result.get("wav")),
            "stats": stats
        })

    async def handle_events(self, request):
        """Server-Sent Events (SSE) для обновления дашборда в реальном времени."""
        response = web.StreamResponse(
            status=200,
            reason='OK',
            headers={
                'Content-Type': 'text/event-stream',
                'Cache-Control': 'no-cache, no-transform',
                'Connection': 'keep-alive',
                'X-Accel-Buffering': 'no',
                'Access-Control-Allow-Origin': '*'
            }
        )
        await response.prepare(request)
        
        q = asyncio.Queue(maxsize=100)
        self.sse_queues.add(q)
        
        try:
            # Отправляем приветственное событие и сразу принудительно сбрасываем буфер
            await response.write(b": keepalive\n\ndata: {\"event\": \"connected\"}\n\n")
            await response.drain()
            while True:
                msg = await q.get()
                await response.write(f"data: {msg}\n\n".encode("utf-8"))
                await response.drain()
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError, aiohttp.ClientConnectionResetError, aiohttp.ClientPayloadError):
            pass
        except Exception as e:
            logger.debug(f"SSE connection closed: {e}")
        finally:
            self.sse_queues.discard(q)
            
        return response

    async def handle_ww_monitor(self, request):
        """Быстрый REST-эндпоинт живой телеметрии вейкворда (гарантированный fallback)."""
        data = {}
        for mac, dev in self.device_manager.devices.items():
            if dev.get("device_type") == "pc_streamer" or (dev.get("config") and dev.get("config").get("wake_word_mode") == "server"):
                data[mac] = {
                    "mac": mac,
                    "name": str(dev.get("name", mac)),
                    "score": float(dev.get("ww_score", 0.0)),
                    "peak": float(dev.get("ww_peak_score", 0.0)),
                    "rms": float(dev.get("ww_rms_dbfs", -60.0)),
                    "threshold": float(dev.get("config", {}).get("ww_threshold", 0.94)),
                    "is_online": bool(dev.get("is_online", False))
                }

        ww_enabled = bool((self.options_callback() or {}).get("ww_server_enabled", False)) if self.options_callback else False
        engine_info = {
            "enabled": ww_enabled,
            "is_ready": False,
            "model_name": None,
            "backend_mode": None,
            "vad_ready": False,
            "error": None
        }
        if self.ww_engine_callback:
            try:
                engine = self.ww_engine_callback()
                if engine:
                    engine_info = {
                        "enabled": ww_enabled,
                        "is_ready": bool(engine.is_ready),
                        "model_name": getattr(engine, "model_name", None),
                        "backend_mode": getattr(engine, "backend_mode", None),
                        "vad_ready": bool(getattr(engine, "vad_ready", False)),
                        "error": getattr(engine, "last_error", None)
                    }
            except Exception:
                pass
        data["__engine__"] = engine_info
        return web.json_response(data)

    async def handle_get_ww_captures(self, request):
        mac = request.query.get("mac", "").strip() or None
        try:
            limit = int(request.query.get("limit", "50"))
        except Exception:
            limit = 50
        data = get_ww_captures().list_clips(mac=mac, limit=limit)
        return web.json_response({"success": True, **data})

    async def handle_get_ww_capture_clip(self, request):
        filename = request.match_info.get("filename", "")
        full_path = get_ww_captures().get_clip_path(filename)
        if not full_path:
            return web.json_response({"success": False, "error": "Clip not found"}, status=404)
        return web.FileResponse(full_path, headers={"Content-Type": "audio/wav", "Cache-Control": "no-store"})

    async def handle_delete_ww_capture_clip(self, request):
        filename = request.match_info.get("filename", "")
        ok = get_ww_captures().delete_clip(filename)
        return web.json_response({"success": ok})

    async def handle_clear_ww_captures(self, request):
        mac = request.query.get("mac", "").strip() or None
        removed = get_ww_captures().clear_clips(mac=mac)
        return web.json_response({"success": True, "removed": removed})

    async def handle_download_ww_captures_archive(self, request):
        from datetime import datetime
        mac = request.query.get("mac", "").strip() or None
        zip_bytes = await asyncio.to_thread(get_ww_captures().build_zip_bytes, mac)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        fname = f"porfiriy_ww_captures_{ts}.zip"
        return web.Response(
            body=zip_bytes,
            headers={
                "Content-Type": "application/zip",
                "Content-Disposition": f'attachment; filename="{fname}"',
                "Cache-Control": "no-store",
            },
        )

    async def handle_earcons_catalog(self, request):
        return web.json_response({"success": True, "catalog": list_earcon_presets()})

    async def handle_earcon_preview(self, request):
        category = request.match_info.get("category", "").strip().lower()
        preset = request.match_info.get("preset", "").strip().lower()
        wav = get_earcon_wav(category, preset, sample_rate=24000)
        return web.Response(
            body=wav,
            content_type="audio/wav",
            headers={"Cache-Control": "no-cache"},
        )

    async def handle_device_play_earcon(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        category = str(data.get("category", "smarthome"))
        preset = str(data.get("preset", "marimba_tudun"))
        dev = self.device_manager.get_device(mac)
        if not dev:
            return web.json_response({"success": False, "error": "Device not found"}, status=404)
        opts = self.options_callback() if self.options_callback else {}
        dev_cfg = self.device_manager.get_device_config(mac)
        try:
            quiet_active = get_quiet_mode().is_active(opts)
        except Exception:
            quiet_active = False
        base_gain = compute_ambient_gain(None, dev_cfg, opts, quiet_active)
        vol = compute_earcon_volume(base_gain, dev_cfg, opts, quiet_active)
        if vol <= 0.0:
            vol = max(0.05, min(0.15, float((dev_cfg or {}).get("speaker_volume") or 0.15)))
        ws = self.device_manager.active_sockets.get(mac)
        if ws and not getattr(ws, "closed", False):
            pcm = get_earcon_pcm(category, preset, sample_rate=24000, volume=vol)
            if pcm:
                await ws.send(pcm)
                return web.json_response({"success": True, "via": "ws"})
        ok = await self.quasar_manager.play_earcon_ssh(dev, category, preset, volume=vol, options=opts)
        return web.json_response({"success": ok, "via": "ssh"})

    async def handle_add_yandex_station(self, request):
        """Ручное добавление или регистрация Яндекс Станции (Quasar Bridge)."""
        import uuid
        try:
            body = await request.json()
            mac = (body.get("mac") or body.get("id") or f"yandex_{uuid.uuid4().hex[:6]}").strip().lower()
            name = body.get("name", "Яндекс Станция").strip()
            ip = body.get("ip", "").strip()
            airplay_player = body.get("airplay_player", "").strip()
            mass_player = (body.get("mass_player") or airplay_player).strip()
            output_mode = body.get("output_mode", "ssh_stream").strip()
            api_key = body.get("api_key", "").strip()
            area_name = body.get("area_name", "").strip() or None

            dev = self.device_manager.register_device(mac, {
                "name": name,
                "ip": ip,
                "device_type": "yandex_station",
                "firmware": "Quasar Bridge",
                "area_name": area_name,
                "config": {
                    "output_mode": output_mode,
                    "mass_player": mass_player,
                    "airplay_player": mass_player,
                    "api_key": api_key,
                    "ssh_port": 2222
                }
            })
            if area_name:
                self.device_manager.set_device_area(mac, area_name)
            return web.json_response({"success": True, "device": dev})
        except Exception as e:
            logger.error(f"Error adding Yandex Station: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=400)

    def _resolve_quasar_target(self, param_mac: str = None, param_ip: str = None) -> Tuple[str, int]:
        """Определяет IP и порт SSH для Яндекс Станции по MAC или явному IP."""
        ip = param_ip or ""
        port = 2222
        if param_mac:
            dev = self.device_manager.get_device(param_mac)
            if dev:
                ip = dev.get("ip") or dev.get("config", {}).get("ip") or ip
                port = int(dev.get("config", {}).get("ssh_port", 2222))
        return ip, port

    def _sync_quasar_device_metadata(
        self,
        mac: str,
        *,
        ip: Optional[str] = None,
        installed_version: str = "",
        target_version: str = "",
        has_update: Optional[bool] = None,
        res: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Обновляет метаданные карточки Яндекс Станции и уведомляет SSE-клиентов."""
        if not mac:
            return
        dev = self.device_manager.get_device(mac)
        if not dev:
            return
        if ip and dev.get("ip") != ip:
            dev["ip"] = ip
        if installed_version:
            dev["firmware"] = installed_version
            dev.setdefault("config", {})["quasar_version"] = installed_version
        if target_version:
            dev["target_firmware"] = target_version
        if has_update is not None:
            dev["has_update"] = has_update
        if res:
            if "squeezelite_running" in res:
                dev["squeezelite_running"] = res["squeezelite_running"]
            if "airplay_running" in res:
                dev["airplay_running"] = res["airplay_running"]
        self.device_manager.notify_device_updated("registered", dev)

    async def handle_quasar_squeezelite(self, request: web.Request) -> web.Response:
        """POST /api/quasar/squeezelite {"mac": "...", "ip": "...", "action": "restart"}"""
        try:
            body = await request.json()
            mac = body.get("mac", "")
            ip_body = body.get("ip", "")
            action = body.get("action", "restart")
            ip, port = self._resolve_quasar_target(mac, ip_body)
            if not ip or ip == "---":
                return web.json_response({"success": False, "error": "IP-адрес колонки не найден"}, status=400)

            res = await self.quasar_manager.control_squeezelite(ip, port, action)
            if mac and res.get("success"):
                self.device_manager.update_device_runtime(mac, {"squeezelite_running": res.get("squeezelite_running", False)})
            status_code = 200 if res.get("success") else 400
            return web.json_response(res, status=status_code)
        except Exception as e:
            logger.error(f"Error controlling squeezelite: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_quasar_airplay(self, request: web.Request) -> web.Response:
        """POST /api/quasar/airplay {"mac": "...", "ip": "...", "action": "restart"}"""
        try:
            body = await request.json()
            mac = body.get("mac", "")
            ip_body = body.get("ip", "")
            action = body.get("action", "restart")
            ip, port = self._resolve_quasar_target(mac, ip_body)
            if not ip or ip == "---":
                return web.json_response({"success": False, "error": "IP-адрес колонки не найден"}, status=400)

            res = await self.quasar_manager.control_station_airplay(ip, port, action)
            if mac and res.get("success"):
                self.device_manager.update_device_runtime(mac, {"airplay_running": res.get("airplay_running", False)})
            status_code = 200 if res.get("success") else 400
            return web.json_response(res, status=status_code)
        except Exception as e:
            logger.error(f"Error controlling station airplay: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_station_airplay_state(self, request: web.Request) -> web.Response:
        """
        Принимает событие состояния AirPlay со Станции (playing / idle).
        POST /api/station/airplay_state {"state": "playing", "ip": "..."}
        Если AirPlay начинает воспроизведение, ставит на паузу медиаплеер Squeezelite (Music Assistant).
        """
        try:
            body = await request.json()
            state = body.get("state", "")
            ip = body.get("ip") or request.remote or ""
            opts = self.options_callback() if self.options_callback else {}
            res = await self.ducking_manager.on_airplay_state(ip, state, opts)
            return web.json_response(res)
        except Exception as e:
            logger.error(f"[MUTUAL PLAYBACK] Error in handle_station_airplay_state: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    def _resolve_station_ssh(self, mac: str):
        dev = self.device_manager.get_device(mac)
        if not dev:
            return None, None, 2222
        cfg = dev.get("config", {})
        ip = (dev.get("ip") or cfg.get("ip") or "").strip()
        port = int(cfg.get("ssh_port", 2222))
        return dev, ip, port

    async def handle_station_native_status(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        dev, ip, port = self._resolve_station_ssh(mac)
        if not dev or not ip or ip == "---":
            return web.json_response({"success": False, "error": "Station IP not configured"}, status=400)
        res = await self.quasar_manager.get_native_station_status(ip, port=port)
        return web.json_response(res)

    async def handle_station_toggle_alice(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        dev, ip, port = self._resolve_station_ssh(mac)
        if not dev or not ip or ip == "---":
            return web.json_response({"success": False, "error": "Station IP not configured"}, status=400)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        disable_alice = bool(data.get("disable_alice", False))
        res = await self.quasar_manager.set_alice_disabled(ip, disable_alice, port=port)
        if res.get("success"):
            await self.device_manager.update_device_config(mac, {"disable_alice": disable_alice})
        return web.json_response(res)

    async def handle_station_control_stationd(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        dev, ip, port = self._resolve_station_ssh(mac)
        if not dev or not ip or ip == "---":
            return web.json_response({"success": False, "error": "Station IP not configured"}, status=400)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        action = str(data.get("action", "status"))
        if action == "deploy":
            server_ip = request.host.split(":")[0] if request.host else None
            res = await self.quasar_manager.deploy_stationd_files(ip, port=port, server_ip=server_ip)
        else:
            res = await self.quasar_manager.control_stationd(ip, action, port=port)
        return web.json_response(res)

    async def handle_station_upload_model(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        dev, ip, port = self._resolve_station_ssh(mac)
        if not dev or not ip or ip == "---":
            return web.json_response({"success": False, "error": "Station IP not configured"}, status=400)
        try:
            reader = await request.multipart()
            field = await reader.next()
            if not field or field.name != "model":
                return web.json_response({"success": False, "error": "Field 'model' not found"}, status=400)
            filename = field.filename or "porfiriy.onnx"
            if not filename.endswith(".onnx"):
                return web.json_response({"success": False, "error": "Only .onnx files allowed"}, status=400)
            chunks = []
            while True:
                chunk = await field.read_chunk(16384)
                if not chunk:
                    break
                chunks.append(chunk)
            model_bytes = b"".join(chunks)
            res = await self.quasar_manager.upload_station_ww_model(ip, model_bytes, filename=filename, port=port)
            if res.get("success") and res.get("model_name"):
                await self.device_manager.update_device_config(mac, {"ww_model": res["model_name"]})
            return web.json_response(res)
        except Exception as e:
            logger.error(f"[STATIOND] Upload model error: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_station_dump_mic(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        ws = self.device_manager.active_sockets.get(mac)
        if not ws or getattr(ws, "closed", False):
            return web.json_response({"success": False, "error": "Станция не подключена по WebSocket (porfiriy-stationd не запущен)"}, status=400)
        try:
            await ws.send(json.dumps({"type": "dump_mic"}))
            return web.json_response({"success": True})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_station_wifi_get(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        dev, ip, port = self._resolve_station_ssh(mac)
        if not dev or not ip or ip == "---":
            return web.json_response({"success": False, "error": "Station IP not configured"}, status=400)
        res = await self.quasar_manager.get_station_wifi_networks(ip, port=port)
        return web.json_response(res)

    async def handle_station_wifi_save(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        dev, ip, port = self._resolve_station_ssh(mac)
        if not dev or not ip or ip == "---":
            return web.json_response({"success": False, "error": "Station IP not configured"}, status=400)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        res = await self.quasar_manager.save_station_wifi_network(
            ip,
            ssid=str(data.get("ssid", "")),
            password=str(data.get("password", "")),
            server_ip=str(data.get("server_ip", "")),
            priority=int(data.get("priority", 10)),
            ws_port=int(data.get("ws_port", 8765)),
            port=port,
        )
        return web.json_response(res)

    async def handle_station_wifi_delete(self, request):
        mac = request.match_info.get("mac", "").strip().lower()
        dev, ip, port = self._resolve_station_ssh(mac)
        if not dev or not ip or ip == "---":
            return web.json_response({"success": False, "error": "Station IP not configured"}, status=400)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        res = await self.quasar_manager.delete_station_wifi_network(ip, ssid=str(data.get("ssid", "")), port=port)
        return web.json_response(res)
