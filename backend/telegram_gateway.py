"""Backward-compatible facade for `backend/channels/telegram/`.

Preserves `from telegram_gateway import TelegramBotGateway, db_singleton` and test monkeypatching
(`patch("telegram_gateway.db_singleton", ...)`).
"""
from __future__ import annotations

from channels.telegram import (
    TelegramBotGateway,
    TelegramContentHook,
    TelegramContentHookRegistry,
    TelegramHookContext,
    telegram_content_hooks_singleton,
)
from db import db_singleton

try:
    from gemini_client import GeminiProxyClient
except ImportError:
    GeminiProxyClient = None

__all__ = [
    "TelegramBotGateway",
    "TelegramContentHook",
    "TelegramContentHookRegistry",
    "TelegramHookContext",
    "telegram_content_hooks_singleton",
    "db_singleton",
    "GeminiProxyClient",
]
