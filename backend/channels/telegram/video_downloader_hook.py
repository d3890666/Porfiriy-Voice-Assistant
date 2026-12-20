"""Telegram Content Hook: download short social videos (Instagram Reels, TikTok, YouTube Shorts, VK Clips) via yt-dlp.

Registered in `TelegramContentHookRegistry` so sending a supported video link in Telegram
downloads and returns the MP4 directly without invoking the LLM.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tempfile
from typing import Any, Optional

import aiohttp

from channels.telegram.content_hooks import TelegramHookContext

logger = logging.getLogger("tg_gateway.video_hook")

VIDEO_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?"
    r"(?:instagram\.com/(?:reel|reels|p|tv|share)/[^\s]+|"
    r"instagr\.am/[^\s]+|"
    r"(?:vm\.|vt\.)?tiktok\.com/[^\s]+|"
    r"youtube\.com/(?:shorts/|live/|embed/|watch\?)[^\s]+|"
    r"youtu\.be/[^\s]+|"
    r"vk\.(?:com|ru)/(?:clip|video)[^\s]+)",
    re.IGNORECASE,
)

MAX_TG_VIDEO_BYTES = 49 * 1024 * 1024  # Telegram Bot API limit is 50 MB


def extract_supported_video_url(text: str) -> Optional[str]:
    if not text or len(text) > 500:
        return None
    m = VIDEO_URL_RE.search(text.strip())
    return m.group(0).rstrip(".,);!?>") if m else None


async def _resolve_share_redirect(video_url: str) -> str:
    low = (video_url or "").lower()
    if "instagram.com/share/" not in low and "instagr.am/" not in low:
        return video_url
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        }
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as sess:
            async with sess.get(video_url, allow_redirects=True, headers=headers) as resp:
                final_url = str(resp.url)
                if "instagram.com/" in final_url.lower() and "/share/" not in final_url.lower():
                    logger.info(f"[TG-VIDEO] Resolved share link -> {final_url}")
                    return final_url
    except Exception as exc:
        logger.debug(f"[TG-VIDEO] Share redirect resolve skipped: {exc}")
    return video_url


def is_video_download_request(ctx: TelegramHookContext) -> bool:
    if ctx.is_voice or ctx.image_frames:
        return False
    if not bool((ctx.options or {}).get("tg_video_downloader_enabled", True)):
        return False
    return extract_supported_video_url(ctx.text_in) is not None


async def _send_tg_video(
    session: aiohttp.ClientSession,
    bot_token: str,
    chat_id: str,
    video_path: str,
    caption: str = "",
) -> Optional[int]:
    url = f"https://api.telegram.org/bot{bot_token}/sendVideo"
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("supports_streaming", "true")
    if caption:
        form.add_field("caption", caption[:1000])
    with open(video_path, "rb") as f:
        form.add_field("video", f.read(), filename=os.path.basename(video_path), content_type="video/mp4")
    async with session.post(url, data=form, timeout=aiohttp.ClientTimeout(total=120)) as resp:
        data = await resp.json(content_type=None)
        if resp.status == 200 and isinstance(data, dict) and data.get("ok"):
            return (data.get("result") or {}).get("message_id")
        logger.warning(f"[TG-VIDEO] sendVideo failed ({resp.status}): {data}")
        return None


async def download_video_via_ytdlp(video_url: str, out_dir: str, timeout_s: float = 90.0) -> tuple[Optional[str], str]:
    """Downloads video into `out_dir` via `yt-dlp`. Returns `(file_path, error_text)`."""
    if not shutil.which("yt-dlp"):
        return None, "yt-dlp не установлен в окружении аддона."

    video_url = await _resolve_share_redirect(video_url)
    out_tpl = os.path.join(out_dir, "video.%(ext)s")
    formats = [
        "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/bv*[height<=480][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
        "b[height<=480][ext=mp4]/b[ext=mp4]/b",
    ]
    last_err = ""
    for fmt in formats:
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "--no-warnings",
            "--max-filesize",
            "49M",
            "-f",
            fmt,
            "--merge-output-format",
            "mp4",
            "-o",
            out_tpl,
            video_url,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
            if proc.returncode == 0:
                break
            err = (stderr or b"").decode("utf-8", errors="replace").strip().splitlines()
            last_err = err[-1][:220] if err else f"exit code {proc.returncode}"
        except asyncio.TimeoutError:
            return None, "Превышено время скачивания видео (90с)."
        except Exception as exc:
            return None, f"Ошибка запуска yt-dlp: {exc}"
    else:
        return None, f"Не удалось скачать видео: {last_err}"

    for fn in sorted(os.listdir(out_dir)):
        fp = os.path.join(out_dir, fn)
        if os.path.isfile(fp) and os.path.getsize(fp) > 0:
            if os.path.getsize(fp) > MAX_TG_VIDEO_BYTES:
                return None, "Видео больше лимита Telegram (50 МБ)."
            return fp, ""
    return None, "Файл видео не найден после скачивания."


async def handle_video_download_hook(ctx: TelegramHookContext) -> bool:
    video_url = extract_supported_video_url(ctx.text_in)
    if not video_url:
        return False

    await ctx.gateway._send_chat_action(ctx.http_sess, ctx.bot_token, ctx.chat_id, "upload_video")
    status_id = await ctx.gateway._send_tg_text(ctx.http_sess, ctx.bot_token, ctx.chat_id, "⬇️ Скачиваю видео...")
    tmp_dir = tempfile.mkdtemp(prefix="porfiriy_vid_")
    try:
        video_path, err = await download_video_via_ytdlp(video_url, tmp_dir)
        await ctx.gateway._delete_tg_msg(ctx.http_sess, ctx.bot_token, ctx.chat_id, status_id)
        if not video_path:
            await ctx.gateway._send_tg_text(ctx.http_sess, ctx.bot_token, ctx.chat_id, err)
            return True
        sent_id = await _send_tg_video(ctx.http_sess, ctx.bot_token, ctx.chat_id, video_path)
        if sent_id is None:
            await ctx.gateway._send_tg_text(ctx.http_sess, ctx.bot_token, ctx.chat_id, "Видео скачано, но Telegram отклонил отправку.")
        return True
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
