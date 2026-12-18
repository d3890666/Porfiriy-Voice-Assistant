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


def _format_fact_html(topic: str, answer: str, items: List[Dict[str, str]]) -> str:
    """Форматирует результат обычного веб-поиска в безопасный Telegram HTML со ссылками."""
    parts = [f"🔍 <b>{_html.escape(topic)}</b>", "", _html.escape(answer)]
    links: List[str] = []
    for item in (items or [])[:3]:
        link = str(item.get("link") or "").strip()
        title = str(item.get("title") or link).strip()
        if link.startswith("http://") or link.startswith("https://"):
            links.append(f"• <a href=\"{_html.escape(link, quote=True)}\">{_html.escape(title[:90])}</a>")
    if links:
        parts.append("")
        parts.append("🔗 <b>Источники:</b>")
        parts.extend(links)
    return "\n".join(parts).strip()


def _build_schedule_trigger_and_action(
    args: Dict[str, Any],
    *,
    dev: Optional[Dict[str, Any]] = None,
    base_trigger: Optional[Dict[str, Any]] = None,
    base_action: Optional[Dict[str, Any]] = None,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Собирает trigger и action как из плоских аргументов Gemini Live, так и из вложенных словарей."""
    raw_trig = args.get("trigger")
    if isinstance(raw_trig, str) and raw_trig.strip().startswith("{"):
        try:
            raw_trig = json.loads(raw_trig)
        except Exception:
            raw_trig = None
    trig: Dict[str, Any] = dict(raw_trig) if isinstance(raw_trig, dict) and raw_trig else dict(base_trigger or {})

    if args.get("trigger_type"):
        trig["type"] = str(args["trigger_type"]).strip().lower()
    if args.get("delay_seconds") is not None:
        trig["delay_seconds"] = args["delay_seconds"]
    if args.get("run_at"):
        trig["run_at"] = str(args["run_at"]).strip()
    if args.get("every_minutes") is not None:
        trig["every_minutes"] = args["every_minutes"]
    if args.get("jitter_minutes") is not None:
        trig["jitter_minutes"] = args["jitter_minutes"]
    if args.get("cron_expr"):
        trig["expr"] = str(args["cron_expr"]).strip()
    if args.get("entity_id"):
        trig["entity_id"] = str(args["entity_id"]).strip()
    if args.get("to_state"):
        trig["to_state"] = str(args["to_state"]).strip()
    if args.get("above") is not None:
        trig["above"] = float(args["above"])
    if args.get("below") is not None:
        trig["below"] = float(args["below"])
    if args.get("attribute"):
        trig["attribute"] = str(args["attribute"]).strip()
    if args.get("for_seconds") is not None:
        trig["for_seconds"] = args["for_seconds"]
    if args.get("conditions_json"):
        raw_conds = args["conditions_json"]
        if isinstance(raw_conds, str) and raw_conds.strip().startswith("["):
            try:
                parsed_conds = json.loads(raw_conds)
                if isinstance(parsed_conds, list):
                    trig["conditions"] = parsed_conds
            except Exception:
                pass
    elif isinstance(args.get("conditions"), list):
        trig["conditions"] = args["conditions"]

    raw_act = args.get("action")
    if isinstance(raw_act, str) and raw_act.strip().startswith("{"):
        try:
            raw_act = json.loads(raw_act)
        except Exception:
            raw_act = None
    act: Dict[str, Any] = dict(raw_act) if isinstance(raw_act, dict) and raw_act else dict(base_action or {})

    if args.get("action_type"):
        act["type"] = str(args["action_type"]).strip().lower()
    elif not act.get("type"):
        if args.get("tool_name") or args.get("telegram_text") or (args.get("ha_domain") and args.get("ha_service")):
            act["type"] = "direct_tool"
        elif args.get("prompt"):
            act["type"] = "ai_prompt"

    if act.get("type") == "direct_tool":
        t_name = str(args.get("tool_name") or act.get("tool") or "").strip()
        if not t_name:
            if args.get("telegram_text"):
                t_name = "send_to_telegram"
            elif args.get("ha_domain") and args.get("ha_service"):
                t_name = "call_ha_service"
        if t_name:
            act["tool"] = t_name
        tool_args: Dict[str, Any] = dict(act.get("args") or {})
        raw_extra = args.get("tool_args_json")
        if isinstance(raw_extra, str) and raw_extra.strip().startswith("{"):
            try:
                parsed_extra = json.loads(raw_extra)
                if isinstance(parsed_extra, dict):
                    tool_args.update(parsed_extra)
            except Exception:
                pass
        if t_name == "send_to_telegram":
            if args.get("telegram_target"):
                tool_args["target"] = str(args["telegram_target"]).strip()
            elif not tool_args.get("target"):
                mac = (dev or {}).get("mac", "")
                if mac.startswith("tg_") and len(mac) > 3:
                    tool_args["target"] = mac[3:]
            if args.get("telegram_text"):
                tool_args["text"] = str(args["telegram_text"]).strip()
        elif t_name == "call_ha_service":
            if args.get("ha_domain"):
                tool_args["domain"] = str(args["ha_domain"]).strip()
            if args.get("ha_service"):
                tool_args["service"] = str(args["ha_service"]).strip()
            if args.get("ha_entity_id"):
                tool_args["entity_id"] = str(args["ha_entity_id"]).strip()
        elif t_name == "alarm_chime":
            if dev and dev.get("mac") and not tool_args.get("mac"):
                tool_args["mac"] = dev["mac"]
            if args.get("title") and not tool_args.get("label"):
                tool_args["label"] = str(args["title"]).strip()
        elif t_name == "voice_announce":
            v_txt = str(args.get("voice_text") or args.get("telegram_text") or tool_args.get("text") or args.get("title") or "").strip()
            if v_txt:
                tool_args["text"] = v_txt
        act["args"] = tool_args
    elif act.get("type") == "ai_prompt":
        if args.get("prompt"):
            act["prompt"] = str(args["prompt"]).strip()
        if args.get("allowed_tools") is not None:
            act["allowed_tools"] = args["allowed_tools"]

    return trig, act


class ToolExecutor:
    """Единый исполнитель инструментов Gemini Live (Home Assistant, Music Assistant, планировщик)."""

    def __init__(self, ha_api: Any, quasar_manager: Any = None, ducking_manager: Any = None, device_manager: Any = None):
        self.ha_api = ha_api
        self.quasar_manager = quasar_manager
        self.ducking_manager = ducking_manager
        self.device_manager = device_manager

    async def execute(
        self,
        name: str,
        raw_args: Optional[Dict[str, Any]],
        options: Dict[str, Any],
        *,
        dev: Optional[Dict[str, Any]] = None,
        turn_state: Optional[Dict[str, Any]] = None,
        on_feedback: Optional[Callable[[str, bool], Awaitable[None]]] = None,
        default_player_fallback: str = "media_player.living_room",
        user_query: str = "",
        on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
        on_media: Optional[Callable[[List[bytes], List[Tuple[str, bytes]]], Awaitable[bool]]] = None,
    ) -> Dict[str, Any]:
        """
        Выполняет инструмент и возвращает словарь ответа для Gemini FunctionResponse.
        on_feedback(kind, has_data): опциональный коллбэк для звуковых уведомлений (ESP32 earcons),
        где kind in ("success", "error").
        """
        args = dict(raw_args) if raw_args else {}
        skip_vp_guard = bool(args.pop("_vp_approved", False))
        target_default_player = resolve_target_player(dev, options) or default_player_fallback

        def _is_sensitive_tool(t_name: str, t_args: Dict[str, Any]) -> bool:
            if t_name.startswith(("keenetic_", "mail_", "tg_userbot_")):
                return True
            if t_name == "schedule_manage" and str(t_args.get("operation") or "").lower() == "delete":
                return True
            if t_name == "call_ha_service" and str(t_args.get("domain") or "").lower() in ("lock", "alarm_control_panel"):
                return True
            return False

        dev_type = (dev or {}).get("device_type", "")
        dev_mac = (dev or {}).get("mac", "")
        is_shared_voice = (dev_type in ("yandex_station", "esp32", "pc_streamer")) and not dev_mac.startswith("tg_")
        if not skip_vp_guard and is_shared_voice and _is_sensitive_tool(name, args):
            try:
                from voiceprint import voiceprint_singleton
                if voiceprint_singleton.has_enrolled_users() and voiceprint_singleton.is_model_ready():
                    spk = (turn_state or {}).get("speaker") or {}
                    if not spk.get("confident"):
                        from tg_approvals import approval_manager

                        approved_args = dict(args)
                        approved_args["_vp_approved"] = True

                        async def _run_approved() -> str:
                            r = await self.execute(
                                name,
                                approved_args,
                                options,
                                dev=dev,
                                turn_state=None,
                                default_player_fallback=default_player_fallback,
                                user_query=user_query,
                            )
                            return json.dumps(r, ensure_ascii=False)[:600]

                        appr_res = await approval_manager.request_approval(
                            title="🔐 Запрос с колонки (голос не подтверждён)",
                            details_text=f"Инструмент: {name}\nПараметры: {json.dumps(args, ensure_ascii=False)[:400]}",
                            on_approve=_run_approved,
                        )
                        tool_logger.warning(f"[VOICEPRINT] Blocked sensitive tool '{name}' for unrecognized speaker -> TG approval: {appr_res}")
                        return {
                            "status": "approval_required",
                            "message": "Голос говорящего не подтверждён. Запрос на подтверждение отправлен владельцу в Telegram.",
                        }
            except Exception as e_vp_g:
                tool_logger.debug(f"[VOICEPRINT] Guard check note: {e_vp_g}")

        try:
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

            if name == "bus_watch":
                try:
                    from scheduler import scheduler_singleton
                except ImportError:
                    from .scheduler import scheduler_singleton
                spk = (turn_state or {}).get("speaker") or {}
                caller_mac = (dev or {}).get("mac", "")
                owner = (
                    spk.get("user_id")
                    or (caller_mac[3:] if caller_mac.startswith("tg_") and len(caller_mac) > 3 else None)
                    or None
                )
                return await scheduler_singleton.manage_bus_watch(
                    action=str(args.get("action") or "status"),
                    stop=str(args.get("stop") or ""),
                    route=str(args.get("route") or ""),
                    lead_minutes=int(args.get("lead_minutes") or 4),
                    duration_minutes=int(args.get("duration_minutes") or 30),
                    allow_in_quiet=bool(args.get("allow_in_quiet", True)),
                    owner_user_id=owner,
                )

            if name == "schedule_create":
                try:
                    from scheduler import scheduler_singleton, format_iso_local
                except ImportError:
                    from .scheduler import scheduler_singleton, format_iso_local
                trig, act = _build_schedule_trigger_and_action(args, dev=dev)
                title = str(args.get("title") or "").strip()
                caller_mac = (dev or {}).get("mac", "")
                default_owner = caller_mac[3:] if caller_mac.startswith("tg_") and len(caller_mac) > 3 else "family"
                owner = str(args.get("owner_user_id") or default_owner).strip() or "family"
                notify_ch = str(args.get("notify_channel") or "").strip()
                if not notify_ch and act.get("type") == "direct_tool" and act.get("tool") == "voice_announce":
                    notify_ch = "voice"
                quiet_h = str(args.get("quiet_hours") or "").strip()
                one_shot = args.get("one_shot")
                if one_shot is not None:
                    one_shot = bool(one_shot)
                tool_logger.info(f"[SCHEDULER TOOL] schedule_create args={json.dumps(args, ensure_ascii=False)[:400]}")
                job = await scheduler_singleton.create_job(
                    title=title,
                    trigger=trig,
                    action=act,
                    owner_user_id=owner,
                    notify_channel=notify_ch,
                    quiet_hours=quiet_h,
                    one_shot=one_shot,
                )
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                job_out = dict(job) if isinstance(job, dict) else job
                if isinstance(job_out, dict):
                    if job_out.get("next_run_at"):
                        job_out["next_run_at"] = format_iso_local(job_out["next_run_at"])
                    cr = str(job_out.get("cron_or_run_at") or "")
                    if len(cr) >= 16 and cr[4:5] == "-" and "T" in cr:
                        job_out["cron_or_run_at"] = format_iso_local(cr)
                return {"status": "scheduled", "job": job_out}

            if name == "schedule_list":
                try:
                    from scheduler import scheduler_singleton, format_iso_local
                except ImportError:
                    from .scheduler import scheduler_singleton, format_iso_local
                status_filter = str(args.get("status") or "").strip() or None
                jobs = scheduler_singleton.db.list_scheduled_jobs(status=status_filter)
                compact = []
                for j in jobs:
                    cr = str(j["cron_or_run_at"] or "")
                    if len(cr) >= 16 and cr[4:5] == "-" and "T" in cr:
                        cr = format_iso_local(cr) or cr
                    compact.append(
                        {
                            "id": j["id"],
                            "title": j["title"],
                            "job_type": j["job_type"],
                            "cron_or_run_at": cr,
                            "enabled": j["enabled"],
                            "status": j["status"],
                            "next_run_at": format_iso_local(j["next_run_at"]),
                            "last_status": j["last_status"],
                            "last_error": j["last_error"],
                        }
                    )
                return {"status": "ok", "count": len(compact), "jobs": compact}

            if name == "schedule_manage":
                try:
                    from scheduler import scheduler_singleton
                except ImportError:
                    from .scheduler import scheduler_singleton
                op = str(args.get("operation") or "").strip().lower()
                query = str(args.get("job_id") or args.get("query") or "").strip()
                matches = scheduler_singleton.find_jobs_by_query(query) if query else []
                if not matches:
                    return {"status": "not_found", "error": f"Задача '{query}' не найдена"}
                target_job = matches[0]
                jid = target_job["id"]

                if op == "delete":
                    ok = scheduler_singleton.db.delete_scheduled_job(jid)
                    return {"status": "ok" if ok else "not_found", "deleted_id": jid, "title": target_job["title"]}
                if op in ("pause", "resume"):
                    en = (op == "resume")
                    nxt = target_job.get("next_run_at")
                    if en and not nxt and (target_job.get("trigger") or {}).get("type") in ("interval", "cron"):
                        nxt = scheduler_singleton._compute_following_run(target_job["trigger"])
                    upd = scheduler_singleton.db.upsert_scheduled_job(
                        job_id=jid,
                        job_type=target_job["job_type"],
                        title=target_job["title"],
                        owner_user_id=target_job["owner_user_id"],
                        cron_or_run_at=target_job["cron_or_run_at"],
                        trigger=target_job["trigger"],
                        action=target_job["action"],
                        notify_channel=target_job["notify_channel"],
                        quiet_hours=target_job["quiet_hours"],
                        one_shot=target_job["one_shot"],
                        enabled=en,
                        status="active" if en else "paused",
                        next_run_at=nxt,
                    )
                    return {"status": "ok", "job": upd}
                if op == "run_now":
                    res = await scheduler_singleton.run_job_now(jid)
                    return {"status": "ok", "job_id": jid, "run_result": res}
                if op == "update":
                    new_title = str(args.get("title") or target_job["title"]).strip()
                    new_trig, new_act = _build_schedule_trigger_and_action(
                        args,
                        dev=dev,
                        base_trigger=target_job["trigger"],
                        base_action=target_job["action"],
                    )
                    new_ch = str(args.get("notify_channel") if args.get("notify_channel") is not None else target_job["notify_channel"])
                    new_qh = str(args.get("quiet_hours") if args.get("quiet_hours") is not None else target_job["quiet_hours"])
                    upd = await scheduler_singleton.create_job(
                        job_id=jid,
                        title=new_title,
                        trigger=new_trig,
                        action=new_act,
                        owner_user_id=str(args.get("owner_user_id") or target_job["owner_user_id"]),
                        notify_channel=new_ch,
                        quiet_hours=new_qh,
                        one_shot=target_job["one_shot"],
                        enabled=target_job["enabled"],
                    )
                    return {"status": "ok", "job": upd}
                return {"status": "error", "error": f"Unknown schedule_manage operation: {op}"}

            if name == "web_search":
                try:
                    from big_models import big_model_pool_singleton
                    from db import db_singleton
                    from serper_search import serper_search_singleton
                except ImportError:
                    from .big_models import big_model_pool_singleton
                    from .db import db_singleton
                    from .serper_search import serper_search_singleton

                q_txt = str(args.get("query") or "").strip()
                if not q_txt:
                    return {"status": "error", "error": "Укажите поисковый запрос query"}

                mode = str(args.get("mode") or "fact").strip().lower()
                if mode not in ("fact", "recipe", "cocktail"):
                    mode = "fact"
                if mode == "recipe" and "коктейл" in q_txt.lower():
                    mode = "cocktail"

                mac = (dev or {}).get("mac", "")
                serper_key = str(options.get("serper_api_key") or "").strip()
                pref_model = str(options.get("web_search_model") or "").strip()

                if mode in ("recipe", "cocktail"):
                    if on_progress:
                        try:
                            msg = "🍸 Ищу рецепт коктейля..." if mode == "cocktail" else "🍽️ Ищу точный рецепт..."
                            await on_progress(msg)
                        except Exception:
                            pass

                    serper_res: Dict[str, Any] = {}
                    items: List[Dict[str, str]] = []
                    if serper_key:
                        if mode == "cocktail":
                            serper_res = await serper_search_singleton.search(f"site:edim.tv {q_txt}", serper_key, num=5)
                            if not (serper_res.get("success") and serper_res.get("items")):
                                serper_res = await serper_search_singleton.search(q_txt, serper_key, num=5)
                        else:
                            serper_res = await serper_search_singleton.search(q_txt, serper_key, num=5)
                        if serper_res.get("success"):
                            items = serper_res.get("items") or []

                    page_text = ""
                    source_url = ""
                    source_title = ""
                    for it in items[:2]:
                        link = str(it.get("link") or "").strip()
                        if not link:
                            continue
                        fetched = await serper_search_singleton.fetch_page_text(link, max_chars=8000, timeout_s=6.0)
                        if len(fetched) >= 400:
                            page_text = fetched
                            source_url = link
                            source_title = str(it.get("title") or "").strip()
                            break
                    if not source_url and items:
                        source_url = str(items[0].get("link") or "").strip()
                        source_title = str(items[0].get("title") or "").strip()

                    icon = "🍸" if mode == "cocktail" else "🍽️"
                    src_line = f'\nИсточник (уже найденный URL): {source_url} ({source_title})' if source_url else ""
                    snippets_txt = serper_res.get("answer") or ""
                    has_serper_data = bool(page_text or snippets_txt)

                    card_prompt = (
                        f"Запрос пользователя: {q_txt}\n"
                        f"Собери и оформи точный рецепт строго в формате **Telegram HTML**.\n"
                        f"ПРАВИЛА:\n"
                        f"1. Разрешены ТОЛЬКО теги Telegram HTML: <b>, <i>, <a href=\"URL\">, <code>. "
                        f"НЕ используй Markdown (**, ##, []()), списки <ul>/<li> и <br>. Символ & экранируй как &amp;.\n"
                        f"2. Заголовок: {icon} <b>Рецепт: ...</b>\n"
                        f"3. Обязательно укажи точные ингредиенты с цифрами и единицами измерения (50 мл, 200 г, 1 ч.л., температура, время) — НЕ сокращай граммовки!\n"
                        f"4. Шаги приготовления пронумеруй (1., 2., 3. ...).\n"
                        f"5. При желании в конце добавь короткий совет по подаче/украшению.\n"
                        f"6. Если есть URL источника, добавь внизу строку: 🔗 <a href=\"{source_url or 'URL'}\">Источник</a>.{src_line}\n\n"
                        + (f"СНИППЕТЫ ПОИСКА:\n{snippets_txt}\n\n" if snippets_txt else "")
                        + (f"ТЕКСТ СТРАНИЦЫ:\n{page_text}" if page_text else "Найди точный рецепт через Google Поиск (для коктейлей приоритетно ориентируйся на edim.tv).")
                    )
                    big_res = await big_model_pool_singleton.run_text_task(
                        card_prompt,
                        options,
                        enable_google_search=not has_serper_data,
                        preferred_model=pref_model,
                    )
                    if not big_res.get("success") or not (big_res.get("text") or "").strip():
                        return {"status": "error", "error": big_res.get("error") or "Не удалось получить рецепт"}

                    card_html = big_res["text"].strip()
                    if card_html.startswith("```"):
                        card_html = card_html.split("\n", 1)[-1]
                        if card_html.endswith("```"):
                            card_html = card_html[:-3].strip()

                    plain_summary = _re.sub(r"<[^>]+>", "", card_html)
                    try:
                        db_singleton.save_rich_result(
                            kind="recipe",
                            topic=q_txt,
                            query=q_txt,
                            html_text=card_html,
                            plain_text=plain_summary,
                            device_mac=mac,
                        )
                    except Exception as cache_ex:
                        tool_logger.warning(f"Failed to cache recipe rich result: {cache_ex}")

                    tg_target = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else "family"
                    tg_dest_label = "этот Telegram-чат" if mac.startswith("tg_") else "общий семейный Telegram-чат"
                    tg_sent = False
                    try:
                        try:
                            from plugins.telegram_bot import TelegramBotPlugin
                        except ImportError:
                            from .plugins.telegram_bot import TelegramBotPlugin
                        tg_prov = db_singleton.get_provider("builtin.telegram_bot", mask_secrets=False)
                        if tg_prov and tg_prov.get("enabled"):
                            tg_res = await TelegramBotPlugin.send_message(
                                db=db_singleton,
                                provider=tg_prov,
                                ha_api=self.ha_api,
                                target=tg_target,
                                text=card_html,
                                parse_mode="HTML",
                                disable_web_page_preview=True,
                            )
                            tg_sent = tg_res.get("status") == "ok"
                            if not tg_sent:
                                tool_logger.warning(f"Recipe Telegram send failed ({tg_target}): {tg_res.get('error')}")
                    except Exception as tg_ex:
                        tool_logger.warning(f"Recipe Telegram send exception: {tg_ex}")

                    if turn_state is not None:
                        turn_state["tool_executed"] = True
                    return {
                        "status": "ok",
                        "mode": mode,
                        "source_url": source_url,
                        "sent_to_telegram": tg_sent,
                        "card_sent_in_same_chat": bool(tg_sent and mac.startswith("tg_")),
                        "telegram_target": tg_dest_label,
                        "instruction": (
                            f"Полный оформленный рецепт со всеми точными граммовками и шагами УЖЕ отправлен в {tg_dest_label}. "
                            "НЕ зачитывай всю простыню целиком и НЕ читай ссылки. Кратко (2–3 предложения) назови ключевые ингредиенты/пропорции "
                            f"и главную суть приготовления, и сообщи, что подробный рецепт с граммовками отправлен в {tg_dest_label}."
                            if tg_sent
                            else "Озвучь рецепт с точными ингредиентами, граммовками и шагами из summary."
                        ),
                        "summary": plain_summary[:2500],
                    }

                # Обычный веб-поиск фактов, новостей, погоды (в ТГ автоматически НЕ отправляем, но кэшируем на 3 дня)
                if on_progress:
                    try:
                        await on_progress("🔍 Ищу актуальную информацию в интернете...")
                    except Exception:
                        pass

                if serper_key:
                    serper_res = await serper_search_singleton.search(q_txt, serper_key, num=8)
                    if serper_res.get("success") and serper_res.get("answer"):
                        tool_logger.info(
                            f"Web search via serper.dev completed in {serper_res.get('latency_ms')} ms "
                            f"({serper_res.get('results_count', 0)} results, answer_box={serper_res.get('has_answer_box')})"
                        )
                        items = serper_res.get("items") or []
                        raw_snippets = serper_res["answer"]
                        today_str = datetime.datetime.now().strftime("%Y-%m-%d (%d.%m.%Y)")
                        answer_txt = f"[Актуальная дата: {today_str}]\n{raw_snippets}"
                        verified_by = ""

                        # Умный слой фактчекинга: для нетривиальных запросов (без быстрого answerBox)
                        # прогоняем 8 сниппетов через пул текстовых моделей для сверки дат, статусов и противоречий
                        if not serper_res.get("has_answer_box") and options.get("big_models_enabled"):
                            verify_prompt = (
                                f"Текущая дата: {today_str}.\n"
                                f"Запрос пользователя: {q_txt}\n\n"
                                f"Ниже 8 результатов поиска Google с датами и доменами.\n"
                                f"Задача (строгий фактчек и синтез):\n"
                                f"1. Сопоставь ВСЕ источники относительно текущей даты ({today_str}).\n"
                                f"2. Актуальность — ключевое свойство факта: если старый источник пишет одно (например, ранний срок или закрытие), "
                                f"а более свежий или официальный — продление, перенос, обновление или иной статус, приоритет у актуального; "
                                f"если есть реальное противоречие — явно отметь его.\n"
                                f"3. Дай сжатую, точную, проверенную выжимку на русском языке: ключевые факты, точные даты, цифры, адреса, цены, режим работы и актуальный статус.\n"
                                f"4. Без воды, без приветствий и без выдумок — опирайся строго на факты из выдачи.\n"
                                f"5. Если в выдаче нет релевантной информации о запрошенном имени/бренде и запрос похож на ослышку/искажённое иностранное имя, кратко укажи вероятное правильное написание (в т.ч. на латинице), чтобы ассистент мог повторить поиск.\n\n"
                                f"РЕЗУЛЬТАТЫ ПОИСКА:\n{raw_snippets[:12000]}"
                            )
                            try:
                                v_res = await asyncio.wait_for(
                                    big_model_pool_singleton.run_text_task(
                                        verify_prompt,
                                        options,
                                        enable_google_search=False,
                                        preferred_model=pref_model,
                                        timeout_s=6.0,
                                    ),
                                    timeout=8.0,
                                )
                                if v_res.get("success") and (v_res.get("text") or "").strip():
                                    answer_txt = v_res["text"].strip()
                                    verified_by = str(v_res.get("model") or "big_model_pool")
                                    tool_logger.info(
                                        f"Web search fact-checked via {verified_by} ({len(answer_txt)} chars)"
                                    )
                            except Exception as v_ex:
                                tool_logger.warning(f"Web search fact-check skipped (using raw Serper): {v_ex}")

                        try:
                            db_singleton.save_rich_result(
                                kind="web_search",
                                topic=q_txt,
                                query=q_txt,
                                html_text=_format_fact_html(q_txt, answer_txt, items),
                                plain_text=answer_txt,
                                device_mac=mac,
                            )
                        except Exception as cache_ex:
                            tool_logger.warning(f"Failed to cache serper rich result: {cache_ex}")
                        if turn_state is not None:
                            turn_state["tool_executed"] = True
                        out_payload: Dict[str, Any] = {
                            "status": "ok",
                            "provider": "serper.dev",
                            "latency_ms": serper_res.get("latency_ms"),
                            "today": today_str,
                            "answer": answer_txt,
                        }
                        if verified_by:
                            out_payload["verified_by"] = verified_by
                        return out_payload
                    tool_logger.warning(
                        f"Serper.dev failed ({serper_res.get('error')}), falling back to web_search_model / BigModelPool"
                    )

                search_prompt = (
                    f"Найди актуальную информацию в интернете и дай точный, краткий ответ на русском языке "
                    f"(с датами, цифрами и фактами без воды):\n{q_txt}"
                )
                big_res = await big_model_pool_singleton.run_text_task(
                    search_prompt,
                    options,
                    enable_google_search=True,
                    preferred_model=pref_model,
                )
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                if big_res.get("success"):
                    answer_txt = big_res["text"]
                    try:
                        db_singleton.save_rich_result(
                            kind="web_search",
                            topic=q_txt,
                            query=q_txt,
                            html_text=_format_fact_html(q_txt, answer_txt, []),
                            plain_text=answer_txt,
                            device_mac=mac,
                        )
                    except Exception as cache_ex:
                        tool_logger.warning(f"Failed to cache fallback web_search rich result: {cache_ex}")
                    return {"status": "ok", "model": big_res["model"], "answer": answer_txt}
                return {"status": "error", "error": big_res.get("error") or "Web search failed"}

            if name == "ask_big_model":
                try:
                    from big_models import big_model_pool_singleton
                except ImportError:
                    from .big_models import big_model_pool_singleton
                if on_progress:
                    try:
                        await on_progress("🔍 Передаю сложную задачу большой модели, скоро вернусь...")
                    except Exception:
                        pass
                task_txt = str(args.get("task") or "").strip()
                ctx_txt = str(args.get("context") or "").strip()
                full_prompt = f"{task_txt}\n\nКонтекст:\n{ctx_txt}" if ctx_txt else task_txt
                big_res = await big_model_pool_singleton.run_text_task(full_prompt, options)
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                if big_res.get("success"):
                    return {"status": "ok", "model": big_res["model"], "answer": big_res["text"]}
                return {"status": "error", "error": big_res.get("error") or "Big model pool failed"}

            if name == "inspect_camera":
                from media_utils import load_all_user_reference_photos, resize_image_jpeg
                from db import db_singleton
                from plugins.telegram_bot import TelegramBotPlugin

                entity_id = str(args.get("entity_id") or "").strip()
                question = str(args.get("question") or "").strip()
                frames_n = min(5, max(1, int(args.get("frames") or 1)))
                try:
                    delay_s = max(0.0, min(10.0, float(args.get("delay_seconds") or 0)))
                except (TypeError, ValueError):
                    delay_s = 0.0
                send_to_tg = bool(args.get("send_to_tg", False))
                tg_target = str(args.get("tg_target") or "").strip()
                caption = str(args.get("caption") or "").strip()
                identify_people = bool(args.get("identify_people", True))

                if not entity_id:
                    return {"status": "error", "error": "Не указан entity_id камеры"}

                tool_logger.info(
                    f"[CAMERA] inspect_camera entity={entity_id} frames={frames_n} delay={delay_s}s "
                    f"send_to_tg={send_to_tg} q='{question[:80]}'"
                )
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
                raw_frames = await self.ha_api.get_camera_frames(entity_id, count=frames_n, interval_s=1.0)
                if not raw_frames:
                    tool_logger.warning(f"[CAMERA] get_camera_frames returned 0 frames for {entity_id}")
                    return {"status": "error", "error": f"Не удалось получить кадр с камеры {entity_id}"}

                live_frames: List[bytes] = []
                for rf in raw_frames:
                    live_frames.append(await resize_image_jpeg(rf, max_dim=768, quality=4))
                _raw_kb = sum(len(b) for b in raw_frames) / 1024.0
                _live_kb = sum(len(b) for b in live_frames) / 1024.0
                tool_logger.info(
                    f"[CAMERA] Captured {len(live_frames)} frame(s) from {entity_id} "
                    f"(raw={_raw_kb:.1f} KB -> resized={_live_kb:.1f} KB)"
                )

                ref_photos: List[Tuple[str, bytes]] = []
                ref_names: List[str] = []
                if identify_people and not (send_to_tg and not question):
                    for uname, _uid, rbytes in load_all_user_reference_photos(db_singleton, max_per_user=1):
                        ref_photos.append((f"Reference photo of resident {uname}", rbytes))
                        if uname not in ref_names:
                            ref_names.append(uname)

                tg_sent = False
                tg_info: Dict[str, Any] = {}
                if send_to_tg:
                    mac = (dev or {}).get("mac", "")
                    target = tg_target or (mac[3:] if mac.startswith("tg_") and len(mac) > 3 else "")
                    if not target and dev:
                        target = str((dev.get("config") or {}).get("user_id") or "").strip()
                    target = target or "family"
                    prov = db_singleton.get_provider("builtin.telegram_bot", mask_secrets=False)
                    tg_info = await TelegramBotPlugin.send_photo(
                        db=db_singleton,
                        provider=prov,
                        ha_api=self.ha_api,
                        target=target,
                        photo_bytes=live_frames[-1],
                        caption=caption or f"📷 {entity_id}",
                        filename=f"{entity_id.replace('.', '_')}.jpg",
                    )
                    tg_sent = (tg_info.get("status") == "ok")
                    if not tg_sent:
                        tool_logger.warning(f"[CAMERA] send_photo failed for {entity_id} (target={target}): {tg_info}")

                if not question and send_to_tg:
                    if turn_state is not None:
                        turn_state["tool_executed"] = True
                    if on_feedback:
                        await on_feedback("success" if tg_sent else "error", False)
                    return {
                        "status": "success" if tg_sent else "error",
                        "entity_id": entity_id,
                        "tg_sent": tg_sent,
                        "tg_result": tg_info,
                    }

                streamed = False
                if on_media is not None:
                    try:
                        streamed = await on_media(live_frames, ref_photos)
                    except Exception as e_om:
                        tool_logger.warning(f"[CAMERA] on_media live stream failed, falling back to BigModelPool: {e_om}")
                        streamed = False

                if streamed:
                    tool_logger.info(
                        f"[CAMERA] Delivered {len(live_frames)} frame(s) + {len(ref_photos)} ref(s) "
                        f"({ref_names}) from {entity_id} directly to Gemini Live"
                    )
                    if turn_state is not None:
                        turn_state["tool_executed"] = True
                    if on_feedback:
                        await on_feedback("success", True)
                    return {
                        "status": "success",
                        "entity_id": entity_id,
                        "frames_streamed_to_live": len(live_frames),
                        "reference_people": ref_names,
                        "tg_sent": tg_sent,
                        "note": (
                            "Camera frame(s) (and resident reference photos if any) have been streamed directly "
                            "into your live visual input. Describe what you see and answer the user's question concisely in Russian."
                        ),
                    }

                # Fallback на BigModelPool vision
                try:
                    from .big_models import big_model_pool_singleton
                except ImportError:
                    from big_models import big_model_pool_singleton

                labeled_imgs: List[Tuple[str, bytes]] = list(ref_photos)
                for i, lf in enumerate(live_frames):
                    labeled_imgs.append((f"Camera {entity_id} frame {i + 1}/{len(live_frames)}", lf))

                vision_prompt = (
                    (question or "Опиши кратко, что происходит в кадре камеры.")
                    + ("\nЕсли на камере человек, сравни с приложенными Reference photo и назови имя, если уверен." if ref_photos else "")
                )
                vres = await big_model_pool_singleton.run_vision_task(vision_prompt, labeled_imgs, options)
                if vres.get("success"):
                    if turn_state is not None:
                        turn_state["tool_executed"] = True
                    if on_feedback:
                        await on_feedback("success", True)
                    return {
                        "status": "success",
                        "entity_id": entity_id,
                        "analysis": vres["text"],
                        "vision_model": vres["model"],
                        "tg_sent": tg_sent,
                    }
                if on_feedback:
                    await on_feedback("error", False)
                return {
                    "status": "error",
                    "error": vres.get("error") or "Не удалось проанализировать кадр с камеры",
                    "tg_sent": tg_sent,
                }

            if name == "set_dialogue_mode":
                mode_val = str(args.get("mode") or "").strip().lower()
                if mode_val not in ("conversation", "clarify_once", "end"):
                    return {"status": "error", "error": "Invalid dialogue mode"}
                if turn_state is not None:
                    turn_state["dialogue_mode_cmd"] = mode_val
                return {"status": "ok", "dialogue_mode": mode_val}

            if name == "intercom_watch":
                try:
                    from .intercom_watcher import intercom_watcher_singleton
                except ImportError:
                    from intercom_watcher import intercom_watcher_singleton

                act = str(args.get("action") or "status").strip().lower()
                if act == "start":
                    dur = float(args.get("duration_minutes") or 15.0)
                    dly = float(args.get("delay_seconds") or 0.0)
                    tp = str(args.get("target_person") or "").strip()
                    dry = args.get("dry_run")
                    if dry is not None:
                        dry = bool(dry)
                    mac = (dev or {}).get("mac", "")
                    nt = mac[3:] if mac.startswith("tg_") and len(mac) > 3 else ""
                    if not nt and dev:
                        nt = str((dev.get("config") or {}).get("user_id") or "").strip()
                    st = await intercom_watcher_singleton.start(
                        self.ha_api,
                        options,
                        duration_minutes=dur,
                        delay_seconds=dly,
                        target_person=tp,
                        dry_run=dry,
                        notify_target=nt or "denis",
                    )
                    if turn_state is not None:
                        turn_state["tool_executed"] = True
                    return {"status": "success", "intercom_watch": st}
                if act == "stop":
                    st = await intercom_watcher_singleton.stop("user_requested")
                    if turn_state is not None:
                        turn_state["tool_executed"] = True
                    return {"status": "success", "intercom_watch": st}
                return {"status": "success", "intercom_watch": intercom_watcher_singleton.get_status(options)}

            if plugin_registry_singleton and plugin_registry_singleton.handles_tool(name):
                tool_logger.info(
                    f"[PLUGIN-TOOL] Calling {name} args={json.dumps(args, ensure_ascii=False)[:300]}"
                )
                res = await plugin_registry_singleton.execute_tool(
                    name,
                    args,
                    {
                        "options": options,
                        "dev": dev,
                        "ha_api": self.ha_api,
                        "turn_state": turn_state,
                        "device_manager": self.device_manager,
                        "user_query": user_query,
                        "on_progress": on_progress,
                        "on_media": on_media,
                    },
                )
                _p_status = res.get("status") if isinstance(res, dict) else type(res).__name__
                tool_logger.info(
                    f"[PLUGIN-TOOL] {name} done: status={_p_status} preview={str(res)[:200]}"
                )
                if turn_state is not None:
                    turn_state["tool_executed"] = True
                return res

            tool_logger.warning(f"Unknown tool called: {name}")
            return {"status": "unknown_tool", "error": f"Unknown tool: {name}"}

        except Exception as e:
            tool_logger.error(f"Error executing tool {name}: {e}")
            if on_feedback:
                try:
                    await on_feedback("error", False)
                except Exception:
                    pass
            return {"status": "error", "error": str(e)}
