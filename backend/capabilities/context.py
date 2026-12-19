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


@dataclass
class ToolExecutionCall:
    executor: Any
    name: str
    args: Dict[str, Any]
    options: Dict[str, Any]
    dev: Optional[Dict[str, Any]]
    turn_state: Optional[Dict[str, Any]]
    on_feedback: Optional[Callable[[str, bool], Awaitable[None]]]
    target_default_player: str
    default_player_fallback: str
    user_query: str
    on_progress: Optional[Callable[[str], Awaitable[None]]]
    on_media: Optional[Callable[[List[bytes], List[Tuple[str, bytes]]], Awaitable[bool]]]
