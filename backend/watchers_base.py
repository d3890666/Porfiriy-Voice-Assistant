"""Base class for restart-surviving local watchers (`PersistentWatcherBase`).

Invariant:
- Active watcher state and `expires_at` are persisted in `kv_store` with `sync_scope="local"`
  (and registered in `KV_SCOPE_REGISTRY`).
- On `asyncio.CancelledError` (container stop / restart), persistent state is NEVER cleared
  so `restore_if_active()` can resume the watch automatically after startup.
- Persistent state is cleared ONLY on explicit `stop()`, completion, or deadline expiry.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("Porfiriy.Watchers")


class PersistentWatcherBase:
    """Reusable persistence & deadline helper for background watchers (`intercom_watch`, `bus_watch`, etc.)."""

    kv_key: str = ""

    def __init__(self, db: Any = None):
        self._db = db

    def _resolve_db(self) -> Any:
        if self._db is not None:
            return self._db
        from db import db_singleton
        return db_singleton

    def load_persisted_state(self) -> Optional[Dict[str, Any]]:
        if not self.kv_key:
            return None
        try:
            raw = self._resolve_db().get_kv(self.kv_key)
            return raw if isinstance(raw, dict) else None
        except Exception as exc:
            logger.debug(f"[WATCHER:{self.kv_key}] load_persisted_state failed: {exc}")
            return None

    def save_persisted_state(self, state: Dict[str, Any]) -> None:
        if not self.kv_key:
            return
        try:
            self._resolve_db().set_kv(self.kv_key, state, sync_scope="local")
        except Exception as exc:
            logger.warning(f"[WATCHER:{self.kv_key}] save_persisted_state failed: {exc}")

    def clear_persisted_state(self) -> None:
        if not self.kv_key:
            return
        try:
            self._resolve_db().set_kv(self.kv_key, None, sync_scope="local")
        except Exception as exc:
            logger.debug(f"[WATCHER:{self.kv_key}] clear_persisted_state failed: {exc}")

    @staticmethod
    def is_expired(state: Optional[Dict[str, Any]], now: Optional[float] = None) -> bool:
        if not isinstance(state, dict):
            return True
        exp = float(state.get("expires_at") or 0.0)
        if exp <= 0.0:
            return False
        return (now if now is not None else time.time()) >= exp
