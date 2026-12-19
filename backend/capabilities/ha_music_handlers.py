from __future__ import annotations
import asyncio
import datetime
import html as _html
import json
import logging
import re as _re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from audio_utils import get_earcon_pcm, is_simple_smarthome_action
from net_utils import get_device_ip
from prompt_builder import resolve_target_player

try:
    from .plugin_registry import plugin_registry_singleton
except ImportError:
    try:
        from plugin_registry import plugin_registry_singleton
    except ImportError:
        plugin_registry_singleton = None

tool_logger = logging.getLogger("tools")


from dataclasses import dataclass

from .context import ToolExecutionCall

async def handle_ha_audio_music(call: ToolExecutionCall) -> Dict[str, Any]:
    self = call.executor
    name = call.name
    args = call.args
    options = call.options
    dev = call.dev
    turn_state = call.turn_state
    on_feedback = call.on_feedback
    target_default_player = call.target_default_player
    default_player_fallback = call.default_player_fallback
    user_query = call.user_query
    on_progress = call.on_progress
    on_media = call.on_media
    if name == "get_domain_instructions":
        domain = str(args.get("domain") or "").strip()
        if plugin_registry_singleton:
            inst = plugin_registry_singleton.get_domain_instructions(domain, options)
            return {"status": "ok", "domain": domain, "instructions": inst}
        return {"status": "error", "error": "Plugin registry unavailable"}

    if name == "call_ha_service":
        domain = args.get("domain")
        service = args.get("service")
        entity_id = args.get("entity_id")

        service_data = {
            k: v
            for k, v in args.items()
            if k not in ("domain", "service", "parameters") and v is not None
        }
        if isinstance(args.get("parameters"), dict):
            service_data.update(args["parameters"])
        if entity_id and "entity_id" not in service_data:
            service_data["entity_id"] = entity_id

        # Защита от вызовов без цели (HA отвечает 400, модель зря ретраит)
        _target_keys = ("entity_id", "device_id", "area_id", "floor_id", "label_id")
        _has_target = any(service_data.get(k) for k in _target_keys)
        _needs_target = (
            domain in ("light", "switch", "cover", "fan", "climate", "lock", "vacuum", "media_player", "humidifier", "water_heater", "siren", "valve", "select", "input_select", "button")
            or (domain in ("homeassistant", "mass", "music_assistant") and service in ("turn_on", "turn_off", "toggle", "play_media"))
        )
        if _needs_target and not _has_target and service_data.get("entity_id") != "all":
            if domain == "media_player" and target_default_player and service not in ("join", "unjoin"):
                service_data["entity_id"] = target_default_player
                tool_logger.info(f"[HA-GUARD] {domain}.{service} without target -> default player {target_default_player}")
            else:
                tool_logger.warning(f"[HA-GUARD] Rejected {domain}.{service}: no entity_id/device_id/area_id (service_data={service_data})")
                if on_feedback:
                    await on_feedback("error", False)
                return {
                    "status": "error",
                    "error": f"{domain}.{service} requires a target. Specify entity_id (or area_id/device_id). "
                             f"If unsure which entity, look it up first (get_ha_state / entity list) instead of guessing.",
                }

        orig_vol_service = service
        target_player_state = None
        station_dev = None
        if domain == "media_player" and self.device_manager:
            if (
                dev
                and dev.get("device_type") == "yandex_station"
                and dev.get("mac")
                and (not target_default_player or service_data.get("entity_id") == target_default_player)
            ):
                station_dev = dev
            elif service_data.get("entity_id"):
                req_eid = str(service_data["entity_id"])
                global_def_player = str((options or {}).get("default_media_player") or (options or {}).get("default_music_player") or "").strip()
                for d_item in self.device_manager.get_all_devices():
                    if not isinstance(d_item, dict) or d_item.get("device_type") != "yandex_station" or not d_item.get("mac"):
                        continue
                    d_cfg = d_item.get("config") if isinstance(d_item.get("config"), dict) else {}
                    d_player = str(d_cfg.get("music_player") or global_def_player or "").strip()
                    if d_player and d_player == req_eid:
                        station_dev = d_item
                        break
        _is_station_own_player = bool(station_dev)
        if domain == "media_player" and service_data.get("entity_id") and (
            service in ("volume_up", "volume_down", "volume_set", "media_pause", "media_stop", "media_play_pause")
        ):
            try:
                st = await self.ha_api.get_entity_state(str(service_data["entity_id"]))
                target_player_state = (st or {}).get("state") if isinstance(st, dict) else None
                if service in ("volume_up", "volume_down") and not _is_station_own_player:
                    cur_vol = (st or {}).get("attributes", {}).get("volume_level") if isinstance(st, dict) else None
                    if cur_vol is not None:
                        delta = 0.12 if service == "volume_up" else -0.12
                        new_vol = round(min(1.0, max(0.05, float(cur_vol) + delta)), 2)
                        tool_logger.info(
                            f"[HA-VOL] Converted {service} -> volume_set on {service_data['entity_id']} ({float(cur_vol):.2f} -> {new_vol:.2f})"
                        )
                        service = "volume_set"
                        service_data["volume_level"] = new_vol
            except Exception as e_vol:
                tool_logger.debug(f"[HA-VOL] State/step check skipped: {e_vol}")

        if domain == "media_player" and service == "volume_set" and service_data.get("volume_level") is not None:
            try:
                v = float(service_data["volume_level"])
                if v > 1.0:
                    service_data["volume_level"] = round(min(100.0, max(0.0, v)) / 100.0, 2)
                else:
                    service_data["volume_level"] = round(min(1.0, max(0.0, v)), 2)
            except (TypeError, ValueError):
                pass

        _eid_str = str(service_data.get("entity_id") or "")
        _eid_low = _eid_str.lower()
        _is_camera_ptz = (
            domain in ("select", "button", "number", "onvif", "camera")
            and any(k in _eid_low for k in ("preset", "ptz", "pan", "tilt", "tapo", "camera", "move_to"))
        )
        _ptz_prev_state = None
        _ptz_options = None
        if _is_camera_ptz and domain == "select" and _eid_str:
            try:
                _st_ptz = await self.ha_api.get_entity_state(_eid_str)
                if isinstance(_st_ptz, dict):
                    _ptz_prev_state = _st_ptz.get("state")
                    _ptz_options = (_st_ptz.get("attributes") or {}).get("options")
            except Exception:
                pass

        tool_logger.info(f"Gemini Calling Tool: {domain}.{service} with service_data: {service_data}")

        if turn_state is not None:
            if domain in ("media_player", "music_assistant", "mass"):
                turn_state["playback_changed"] = True
            if domain == "media_player" and service == "volume_set" and self.ducking_manager and dev:
                vol_lvl = service_data.get("volume_level")
                if vol_lvl is not None:
                    self.ducking_manager.set_explicit_volume(dev.get("mac", ""), float(vol_lvl))

        if _is_station_own_player and orig_vol_service in ("volume_up", "volume_down", "volume_set"):
            ma_playing = (target_player_state == "playing")
            airplay_playing = bool((station_dev or {}).get("airplay_active", False))
            if ma_playing or airplay_playing or orig_vol_service == "volume_set" or not (dev and dev.get("device_type") == "yandex_station"):
                cmd_payload: Dict[str, Any] = {"type": "set_volume"}
                if orig_vol_service in ("volume_up", "volume_down"):
                    cmd_payload["delta"] = 0.15 if orig_vol_service == "volume_up" else -0.15
                elif service_data.get("volume_level") is not None:
                    cmd_payload["level"] = float(service_data["volume_level"])
                await self.device_manager.send_command(station_dev["mac"], cmd_payload)
                tool_logger.info(f"[STATION-MUSIC-VOL] Routed {orig_vol_service} -> ALSA Music ({cmd_payload}, mac={station_dev['mac']})")
                if on_feedback:
                    await on_feedback("success", False)
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                    turn_state["volume_changed"] = True
                return {"status": "success", "target": "station_music_alsa", "command": cmd_payload}
            else:
                dev_cfg = self.device_manager.get_device_config(station_dev["mac"])
                cur_spk = float(dev_cfg.get("speaker_volume") if dev_cfg.get("speaker_volume") is not None else 0.15)
                step = 0.04 if orig_vol_service == "volume_up" else -0.04
                new_spk = round(max(0.04, min(1.0, cur_spk + step)), 2)
                await self.device_manager.update_device_config(station_dev["mac"], {"speaker_volume": new_spk})
                tool_logger.info(f"[ASSISTANT-VOL] No music playing -> speaker_volume {cur_spk:.2f} -> {new_spk:.2f}")
                if on_feedback:
                    await on_feedback("success", False)
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                    turn_state["volume_changed"] = True
                return {"status": "success", "target": "assistant_voice", "speaker_volume": new_spk}

        if (
            _is_station_own_player
            and service in ("media_pause", "media_stop", "media_play_pause")
            and target_player_state != "playing"
            and self.quasar_manager
        ):
            speaker_ip = get_device_ip(dev)
            if speaker_ip and await self.quasar_manager.stop_station_airplay_if_playing(speaker_ip):
                tool_logger.info(f"[AIRPLAY] Stopped active AirPlay stream on {speaker_ip} via {service}; skipping HA media_player call.")
                if on_feedback:
                    await on_feedback("success", False)
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                    turn_state["simple_smarthome_executed"] = True
                return {"status": "success", "stopped": "airplay"}

        action_res = await self.ha_api.call_ha_action(
            domain=domain,
            service=service,
            service_data=service_data,
        )
        tool_logger.info(f"HA Action Result: {action_res}")

        has_data = bool(action_res.get("has_response_data", False)) if isinstance(action_res, dict) else False
        if isinstance(action_res, dict) and action_res.get("status") == "error":
            if on_feedback:
                await on_feedback("error", has_data)
            return {"status": "error", "error": action_res.get("error", "Unknown error")}

        if on_feedback:
            await on_feedback("success", has_data)

        if turn_state is not None:
            turn_state["tool_executed"] = True
            if domain == "media_player" and service in ("volume_set", "volume_up", "volume_down"):
                turn_state["volume_changed"] = True
            elif not has_data and is_simple_smarthome_action(domain, service):
                turn_state["simple_smarthome_executed"] = True

        safe_result: Dict[str, Any] = {"status": "success"}
        if isinstance(action_res, dict):
            if has_data:
                safe_result["data"] = action_res.get("data")
            elif action_res.get("result"):
                safe_result["data"] = action_res.get("result")
        if _is_camera_ptz:
            safe_result["camera_image_received"] = False
            if _ptz_options:
                safe_result["available_presets"] = _ptz_options
            if _ptz_prev_state is not None:
                safe_result["previous_preset"] = _ptz_prev_state
            if (
                service == "select_option"
                and _ptz_prev_state is not None
                and str(_ptz_prev_state) == str(service_data.get("option") or "")
            ):
                tool_logger.info(
                    f"[CAMERA-PTZ] {_eid_str} was ALREADY on preset '{_ptz_prev_state}' (available={_ptz_options})"
                )
                safe_result["warning"] = (
                    f"Camera was ALREADY at preset '{_ptz_prev_state}', so it may NOT have physically moved! "
                    f"Pick a DIFFERENT preset from available_presets, and remember: moving a camera NEVER shows you an image — "
                    f"you MUST call inspect_camera(entity_id=..., delay_seconds=3, question=...) before stating what is in view."
                )
            else:
                safe_result["warning"] = (
                    "PTZ command sent ONLY — NO image was captured! You are BLIND to the new angle until you call "
                    "inspect_camera(entity_id=..., delay_seconds=3, question=...). NEVER claim what is or isn't in frame without calling inspect_camera first."
                )
        return safe_result

    if name == "set_assistant_audio":
        if not self.device_manager or not dev or not dev.get("mac"):
            return {"status": "error", "error": "Device context unavailable"}
        mac = dev["mac"]
        target = str(args.get("target") or "voice").strip().lower()
        action = str(args.get("action") or "down").strip().lower()
        dev_cfg = self.device_manager.get_device_config(mac)
        if target == "earcons":
            cur = float(dev_cfg.get("earcon_volume_scale") if dev_cfg.get("earcon_volume_scale") is not None else options.get("earcon_volume_scale", 0.70))
            if action == "set" and args.get("level") is not None:
                lv = float(args["level"])
                new_val = round(max(0.0, min(1.5, lv / 100.0 if lv > 1.5 else lv)), 2)
            else:
                new_val = round(max(0.0, min(1.5, cur + (0.20 if action == "up" else -0.20))), 2)
            await self.device_manager.update_device_config(mac, {"earcon_volume_scale": new_val})
        else:
            cur = float(dev_cfg.get("speaker_volume") if dev_cfg.get("speaker_volume") is not None else 0.15)
            if action == "set" and args.get("level") is not None:
                lv = float(args["level"])
                new_val = round(max(0.04, min(1.0, lv / 100.0 if lv > 1.0 else lv)), 2)
            else:
                new_val = round(max(0.04, min(1.0, cur + (0.04 if action == "up" else -0.04))), 2)
            await self.device_manager.update_device_config(mac, {"speaker_volume": new_val})
        if turn_state is not None:
            turn_state["tool_executed"] = True
            turn_state["volume_changed"] = True
        if on_feedback:
            await on_feedback("success", False)
        return {"status": "ok", "target": target, "value": new_val}

    if name == "get_ha_state":
        entity_id = args.get("entity_id")
        tool_logger.info(f"Gemini Calling get_ha_state for entity: {entity_id}")
        state_obj = await self.ha_api.get_entity_state(entity_id)
        if isinstance(state_obj, dict) and "state" in state_obj:
            attrs = state_obj.get("attributes") or {}
            safe_result = {
                "status": "success",
                "entity_id": entity_id,
                "state": state_obj.get("state"),
                "unit": attrs.get("unit_of_measurement"),
                "friendly_name": attrs.get("friendly_name"),
                "attributes": attrs,
            }
        elif isinstance(state_obj, dict):
            safe_result = state_obj
        else:
            safe_result = {"status": "not_found", "entity_id": entity_id}
        tool_logger.info(f"HA get_ha_state result: {safe_result}")
        return safe_result

    if name == "search_music_assistant":
        query = args.get("name") or args.get("query") or ""
        artist = args.get("artist")
        media_type = args.get("media_type")
        tool_logger.info(f"Gemini Calling MA Search: name='{query}', artist='{artist or ''}', media_type={media_type}")
        res = await self.ha_api.search_music_assistant(
            name=query,
            media_type=media_type,
            artist=artist,
        )
        tool_logger.info(f"MA Search Result: {res}")
        return res if isinstance(res, dict) else {"result": res}

    if name in ("play_music_assistant", "play_music"):
        uri_or_query = args.get("uri") or args.get("query") or args.get("name") or ""
        media_type = args.get("media_type")
        radio_mode = bool(args.get("radio_mode", False))
        target_player = args.get("player") or target_default_player

        # Pre-check: verify target_player exists and is not unavailable/unknown
        pre_st = await self.ha_api.get_entity_state(target_player) if target_player else None
        pre_state = pre_st.get("state") if isinstance(pre_st, dict) else None
        if not isinstance(pre_st, dict) or pre_state in (None, "unavailable", "unknown"):
            tool_logger.warning(f"[MA PLAY PRE-CHECK] Player {target_player} unavailable (state={pre_state})")
            if on_feedback:
                await on_feedback("error", False)
            return {
                "status": "error",
                "player": target_player,
                "player_state": pre_state,
                "error": f"Плеер {target_player} недоступен (state={pre_state or 'not_found'}). Проверьте, выбран ли правильный плеер.",
            }

        tool_logger.info(f"Gemini Playing MA URI: {uri_or_query} on {target_player}")
        res = await self.ha_api.play_music_assistant(
            entity_id=target_player,
            uri_or_query=uri_or_query,
            media_type=media_type,
            radio_mode=radio_mode,
        )
        tool_logger.info(f"MA Play Result: {res}")

        is_ma_err = isinstance(res, dict) and res.get("status") == "error"
        if not is_ma_err:
            await asyncio.sleep(1.8)
            post_st = await self.ha_api.get_entity_state(target_player)
            post_state = post_st.get("state") if isinstance(post_st, dict) else None
            if post_state not in ("playing", "buffering"):
                tool_logger.warning(f"[MA PLAY POST-CHECK] Player {target_player} did not start playing (state={post_state})")
                if on_feedback:
                    await on_feedback("error", False)
                return {
                    "status": "error",
                    "player": target_player,
                    "player_state": post_state,
                    "error": f"Команда отправлена на {target_player}, но воспроизведение не началось (состояние плеера: {post_state}).",
                }
            if isinstance(res, dict):
                res["player_state"] = post_state
                attrs = post_st.get("attributes") if isinstance(post_st, dict) else {}
                if isinstance(attrs, dict) and attrs.get("media_title"):
                    res["media_title"] = attrs.get("media_title")

        if turn_state is not None and not is_ma_err:
            turn_state["tool_executed"] = True
            turn_state["playback_changed"] = True

        if on_feedback:
            await on_feedback("error" if is_ma_err else "success", False)
        return res if isinstance(res, dict) else {"result": res}

