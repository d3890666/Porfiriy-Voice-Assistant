"""Multi-zone PlaybackStateWatcher & unified media_control router.

Single source of truth for what is currently playing across all speaker/media zones
(Music Assistant, AirPlay via shairport-sync metadata+DACP, HA media_player, or idle).
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from audio_utils import is_simple_smarthome_action
from net_utils import get_device_ip

logger = logging.getLogger("playback_watcher")


def _norm_text(s: str) -> str:
    return (s or "").strip().lower().replace("ё", "е")


@dataclass
class ZonePlaybackState:
    zone_id: str
    name: str
    area: str = ""
    device_mac: Optional[str] = None
    ha_entity_id: Optional[str] = None
    ma_player_id: Optional[str] = None
    source: str = "none"  # "ma" | "airplay" | "ha_media" | "none"
    state: str = "idle"   # "playing" | "paused" | "idle"
    last_active_source: Optional[str] = None
    last_active_ts: float = 0.0
    title: str = ""
    artist: str = ""
    volume: Optional[float] = None
    dacp_ready: bool = False
    client_ip: str = ""
    airplay_active: bool = False
    airplay_session_active: bool = False
    music_volume: Optional[float] = None
    updated_at: float = 0.0


class PlaybackStateWatcher:
    """Tracks playback state across all home zones and routes media_control deterministically."""

    _REFRESH_TTL_S = 1.5

    def __init__(self):
        self.zones: Dict[str, ZonePlaybackState] = {}
        self._mac_to_zone: Dict[str, str] = {}
        self._entity_to_zone: Dict[str, str] = {}
        self._pending_airplay_rpc: Dict[str, asyncio.Future] = {}
        self._last_ha_refresh: float = 0.0

    def _ensure_zone_for_device(
        self,
        dev: Dict[str, Any],
        options: Optional[Dict[str, Any]] = None,
    ) -> Optional[ZonePlaybackState]:
        if not isinstance(dev, dict):
            return None
        mac = str(dev.get("mac") or "").strip().lower()
        if not mac:
            return None
        dtype = str(dev.get("device_type") or "").strip().lower()
        if dtype not in ("yandex_station", "esp32"):
            return None

        cfg = dev.get("config") if isinstance(dev.get("config"), dict) else {}
        opts = options or {}
        try:
            from prompt_builder import resolve_target_player
            resolved = str(resolve_target_player(dev, opts) or "").strip()
        except Exception:
            resolved = ""
        global_def = str(opts.get("default_media_player") or opts.get("default_music_player") or "").strip()
        ha_eid = resolved or str(cfg.get("music_player") or global_def or "").strip() or None
        zone_id = f"dev:{mac}"
        z = self.zones.get(zone_id)
        if z is None:
            z = ZonePlaybackState(
                zone_id=zone_id,
                name=str(dev.get("name") or mac),
                area=str(cfg.get("area") or dev.get("area") or ""),
                device_mac=mac,
                ha_entity_id=ha_eid,
            )
            self.zones[zone_id] = z
        else:
            z.name = str(dev.get("name") or z.name)
            if cfg.get("area") or dev.get("area"):
                z.area = str(cfg.get("area") or dev.get("area") or "")
            if ha_eid:
                z.ha_entity_id = ha_eid
        if dev.get("airplay_active") is not None:
            z.airplay_active = bool(dev.get("airplay_active"))
        ap_meta = dev.get("airplay_meta") if isinstance(dev.get("airplay_meta"), dict) else None
        if ap_meta:
            z.airplay_session_active = bool(ap_meta.get("session_active", z.airplay_session_active))
            z.dacp_ready = bool(ap_meta.get("dacp_ready", z.dacp_ready))
            if ap_meta.get("client_ip"):
                z.client_ip = str(ap_meta["client_ip"])
            if ap_meta.get("title"):
                z.title = str(ap_meta["title"])
            if ap_meta.get("artist"):
                z.artist = str(ap_meta["artist"])
        self._mac_to_zone[mac] = zone_id
        if z.ha_entity_id:
            self._entity_to_zone[z.ha_entity_id] = zone_id
        return z

    def _ensure_zone_for_entity(self, entity_id: str, name: str = "") -> ZonePlaybackState:
        eid = str(entity_id or "").strip()
        existing_id = self._entity_to_zone.get(eid)
        if existing_id and existing_id in self.zones:
            return self.zones[existing_id]
        zone_id = f"ha:{eid}"
        z = self.zones.get(zone_id)
        if z is None:
            z = ZonePlaybackState(
                zone_id=zone_id,
                name=name or eid,
                ha_entity_id=eid,
            )
            self.zones[zone_id] = z
        self._entity_to_zone[eid] = zone_id
        return z

    def update_from_station_media_state(
        self,
        mac: str,
        payload: Dict[str, Any],
        *,
        device_manager: Any = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> None:
        clean_mac = str(mac or "").strip().lower()
        if not clean_mac:
            return
        dev = device_manager.get_device(clean_mac) if device_manager else None
        if dev is None:
            dev = {"mac": clean_mac, "device_type": "yandex_station", "name": clean_mac, "config": {}}
        z = self._ensure_zone_for_device(dev, options)
        if z is None:
            return

        ap_active = bool(payload.get("airplay_active", False))
        z.airplay_active = ap_active
        if payload.get("music_volume") is not None:
            try:
                z.music_volume = float(payload["music_volume"])
            except (TypeError, ValueError):
                pass

        meta = payload.get("airplay_meta") if isinstance(payload.get("airplay_meta"), dict) else {}
        if meta:
            z.airplay_session_active = bool(meta.get("session_active", False))
            z.dacp_ready = bool(meta.get("dacp_ready", False))
            z.client_ip = str(meta.get("client_ip") or "")
            if meta.get("title"):
                z.title = str(meta["title"])
            if meta.get("artist"):
                z.artist = str(meta["artist"])
        z.updated_at = time.time()
        self._recompute_zone_source(z, ha_state_obj=None)

    def resolve_airplay_control_result(self, req_id: Optional[str], payload: Dict[str, Any]) -> None:
        if not req_id:
            return
        fut = self._pending_airplay_rpc.pop(str(req_id), None)
        if fut is not None and not fut.done():
            fut.set_result(dict(payload or {}))

    async def send_station_airplay_control(
        self,
        mac: str,
        action: str,
        device_manager: Any,
        *,
        level: Optional[float] = None,
        timeout: float = 5.0,
    ) -> Dict[str, Any]:
        if not device_manager or not mac:
            return {"ok": False, "via": "none", "error": "Device manager or MAC unavailable"}
        req_id = uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending_airplay_rpc[req_id] = fut
        try:
            payload: Dict[str, Any] = {"type": "airplay_control", "action": action, "req_id": req_id}
            if level is not None:
                payload["level"] = level
            sent = await device_manager.send_command(mac, payload)
            if not sent:
                self._pending_airplay_rpc.pop(req_id, None)
                return {"ok": False, "via": "none", "error": "Station WebSocket not connected"}
            res = await asyncio.wait_for(fut, timeout=timeout)
            return res if isinstance(res, dict) else {"ok": False, "via": "none", "error": "Invalid RPC response"}
        except asyncio.TimeoutError:
            self._pending_airplay_rpc.pop(req_id, None)
            return {"ok": False, "via": "none", "error": "Station airplay_control timeout"}
        except Exception as e:
            self._pending_airplay_rpc.pop(req_id, None)
            return {"ok": False, "via": "none", "error": str(e)}

    def _recompute_zone_source(
        self,
        z: ZonePlaybackState,
        ha_state_obj: Optional[Dict[str, Any]],
    ) -> None:
        now = time.time()
        ha_state = str((ha_state_obj or {}).get("state") or "").strip().lower()
        ha_attrs = (ha_state_obj or {}).get("attributes") if isinstance((ha_state_obj or {}).get("attributes"), dict) else {}

        if ha_state in ("playing", "buffering"):
            z.source = "ma"
            z.state = "playing"
            z.last_active_source = "ma"
            z.last_active_ts = now
            if ha_attrs.get("media_title"):
                z.title = str(ha_attrs["media_title"])
            if ha_attrs.get("media_artist"):
                z.artist = str(ha_attrs["media_artist"])
            if ha_attrs.get("volume_level") is not None:
                try:
                    z.volume = float(ha_attrs["volume_level"])
                except (TypeError, ValueError):
                    pass
        elif z.airplay_active or z.airplay_session_active:
            z.source = "airplay"
            z.state = "playing" if z.airplay_active else "paused"
            z.last_active_source = "airplay"
            z.last_active_ts = now
            if z.music_volume is not None:
                z.volume = z.music_volume
        elif ha_state == "paused":
            z.source = "ma"
            z.state = "paused"
            z.last_active_source = "ma"
            z.last_active_ts = now
            if ha_attrs.get("volume_level") is not None:
                try:
                    z.volume = float(ha_attrs["volume_level"])
                except (TypeError, ValueError):
                    pass
        else:
            z.source = "none"
            z.state = "idle"
            if ha_attrs.get("volume_level") is not None:
                try:
                    z.volume = float(ha_attrs["volume_level"])
                except (TypeError, ValueError):
                    pass
        z.updated_at = now

    def mark_source_started(
        self,
        source: str,
        *,
        dev: Optional[Dict[str, Any]] = None,
        ha_entity_id: Optional[str] = None,
        device_manager: Any = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> None:
        z: Optional[ZonePlaybackState] = None
        if dev and dev.get("mac"):
            z = self._ensure_zone_for_device(dev, options)
        if z is None and ha_entity_id:
            z = self._ensure_zone_for_entity(ha_entity_id)
        if z is None:
            return
        z.source = source
        z.state = "playing"
        z.last_active_source = source
        z.last_active_ts = time.time()
        z.updated_at = time.time()

    async def refresh_zones(
        self,
        ha_api: Any,
        device_manager: Any,
        options: Optional[Dict[str, Any]] = None,
        *,
        force: bool = False,
    ) -> List[ZonePlaybackState]:
        opts = options or {}
        if device_manager:
            for d_item in device_manager.get_all_devices():
                self._ensure_zone_for_device(d_item, opts)

        global_def = str(opts.get("default_media_player") or "").strip()
        if global_def and global_def not in self._entity_to_zone:
            self._ensure_zone_for_entity(global_def, name="Основной плеер")

        extra_players = opts.get("extra_media_players") or []
        if isinstance(extra_players, str):
            extra_players = [x.strip() for x in extra_players.split(",") if x.strip()]
        for eid in extra_players:
            if eid and eid not in self._entity_to_zone:
                self._ensure_zone_for_entity(str(eid))

        now = time.time()
        if not force and (now - self._last_ha_refresh) < self._REFRESH_TTL_S:
            return list(self.zones.values())

        if ha_api:
            seen_eids: Dict[str, Optional[Dict[str, Any]]] = {}
            for z in self.zones.values():
                if z.ha_entity_id and z.ha_entity_id not in seen_eids:
                    try:
                        seen_eids[z.ha_entity_id] = await ha_api.get_entity_state(z.ha_entity_id)
                    except Exception:
                        seen_eids[z.ha_entity_id] = None
            for z in self.zones.values():
                st_obj = seen_eids.get(z.ha_entity_id) if z.ha_entity_id else None
                self._recompute_zone_source(z, st_obj)
            self._last_ha_refresh = time.time()

        return list(self.zones.values())

    def is_known_zone_entity(self, entity_id: Optional[str]) -> bool:
        eid = str(entity_id or "").strip().lower()
        if not eid:
            return False
        for z in self.zones.values():
            if (z.ha_entity_id and z.ha_entity_id.strip().lower() == eid) or (z.zone_id and z.zone_id.strip().lower() == eid):
                return True
        return False

    def resolve_target_zones(
        self,
        target: Optional[str],
        dev: Optional[Dict[str, Any]],
        action: str,
    ) -> Tuple[List[ZonePlaybackState], Optional[str]]:
        zones = list(self.zones.values())
        if not zones:
            return [], None

        t_norm = _norm_text(target or "")
        if t_norm in ("all", "все", "везде", "повсюду"):
            playing = [z for z in zones if z.state == "playing"]
            if action in ("pause", "stop") and playing:
                return playing, None
            return zones, None

        if t_norm:
            matched = [
                z for z in zones
                if t_norm in _norm_text(z.name)
                or (z.area and t_norm in _norm_text(z.area))
                or (z.ha_entity_id and t_norm in _norm_text(z.ha_entity_id))
                or t_norm == _norm_text(z.zone_id)
            ]
            if matched:
                return [matched[0]], None
            if dev and dev.get("mac"):
                own_id = self._mac_to_zone.get(str(dev["mac"]).strip().lower())
                own_zone = self.zones.get(own_id) if own_id else None
                if own_zone is not None and (own_zone.state != "idle" or own_zone.airplay_active):
                    return [own_zone], None
            return [], f"Колонка или зона '{target}' не найдена."

        if dev and dev.get("mac"):
            mac = str(dev["mac"]).strip().lower()
            own_id = self._mac_to_zone.get(mac)
            own_zone = self.zones.get(own_id) if own_id else None
            if own_zone is not None:
                if own_zone.state == "idle" and action in ("pause", "stop"):
                    playing = [z for z in zones if z.state == "playing"]
                    if len(playing) == 1:
                        return playing, None
                return [own_zone], None

        playing = [z for z in zones if z.state == "playing"]
        if len(playing) == 1:
            return playing, None
        if len(playing) > 1:
            names = ", ".join(z.name for z in playing)
            return [], f"Сейчас играет несколько колонок ({names}). Уточните, на какой именно выполнить команду."
        return [zones[0]], None

    async def execute_media_control(
        self,
        action: str,
        *,
        target: Optional[str] = None,
        level: Optional[float] = None,
        ha_api: Any,
        device_manager: Any,
        quasar_manager: Any = None,
        ducking_manager: Any = None,
        options: Optional[Dict[str, Any]] = None,
        dev: Optional[Dict[str, Any]] = None,
        turn_state: Optional[Dict[str, Any]] = None,
        on_feedback: Optional[Callable[[str, bool], Awaitable[None]]] = None,
    ) -> Dict[str, Any]:
        act = str(action or "").strip().lower()
        act_aliases = {
            "resume": "play",
            "media_play": "play",
            "media_pause": "pause",
            "media_stop": "stop",
            "media_play_pause": "pause",
            "media_next_track": "next",
            "media_previous_track": "previous",
            "prev": "previous",
        }
        act = act_aliases.get(act, act)
        opts = options or {}

        await self.refresh_zones(ha_api, device_manager, opts, force=True)
        if act == "status":
            if turn_state is not None:
                turn_state["tool_executed"] = True
            return {
                "status": "ok",
                "zones": [
                    {
                        "zone": z.name,
                        "area": z.area,
                        "source": z.source,
                        "state": z.state,
                        "artist": z.artist,
                        "title": z.title,
                        "volume": z.volume,
                        "dacp_ready": z.dacp_ready,
                    }
                    for z in self.zones.values()
                ],
            }
        target_str = str(target or "").strip()
        if target_str.lower().startswith("media_player.") and not self.is_known_zone_entity(target_str):
            ha_svc_map = {
                "play": "media_play",
                "pause": "media_pause",
                "stop": "media_stop",
                "next": "media_next_track",
                "previous": "media_previous_track",
                "volume_up": "volume_up",
                "volume_down": "volume_down",
                "volume_set": "volume_set",
            }
            ha_svc = ha_svc_map.get(act)
            if ha_svc and ha_api and hasattr(ha_api, "call_ha_action"):
                svc_data: Dict[str, Any] = {"entity_id": target_str}
                if ha_svc == "volume_set" and level is not None:
                    svc_data["volume_level"] = max(0.0, min(1.0, float(level)))
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                    turn_state["playback_changed"] = True
                res_ha = await ha_api.call_ha_action("media_player", ha_svc, svc_data)
                if isinstance(res_ha, dict) and res_ha.get("status") == "error":
                    if on_feedback:
                        await on_feedback("error", False)
                    return res_ha
                if on_feedback:
                    await on_feedback("ok", False)
                return {"status": "ok", "source": "ha_direct", "entity_id": target_str, "service": ha_svc, "result": res_ha}

        target_zones, err_msg = self.resolve_target_zones(target, dev, act)
        if err_msg:
            if on_feedback:
                await on_feedback("error", False)
            return {"status": "error", "error": err_msg}
        if not target_zones:
            if on_feedback:
                await on_feedback("error", False)
            return {"status": "error", "error": "Нет доступных медиа-зон для управления."}

        results: List[Dict[str, Any]] = []
        for z in target_zones:
            res = await self._execute_on_zone(
                z,
                act,
                level=level,
                ha_api=ha_api,
                device_manager=device_manager,
                quasar_manager=quasar_manager,
                ducking_manager=ducking_manager,
                dev=dev,
                turn_state=turn_state,
            )
            results.append(res)

        any_ok = any(r.get("status") in ("success", "ok") for r in results)
        if on_feedback:
            await on_feedback("success" if any_ok else "error", False)

        if len(results) == 1:
            return results[0]
        return {
            "status": "success" if any_ok else "error",
            "zones": results,
        }

    async def _execute_on_zone(
        self,
        z: ZonePlaybackState,
        act: str,
        *,
        level: Optional[float],
        ha_api: Any,
        device_manager: Any,
        quasar_manager: Any,
        ducking_manager: Any,
        dev: Optional[Dict[str, Any]],
        turn_state: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        if act in ("volume_up", "volume_down", "volume_set"):
            if z.source in ("ma", "ha_media") and z.ha_entity_id and ha_api:
                if act in ("volume_up", "volume_down"):
                    cur_v = z.volume if z.volume is not None else 0.5
                    delta = 0.12 if act == "volume_up" else -0.12
                    new_v = round(min(1.0, max(0.05, float(cur_v) + delta)), 2)
                else:
                    raw_l = float(level if level is not None else 0.5)
                    new_v = round(min(1.0, max(0.0, raw_l / 100.0 if raw_l > 1.0 else raw_l)), 2)

                if ducking_manager and z.device_mac:
                    ducking_manager.set_explicit_volume(z.device_mac, new_v)
                res = await ha_api.call_ha_action(
                    domain="media_player",
                    service="volume_set",
                    service_data={"entity_id": z.ha_entity_id, "volume_level": new_v},
                )
                if isinstance(res, dict) and res.get("status") == "error":
                    return {"status": "error", "zone": z.name, "error": res.get("error", "HA error")}
                z.volume = new_v
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                    turn_state["volume_changed"] = True
                    turn_state["playback_changed"] = True
                return {"status": "success", "zone": z.name, "source": z.source, "volume_level": new_v}

            if z.source == "airplay" and z.device_mac and device_manager:
                if act in ("volume_up", "volume_down", "volume_set") and z.dacp_ready:
                    rpc = await self.send_station_airplay_control(z.device_mac, act, device_manager, level=level)
                    if rpc.get("ok"):
                        if turn_state is not None:
                            turn_state["tool_executed"] = True
                            turn_state["volume_changed"] = True
                            turn_state["playback_changed"] = True
                        return {"status": "success", "zone": z.name, "source": "airplay", "via": "dacp"}

                cmd_payload: Dict[str, Any] = {"type": "set_volume"}
                if act == "volume_set" and level is not None:
                    raw_l = float(level)
                    cmd_payload["level"] = round(min(1.0, max(0.1, raw_l / 100.0 if raw_l > 1.0 else raw_l)), 2)
                else:
                    cmd_payload["delta"] = 0.15 if act == "volume_up" else -0.15
                await device_manager.send_command(z.device_mac, cmd_payload)
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                    turn_state["volume_changed"] = True
                    turn_state["playback_changed"] = True
                return {"status": "success", "zone": z.name, "source": "airplay", "via": "alsa_music"}

            if z.source == "none" and z.device_mac and device_manager and act in ("volume_up", "volume_down"):
                dev_cfg = device_manager.get_device_config(z.device_mac)
                cur_spk = float(dev_cfg.get("speaker_volume") if dev_cfg.get("speaker_volume") is not None else 0.15)
                step = 0.04 if act == "volume_up" else -0.04
                new_spk = round(max(0.04, min(1.0, cur_spk + step)), 2)
                await device_manager.update_device_config(z.device_mac, {"speaker_volume": new_spk})
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                    turn_state["volume_changed"] = True
                return {"status": "success", "target": "assistant_voice", "zone": z.name, "speaker_volume": new_spk}

            return {"status": "error", "zone": z.name, "error": "Не удалось определить активный источник для регулировки громкости."}

        eff_source = z.source
        if eff_source == "none" and act == "play":
            eff_source = z.last_active_source or ("ma" if z.ha_entity_id else "none")

        if eff_source == "none":
            return {"status": "idle", "zone": z.name, "message": "Сейчас ничего не играет."}

        if eff_source == "airplay":
            if z.device_mac and device_manager:
                if act in ("next", "previous", "play") and not z.dacp_ready:
                    return {
                        "status": "error",
                        "zone": z.name,
                        "source": "airplay",
                        "error": "Сейчас играет AirPlay с телефона, и DACP-управление для этой сессии недоступно.",
                    }
                rpc = await self.send_station_airplay_control(z.device_mac, act, device_manager)
                if rpc.get("ok"):
                    if act in ("pause", "stop"):
                        z.state = "paused" if act == "pause" else "idle"
                        if act == "stop":
                            z.source = "none"
                    elif act == "play":
                        z.state = "playing"
                        z.source = "airplay"
                    if turn_state is not None:
                        turn_state["tool_executed"] = True
                        turn_state["playback_changed"] = True
                        turn_state["simple_smarthome_executed"] = True
                    return {"status": "success", "zone": z.name, "source": "airplay", "via": rpc.get("via", "dacp"), "action": act}

            if act in ("stop", "pause") and quasar_manager and dev:
                speaker_ip = get_device_ip(dev)
                if speaker_ip and await quasar_manager.stop_station_airplay_if_playing(speaker_ip):
                    z.source = "none"
                    z.state = "idle"
                    if turn_state is not None:
                        turn_state["tool_executed"] = True
                        turn_state["playback_changed"] = True
                        turn_state["simple_smarthome_executed"] = True
                    return {"status": "success", "zone": z.name, "source": "airplay", "via": "ssh_restart", "action": act}

            return {"status": "error", "zone": z.name, "source": "airplay", "error": f"Не удалось выполнить '{act}' для AirPlay."}

        # MA / HA media_player
        if z.ha_entity_id and ha_api:
            svc_map = {
                "play": "media_play",
                "pause": "media_pause",
                "stop": "media_stop",
                "next": "media_next_track",
                "previous": "media_previous_track",
            }
            ha_svc = svc_map.get(act)
            if not ha_svc:
                return {"status": "error", "zone": z.name, "error": f"Неизвестное действие: {act}"}
            res = await ha_api.call_ha_action(
                domain="media_player",
                service=ha_svc,
                service_data={"entity_id": z.ha_entity_id},
            )
            if isinstance(res, dict) and res.get("status") == "error":
                return {"status": "error", "zone": z.name, "error": res.get("error", "HA error")}
            if act in ("pause", "stop"):
                z.state = "paused" if act == "pause" else "idle"
            elif act == "play":
                z.state = "playing"
                z.source = "ma"
            if turn_state is not None:
                turn_state["tool_executed"] = True
                turn_state["playback_changed"] = True
                if is_simple_smarthome_action("media_player", ha_svc):
                    turn_state["simple_smarthome_executed"] = True
            return {"status": "success", "zone": z.name, "source": "ma", "action": act}

        return {"status": "error", "zone": z.name, "error": "Плеер зоны не настроен."}

    def format_prompt_summary(
        self,
        dev: Optional[Dict[str, Any]],
        device_manager: Any,
        options: Optional[Dict[str, Any]],
    ) -> str:
        opts = options or {}
        if device_manager:
            for d_item in device_manager.get_all_devices():
                self._ensure_zone_for_device(d_item, opts)

        lines: List[str] = []
        if isinstance(dev, dict) and dev.get("device_type") == "yandex_station":
            d_cfg = dev.get("config") or {}
            v_raw = d_cfg.get("speaker_volume")
            e_raw = d_cfg.get("earcon_volume_scale")
            if e_raw is None:
                e_raw = opts.get("earcon_volume_scale")
            v_str = f"{int(round(float(v_raw if v_raw is not None else 0.15) * 100))}%"
            e_str = f"{int(round(float(e_raw if e_raw is not None else 0.70) * 100))}%"
            lines.append(f"STATION AUDIO: Porfiriy voice={v_str}, earcons={e_str}.")

        if self.zones:
            zone_strs = []
            for z in self.zones.values():
                if z.source == "airplay":
                    src_label = f"AirPlay({'DACP' if z.dacp_ready else 'no-DACP'})"
                else:
                    src_label = z.source
                track = f" [{z.artist} - {z.title}]" if (z.state == "playing" and (z.title or z.artist)) else ""
                zone_strs.append(f"{z.name}: {z.state}/{src_label}{track}")
            lines.append("PLAYBACK ZONES: " + "; ".join(zone_strs) + ".")

        lines.append(
            "MEDIA ROUTING: For searching/starting NEW music use Music Assistant MCP (`search_music`, `play`). "
            "For pause, stop, resume, next/previous track, checking what is playing (`action='status'`), "
            "AND ALL generic volume commands ('тише', 'громче', 'сделай тише/громче', 'убавь/прибавь звук', 'громкость N%') "
            "ALWAYS use `media_control` (supports `target` room/speaker or `'all'`; it automatically routes to MA, AirPlay, or your voice when idle). "
            "Use `set_assistant_audio` ONLY when the user EXPLICITLY says 'говори тише/громче', 'твой голос', or 'шиммеры/звуки уведомлений'."
        )
        return " ".join(lines)


playback_watcher_singleton = PlaybackStateWatcher()
