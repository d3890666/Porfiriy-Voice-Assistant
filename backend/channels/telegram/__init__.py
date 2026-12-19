"""Telegram channel adapter package (`TelegramBotGateway` + `TelegramContentHookRegistry`)."""
from channels.telegram.content_hooks import (
    TelegramContentHook,
    TelegramContentHookRegistry,
    TelegramHookContext,
    telegram_content_hooks_singleton,
)
from channels.telegram.gateway import TelegramBotGateway

__all__ = [
    "TelegramBotGateway",
    "TelegramContentHook",
    "TelegramContentHookRegistry",
    "TelegramHookContext",
    "telegram_content_hooks_singleton",
]
