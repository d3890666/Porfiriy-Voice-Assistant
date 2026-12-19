"""Dynamic runtime dependency lookups for `backend/api/` route modules.

Checks `sys.modules["web_server"]` first so `unittest.mock.patch("web_server.db_singleton", ...)`
and similar test overrides propagate transparently to all split route mixins.
"""
from __future__ import annotations

import sys

from big_models import big_model_pool_singleton as _default_big_models
from db import db_singleton as _default_db
from mcp_client import mcp_http_client_singleton as _default_mcp
from presence_proxy import presence_proxy_singleton as _default_presence
from quiet_mode import quiet_mode_singleton as _default_quiet
from scheduler import scheduler_singleton as _default_scheduler
from serper_search import serper_search_singleton as _default_serper
from ww_capture import ww_capture_store as _default_ww_capture


def _ws_mod():
    return sys.modules.get("web_server")


def get_db():
    return getattr(_ws_mod(), "db_singleton", _default_db)


def get_quiet_mode():
    return getattr(_ws_mod(), "quiet_mode_singleton", _default_quiet)


def get_scheduler():
    import scheduler as sched_mod
    m = _ws_mod()
    if m is not None and hasattr(m, "scheduler_singleton"):
        val = getattr(m, "scheduler_singleton")
        if val is not _default_scheduler:
            return val
    return getattr(sched_mod, "scheduler_singleton", _default_scheduler)


def get_big_models():
    return getattr(_ws_mod(), "big_model_pool_singleton", _default_big_models)


def get_serper():
    return getattr(_ws_mod(), "serper_search_singleton", _default_serper)


def get_mcp_client():
    return getattr(_ws_mod(), "mcp_http_client_singleton", _default_mcp)


def get_ww_captures():
    return getattr(_ws_mod(), "ww_capture_store", _default_ww_capture)


def get_presence_proxy():
    return getattr(_ws_mod(), "presence_proxy_singleton", _default_presence)
