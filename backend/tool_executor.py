"""ToolExecutor facade delegating all native, plugin, and MCP execution to Unified CapabilityRegistry."""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from capabilities import (
    _build_schedule_trigger_and_action,
    _format_fact_html,
    capability_registry_singleton,
)


class ToolExecutor:
    """Unified tool execution entry point backed by `CapabilityRegistry`."""

    def __init__(self, ha_api: Any, quasar_manager: Any = None, ducking_manager: Any = None, device_manager: Any = None, registry: Any = None):
        self.ha_api = ha_api
        self.quasar_manager = quasar_manager
        self.ducking_manager = ducking_manager
        self.device_manager = device_manager
        self.registry = registry or capability_registry_singleton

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
        return await self.registry.execute(
            self,
            name,
            raw_args,
            options,
            dev=dev,
            turn_state=turn_state,
            on_feedback=on_feedback,
            default_player_fallback=default_player_fallback,
            user_query=user_query,
            on_progress=on_progress,
            on_media=on_media,
        )
