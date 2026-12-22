"""Unified CapabilityRegistry — single source of truth for all Native, Plugin, and MCP capabilities."""
from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from google.genai import types

from prompt_builder import resolve_target_player
from .context import ToolExecutionCall
from .declarations import build_all_tool_declarations
from .ha_music_handlers import handle_ha_audio_music
from .scheduler_handlers import _build_schedule_trigger_and_action, handle_scheduler_and_bus
from .search_bigmodel_handlers import _format_fact_html, handle_search_bigmodel_dialogue
from .vision_intercom_handlers import handle_vision_and_intercom

try:
    from plugin_registry import plugin_registry_singleton
except ImportError:
    plugin_registry_singleton = None

tool_logger = logging.getLogger("tools")


def is_sensitive_capability(t_name: str, t_args: Dict[str, Any]) -> bool:
    """Centralized security policy for speaker voiceprint / Telegram approval guard."""
    if t_name.startswith(("keenetic_", "mail_", "tg_userbot_")) or t_name == "personal_search":
        return True
    if t_name == "schedule_manage" and str(t_args.get("operation") or "").lower() == "delete":
        return True
    if t_name == "call_ha_service" and str(t_args.get("domain") or "").lower() in ("lock", "alarm_control_panel"):
        return True
    return False


NATIVE_CAPABILITY_DISPATCH: Dict[str, Callable[[ToolExecutionCall], Awaitable[Dict[str, Any]]]] = {
    "get_domain_instructions": handle_ha_audio_music,
    "call_ha_service": handle_ha_audio_music,
    "set_assistant_audio": handle_ha_audio_music,
    "get_ha_state": handle_ha_audio_music,
    "search_music_assistant": handle_ha_audio_music,
    "play_music_assistant": handle_ha_audio_music,
    "play_music": handle_ha_audio_music,
    "media_control": handle_ha_audio_music,
    "run_scenario": handle_ha_audio_music,
    "manage_scenario": handle_ha_audio_music,
    "bus_watch": handle_scheduler_and_bus,
    "schedule_create": handle_scheduler_and_bus,
    "schedule_list": handle_scheduler_and_bus,
    "schedule_manage": handle_scheduler_and_bus,
    "web_search": handle_search_bigmodel_dialogue,
    "ask_big_model": handle_search_bigmodel_dialogue,
    "refresh_big_models_pool": handle_search_bigmodel_dialogue,
    "set_dialogue_mode": handle_search_bigmodel_dialogue,
    "travel_search": handle_search_bigmodel_dialogue,
    "shop_search": handle_search_bigmodel_dialogue,
    "realty_search": handle_search_bigmodel_dialogue,
    "smart_mcp_search": handle_search_bigmodel_dialogue,
    "personal_search": handle_search_bigmodel_dialogue,
    "inspect_camera": handle_vision_and_intercom,
    "intercom_watch": handle_vision_and_intercom,
}


class CapabilityRegistry:
    """Single registry exposing declarations and zero-duplication execution for all Porfiriy capabilities."""

    def __init__(self, plugin_registry: Any = None):
        self.plugin_registry = plugin_registry or plugin_registry_singleton

    def build_declarations(
        self,
        *,
        manual_vad: bool,
        model_name: str,
        schema_converter: Callable[[Dict[str, Any]], types.Schema],
    ) -> List[types.FunctionDeclaration]:
        return build_all_tool_declarations(
            manual_vad=manual_vad,
            model_name=model_name,
            plugin_registry=self.plugin_registry or plugin_registry_singleton,
            _json_schema_to_genai=schema_converter,
        )

    def list_native_capability_names(self) -> List[str]:
        return sorted(NATIVE_CAPABILITY_DISPATCH.keys())

    async def execute(
        self,
        executor: Any,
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
        args = dict(raw_args) if raw_args else {}
        skip_vp_guard = bool(args.pop("_vp_approved", False))
        target_default_player = resolve_target_player(dev, options) or default_player_fallback

        dev_type = (dev or {}).get("device_type", "")
        dev_mac = (dev or {}).get("mac", "")
        is_shared_voice = (dev_type in ("yandex_station", "esp32", "pc_streamer")) and not dev_mac.startswith("tg_")
        if not skip_vp_guard and is_shared_voice and is_sensitive_capability(name, args):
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
                                executor,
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

        call = ToolExecutionCall(
            executor=executor,
            name=name,
            args=args,
            options=options,
            dev=dev,
            turn_state=turn_state,
            on_feedback=on_feedback,
            target_default_player=target_default_player,
            default_player_fallback=default_player_fallback,
            user_query=user_query,
            on_progress=on_progress,
            on_media=on_media,
        )

        try:
            native_handler = NATIVE_CAPABILITY_DISPATCH.get(name)
            if native_handler is not None:
                return await native_handler(call)

            preg = self.plugin_registry or plugin_registry_singleton
            if preg and preg.handles_tool(name):
                tool_logger.info(f"[PLUGIN-TOOL] Calling {name} args={json.dumps(args, ensure_ascii=False)[:300]}")
                res = await preg.execute_tool(
                    name,
                    args,
                    {
                        "options": options,
                        "dev": dev,
                        "ha_api": executor.ha_api,
                        "turn_state": turn_state,
                        "device_manager": executor.device_manager,
                        "user_query": user_query,
                        "on_progress": on_progress,
                        "on_media": on_media,
                    },
                )
                _p_status = res.get("status") if isinstance(res, dict) else type(res).__name__
                tool_logger.info(f"[PLUGIN-TOOL] {name} done: status={_p_status} preview={str(res)[:200]}")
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


capability_registry_singleton = CapabilityRegistry()
