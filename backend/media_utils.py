from __future__ import annotations

import asyncio
import glob
import logging
import os
import re
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

from audio_utils import pcm16_to_wav

logger = logging.getLogger("media_utils")

USER_PHOTOS_DIR = (
    "/data/user_photos"
    if os.path.exists("/data")
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), "user_photos")
)
MAX_USER_PHOTOS = 3


def _safe_user_id(user_id: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]", "", (user_id or "").strip().lower())
    return clean[:48]


async def _run_ffmpeg_cmd(args: List[str], input_bytes: Optional[bytes] = None, timeout_s: float = 25.0) -> Tuple[int, bytes, bytes]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            *args,
            stdin=asyncio.subprocess.PIPE if input_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(input=input_bytes), timeout=timeout_s)
        return proc.returncode or 0, stdout or b"", stderr or b""
    except FileNotFoundError:
        logger.error("[MEDIA] ffmpeg binary not found in container!")
        return -1, b"", b"ffmpeg not found"
    except asyncio.TimeoutError:
        logger.warning("[MEDIA] ffmpeg timed out")
        return -2, b"", b"timeout"
    except Exception as e:
        logger.warning(f"[MEDIA] ffmpeg error: {e}")
        return -3, b"", str(e).encode("utf-8", errors="ignore")


async def resize_image_jpeg(raw_bytes: bytes, max_dim: int = 1024, quality: int = 4) -> bytes:
    """Приводит любое изображение (PNG/WebP/JPEG) к компактному JPEG с ограничением по большей стороне."""
    if not raw_bytes:
        return b""
    vf = f"scale='if(gt(iw,ih),min({max_dim},iw),-2)':'if(gt(iw,ih),-2,min({max_dim},ih))'"
    rc, out, _ = await _run_ffmpeg_cmd(
        ["-y", "-i", "pipe:0", "-vf", vf, "-q:v", str(quality), "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
        input_bytes=raw_bytes,
        timeout_s=15.0,
    )
    if rc == 0 and out and len(out) > 200:
        return out
    return raw_bytes


async def extract_video_frames_and_audio(
    video_bytes: bytes,
    max_frames: int = 8,
    max_dim: int = 768,
) -> Tuple[List[bytes], Optional[bytes]]:
    """
    Извлекает из короткого видео/кружка до max_frames JPEG-кадров (1 FPS, <= max_dim px)
    и опциональную аудиодорожку (16 кГц моно WAV).
    """
    if not video_bytes:
        return [], None

    frames: List[bytes] = []
    wav_bytes: Optional[bytes] = None
    with tempfile.TemporaryDirectory(prefix="porfiriy_vid_") as tmpdir:
        in_path = os.path.join(tmpdir, "input.mp4")
        with open(in_path, "wb") as f:
            f.write(video_bytes)

        vf = f"fps=1,scale='if(gt(iw,ih),min({max_dim},iw),-2)':'if(gt(iw,ih),-2,min({max_dim},ih))'"
        frame_pattern = os.path.join(tmpdir, "frame_%03d.jpg")
        rc_v, _, _ = await _run_ffmpeg_cmd(
            ["-y", "-i", in_path, "-vf", vf, "-frames:v", str(max(1, min(15, max_frames))), "-q:v", "5", frame_pattern],
            timeout_s=25.0,
        )
        if rc_v == 0:
            for fp in sorted(glob.glob(os.path.join(tmpdir, "frame_*.jpg"))):
                try:
                    data = open(fp, "rb").read()
                    if data:
                        frames.append(data)
                except Exception:
                    pass

        rc_a, pcm_out, _ = await _run_ffmpeg_cmd(
            ["-y", "-i", in_path, "-vn", "-ar", "16000", "-ac", "1", "-f", "s16le", "pipe:1"],
            timeout_s=20.0,
        )
        if rc_a == 0 and pcm_out and len(pcm_out) >= 1600:
            wav_bytes = pcm16_to_wav(pcm_out, sample_rate=16000)

    return frames, wav_bytes


# ---- Эталонные фотографии пользователей (для узнавания на камерах) ----

def list_user_photos(user_id: str) -> List[Dict[str, Any]]:
    uid = _safe_user_id(user_id)
    if not uid:
        return []
    udir = os.path.join(USER_PHOTOS_DIR, uid)
    if not os.path.isdir(udir):
        return []
    out: List[Dict[str, Any]] = []
    for fn in sorted(os.listdir(udir)):
        if not fn.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            continue
        fp = os.path.join(udir, fn)
        if os.path.isfile(fp):
            st = os.stat(fp)
            out.append({
                "filename": fn,
                "size": st.st_size,
                "mtime": int(st.st_mtime),
            })
    return out


async def save_user_photo(user_id: str, raw_bytes: bytes) -> Dict[str, Any]:
    uid = _safe_user_id(user_id)
    if not uid:
        raise ValueError("Invalid user_id")
    if not raw_bytes:
        raise ValueError("Empty image")

    udir = os.path.join(USER_PHOTOS_DIR, uid)
    os.makedirs(udir, exist_ok=True)
    existing = list_user_photos(uid)
    if len(existing) >= MAX_USER_PHOTOS:
        oldest = sorted(existing, key=lambda x: x["mtime"])[0]
        try:
            os.remove(os.path.join(udir, oldest["filename"]))
        except Exception:
            pass

    jpeg_bytes = await resize_image_jpeg(raw_bytes, max_dim=512, quality=4)
    fname = f"ref_{int(time.time() * 1000)}.jpg"
    fpath = os.path.join(udir, fname)
    with open(fpath, "wb") as f:
        f.write(jpeg_bytes)
    return {"filename": fname, "size": len(jpeg_bytes), "mtime": int(time.time())}


def get_user_photo_path(user_id: str, filename: str) -> Optional[str]:
    uid = _safe_user_id(user_id)
    safe_fn = os.path.basename((filename or "").strip())
    if not uid or not safe_fn:
        return None
    fpath = os.path.join(USER_PHOTOS_DIR, uid, safe_fn)
    return fpath if os.path.isfile(fpath) else None


def delete_user_photo(user_id: str, filename: str) -> bool:
    fpath = get_user_photo_path(user_id, filename)
    if not fpath:
        return False
    try:
        os.remove(fpath)
        return True
    except Exception:
        return False


def load_all_user_reference_photos(db: Any, max_per_user: int = 2) -> List[Tuple[str, str, bytes]]:
    """Возвращает [(user_name, user_id, jpeg_bytes), ...] для всех активных пользователей с загруженными фото."""
    if not db:
        return []
    out: List[Tuple[str, str, bytes]] = []
    try:
        users = db.list_users(active_only=True)
    except Exception:
        return []
    for u in users:
        uid = _safe_user_id(u.get("id", ""))
        uname = (u.get("name") or uid).strip()
        if not uid:
            continue
        photos = list_user_photos(uid)[:max_per_user]
        for p in photos:
            fp = get_user_photo_path(uid, p["filename"])
            if fp:
                try:
                    data = open(fp, "rb").read()
                    if data:
                        out.append((uname, uid, data))
                except Exception:
                    pass
    return out
