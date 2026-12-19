"""WebSocket :8765 connection handshake & channel dispatcher (Yandex Station 2 & Wear OS Watch)."""
from __future__ import annotations

import asyncio
import json
import logging
from websockets.exceptions import ConnectionClosed

from .station_ws import _main_mod, handle_yandex_station_streamer
from .watch_ws import handle_watch_client


async def handle_ws_connection(websocket) -> None:
    _m = _main_mod()
    options = _m.get_options()
    logger = _m.logger
    tool_logger = _m.tool_logger
    audio_logger = _m.audio_logger
    device_manager = _m.device_manager

    if options.get("debug_mode"):
        logger.setLevel(logging.DEBUG)
        tool_logger.setLevel(logging.DEBUG)
    audio_logger.setLevel(logging.DEBUG if options.get("debug_audio", False) else logging.INFO)

    remote_ip = websocket.remote_address[0] if websocket.remote_address else "unknown"
    client_mac = f"ws_{remote_ip.replace('.', '_')}"
    logger.info(f"WS client connected from {websocket.remote_address}")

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
            first_data = None

    if not isinstance(first_data, dict) or first_data.get("type") != "register":
        logger.warning(f"Client {remote_ip} did not send valid register payload; closing.")
        try:
            await websocket.close(code=4000, reason="Register required")
        except Exception:
            pass
        return

    client_mac = str(first_data.get("mac", client_mac)).lower()
    device_type = str(first_data.get("device_type", "")).strip().lower()

    # Invariant: IP-matching fallback for Yandex Station when stationd boots with placeholder MAC
    if device_type == "yandex_station" and client_mac not in device_manager.devices:
        reg_ip = (first_data.get("ip") or "").strip() or str(remote_ip)
        for existing_mac, existing_dev in list(device_manager.devices.items()):
            if existing_dev.get("device_type") == "yandex_station":
                ex_ip = (existing_dev.get("ip") or existing_dev.get("config", {}).get("ip") or "").strip()
                if reg_ip and ex_ip == reg_ip:
                    logger.info(f"[YANDEX-WS] Matched station IP {reg_ip} to existing device '{existing_mac}'")
                    client_mac = existing_mac
                    first_data["mac"] = existing_mac
                    first_data["name"] = existing_dev.get("name", first_data.get("name"))
                    break

    # Invariant: Per-watch optional API key authentication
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

    if device_type == "yandex_station":
        device_manager.register_device(client_mac, first_data, ws=websocket)
        logger.info(f"[YANDEX-WS] Routing {client_mac} to Yandex Station native streamer.")
        await handle_yandex_station_streamer(websocket, client_mac, first_data)
        return

    if device_type == "wear_os":
        device_manager.register_device(client_mac, first_data, ws=websocket)
        logger.info(f"[WATCH-WS] Routing {client_mac} to Wear OS watch handler.")
        await handle_watch_client(websocket, client_mac, first_data)
        return

    logger.warning(f"[WS] Unsupported/retired device_type='{device_type}' from {remote_ip} ({client_mac}); closing.")
    try:
        await websocket.send(json.dumps({"type": "error", "message": f"Unsupported device_type: {device_type}"}))
        await websocket.close(code=4002, reason="Unsupported device_type")
    except Exception:
        pass
