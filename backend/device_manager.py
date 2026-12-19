import os
import json
import time
import asyncio
import logging
from typing import Dict, List, Any, Optional, Callable

from audio_utils import filter_pcm16_highpass, pcm16_to_wav, analyze_pcm16
from net_utils import normalize_mac

logger = logging.getLogger("device_manager")

TARGET_FIRMWARE_VERSION = "0.0.108"
TARGET_WATCH_VERSION = "1.0.5"

def is_newer_version(target: str, current: str) -> bool:
    """Проверяет, новее ли целевая версия, чем текущая (SemVer)."""
    try:
        def parse_v(v_str):
            if not v_str:
                return []
            return [int(x) for x in str(v_str).lower().replace("v", "").strip().split(".") if x.isdigit()]
        t_parts = parse_v(target)
        c_parts = parse_v(current)
        if not t_parts or not c_parts:
            return False
        return t_parts > c_parts
    except Exception:
        return False

DEFAULT_DEVICE_CONFIG = {
    "mic_gain": 2.0,
    "mic_limiter_enabled": True,    # WebRTC Peak Limiter / авто-выравнивание микрофона на ESP32
    "speaker_volume": 0.5,
    "wake_word_threshold": 0.93,
    "wake_word_window_size": 3,
    "wake_word_window_mode": 1,
    "wake_word_mode": "local",       # "local" (TFLite на плате) или "server" (openWakeWord ONNX)
    "ww_threshold": 0.94,            # Порог серверного вейкворда
    "audio_output_mode": "stream",   # "stream" (встроенный/в сокет) или "external_player" (HA media_player)
    "response_player": "",           # entity_id плеера HA для вывода звука
    "silence_timeout_ms": 700,
    "max_utterance_s": 20,
    "listen_timeout_s": 6,
    "eos_snr_gate_enabled": False,
    "eos_snr_margin_db": 3.5,
    "eos_vad_keep_threshold": 0.35,
    "eos_voiceprint_cutoff_enabled": False,
    "silence_threshold_energy": 180,
    "barge_in_threshold_rms": None,
    "enable_ducking": True,
    "led_brightness": 50,
    "led_color_idle": "#000000",
    "led_color_listen": "#0000ff",
    "led_color_think": "#ffaa00",
    "led_color_work": "#dc143c",
    "led_color_speak": "#00ff00",
    "led_mode_idle": 0,
    "led_mode_listen": 1,
    "led_mode_think": 2,
    "led_mode_work": 2,
    "led_mode_speak": 1,
    "output_mode": "alice_tts",      # "alice_tts" (возврат текста) или "airplay" (звук в AirPlay)
    "airplay_player": "",            # entity_id плеера HA для AirPlay вывода
    "user_id": "",                   # Привязанный пользователь (для часов/персональных нод)
    "api_key": "",                   # Опциональный токен авторизации ноды
    "adaptive_volume_enabled": False,# Адаптивная громкость голоса (только ослабление <= шкалы колонки)
    "adaptive_volume_mode": "medium",# "weak" (60-95%), "medium" (38-90%), "strong" (22-80%)
    "follow_up_mode": "invite",      # "off" | "invite" | "always"
    "follow_up_voiceprint_filter": False, # Фильтр чужих голосов (ТВ) на follow-up ходах по Voiceprint
    "earcon_volume_scale": None      # Пропорциональная громкость шиммеров (None = из общих настроек)
}

