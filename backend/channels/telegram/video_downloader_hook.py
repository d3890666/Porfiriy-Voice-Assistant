"""Telegram Content Hook: download short social videos (Instagram Reels, TikTok, YouTube Shorts, VK Clips) via yt-dlp.

Registered in `TelegramContentHookRegistry` so sending a supported video link in Telegram
downloads and returns the MP4 directly without invoking the LLM.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
from typing import Any, Dict, List, Optional, Tuple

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
    reply_markup: Optional[Dict[str, Any]] = None,
) -> Optional[int]:
    url = f"https://api.telegram.org/bot{bot_token}/sendVideo"
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("supports_streaming", "true")
    if caption:
        form.add_field("caption", caption[:1000])
    if reply_markup:
        form.add_field("reply_markup", json.dumps(reply_markup, ensure_ascii=False))
    with open(video_path, "rb") as f:
        form.add_field("video", f.read(), filename=os.path.basename(video_path), content_type="video/mp4")
    async with session.post(url, data=form, timeout=aiohttp.ClientTimeout(total=120)) as resp:
        data = await resp.json(content_type=None)
        if resp.status == 200 and isinstance(data, dict) and data.get("ok"):
            return (data.get("result") or {}).get("message_id")
        logger.warning(f"[TG-VIDEO] sendVideo failed ({resp.status}): {data}")
        return None


async def download_video_via_ytdlp(
    video_url: str,
    out_dir: str,
    timeout_s: float = 90.0,
) -> Tuple[Optional[str], Dict[str, Any], str]:
    """Downloads video + info JSON into `out_dir` via `yt-dlp`. Returns `(file_path, meta, error_text)`."""
    if not shutil.which("yt-dlp"):
        return None, {}, "yt-dlp не установлен в окружении аддона."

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
            "--write-info-json",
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
            return None, {}, "Превышено время скачивания видео (90с)."
        except Exception as exc:
            return None, {}, f"Ошибка запуска yt-dlp: {exc}"
    else:
        return None, {}, f"Не удалось скачать видео: {last_err}"

    meta: Dict[str, Any] = {}
    video_fp: Optional[str] = None
    for fn in sorted(os.listdir(out_dir)):
        fp = os.path.join(out_dir, fn)
        if not os.path.isfile(fp) or os.path.getsize(fp) <= 0:
            continue
        if fn.endswith(".info.json"):
            try:
                with open(fp, "r", encoding="utf-8") as jf:
                    info = json.load(jf)
                if isinstance(info, dict):
                    meta = {
                        "title": str(info.get("title") or "").strip(),
                        "description": str(info.get("description") or "").strip(),
                        "uploader": str(info.get("uploader") or info.get("channel") or "").strip(),
                        "duration": float(info.get("duration") or 0.0),
                    }
            except Exception:
                pass
            continue
        if video_fp is None and fn.lower().endswith((".mp4", ".mkv", ".webm", ".mov")):
            video_fp = fp

    if not video_fp:
        return None, meta, "Файл видео не найден после скачивания."
    if os.path.getsize(video_fp) > MAX_TG_VIDEO_BYTES:
        return None, meta, "Видео больше лимита Telegram (50 МБ)."
    return video_fp, meta, ""


async def extract_recipe_from_video(
    *,
    video_url: str,
    title: str = "",
    description: str = "",
    duration_s: float = 0.0,
    video_path: Optional[str] = None,
    options: Dict[str, Any],
) -> Dict[str, Any]:
    """Extracts a culinary recipe from video description first (~500 tokens), falling back to ffmpeg audio + 6 keyframes (~3500 tokens)."""
    try:
        from big_models import big_model_pool_singleton
    except ImportError:
        return {"status": "error", "error": "BigModelPool недоступен."}

    def _clean_html(txt: str) -> str:
        t = (txt or "").strip()
        if t.startswith("```"):
            t = t.split("\n", 1)[-1]
            if t.endswith("```"):
                t = t[:-3].strip()
        return t

    def _extract_recipe_title(html_text: str, fallback: str) -> str:
        for line in (html_text or "").splitlines():
            clean = re.sub(r"<[^>]+>", "", line).strip()
            if clean:
                clean = re.sub(r"^[\U0001F300-\U0001FAFF\s]*(?:Рецепт\s*:\s*)?", "", clean, flags=re.IGNORECASE).strip()
                if clean:
                    return clean[:100]
        return (fallback or "Рецепт из видео").strip()[:100]

    # Step 1: Description text (~500 tokens)
    desc = (description or "").strip()
    if len(desc) >= 40:
        desc_prompt = (
            f"Ниже название и описание кулинарного видео/поста.\n"
            f"Название: {title or 'без названия'}\n"
            f"Описание:\n{desc[:4000]}\n\n"
            f"Если в тексте ЕСТЬ рецепт (ингредиенты и/или шаги приготовления), оформи его красиво строго в **Telegram HTML**:\n"
            f"- Разрешены ТОЛЬКО теги: <b>, <i>, <code>. НЕ используй Markdown (**, ##, []()), <ul>/<li>, <br>. Символ & экранируй как &amp;.\n"
            f"- Заголовок: 🍳 <b>Рецепт: ...</b>\n"
            f"- Раздел <b>Ингредиенты:</b> (список с точными граммовками, каждая строка через обычный перенос).\n"
            f"- Раздел <b>Приготовление:</b> (короткие пронумерованные шаги).\n"
            f"Если рецепта в тексте НЕТ (только хэштеги/ссылки/общие слова) — верни СТРОГО одну строку: NO_RECIPE_IN_DESC"
        )
        t_res = await big_model_pool_singleton.run_text_task(desc_prompt, options)
        if t_res.get("success") and (t_res.get("text") or "").strip():
            out_t = _clean_html(t_res["text"])
            if "NO_RECIPE_IN_DESC" not in out_t:
                return {"status": "ok", "html": out_t, "source": "description", "title": _extract_recipe_title(out_t, title)}

    # Step 2: Multimodal fallback via ffmpeg audio + up to 6 keyframes (~3500 tokens)
    tmp_dir = tempfile.mkdtemp(prefix="porfiriy_recipe_")
    try:
        src_video = video_path
        if not src_video or not os.path.exists(src_video):
            src_video, meta, err = await download_video_via_ytdlp(video_url, tmp_dir)
            if not src_video:
                return {"status": "error", "error": err or "Не удалось скачать видео для разбора рецепта."}
            if not title and meta.get("title"):
                title = meta["title"]
            if not duration_s and meta.get("duration"):
                duration_s = float(meta["duration"])

        if not shutil.which("ffmpeg"):
            return {"status": "error", "error": "ffmpeg не установлен в окружении аддона."}

        media_parts: List[tuple] = []
        audio_path = os.path.join(tmp_dir, "audio.mp3")
        p_aud = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", src_video,
            "-vn", "-t", "180", "-ac", "1", "-ar", "16000", "-b:a", "32k",
            audio_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(p_aud.communicate(), timeout=30.0)
        except asyncio.TimeoutError:
            p_aud.kill()
        if os.path.exists(audio_path) and os.path.getsize(audio_path) > 0:
            with open(audio_path, "rb") as af:
                media_parts.append(("Аудиодорожка ролика:", "audio/mpeg", af.read()))

        eff_dur = max(6.0, float(duration_s or 60.0))
        fps_expr = f"6/{min(180.0, eff_dur):.2f}"
        frames_tpl = os.path.join(tmp_dir, "frame_%02d.jpg")
        p_fr = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-i", src_video,
            "-t", "180", "-vf", f"fps={fps_expr},scale=512:-1",
            "-frames:v", "6", "-q:v", "6",
            frames_tpl,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(p_fr.communicate(), timeout=30.0)
        except asyncio.TimeoutError:
            p_fr.kill()
        idx_f = 0
        for fn in sorted(os.listdir(tmp_dir)):
            if fn.startswith("frame_") and fn.endswith(".jpg"):
                idx_f += 1
                with open(os.path.join(tmp_dir, fn), "rb") as jf:
                    media_parts.append((f"Кадр {idx_f}:", "image/jpeg", jf.read()))

        if not media_parts:
            return {"status": "error", "error": "Не удалось извлечь аудио или кадры из видео."}

        media_prompt = (
            f"Это аудиодорожка и ключевые кадры (с титрами) из видео «{title or 'ролик'}».\n"
            f"Вытащи кулинарный рецепт (ингредиенты с граммовками и шаги приготовления) из речи и текста на экране.\n"
            f"Оформи красиво строго в **Telegram HTML**:\n"
            f"- Разрешены ТОЛЬКО теги: <b>, <i>, <code>. НЕ используй Markdown (**, ##, []()), <ul>/<li>, <br>. Символ & экранируй как &amp;.\n"
            f"- Заголовок: 🍳 <b>Рецепт: ...</b>\n"
            f"- Разделы <b>Ингредиенты:</b> и <b>Приготовление:</b>.\n"
            f"Если в видео вообще НЕТ рецепта — верни СТРОГО одну строку: NO_RECIPE"
        )
        v_res = await big_model_pool_singleton.run_vision_task(media_prompt, media_parts, options)
        if not v_res.get("success") or not (v_res.get("text") or "").strip():
            return {"status": "error", "error": f"Не удалось разобрать рецепт из видео: {v_res.get('error', '')}"}
        out_v = _clean_html(v_res["text"])
        if "NO_RECIPE" in out_v:
            return {"status": "no_recipe", "error": "Похоже, в этом видео нет кулинарного рецепта."}
        return {"status": "ok", "html": out_v, "source": "video", "title": _extract_recipe_title(out_v, title)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def handle_video_download_hook(ctx: TelegramHookContext) -> bool:
    video_url = extract_supported_video_url(ctx.text_in)
    if not video_url:
        return False

    want_recipe_now = "рецепт" in (ctx.text_in or "").lower()
    await ctx.gateway._send_chat_action(ctx.http_sess, ctx.bot_token, ctx.chat_id, "upload_video")
    status_id = await ctx.gateway._send_tg_text(ctx.http_sess, ctx.bot_token, ctx.chat_id, "⬇️ Скачиваю видео...")
    tmp_dir = tempfile.mkdtemp(prefix="porfiriy_vid_")
    try:
        video_path, meta, err = await download_video_via_ytdlp(video_url, tmp_dir)
        await ctx.gateway._delete_tg_msg(ctx.http_sess, ctx.bot_token, ctx.chat_id, status_id)
        if not video_path:
            await ctx.gateway._send_tg_text(ctx.http_sess, ctx.bot_token, ctx.chat_id, err)
            return True

        btn_kb = None
        if not want_recipe_now:
            try:
                from tg_actions import action_manager
                btn_kb = action_manager.build_keyboard(
                    [[{
                        "text": "🍳 Вытащить рецепт",
                        "action_type": "extract_recipe",
                        "payload": {
                            "video_url": video_url,
                            "title": meta.get("title", "")[:120],
                            "description": meta.get("description", "")[:2500],
                            "duration": meta.get("duration", 0.0),
                        },
                    }]],
                    owner_user_id=str(getattr(ctx, "speaker_user_id", "") or "family"),
                    chat_id=str(ctx.chat_id),
                )
            except Exception as kb_ex:
                logger.debug(f"[TG-VIDEO] Failed to build recipe button: {kb_ex}")

        sent_id = await _send_tg_video(
            ctx.http_sess, ctx.bot_token, ctx.chat_id, video_path,
            reply_markup=btn_kb,
        )
        if sent_id is None:
            await ctx.gateway._send_tg_text(ctx.http_sess, ctx.bot_token, ctx.chat_id, "Видео скачано, но Telegram отклонил отправку.")
            return True

        if want_recipe_now:
            r_status_id = await ctx.gateway._send_tg_text(ctx.http_sess, ctx.bot_token, ctx.chat_id, "🍳 Извлекаю рецепт...")
            r_res = await extract_recipe_from_video(
                video_url=video_url,
                title=meta.get("title", ""),
                description=meta.get("description", ""),
                duration_s=float(meta.get("duration") or 0.0),
                video_path=video_path,
                options=ctx.options or {},
            )
            await ctx.gateway._delete_tg_msg(ctx.http_sess, ctx.bot_token, ctx.chat_id, r_status_id)
            if r_res.get("status") == "ok" and r_res.get("html"):
                mem_kb = None
                try:
                    from tg_actions import action_manager
                    plain = re.sub(r"<[^>]+>", "", r_res["html"])
                    mem_kb = action_manager.build_keyboard(
                        [[{
                            "text": "🍳 В рецепты",
                            "action_type": "save_memory",
                            "payload": {
                                "kind": "recipe",
                                "title": (r_res.get("title") or "Рецепт из видео")[:100],
                                "content": plain[:4000],
                            },
                        }]],
                        owner_user_id=str(getattr(ctx, "speaker_user_id", "") or "family"),
                        chat_id=str(ctx.chat_id),
                    )
                except Exception:
                    pass
                try:
                    from plugins.telegram_bot import TelegramBotPlugin
                    from db import db_singleton
                    tg_prov = db_singleton.get_provider("builtin.telegram_bot", mask_secrets=False)
                    if tg_prov and tg_prov.get("enabled"):
                        await TelegramBotPlugin.send_message(
                            db=db_singleton,
                            provider=tg_prov,
                            ha_api=None,
                            target=str(ctx.chat_id),
                            text=r_res["html"],
                            parse_mode="HTML",
                            disable_web_page_preview=True,
                            reply_markup=mem_kb,
                        )
                except Exception as send_ex:
                    logger.warning(f"[TG-VIDEO] Failed to send recipe HTML: {send_ex}")
            else:
                await ctx.gateway._send_tg_text(ctx.http_sess, ctx.bot_token, ctx.chat_id, r_res.get("error") or "Не удалось извлечь рецепт.")
        return True
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
