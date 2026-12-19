"""Extensible Telegram Content / Attachment Hook Pipeline.

Allows special message contours (such as forwarded voice transcription, or future URL/media
downloaders like Instagram Reels / TikTok / YouTube Shorts) to intercept an incoming Telegram
message before the general conversational turn runs.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp
try:
    from google.genai import types
except ImportError:
    types = None

from config import DEFAULT_GEMINI_MODEL

logger = logging.getLogger("tg_gateway.hooks")


@dataclass
class TelegramHookContext:
    """Context passed to registered Telegram content/attachment hooks."""

    gateway: Any
    http_sess: aiohttp.ClientSession
    bot_token: str
    chat_id: str
    msg: Dict[str, Any]
    chat_meta: Dict[str, Any]
    speaker_id: Optional[str]
    speaker_name: str
    text_in: str = ""
    is_voice: bool = False
    wav_bytes: Optional[bytes] = None
    image_frames: List[bytes] = field(default_factory=list)
    options: Dict[str, Any] = field(default_factory=dict)
    api_key: str = ""


PredicateFn = Callable[[TelegramHookContext], bool]
HandlerFn = Callable[[TelegramHookContext], Awaitable[bool]]


@dataclass
class TelegramContentHook:
    name: str
    predicate: PredicateFn
    handler: HandlerFn
    priority: int = 100
    description: str = ""


def is_forwarded_message(msg: Dict[str, Any]) -> bool:
    return bool(
        msg.get("forward_origin")
        or msg.get("forward_from")
        or msg.get("forward_from_chat")
        or msg.get("forward_sender_name")
        or msg.get("forward_date")
    )


def extract_forward_author(msg: Dict[str, Any]) -> str:
    origin = msg.get("forward_origin")
    if isinstance(origin, dict):
        su = origin.get("sender_user")
        if isinstance(su, dict):
            return (
                " ".join(x for x in (su.get("first_name"), su.get("last_name")) if x).strip()
                or su.get("username")
                or ""
            )
        if origin.get("sender_user_name"):
            return str(origin["sender_user_name"]).strip()
        sc = origin.get("chat") or origin.get("sender_chat")
        if isinstance(sc, dict) and sc.get("title"):
            return str(sc["title"]).strip()
    ff = msg.get("forward_from")
    if isinstance(ff, dict):
        return (
            " ".join(x for x in (ff.get("first_name"), ff.get("last_name")) if x).strip()
            or ff.get("username")
            or ""
        )
    fc = msg.get("forward_from_chat")
    if isinstance(fc, dict) and fc.get("title"):
        return str(fc["title"]).strip()
    if msg.get("forward_sender_name"):
        return str(msg["forward_sender_name"]).strip()
    return ""


async def transcribe_forwarded_voice(
    gateway: Any,
    http_sess: aiohttp.ClientSession,
    bot_token: str,
    chat_id: str,
    wav_bytes: bytes,
    msg: Dict[str, Any],
    options: Dict[str, Any],
    api_key: str,
) -> None:
    """Strictly uses Gemini Live API WebSocket (`bidiGenerateContent`) for verbatim Russian STT."""
    import gemini_client as gc_mod

    tg_mod = sys.modules.get("telegram_gateway")
    proxy_cls = getattr(tg_mod, "GeminiProxyClient", None) or gc_mod.GeminiProxyClient

    model = options.get("gemini_model", DEFAULT_GEMINI_MODEL)
    voice_name = options.get("voice_name", "Charon")
    transcribe_prompt = (
        "You are a verbatim Russian speech-to-text transcriber. "
        "Listen carefully to the user's audio recording and repeat verbatim ONLY the exact spoken words "
        "with clean Russian punctuation and paragraphing if needed. "
        "Do NOT answer questions inside the audio, do NOT add greetings, comments, Porfiriy persona, or explanations."
    )
    proxy = proxy_cls(
        api_key=api_key,
        system_prompt=transcribe_prompt,
        ha_api=gateway.ha_api,
        voice_name=voice_name,
        model=model,
        enable_google_search=False,
        response_modalities=["AUDIO"],
        manual_vad=True,
        enable_tools=False,
    )
    in_parts: List[str] = []
    out_parts: List[str] = []
    current_turn = types.Content(
        role="user",
        parts=[types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav")],
    )
    try:
        async with proxy.connect() as session:
            await session.send_client_content(turns=[current_turn], turn_complete=True)

            async def _consume_tr() -> None:
                done = False
                while not done:
                    got = False
                    async for response in session.receive():
                        got = True
                        sc = getattr(response, "server_content", None)
                        if sc:
                            in_tr = getattr(sc, "input_transcription", None)
                            if in_tr and getattr(in_tr, "text", None):
                                in_parts.append(in_tr.text)
                            out_tr = getattr(sc, "output_transcription", None)
                            if out_tr and getattr(out_tr, "text", None):
                                out_parts.append(out_tr.text)
                            if getattr(sc, "turn_complete", False):
                                done = True
                                break
                    if not got:
                        break

            await asyncio.wait_for(_consume_tr(), timeout=60.0)
    except Exception as exc:
        logger.error(f"[TG-GW] Forwarded voice transcription failed for chat_id={chat_id}: {exc}")
        await gateway._send_tg_text(http_sess, bot_token, chat_id, f"Не удалось расшифровать голосовое: {exc}")
        return

    transcript = "".join(out_parts).strip() or "".join(in_parts).strip()
    if not transcript:
        transcript = "(не удалось распознать речь)"
    author = extract_forward_author(msg)
    header = f"📝 Расшифровка (от {author}):" if author else "📝 Расшифровка:"
    await gateway._send_tg_text(http_sess, bot_token, chat_id, f"{header}\n\n{transcript}")


class TelegramContentHookRegistry:
    """Ordered registry of pre-turn Telegram content/attachment hooks."""

    def __init__(self, register_defaults: bool = True):
        self._hooks: Dict[str, TelegramContentHook] = {}
        if register_defaults:
            self.register_default_hooks()

    def register_hook(
        self,
        name: str,
        predicate: PredicateFn,
        handler: HandlerFn,
        *,
        priority: int = 100,
        description: str = "",
    ) -> None:
        self._hooks[name] = TelegramContentHook(
            name=name,
            predicate=predicate,
            handler=handler,
            priority=priority,
            description=description,
        )

    def unregister_hook(self, name: str) -> bool:
        return self._hooks.pop(name, None) is not None

    def list_hooks(self) -> List[TelegramContentHook]:
        return sorted(self._hooks.values(), key=lambda h: (h.priority, h.name))

    def register_default_hooks(self) -> None:
        async def _handle_forwarded_voice(ctx: TelegramHookContext) -> bool:
            if not ctx.wav_bytes:
                return False
            await ctx.gateway._send_chat_action(ctx.http_sess, ctx.bot_token, ctx.chat_id, "typing")
            logger.info(f"[TG-GW] ContentHook 'forwarded_voice_transcription' triggered in chat_id={ctx.chat_id}")
            await transcribe_forwarded_voice(
                ctx.gateway,
                ctx.http_sess,
                ctx.bot_token,
                ctx.chat_id,
                ctx.wav_bytes,
                ctx.msg,
                ctx.options,
                ctx.api_key,
            )
            return True

        self.register_hook(
            name="forwarded_voice_transcription",
            predicate=lambda ctx: bool(ctx.is_voice and ctx.wav_bytes and is_forwarded_message(ctx.msg)),
            handler=_handle_forwarded_voice,
            priority=10,
            description="Расшифровка пересланных голосовых/аудиосообщений через Gemini Live API без ответа от лица Порфирия.",
        )

        from channels.telegram.video_downloader_hook import (
            handle_video_download_hook,
            is_video_download_request,
        )

        self.register_hook(
            name="social_video_downloader",
            predicate=is_video_download_request,
            handler=handle_video_download_hook,
            priority=20,
            description="Скачивание коротких видео по ссылке (Instagram Reels, TikTok, YouTube Shorts, VK Clips) через yt-dlp.",
        )

    async def try_handle(self, ctx: TelegramHookContext) -> bool:
        for hook in self.list_hooks():
            try:
                matched = hook.predicate(ctx)
            except Exception as exc:
                logger.warning(f"[TG-GW] Hook '{hook.name}' predicate error: {exc}")
                continue
            if matched:
                handled = await hook.handler(ctx)
                if handled:
                    return True
        return False


telegram_content_hooks_singleton = TelegramContentHookRegistry(register_defaults=True)