class DeviceManager:
    def __init__(self, storage_path: Optional[str] = None):
        if storage_path:
            self.storage_path = storage_path
        elif os.path.exists("/data"):
            self.storage_path = "/data/devices.json"
        else:
            self.storage_path = os.path.join(os.path.dirname(__file__), "devices.json")
            
        self.devices: Dict[str, Dict[str, Any]] = {}
        self.active_sockets: Dict[str, Any] = {}
        self.subscribers: List[Callable[[str, Dict[str, Any]], Any]] = []
        self.mic_test_sessions: Dict[str, Dict[str, Any]] = {}
        self.mic_test_results: Dict[str, Dict[str, Any]] = {}
        self.last_utterance_results: Dict[str, Dict[str, Any]] = {}
        # Кэш WAV-ответов Gemini для виртуальных стримеров (pc_streamer)
        self._response_wav: Dict[str, bytes] = {}
        # Обработчики принудительного вызова ассистента
        self._wake_handlers: Dict[str, Callable] = {}
        self._load()

    def _load(self):
        """Загрузка сохраненных устройств и их конфигураций из файла."""
        if os.path.exists(self.storage_path):
            try:
                with open(self.storage_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    for mac, data in saved.items():
                        # При старте все устройства считаются офлайн до подключения
                        data["is_online"] = False
                        data["state"] = "offline"
                        self.devices[mac] = data
                logger.info(f"Loaded {len(self.devices)} devices from {self.storage_path}")
            except Exception as e:
                logger.error(f"Failed to load devices from {self.storage_path}: {e}")

    def _save(self):
        """Сохранение устройств на диск."""
        try:
            to_save = {}
            for mac, data in self.devices.items():
                copy_d = dict(data)
                # Не сохраняем временные статусы и ссылки
                copy_d["is_online"] = False
                copy_d["state"] = "offline"
                to_save[mac] = copy_d
            with open(self.storage_path, "w", encoding="utf-8") as f:
                json.dump(to_save, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"Failed to save devices to {self.storage_path}: {e}")

    def save_devices(self):
        """Публичный метод сохранения устройств на диск."""
        self._save()

    def notify_device_updated(self, event_type: str, device_data: Dict[str, Any]):
        """Публичный метод сохранения и уведомления подписчиков об изменении устройства."""
        self._save()
        self._notify(event_type, device_data)

    def _resolve_mac(self, mac: str, require_online: bool = False) -> Optional[str]:
        """Ищет канонический ключ MAC в self.devices (с учётом форматов без ':' и '-')."""
        clean_mac = (mac or "").strip().lower()
        dev = self.devices.get(clean_mac)
        if dev and (not require_online or dev.get("is_online")):
            return clean_mac
        norm_target = normalize_mac(clean_mac)
        for k, d in self.devices.items():
            if normalize_mac(k) == norm_target and (not require_online or d.get("is_online")):
                return k
        return None

    def add_subscriber(self, callback: Callable[[str, Dict[str, Any]], Any]):
        """Подписка на события изменения состояния устройств (для SSE и MQTT)."""
        self.subscribers.append(callback)

    def _notify(self, event_type: str, device_data: Dict[str, Any]):
        for cb in self.subscribers:
            try:
                if asyncio.iscoroutinefunction(cb):
                    asyncio.create_task(cb(event_type, device_data))
                else:
                    cb(event_type, device_data)
            except Exception as e:
                logger.error(f"Error in device subscriber: {e}")

    def register_device(self, mac: str, info: Dict[str, Any], ws=None) -> Dict[str, Any]:
        """Регистрация или обновление устройства при подключении к WebSocket."""
        clean_mac = mac.strip().lower()
        now = time.time()
        
        if clean_mac in self.devices:
            dev = self.devices[clean_mac]
            dev["ip"] = info.get("ip", dev.get("ip", ""))
            dev["name"] = info.get("name", dev.get("name", f"Porfiriy {clean_mac[-6:]}"))
            dev["rssi"] = info.get("rssi", dev.get("rssi", -60))
            dev["uptime"] = info.get("uptime", 0)
            dev["device_type"] = info.get("device_type", dev.get("device_type", "esp32"))
            dev["firmware"] = info.get("firmware", dev.get("firmware", "0.0.52"))
            if "area_name" in info and info["area_name"] is not None:
                dev["area_name"] = info["area_name"]
            
            # Мерджим конфиг (сохраненный конфиг сервера имеет приоритет)
            dev_config = dict(DEFAULT_DEVICE_CONFIG)
            dev_config.update(info.get("config", {}))
            dev_config.update(dev.get("config", {}))
            dev["config"] = dev_config
        else:
            dev_config = dict(DEFAULT_DEVICE_CONFIG)
            dev_config.update(info.get("config", {}))
            dev = {
                "mac": clean_mac,
                "name": info.get("name", f"Porfiriy {clean_mac[-6:]}"),
                "ip": info.get("ip", ""),
                "rssi": info.get("rssi", -60),
                "uptime": info.get("uptime", 0),
                "device_type": info.get("device_type", "esp32"),
                "firmware": info.get("firmware", "0.0.52"),
                "config": dev_config,
                "area_name": info.get("area_name")
            }
            self.devices[clean_mac] = dev

        if dev.get("device_type") == "pc_streamer":
            dev["config"].setdefault("wake_word_mode", "server")
        elif dev.get("device_type") == "wear_os":
            # Для часов по умолчанию отключаем дакинг, вейкворд и вывод звука (текст на экран)
            if not dev["config"].get("_wear_initialized"):
                dev["config"]["enable_ducking"] = False
                dev["config"]["wake_word_mode"] = "none"
                dev["config"]["output_mode"] = "text_only"
                dev["config"]["_wear_initialized"] = True
            
        if dev.get("device_type") == "wear_os":
            apk_info = self.get_watch_apk_info()
            dev["target_firmware"] = TARGET_WATCH_VERSION
            dev["has_update"] = bool(
                apk_info.get("available") and is_newer_version(TARGET_WATCH_VERSION, dev.get("firmware", ""))
            )
        else:
            dev["target_firmware"] = TARGET_FIRMWARE_VERSION
            dev["has_update"] = (
                dev.get("device_type") == "esp32" and 
                is_newer_version(TARGET_FIRMWARE_VERSION, dev.get("firmware", ""))
            )
        # Сброс зависшего статуса OTA при успешном подключении платы
        dev["ota_status"] = None
        dev["ota_progress"] = 0
        dev["is_online"] = True
        dev["state"] = "idle"
        dev["last_seen"] = now
        
        if ws:
            old_ws = self.active_sockets.get(clean_mac)
            if old_ws and old_ws != ws and not getattr(old_ws, "closed", False):
                try:
                    logger.info(f"Closing previous socket for {clean_mac} upon new connection")
                    asyncio.create_task(old_ws.close())
                except Exception:
                    pass
            self.active_sockets[clean_mac] = ws
            # Автоматически отправляем сохраненный на сервере конфиг на устройство при подключении
            # (для yandex_station актуальный set_config с quiet-порогом отправляет handle_yandex_station_streamer)
            if dev.get("device_type") != "yandex_station":
                cfg_to_send = dict(dev["config"])
                if dev.get("device_type") == "esp32":
                    cfg_to_send["speaker_volume"] = 1.0  # На ESP32 держим 1.0, чтобы не было двойного затухания
                asyncio.create_task(self.send_command(clean_mac, {"type": "set_config", "config": cfg_to_send}))
            
        self._save()
        self._notify("registered", dev)
        logger.info(f"Device registered: {clean_mac} ({dev['name']}) @ {dev['ip']} (firmware: {dev['firmware']}, update: {dev['has_update']})")
        return dev

    def update_heartbeat(self, mac: str, rssi: int, uptime: int, state: Optional[str] = None):
        """Обновление периодической телеметрии (RSSI, uptime)."""
        clean_mac = mac.strip().lower()
        if clean_mac in self.devices:
            dev = self.devices[clean_mac]
            dev["rssi"] = rssi
            dev["uptime"] = uptime
            dev["last_seen"] = time.time()
            dev["is_online"] = True
            if state:
                dev["state"] = state
            self._notify("heartbeat", dev)

    def set_device_state(self, mac: str, state: str):
        """Обновление состояния (idle, listening, thinking, speaking)."""
        clean_mac = mac.strip().lower()
        if clean_mac in self.devices:
            dev = self.devices[clean_mac]
            dev["state"] = state
            dev["last_seen"] = time.time()
            dev["is_online"] = True
            self._notify("state_changed", dev)

    def update_device_runtime(self, mac: str, data: Dict[str, Any]):
        """Обновляет рантайм-поля устройства (например squeezelite_running) и уведомляет подписчиков."""
        clean_mac = mac.strip().lower()
        if clean_mac in self.devices:
            dev = self.devices[clean_mac]
            dev.update(data)
            self._notify("device_update", dev)

    def set_device_offline(self, mac: str, ws: Any = None):
        """Фиксация отключения устройства с защитой от ложного офлайна при реконнекте."""
        clean_mac = mac.strip().lower()
        if ws is not None and clean_mac in self.active_sockets and self.active_sockets[clean_mac] != ws:
            logger.info(f"Ignoring offline event for {clean_mac}: replaced by newer active socket")
            return
        self._wake_handlers.pop(clean_mac, None)
        if clean_mac in self.active_sockets:
            del self.active_sockets[clean_mac]
        if clean_mac in self.devices:
            dev = self.devices[clean_mac]
            dev["is_online"] = False
            dev["state"] = "offline"
            self._notify("offline", dev)
            logger.info(f"Device went offline: {clean_mac}")

    def delete_device(self, mac: str) -> bool:
        """Полное удаление устройства из системы и постоянного хранилища."""
        clean_mac = mac.strip().lower()
        dev = self.devices.get(clean_mac)
        if not dev:
            clean_mac_norm = clean_mac.replace(":", "").replace("-", "")
            for k, d in list(self.devices.items()):
                if k.replace(":", "").replace("-", "") == clean_mac_norm:
                    clean_mac = k
                    dev = d
                    break

        if not dev:
            logger.warning(f"Cannot delete device: {mac} not found")
            return False

        # 1. Если сокет активен, закрываем его
        ws = self.active_sockets.pop(clean_mac, None)
        if ws and not getattr(ws, "closed", False):
            try:
                asyncio.create_task(ws.close())
            except Exception:
                pass

        # 2. Очищаем все внутренние сессии и кэши
        self._wake_handlers.pop(clean_mac, None)
        self.mic_test_sessions.pop(clean_mac, None)
        self.mic_test_results.pop(clean_mac, None)
        self.last_utterance_results.pop(clean_mac, None)
        self._response_wav.pop(clean_mac, None)

        # 3. Удаляем из словаря устройств
        del self.devices[clean_mac]

        # 4. Сохраняем на диск
        self._save()

        # 5. Оповещаем подписчиков (SSE, UI)
        self._notify("device_deleted", {"mac": clean_mac})
        logger.info(f"Device deleted successfully: {clean_mac} ({dev.get('name')})")
        return True

    def get_device(self, mac: str) -> Optional[Dict[str, Any]]:
        return self.devices.get(mac.strip().lower())

    def get_firmware_path(self) -> Optional[str]:
        """Поиск пути к бинарнику прошивки."""
        candidates = [
            "/backend/firmware/firmware.bin",
            os.path.join(os.path.dirname(__file__), "firmware", "firmware.bin"),
            os.path.join(os.path.dirname(__file__), "..", "esp32_firmware", ".pio", "build", "esp32-s3-devkitc-1", "firmware.bin"),
            "/data/firmware.bin"
        ]
        for c in candidates:
            if os.path.exists(c) and os.path.isfile(c):
                return os.path.abspath(c)
        return None

    def get_firmware_info(self) -> Dict[str, Any]:
        """Информация об актуальной серверной прошивке."""
        path = self.get_firmware_path()
        exists = bool(path and os.path.exists(path))
        size = os.path.getsize(path) if exists else 0
        outdated = self.get_outdated_devices()
        return {
            "target_version": TARGET_FIRMWARE_VERSION,
            "available": exists,
            "size": size,
            "path": path,
            "outdated_count": len(outdated)
        }

    def get_outdated_devices(self) -> List[Dict[str, Any]]:
        """Список подключенных ESP32 с устаревшей прошивкой."""
        outdated = []
        for d in self.get_all_devices():
            if d.get("device_type") == "esp32" and d.get("is_online", False):
                if is_newer_version(TARGET_FIRMWARE_VERSION, d.get("firmware", "")):
                    outdated.append(d)
        return outdated

    def get_watch_apk_path(self) -> Optional[str]:
        """Поиск пути к собранному Wear OS APK."""
        candidates = [
            "/backend/firmware/porfiriy-watch.apk",
            os.path.join(os.path.dirname(__file__), "firmware", "porfiriy-watch.apk"),
            os.path.join(os.path.dirname(__file__), "..", "wear_os_app", "app", "build", "outputs", "apk", "release", "app-release.apk"),
            "/data/porfiriy-watch.apk",
        ]
        for c in candidates:
            if os.path.exists(c) and os.path.isfile(c):
                return os.path.abspath(c)
        return None

    def get_watch_apk_info(self) -> Dict[str, Any]:
        """Информация об актуальном Wear OS APK на сервере."""
        import hashlib
        path = self.get_watch_apk_path()
        exists = bool(path and os.path.exists(path))
        size = os.path.getsize(path) if exists else 0
        sha256 = ""
        if exists and path:
            try:
                h = hashlib.sha256()
                with open(path, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        h.update(chunk)
                sha256 = h.hexdigest()
            except Exception:
                pass
        return {
            "target_version": TARGET_WATCH_VERSION,
            "available": exists,
            "size": size,
            "sha256": sha256,
            "path": path,
        }

    def get_all_devices(self) -> List[Dict[str, Any]]:
        result = []
        watch_apk_avail = bool(self.get_watch_apk_path())
        for d in self.devices.values():
            dev_copy = dict(d)
            if dev_copy.get("device_type") == "wear_os":
                dev_copy["target_firmware"] = TARGET_WATCH_VERSION
                dev_copy["apk_available"] = watch_apk_avail
                dev_copy["has_update"] = bool(
                    watch_apk_avail and is_newer_version(TARGET_WATCH_VERSION, dev_copy.get("firmware", ""))
                )
            else:
                dev_copy["target_firmware"] = TARGET_FIRMWARE_VERSION
                dev_copy["has_update"] = (
                    dev_copy.get("device_type") == "esp32" and 
                    dev_copy.get("is_online", False) and 
                    is_newer_version(TARGET_FIRMWARE_VERSION, dev_copy.get("firmware", ""))
                )
            result.append(dev_copy)
        return result

    def get_devices(self) -> List[Dict[str, Any]]:
        """Возвращает список всех зарегистрированных устройств (псевдоним для get_all_devices)."""
        return self.get_all_devices()

    async def send_command(self, mac: str, command: Dict[str, Any]) -> bool:
        """Отправка JSON-команды на подключенное устройство по WebSocket."""
        clean_mac = mac.strip().lower()
        ws = self.active_sockets.get(clean_mac)

        # Fallback 1: Поиск без разделителей (двоеточий и дефисов)
        if not ws or getattr(ws, "closed", False):
            norm_target = clean_mac.replace(":", "").replace("-", "")
            for k, s in self.active_sockets.items():
                if k.replace(":", "").replace("-", "") == norm_target and not getattr(s, "closed", False):
                    ws = s
                    break

        # Fallback 2: Если активен ровно один сокет
        if not ws or getattr(ws, "closed", False):
            active_items = [(k, s) for k, s in self.active_sockets.items() if not getattr(s, "closed", False)]
            if len(active_items) == 1:
                ws = active_items[0][1]
                logger.debug(f"Using single active socket ({active_items[0][0]}) for target {clean_mac}")

        if ws and not getattr(ws, "closed", False):
            try:
                await ws.send(json.dumps(command))
                logger.info(f"Command {command.get('type')} successfully sent to {clean_mac}")
                return True
            except Exception as e:
                logger.error(f"Error sending command to {clean_mac}: {e}")
                return False

        logger.warning(f"send_command failed for {clean_mac}: socket not found or closed. Active sockets: {list(self.active_sockets.keys())}")
        return False

    def register_wake_handler(self, mac: str, handler: Callable):
        """Регистрирует обработчик принудительного вызова для устройства."""
        clean_mac = mac.strip().lower()
        self._wake_handlers[clean_mac] = handler

    def unregister_wake_handler(self, mac: str, handler: Optional[Callable] = None):
        """Удаляет зарегистрированный обработчик вызова для устройства."""
        clean_mac = mac.strip().lower()
        if handler is not None and self._wake_handlers.get(clean_mac) != handler:
            return
        self._wake_handlers.pop(clean_mac, None)

    async def trigger_wake(self, mac: str) -> bool:
        """Принудительный вызов ассистента (эмуляция сработки вейкворда)."""
        resolved = self._resolve_mac(mac, require_online=True) or self._resolve_mac(mac) or mac.strip().lower()
        clean_mac = resolved
        dev = self.devices.get(clean_mac)

        handler = self._wake_handlers.get(clean_mac)
        if handler:
            try:
                res = handler()
                if asyncio.iscoroutine(res):
                    return await res
                return bool(res)
            except Exception as e:
                logger.error(f"[WAKE] Error executing wake handler for {clean_mac}: {e}")
                return False

        # Fallback: для Яндекс Станций (нативный porfiriy-stationd по WebSocket)
        if dev and dev.get("device_type") == "yandex_station":
            if clean_mac in self.active_sockets:
                logger.info(f"[WAKE] Sending 'wake' command over WebSocket to native Yandex Station {clean_mac}")
                return await self.send_command(clean_mac, {"type": "wake"})
            logger.info(f"[WAKE] Triggering state change for Yandex Station {clean_mac}")
            self.set_device_state(clean_mac, "listening")
            return True

        # Fallback: для подключенных плат отправляем команду listen
        if clean_mac in self.active_sockets:
            logger.info(f"[WAKE] Sending 'listen' fallback command to {clean_mac}")
            return await self.send_command(clean_mac, {"type": "listen"})

        logger.warning(f"[WAKE] Device {clean_mac} is offline or has no active connection")
        return False

    async def update_device_config(self, mac: str, new_config: Dict[str, Any]) -> bool:
        """Обновление конфигурации для одного устройства."""
        clean_mac = self._resolve_mac(mac)
        if not clean_mac:
            logger.warning(f"Cannot update config: device {mac} not found")
            return False
        dev = self.devices[clean_mac]
            
        dev.setdefault("config", {})
        dev["config"].update(new_config)
        if "ip" in new_config and new_config["ip"]:
            dev["ip"] = str(new_config["ip"]).strip()
        if "name" in new_config and new_config["name"]:
            dev["name"] = str(new_config["name"]).strip()
        if "area_name" in new_config:
            dev["area_name"] = str(new_config["area_name"]).strip() or None
        self._save()
        
        # Только для ESP32 держим speaker_volume = 1.0 (pass-through), так как сервер масштабирует PCM напрямую
        cfg_to_send = dict(new_config)
        if dev.get("device_type") == "esp32" and "speaker_volume" in cfg_to_send:
            cfg_to_send["speaker_volume"] = 1.0

        await self.send_command(clean_mac, {
            "type": "set_config",
            "config": cfg_to_send
        })
        self._notify("config_updated", dev)
        return True

    async def bulk_update_config(self, target_macs: List[str], field_mask_config: Dict[str, Any]) -> Dict[str, bool]:
        """
        Групповое обновление параметров для выбранных устройств.
        Обновляются ТОЛЬКО поля, переданные в field_mask_config.
        """
        results = {}
        is_all = "all" in target_macs or len(target_macs) == 0
        norm_targets = [m.strip().lower() for m in target_macs]

        for mac, dev in self.devices.items():
            clean_mac = mac.strip().lower()
            if is_all or clean_mac in norm_targets:
                dev.setdefault("config", {})
                dev["config"].update(field_mask_config)
                
                cfg_to_send = dict(field_mask_config)
                if dev.get("device_type") == "esp32" and "speaker_volume" in cfg_to_send:
                    cfg_to_send["speaker_volume"] = 1.0

                if clean_mac in self.active_sockets:
                    sent = await self.send_command(clean_mac, {
                        "type": "set_config",
                        "config": cfg_to_send
                    })
                    results[clean_mac] = sent
                self._notify("config_updated", dev)
                
        self._save()
        return results

    def set_device_area(self, mac: str, area_name: Optional[str]):
        clean_mac = mac.strip().lower()
        if clean_mac in self.devices:
            self.devices[clean_mac]["area_name"] = area_name

    def get_device_config(self, mac: str) -> Dict[str, Any]:
        """Возвращает актуальный конфиг конкретного устройства или дефолты."""
        clean_mac = mac.strip().lower()
        dev = self.devices.get(clean_mac)
        if dev and "config" in dev:
            return dev["config"]
        return dict(DEFAULT_DEVICE_CONFIG)

    def get_device_area(self, mac: str) -> Optional[str]:
        """Возвращает имя комнаты, к которой привязана колонка."""
        clean_mac = mac.strip().lower()
        dev = self.devices.get(clean_mac)
        if dev:
            return dev.get("area_name")
        return None

    async def start_ota_update(self, mac: str) -> bool:
        """Запуск асинхронной передачи прошивки/APK по WebSocket."""
        clean_mac = mac.strip().lower()
        dev = self.devices.get(clean_mac)
        ws = self.active_sockets.get(clean_mac)
        if not ws or getattr(ws, "closed", False):
            logger.error(f"[OTA] Device {clean_mac} is not connected to WebSocket")
            return False

        if dev and dev.get("device_type") == "wear_os":
            apk_info = self.get_watch_apk_info()
            if not apk_info.get("available"):
                logger.error("[OTA] Watch APK not found on server")
                return False
            return await self.send_command(clean_mac, {
                "type": "update_available",
                "version": apk_info["target_version"],
                "size": apk_info["size"],
                "sha256": apk_info["sha256"],
                "auto_start": True,
            })
            
        fw_path = self.get_firmware_path()
        if not fw_path or not os.path.exists(fw_path):
            logger.error(f"[OTA] Firmware binary not found for OTA update")
            return False
            
        asyncio.create_task(self._ota_worker(clean_mac, ws, fw_path))
        return True

    async def _ota_worker(self, mac: str, ws, fw_path: str):
        total_size = os.path.getsize(fw_path)
        logger.info(f"[OTA] Starting OTA stream for {mac}: size {total_size} bytes, target version {TARGET_FIRMWARE_VERSION}")
        
        dev = self.devices.get(mac, {})
        dev["ota_progress"] = 0
        dev["ota_status"] = "starting"
        self._notify("ota_progress", {
            "mac": mac, 
            "percent": 0, 
            "status": "starting", 
            "total": total_size
        })
        
        try:
            # 1. Отправляем команду ota_start
            await ws.send(json.dumps({
                "type": "ota_start",
                "size": total_size,
                "version": TARGET_FIRMWARE_VERSION
            }))
            
            # Даем ESP32 300мс на переход в STATE_OTA, сброс DMA и Update.begin()
            await asyncio.sleep(0.3)
            
            # 2. Потоковая передача файла чанками по 2048 байт (2 КБ)
            chunk_size = 2048
            sent_bytes = 0
            last_notify_percent = 0
            
            with open(fw_path, "rb") as f:
                while True:
                    chunk = f.read(chunk_size)
                    if not chunk:
                        break
                    await ws.send(chunk)
                    sent_bytes += len(chunk)
                    
                    percent = int((sent_bytes / total_size) * 100)
                    if percent >= last_notify_percent + 4 or sent_bytes == total_size:
                        last_notify_percent = percent
                        dev["ota_progress"] = percent
                        dev["ota_status"] = "flashing"
                        self._notify("ota_progress", {
                            "mac": mac, 
                            "percent": percent, 
                            "status": "flashing",
                            "sent": sent_bytes, 
                            "total": total_size
                        })
                    # Темп передачи: ~15мс между чанками 2 КБ = ~130 КБ/с (весь бинарник за ~8-9 сек)
                    await asyncio.sleep(0.015)
                    
            logger.info(f"[OTA] All bytes sent ({sent_bytes}/{total_size}). Sending ota_end to {mac}...")
            
            # 3. Отправляем ota_end для финализации и перезагрузки ESP32
            await ws.send(json.dumps({"type": "ota_end"}))
            
            dev["ota_progress"] = 100
            dev["ota_status"] = "rebooting"
            self._notify("ota_progress", {
                "mac": mac, 
                "percent": 100, 
                "status": "rebooting",
                "total": total_size
            })
            
        except Exception as e:
            logger.error(f"[OTA] Error during OTA update for {mac}: {e}")
            dev["ota_status"] = "error"
            self._notify("ota_progress", {
                "mac": mac, 
                "percent": 0, 
                "status": "error", 
                "error": str(e)
            })

    async def start_bulk_ota(self, target_macs: Optional[List[str]] = None) -> List[str]:
        """Последовательное OTA-обновление выбранных (или всех устаревших) ESP32."""
        if not target_macs or "all" in target_macs or "all_outdated" in target_macs:
            outdated = self.get_outdated_devices()
            target_macs = [d["mac"] for d in outdated]
            
        started = []
        for mac in target_macs:
            clean_mac = mac.strip().lower()
            dev = self.devices.get(clean_mac)
            if dev and dev.get("is_online") and clean_mac in self.active_sockets:
                ok = await self.start_ota_update(clean_mac)
                if ok:
                    started.append(clean_mac)
                    # Пауза между стартами обновлений устройств
                    await asyncio.sleep(0.5)
        return started

    async def start_mic_test(self, mac: str, duration_s: float = 5.0) -> bool:
        """Запуск тестовой записи звука с микрофона на N секунд."""
        clean_mac = mac.strip().lower()
        ws = self.active_sockets.get(clean_mac)
        if not ws:
            logger.warning(f"[MIC-TEST] Cannot start mic test for {clean_mac}: device is offline")
            return False
            
        duration_s = max(1.0, min(15.0, float(duration_s)))
        duration_ms = int(duration_s * 1000)
        
        self.mic_test_sessions[clean_mac] = {
            "active": True,
            "start_time": time.time(),
            "end_time": time.time() + duration_s,
            "duration_s": duration_s,
            "chunks": []
        }
        
        logger.info(f"[MIC-TEST] Starting microphone test for {clean_mac} ({duration_s}s)")
        self._notify("mic_test_started", {"mac": clean_mac, "duration_s": duration_s})
        
        # Гарантируем автоматическое завершение теста по тайм-ауту (даже если плата со старой прошивкой ничего не прислала)
        asyncio.create_task(self._auto_finish_mic_test(clean_mac, duration_s))
        
        await self.send_command(clean_mac, {
            "type": "start_mic_test",
            "duration_ms": duration_ms
        })
        return True

    async def _auto_finish_mic_test(self, mac: str, duration_s: float):
        """Фоновый сторожевой таймер: завершает тест и готовит результат, если от колонки не пришло завершение."""
        await asyncio.sleep(duration_s + 0.6)
        clean_mac = mac.strip().lower()
        session = self.mic_test_sessions.get(clean_mac)
        if session and session.get("active"):
            logger.info(f"[MIC-TEST] Watchdog auto-finishing mic test for {clean_mac}")
            self.finish_mic_test(clean_mac)

    def is_mic_test_active(self, mac: str) -> bool:
        clean_mac = mac.strip().lower()
        session = self.mic_test_sessions.get(clean_mac)
        if not session or not session.get("active"):
            return False
        if time.time() > session.get("end_time", 0) + 2.0:
            session["active"] = False
            return False
        return True

    def get_mic_test_end_time(self, mac: str) -> float:
        clean_mac = mac.strip().lower()
        session = self.mic_test_sessions.get(clean_mac)
        return session.get("end_time", 0.0) if session else 0.0

    def append_mic_test_chunk(self, mac: str, chunk: bytes):
        clean_mac = mac.strip().lower()
        session = self.mic_test_sessions.get(clean_mac)
        if session and session.get("active"):
            session["chunks"].append(chunk)

    def finish_mic_test(self, mac: str) -> Optional[Dict[str, Any]]:
        clean_mac = mac.strip().lower()
        session = self.mic_test_sessions.get(clean_mac)
        if not session:
            return None
            
        session["active"] = False
        chunks = session.get("chunks", [])
        raw_pcm = b"".join(chunks)
        filtered_pcm = filter_pcm16_highpass(raw_pcm) if raw_pcm else b""
        
        wav_bytes = pcm16_to_wav(filtered_pcm) if filtered_pcm else b""
        stats = analyze_pcm16(filtered_pcm)
        stats["mac"] = clean_mac
        stats["timestamp"] = time.time()
        stats["has_audio"] = bool(filtered_pcm and len(filtered_pcm) >= 1600)
        
        self.mic_test_results[clean_mac] = {
            "wav": wav_bytes,
            "stats": stats,
            "timestamp": time.time()
        }
        
        logger.info(f"[MIC-TEST] Finished test for {clean_mac}: {len(filtered_pcm)} bytes PCM, {stats['duration_s']}s, RMS: {stats['rms_dbfs']} dBFS, Peak: {stats['peak']}, Clip: {stats['clipping_percent']}%")
        self._notify("mic_test_ready", {"mac": clean_mac, "stats": stats, "has_audio": stats["has_audio"]})
        return stats

    def get_mic_test_result(self, mac: str) -> Optional[Dict[str, Any]]:
        clean_mac = mac.strip().lower()
        return self.mic_test_results.get(clean_mac)

    def save_last_utterance(self, mac: str, pcm_data: bytes):
        """Сохранение последней боевой команды пользователя."""
        clean_mac = mac.strip().lower()
        if not pcm_data or len(pcm_data) < 1600:
            return
            
        filtered_pcm = filter_pcm16_highpass(pcm_data)
        wav_bytes = pcm16_to_wav(filtered_pcm)
        stats = analyze_pcm16(filtered_pcm)
        stats["mac"] = clean_mac
        stats["timestamp"] = time.time()
        
        self.last_utterance_results[clean_mac] = {
            "wav": wav_bytes,
            "stats": stats,
            "timestamp": time.time()
        }
        logger.info(f"[LAST-UTTERANCE] Saved utterance for {clean_mac}: {len(pcm_data)} bytes PCM, {stats['duration_s']}s, RMS: {stats['rms_dbfs']} dBFS")
        self._notify("last_utterance_ready", {"mac": clean_mac, "stats": stats})

    def get_last_utterance_result(self, mac: str) -> Optional[Dict[str, Any]]:
        clean_mac = mac.strip().lower()
        return self.last_utterance_results.get(clean_mac)

    # ------------------------------------------------------------------ #
    # Виртуальные стримеры (pc_streamer): ww_score и ответный WAV
    # ------------------------------------------------------------------ #

    def update_ww_score(self, mac: str, score: float, peak_score: float = 0.0, rms_dbfs: float = -60.0, infer_ms: Optional[float] = None):
        """Обновляет live-score вейкворда для монитора в Web UI."""
        clean_mac = mac.strip().lower()
        dev = self.devices.get(clean_mac)
        if dev:
            dev["ww_score"] = float(round(score, 4))
            dev["ww_peak_score"] = float(round(peak_score, 4))
            dev["ww_rms_dbfs"] = float(rms_dbfs)
            if infer_ms is not None:
                dev["ww_infer_ms"] = float(round(infer_ms, 1))
            last_score = dev.get("_last_notified_score", -1.0)
            last_rms = dev.get("_last_notified_rms", -99.0)
            now = time.time()
            last_notify_t = dev.get("_last_ww_notify_time", 0.0)

            # Отправка телеметрии:
            # 1. При высокой вероятности вейкворда (score >= 0.10) - отправляем моментально с мягким троттлом 100 мс
            # 2. При наличии звука/речи - регулярный срез 4 раза в секунду (раз в 250 мс)
            # 3. При резком скачке уровня звука (RMS delta >= 4.0 dB)
            should_notify = False
            if score >= 0.10 and (now - last_notify_t >= 0.10):
                should_notify = True
            elif abs(score - last_score) >= 0.02:
                should_notify = True
            elif (now - last_notify_t >= 0.25):
                should_notify = True
            elif abs(rms_dbfs - last_rms) >= 4.0 and (now - last_notify_t >= 0.12):
                should_notify = True

            if should_notify:
                dev["_last_notified_score"] = float(score)
                dev["_last_notified_rms"] = float(rms_dbfs)
                dev["_last_ww_notify_time"] = now
                payload = {
                    "mac": clean_mac,
                    "name": str(dev.get("name", clean_mac)),
                    "ww_score": float(dev["ww_score"]),
                    "ww_peak": float(dev["ww_peak_score"]),
                    "rms_dbfs": float(dev["ww_rms_dbfs"]),
                    "threshold": float(dev.get("config", {}).get("ww_threshold", 0.94))
                }
                if dev.get("ww_infer_ms") is not None:
                    payload["infer_ms"] = float(dev["ww_infer_ms"])
                self._notify("ww_score", payload)


    def save_response_wav(self, mac: str, wav_bytes: bytes):
        """Сохраняет WAV-ответ Gemini для последующей раздачи медиаплееру."""
        clean_mac = mac.strip().lower()
        self._response_wav[clean_mac] = wav_bytes
        logger.info(f"[STREAMER] Saved response WAV for {clean_mac}: {len(wav_bytes)} bytes")

    def get_response_wav(self, mac: str) -> Optional[bytes]:
        """Возвращает последний WAV-ответ Gemini для данного стримера."""
        clean_mac = mac.strip().lower()
        return self._response_wav.get(clean_mac)
