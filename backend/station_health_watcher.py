"""Server-side health watcher for Yandex Station 2 (`porfiriy-stationd`).

Detects:
1. Rapid WebSocket reconnect loops (>= 5 short disconnects within 60s), typically
   caused by a stuck `arecord -D hw:0,2` returning 0 bytes.
2. Extended offline duration (>= 180s).

Recovers cleanly over SSH by killing ONLY `arecord -D hw:0,2` (never touching
`S40adc` / `hw:0,1` AEC loopback), restarting `/etc/init.d/S99porfiriy-stationd`,
and ensuring `pcm1c` (`S40adc`) is RUNNING.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List

logger = logging.getLogger("station_watcher")


class StationHealthWatcher:
    def __init__(self) -> None:
        self._device_manager: Any = None
        self._db: Any = None
        self._ha_api: Any = None
        self._stations: Dict[str, Dict[str, Any]] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        self._running = False

    def configure(self, device_manager: Any = None, db: Any = None, ha_api: Any = None) -> None:
        self._device_manager = device_manager
        self._db = db
        self._ha_api = ha_api

    def _entry(self, mac: str) -> Dict[str, Any]:
        st = self._stations.get(mac)
        if st is None:
            st = {
                "mac": mac,
                "ip": "",
                "name": mac,
                "online": False,
                "connected_at": 0.0,
                "disconnected_at": 0.0,
                "short_disconnects": [],
                "consecutive_failures": 0,
                "last_recovery_ts": 0.0,
            }
            self._stations[mac] = st
        return st

    def on_station_connected(self, mac: str, ip: str = "", name: str = "") -> None:
        if not mac:
            return
        st = self._entry(mac)
        st["online"] = True
        st["connected_at"] = time.monotonic()
        if ip and ip != "---":
            st["ip"] = ip
        if name:
            st["name"] = name

    def on_station_disconnected(self, mac: str, ip: str = "") -> None:
        if not mac:
            return
        now = time.monotonic()
        st = self._entry(mac)
        st["online"] = False
        st["disconnected_at"] = now
        if ip and ip != "---":
            st["ip"] = ip

        conn_at = float(st.get("connected_at") or 0.0)
        if conn_at > 0 and (now - conn_at) < 15.0:
            sd: List[float] = [t for t in st["short_disconnects"] if (now - t) < 60.0]
            sd.append(now)
            st["short_disconnects"] = sd
            if len(sd) >= 5:
                st["short_disconnects"] = []
                logger.warning(
                    f"[STATION-WATCHER] Detected reconnect loop on {mac} ({st.get('ip')}) "
                    f"({len(sd)} short disconnects in 60s) -> scheduling auto-recovery"
                )
                try:
                    asyncio.create_task(self._recover_station(mac, reason="reconnect_loop"))
                except Exception as ex:
                    logger.debug(f"[STATION-WATCHER] Failed to schedule recovery: {ex}")

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        logger.info("[STATION-WATCHER] Started server-side station health watcher")
        while self._running:
            try:
                await asyncio.sleep(30.0)
                now = time.monotonic()
                for mac, st in list(self._stations.items()):
                    if st.get("online"):
                        if (now - float(st.get("connected_at") or 0.0)) >= 60.0:
                            st["consecutive_failures"] = 0
                            st["short_disconnects"] = []
                    else:
                        disc_at = float(st.get("disconnected_at") or 0.0)
                        if disc_at > 0 and (now - disc_at) >= 180.0:
                            await self._recover_station(mac, reason="offline_timeout")
            except asyncio.CancelledError:
                break
            except Exception as ex:
                logger.debug(f"[STATION-WATCHER] Loop error: {ex}")

    async def _recover_station(self, mac: str, reason: str) -> None:
        lock = self._locks.setdefault(mac, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            st = self._entry(mac)
            ip = str(st.get("ip") or "").strip()
            if not ip or ip == "---":
                return
            now = time.monotonic()
            fails = int(st.get("consecutive_failures") or 0)
            cooldown_s = 1800.0 if fails >= 3 else 300.0
            if (now - float(st.get("last_recovery_ts") or 0.0)) < cooldown_s:
                return

            st["last_recovery_ts"] = now
            st["consecutive_failures"] = fails + 1
            attempt = st["consecutive_failures"]

            try:
                from quasar_manager import QuasarManager
                qm = QuasarManager()
                cmd = (
                    "for p in $(ps | grep 'arecord.*hw:0,2' | grep -v grep | awk '{print $1}'); do "
                    "kill -9 \"$p\" 2>/dev/null || true; done; "
                    "/etc/init.d/S99porfiriy-stationd restart >/dev/null 2>&1; "
                    "if ! grep -q 'RUNNING' /proc/asound/card0/pcm1c/sub0/status 2>/dev/null; then "
                    "/etc/init.d/S40adc restart >/dev/null 2>&1; fi"
                )
                async with await asyncio.wait_for(qm._open_ssh_connection(ip), timeout=15.0) as conn:
                    await asyncio.wait_for(conn.run(cmd, check=False), timeout=15.0)
                logger.info(
                    f"[STATION-WATCHER] Auto-restarted stationd on {ip} ({mac}, reason={reason}, attempt={attempt})"
                )
            except Exception as ex:
                logger.warning(
                    f"[STATION-WATCHER] Recovery SSH failed on {ip} ({mac}, reason={reason}, attempt={attempt}): {ex}"
                )

            if attempt == 3:
                await self._send_tg_alert(
                    f"⚠️ <b>{st.get('name') or mac}</b> ({ip}) не восстановилась после 3 авторестартов "
                    f"(причина: <code>{reason}</code>). Ставлю паузу на 30 мин."
                )

    async def _send_tg_alert(self, text_html: str) -> None:
        if not self._db:
            return
        try:
            try:
                from .plugins.telegram_bot import TelegramBotPlugin
            except ImportError:
                from plugins.telegram_bot import TelegramBotPlugin
            tg_prov = self._db.get_provider("builtin.telegram_bot", mask_secrets=False)
            if tg_prov and tg_prov.get("enabled"):
                await TelegramBotPlugin.send_message(
                    db=self._db,
                    provider=tg_prov,
                    ha_api=self._ha_api,
                    target="denis",
                    text=text_html,
                    parse_mode="HTML",
                )
        except Exception as ex:
            logger.debug(f"[STATION-WATCHER] Telegram alert failed: {ex}")


station_health_watcher_singleton = StationHealthWatcher()
