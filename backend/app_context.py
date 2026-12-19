"""Central Dependency Injection & Lifecycle Container (`AppContext`) + Managed HTTP Pool."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import socket
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Dict, Optional

import aiohttp

logger = logging.getLogger("Porfiriy.AppContext")


class ManagedHttpPool:
    """Shared aiohttp.ClientSession manager eliminating per-call session leaks across plugins."""

    def __init__(self, limit: int = 32, keepalive_timeout: float = 60.0):
        self._limit = limit
        self._keepalive = keepalive_timeout
        self._session: Optional[aiohttp.ClientSession] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock: Optional[asyncio.Lock] = None

    async def get_session(self) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        if self._session is not None and not self._session.closed and self._loop is loop:
            return self._session
        if self._loop is not loop or self._lock is None:
            self._loop = loop
            self._lock = asyncio.Lock()
            self._session = None
        async with self._lock:
            if self._session is None or self._session.closed:
                connector = aiohttp.TCPConnector(
                    limit=self._limit,
                    keepalive_timeout=self._keepalive,
                    family=socket.AF_INET,
                )
                self._session = aiohttp.ClientSession(connector=connector)
            return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._loop = None
        self._lock = None


@dataclass
class AppContext:
    """Explicit runtime container holding all domain services for Porfiriy."""

    db: Any = None
    ha_api: Any = None
    device_manager: Any = None
    phrase_manager: Any = None
    big_models: Any = None
    serper: Any = None
    voiceprint: Any = None
    ww_captures: Any = None
    quiet_mode: Any = None
    presence_proxy: Any = None
    mqtt_manager: Any = None
    quasar_manager: Any = None
    ducking_manager: Any = None
    plugin_registry: Any = None
    capability_registry: Any = None
    tool_executor: Any = None
    kernel: Any = None
    scheduler: Any = None
    intercom_watcher: Any = None
    cluster_manager: Any = None
    telegram_gateway: Any = None
    web_server: Any = None
    get_options: Optional[Callable[[], Dict[str, Any]]] = None
    save_options: Optional[Callable[[Dict[str, Any]], None]] = None
    http_pool: ManagedHttpPool = field(default_factory=ManagedHttpPool)

    def options(self) -> Dict[str, Any]:
        return self.get_options() if self.get_options else {}

    async def shutdown(self) -> None:
        if self.mqtt_manager and hasattr(self.mqtt_manager, "stop"):
            self.mqtt_manager.stop()
        if self.scheduler and hasattr(self.scheduler, "stop"):
            self.scheduler.stop()
        if self.cluster_manager and hasattr(self.cluster_manager, "stop"):
            self.cluster_manager.stop()
        await self.http_pool.close()


_app_context_singleton: Optional[AppContext] = None


def get_app_context() -> AppContext:
    global _app_context_singleton
    if _app_context_singleton is None:
        _app_context_singleton = AppContext()
    return _app_context_singleton


def set_app_context(ctx: AppContext) -> AppContext:
    global _app_context_singleton
    _app_context_singleton = ctx
    return ctx


@asynccontextmanager
async def borrow_http_session() -> AsyncIterator[aiohttp.ClientSession]:
    """Borrows the shared keep-alive `aiohttp.ClientSession` from `AppContext.http_pool`."""
    session = await get_app_context().http_pool.get_session()
    yield session
