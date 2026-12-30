from __future__ import annotations

import base64
import datetime
import glob
import gzip
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import uuid
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("db")

SECRET_KEY_MARKERS = ("pass", "token", "secret", "hash", "key", "session")
MASK_VALUE = "••••••••"
SEED_EPOCH = "1970-01-01T00:00:00+00:00"
SYNC_PROTOCOL_VERSION = 1

KV_SCOPE_REGISTRY: Dict[str, str] = {
    "digest_cursors": "shared",
    "cluster_user_homes": "shared",
    "cluster_desired_primary": "shared",
    "cluster_shared_brain_options": "shared",
    "big_models_health_v1": "local",
    "homelab_watchdog_state": "local",
    "cluster_sync_cursors": "local",
    "intercom_active_watch": "local",
    "scenarios_v1": "local",
    "search_wizards_v1": "local",
    "agy_active_jobs": "local",
    "agy_threads": "shared",
    "face_templates_v1": "shared",
}

KV_SCOPE_PREFIXES: Tuple[tuple, ...] = (
    ("digest_cursors", "shared"),
    ("cluster_user_", "shared"),
    ("big_models", "local"),
    ("homelab_", "local"),
    ("cluster_sync_", "local"),
)

_LOCAL_BUILTIN_PROVIDERS = {
    "builtin.keenetic",
    "builtin.homelab",
    "builtin.multi_home",
    "builtin.telegram_userbot",
    "builtin.max_userbot",
}

_SHARED_BUILTIN_PROVIDERS = {
    "builtin.telegram_bot",
    "builtin.memory",
    "builtin.mail_imap",
    "builtin.kinowatch",
    "builtin.yandex_maps",
    "builtin.digest",
}

_LOCAL_JOB_TOOLS = {
    "call_ha_service",
    "voice_announce",
    "bus_watch_tick",
    "get_ha_state",
    "inspect_camera",
    "intercom_watch",
    "bus_watch",
}


def resolve_kv_scope(key: str, explicit_scope: Optional[str] = None, *, allow_unknown_fallback: bool = False) -> str:
    """Определяет обязательный sync_scope ('shared' | 'local') для ключа kv_store."""
    if explicit_scope is not None:
        sc = str(explicit_scope).strip().lower()
        if sc not in ("shared", "local"):
            raise ValueError(f"Invalid sync_scope '{explicit_scope}' for kv_store key '{key}'")
        return sc
    k = (key or "").strip()
    if k in KV_SCOPE_REGISTRY:
        return KV_SCOPE_REGISTRY[k]
    for prefix, sc in KV_SCOPE_PREFIXES:
        if k.startswith(prefix):
            return sc
    if allow_unknown_fallback:
        return "local"
    raise ValueError(f"Unregistered kv_store key '{k}': explicit sync_scope ('shared' or 'local') is required")


def resolve_provider_sync_scope(provider_id: str, kind: str = "builtin", config: Optional[Dict[str, Any]] = None) -> str:
    pid = (provider_id or "").strip()
    k = (kind or "builtin").strip().lower()
    if pid in _LOCAL_BUILTIN_PROVIDERS or k == "mcp_stdio":
        return "local"
    if pid in _SHARED_BUILTIN_PROVIDERS:
        return "shared"
    if isinstance(config, dict) and config.get("sync_scope") in ("shared", "local"):
        return str(config["sync_scope"])
    if k == "agy_agent":
        return "shared"
    return "local"


def resolve_memory_sync_scope(kind: str, explicit_scope: Optional[str] = None) -> str:
    if explicit_scope is not None:
        sc = str(explicit_scope).strip().lower()
        if sc in ("shared", "local"):
            return sc
    return "local" if (kind or "").strip().lower() == "playbook" else "shared"


def resolve_job_sync_scope(
    trigger: Optional[Dict[str, Any]],
    action: Optional[Dict[str, Any]],
    notify_channel: str = "",
    explicit_scope: Optional[str] = None,
) -> str:
    if explicit_scope is not None:
        sc = str(explicit_scope).strip().lower()
        if sc in ("shared", "local"):
            return sc
    trig = trigger if isinstance(trigger, dict) else {}
    act = action if isinstance(action, dict) else {}
    if (
        str(trig.get("type") or "").strip().lower() == "ha_event"
        or bool(trig.get("entity_id"))
        or bool(trig.get("conditions"))
    ):
        return "local"
    a_type = str(act.get("type") or "").strip().lower()
    if a_type == "direct_tool" and str(act.get("tool") or "").strip() in _LOCAL_JOB_TOOLS:
        return "local"
    args = act.get("args") if isinstance(act.get("args"), dict) else {}
    if args.get("device_mac") or args.get("entity_id"):
        return "local"
    if str(notify_channel or "").strip().lower() == "voice":
        return "local"
    allowed = act.get("allowed_tools") if isinstance(act.get("allowed_tools"), list) else []
    if any(str(t).strip() in _LOCAL_JOB_TOOLS for t in allowed):
        return "local"
    return "shared"

_CYRILLIC_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _default_db_path() -> str:
    if os.path.isdir("/data") and os.access("/data", os.W_OK):
        return "/data/porfiriy.db"
    return os.path.join(os.path.dirname(__file__), "porfiriy.db")


def _is_secret_key(key: str) -> bool:
    low = (key or "").lower()
    return any(m in low for m in SECRET_KEY_MARKERS)


def _mask_dict(data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    out: Dict[str, Any] = {}
    for k, v in data.items():
        if _is_secret_key(k):
            out[k] = MASK_VALUE if v else ""
        elif isinstance(v, dict):
            out[k] = _mask_dict(v)
        else:
            out[k] = v
    return out


def _merge_preserving_secrets(existing: Optional[Dict[str, Any]], incoming: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    base = dict(existing or {})
    if not isinstance(incoming, dict):
        return base
    for k, v in incoming.items():
        if _is_secret_key(k) and v == MASK_VALUE:
            # Не перезаписываем сохранённый секрет маской с UI
            continue
        base[k] = v
    return base


def _slugify(text: str, prefix: str = "user") -> str:
    raw = (text or "").strip().lower()
    trans = "".join(_CYRILLIC_MAP.get(ch, ch) for ch in raw)
    slug = re.sub(r"[^a-z0-9_-]+", "_", trans).strip("_-")
    if not slug:
        slug = f"{prefix}_{uuid.uuid4().hex[:6]}"
    return slug[:48]
