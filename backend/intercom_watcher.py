from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger("intercom_watcher")

YUNET_W = 640
YUNET_H = 640
STRIDES = (8, 16, 32)
SFACE_MODEL_NAME = "face_recognition_sface_2021dec.onnx"
SFACE_MODEL_URL = "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx"
SFACE_MODEL_DIR = (
    "/data/models"
    if os.path.exists("/data")
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")
)
INTERCOM_DEBUG_DIR = (
    "/data/intercom_debug"
    if os.path.exists("/data")
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), "intercom_debug")
)


def _save_debug_jpeg(jpeg_bytes: bytes, tag: str) -> Optional[str]:
    """Сохраняет отладочный JPEG в кольцевой буфер (макс. 30 файлов)."""
    if not jpeg_bytes:
        return None
    try:
        os.makedirs(INTERCOM_DEBUG_DIR, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        safe_tag = re.sub(r"[^a-zA-Z0-9_.-]", "_", tag)[:48]
        fpath = os.path.join(INTERCOM_DEBUG_DIR, f"{ts}_{safe_tag}.jpg")
        with open(fpath, "wb") as f:
            f.write(jpeg_bytes)
        files = sorted(
            (os.path.join(INTERCOM_DEBUG_DIR, fn) for fn in os.listdir(INTERCOM_DEBUG_DIR) if fn.endswith(".jpg")),
            key=os.path.getmtime,
        )
        for old in files[:-30]:
            try:
                os.remove(old)
            except Exception:
                pass
        return fpath
    except Exception as e:
        logger.debug(f"[INTERCOM] Debug save failed: {e}")
        return None


def _default_yunet_path() -> str:
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "models",
        "face_detection_yunet_2023mar.onnx",
    )


class YuNetFaceDetector:
    """Локальный ONNX-детектор лиц YuNet (640x384 BGR) с декодером на numpy."""

    def __init__(self, model_path: Optional[str] = None):
        self.model_path = model_path or _default_yunet_path()
        self.session = None
        self.input_name = "input"
        self.input_w = YUNET_W
        self.input_h = YUNET_H
        self.ready = False
        self.error = ""
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.model_path):
            self.error = f"Model not found: {self.model_path}"
            logger.warning(f"[INTERCOM] {self.error}")
            return
        try:
            import onnxruntime as ort

            so = ort.SessionOptions()
            so.intra_op_num_threads = 2
            so.inter_op_num_threads = 1
            self.session = ort.InferenceSession(
                self.model_path,
                sess_options=so,
                providers=["CPUExecutionProvider"],
            )
            inp_meta = self.session.get_inputs()[0]
            self.input_name = inp_meta.name
            inp_shape = getattr(inp_meta, "shape", None) or []
            if len(inp_shape) >= 4:
                if isinstance(inp_shape[2], int) and inp_shape[2] > 0:
                    self.input_h = int(inp_shape[2])
                if isinstance(inp_shape[3], int) and inp_shape[3] > 0:
                    self.input_w = int(inp_shape[3])
            self.ready = True
            logger.info(f"[INTERCOM] YuNet ONNX loaded: {os.path.basename(self.model_path)} input={inp_shape}")
        except Exception as e:
            self.error = str(e)
            logger.warning(f"[INTERCOM] Failed to load YuNet ONNX ({e}), will use motion fallback")

    def detect(self, bgr: np.ndarray, score_thr: float = 0.65, nms_thr: float = 0.3) -> List[Tuple[float, float, float, float, float]]:
        return [item[:5] for item in self.detect_with_kps(bgr, score_thr=score_thr, nms_thr=nms_thr)]

    def detect_with_kps(
        self, bgr: np.ndarray, score_thr: float = 0.65, nms_thr: float = 0.3
    ) -> List[Tuple[float, float, float, float, float, Optional[np.ndarray]]]:
        if not self.ready or self.session is None:
            return []
        inp = np.transpose(bgr.astype(np.float32), (2, 0, 1))[None, ...]  # (1, 3, H, W)
        outputs = self.session.run(None, {self.input_name: inp})
        # YuNet outputs: cls_8, cls_16, cls_32, obj_8, obj_16, obj_32, bbox_8, bbox_16, bbox_32, [kps_8, kps_16, kps_32]
        cls_list = outputs[0:3]
        obj_list = outputs[3:6]
        bbox_list = outputs[6:9]
        kps_list = outputs[9:12] if len(outputs) >= 12 else None

        boxes_all = []
        scores_all = []
        kps_all = []
        for idx, stride in enumerate(STRIDES):
            cls_v = np.clip(cls_list[idx].reshape(-1), 0.0, 1.0)
            obj_v = np.clip(obj_list[idx].reshape(-1), 0.0, 1.0)
            scores = np.sqrt(cls_v * obj_v)
            mask = scores >= score_thr
            if not np.any(mask):
                continue

            cols = self.input_w // stride
            rows = self.input_h // stride
            gy, gx = np.meshgrid(np.arange(rows, dtype=np.float32), np.arange(cols, dtype=np.float32), indexing="ij")
            grid_x = gx.reshape(-1)[mask]
            grid_y = gy.reshape(-1)[mask]

            bb = bbox_list[idx].reshape(-1, 4)[mask]
            cx = (grid_x + bb[:, 0]) * stride
            cy = (grid_y + bb[:, 1]) * stride
            bw = np.exp(np.clip(bb[:, 2], -10.0, 10.0)) * stride
            bh = np.exp(np.clip(bb[:, 3], -10.0, 10.0)) * stride

            x1 = np.clip(cx - bw * 0.5, 0.0, float(self.input_w))
            y1 = np.clip(cy - bh * 0.5, 0.0, float(self.input_h))
            x2 = np.clip(cx + bw * 0.5, 0.0, float(self.input_w))
            y2 = np.clip(cy + bh * 0.5, 0.0, float(self.input_h))

            boxes_all.append(np.stack([x1, y1, x2, y2], axis=1))
            scores_all.append(scores[mask])
            if kps_list is not None:
                kp_raw = kps_list[idx].reshape(-1, 10)[mask]
                kp_pts = np.empty((kp_raw.shape[0], 5, 2), dtype=np.float32)
                for j in range(5):
                    kp_pts[:, j, 0] = (grid_x + kp_raw[:, 2 * j]) * stride
                    kp_pts[:, j, 1] = (grid_y + kp_raw[:, 2 * j + 1]) * stride
                kps_all.append(kp_pts)

        if not boxes_all:
            return []

        boxes = np.concatenate(boxes_all, axis=0)
        scores = np.concatenate(scores_all, axis=0)
        kps_cat = np.concatenate(kps_all, axis=0) if kps_all else None
        order = np.argsort(-scores)
        keep: List[Tuple[float, float, float, float, float, Optional[np.ndarray]]] = []

        while order.size > 0:
            i = int(order[0])
            b = boxes[i]
            kp_i = kps_cat[i] if kps_cat is not None else None
            keep.append((float(b[0]), float(b[1]), float(b[2]), float(b[3]), float(scores[i]), kp_i))
            if order.size == 1:
                break
            rest = boxes[order[1:]]
            xx1 = np.maximum(b[0], rest[:, 0])
            yy1 = np.maximum(b[1], rest[:, 1])
            xx2 = np.minimum(b[2], rest[:, 2])
            yy2 = np.minimum(b[3], rest[:, 3])
            inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
            area_i = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
            area_r = np.maximum(1e-6, (rest[:, 2] - rest[:, 0]) * (rest[:, 3] - rest[:, 1]))
            iou = inter / (area_i + area_r - inter)
            order = order[1:][iou <= nms_thr]

        return keep


def enhance_face_crop_bgr(bgr: np.ndarray, box: Tuple[float, float, float, float, float]) -> np.ndarray:
    """Вырезает лицо с запасом 1.8x и осветляет тени (gamma + contrast stretch) против зимнего контрового света."""
    h, w, _ = bgr.shape
    x1, y1, x2, y2, _ = box
    bw = max(16.0, x2 - x1)
    bh = max(16.0, y2 - y1)
    cx = (x1 + x2) * 0.5
    cy = (y1 + y2) * 0.5
    half_w = bw * 0.9
    half_h = bh * 0.9

    ix1 = max(0, int(round(cx - half_w)))
    iy1 = max(0, int(round(cy - half_h)))
    ix2 = min(w, int(round(cx + half_w)))
    iy2 = min(h, int(round(cy + half_h)))
    crop = bgr[iy1:iy2, ix1:ix2].astype(np.float32) / 255.0
    if crop.size == 0:
        return bgr

    # Поднимаем тени (gamma=0.68) и растягиваем контраст 2..98 перцентиль
    crop = np.power(np.clip(crop, 0.0, 1.0), 0.68)
    lo = float(np.percentile(crop, 2))
    hi = float(np.percentile(crop, 98))
    if hi - lo > 0.05:
        crop = np.clip((crop - lo) / (hi - lo), 0.0, 1.0)
    return (crop * 255.0).astype(np.uint8)


async def bgr_to_jpeg(bgr: np.ndarray, quality: int = 4) -> bytes:
    """Кодирует BGR-массив в JPEG через ffmpeg."""
    h, w, _ = bgr.shape
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-loglevel", "error",
        "-f", "rawvideo",
        "-pix_fmt", "bgr24",
        "-s", f"{w}x{h}",
        "-i", "pipe:0",
        "-q:v", str(quality),
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(input=bgr.tobytes()), timeout=8.0)
        return out or b""
    except (asyncio.TimeoutError, Exception) as exc:
        if proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
        logger.warning(f"[INTERCOM] bgr_to_jpeg failed ({type(exc).__name__}): {exc!r}")
        return b""


def _parse_json_safe(text: str) -> Dict[str, Any]:
    raw = (text or "").strip()
    m = re.search(r"\{[\s\S]*\}", raw)
    if m:
        raw = m.group(0)
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_SFACE_REF_PTS = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    dtype=np.float32,
)


def align_face_112_bgr(
    bgr: np.ndarray,
    kps: Optional[np.ndarray],
    box: Tuple[float, float, float, float, float],
) -> np.ndarray:
    """Выравнивает лицо в 112x112 BGR для SFace (Umeyama 5-point similarity + bilinear в NumPy)."""
    h, w, _ = bgr.shape
    if kps is not None and isinstance(kps, np.ndarray) and kps.shape == (5, 2):
        src = kps.astype(np.float32)
        dst = _SFACE_REF_PTS
        src_mean = src.mean(axis=0)
        dst_mean = dst.mean(axis=0)
        src_c = src - src_mean
        dst_c = dst - dst_mean
        src_var = float(np.mean(np.sum(src_c ** 2, axis=1)))
        if src_var > 1e-6:
            cov = (dst_c.T @ src_c) / 5.0
            U, S, Vt = np.linalg.svd(cov)
            d = np.ones(2, dtype=np.float32)
            if np.linalg.det(U) * np.linalg.det(Vt) < 0:
                d[1] = -1.0
            R = U @ np.diag(d) @ Vt
            scale = float(np.sum(S * d)) / src_var
            M = np.zeros((2, 3), dtype=np.float32)
            M[:, :2] = scale * R
            M[:, 2] = dst_mean - (scale * R) @ src_mean

            # Обратное отображение dst (112x112) -> src (w x h)
            A_inv = np.linalg.inv(M[:, :2])
            b_inv = -A_inv @ M[:, 2]
            gy, gx = np.meshgrid(np.arange(112, dtype=np.float32), np.arange(112, dtype=np.float32), indexing="ij")
            sx = A_inv[0, 0] * gx + A_inv[0, 1] * gy + b_inv[0]
            sy = A_inv[1, 0] * gx + A_inv[1, 1] * gy + b_inv[1]

            x0 = np.floor(sx).astype(np.int32)
            y0 = np.floor(sy).astype(np.int32)
            dx = (sx - x0)[..., None]
            dy = (sy - y0)[..., None]

            x0c = np.clip(x0, 0, w - 1)
            x1c = np.clip(x0 + 1, 0, w - 1)
            y0c = np.clip(y0, 0, h - 1)
            y1c = np.clip(y0 + 1, 0, h - 1)

            c00 = bgr[y0c, x0c].astype(np.float32)
            c10 = bgr[y0c, x1c].astype(np.float32)
            c01 = bgr[y1c, x0c].astype(np.float32)
            c11 = bgr[y1c, x1c].astype(np.float32)
            out = (c00 * (1.0 - dx) * (1.0 - dy) + c10 * dx * (1.0 - dy) + c01 * (1.0 - dx) * dy + c11 * dx * dy)
            return np.clip(out, 0.0, 255.0).astype(np.uint8)

    # Fallback: кроп по bbox с запасом 1.2x и билинейный ресайз в 112x112
    x1, y1, x2, y2, _ = box
    bw = max(16.0, x2 - x1)
    bh = max(16.0, y2 - y1)
    cx, cy = (x1 + x2) * 0.5, (y1 + y2) * 0.5
    ix1 = max(0, int(round(cx - bw * 0.6)))
    iy1 = max(0, int(round(cy - bh * 0.6)))
    ix2 = min(w, int(round(cx + bw * 0.6)))
    iy2 = min(h, int(round(cy + bh * 0.6)))
    crop = bgr[iy1:iy2, ix1:ix2]
    if crop.size == 0:
        crop = bgr
    ch, cw, _ = crop.shape
    ys = np.linspace(0, ch - 1, 112, dtype=np.float32)
    xs = np.linspace(0, cw - 1, 112, dtype=np.float32)
    gy, gx = np.meshgrid(ys, xs, indexing="ij")
    x0 = np.floor(gx).astype(np.int32)
    y0 = np.floor(gy).astype(np.int32)
    x1c = np.clip(x0 + 1, 0, cw - 1)
    y1c = np.clip(y0 + 1, 0, ch - 1)
    dx = (gx - x0)[..., None]
    dy = (gy - y0)[..., None]
    out = (
        crop[y0, x0].astype(np.float32) * (1.0 - dx) * (1.0 - dy)
        + crop[y0, x1c].astype(np.float32) * dx * (1.0 - dy)
        + crop[y1c, x0].astype(np.float32) * (1.0 - dx) * dy
        + crop[y1c, x1c].astype(np.float32) * dx * dy
    )
    return np.clip(out, 0.0, 255.0).astype(np.uint8)


async def jpeg_to_bgr(jpeg_bytes: bytes, w: int = 640, h: int = 640) -> Optional[np.ndarray]:
    """Декодирует JPEG в BGR (w x h) через ffmpeg."""
    if not jpeg_bytes:
        return None
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-loglevel", "error",
        "-i", "pipe:0",
        "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
        "-f", "rawvideo",
        "-pix_fmt", "bgr24",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await asyncio.wait_for(proc.communicate(input=jpeg_bytes), timeout=8.0)
    expected = w * h * 3
    if not out or len(out) < expected:
        return None
    return np.frombuffer(out[:expected], dtype=np.uint8).reshape((h, w, 3)).copy()


class SFaceRecognizer:
    """Локальный ONNX-распознаватель лиц SFace (112x112 BGR -> 128-d L2-эмбеддинг)."""

    def __init__(self, model_path: Optional[str] = None):
        self.model_path = model_path or os.path.join(SFACE_MODEL_DIR, SFACE_MODEL_NAME)
        self.session = None
        self.input_name = "data"
        self.ready = False
        self.error = ""
        self._ref_embeddings: Dict[str, List[np.ndarray]] = {}
        self._ref_cache_keys: set = set()
        self._load_lock = asyncio.Lock()

    @property
    def ref_count(self) -> int:
        return sum(len(v) for v in self._ref_embeddings.values())

    def _load_sync(self) -> None:
        if not os.path.exists(self.model_path) or os.path.getsize(self.model_path) < 1_000_000:
            return
        try:
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = 2
            so.inter_op_num_threads = 1
            self.session = ort.InferenceSession(
                self.model_path,
                sess_options=so,
                providers=["CPUExecutionProvider"],
            )
            self.input_name = self.session.get_inputs()[0].name
            self.ready = True
            self.error = ""
            logger.info(f"[INTERCOM] SFace ONNX loaded: {os.path.basename(self.model_path)}")
        except Exception as e:
            self.error = str(e)
            logger.warning(f"[INTERCOM] Failed to load SFace ONNX: {e}")

    async def ensure_model(self) -> bool:
        if self.ready and self.session is not None:
            return True
        async with self._load_lock:
            if self.ready and self.session is not None:
                return True
            self._load_sync()
            if self.ready:
                return True
            os.makedirs(os.path.dirname(self.model_path), exist_ok=True)
            tmp_path = self.model_path + ".tmp"
            try:
                import aiohttp
                logger.info(f"[INTERCOM] Downloading SFace ONNX -> {self.model_path} ...")
                async with aiohttp.ClientSession() as sess:
                    async with sess.get(SFACE_MODEL_URL, timeout=aiohttp.ClientTimeout(total=120)) as resp:
                        if resp.status != 200:
                            self.error = f"HTTP {resp.status}"
                            logger.warning(f"[INTERCOM] SFace download failed: {self.error}")
                            return False
                        with open(tmp_path, "wb") as f:
                            async for chunk in resp.content.iter_chunked(65536):
                                f.write(chunk)
                os.replace(tmp_path, self.model_path)
                self._load_sync()
                return self.ready
            except Exception as e:
                self.error = str(e)
                logger.warning(f"[INTERCOM] SFace download error: {e}")
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass
                return False

    def get_embedding(self, face_112_bgr: np.ndarray) -> Optional[np.ndarray]:
        if not self.ready or self.session is None:
            return None
        inp = np.transpose(face_112_bgr.astype(np.float32), (2, 0, 1))[None, ...]
        out = self.session.run(None, {self.input_name: inp})[0]
        emb = out.reshape(-1).astype(np.float32)
        norm = float(np.linalg.norm(emb))
        if norm < 1e-6:
            return None
        return emb / norm

    async def sync_reference_embeddings(self, db: Any, yunet: YuNetFaceDetector) -> int:
        if not self.ready or not yunet.ready:
            return self.ref_count
        import hashlib
        from media_utils import load_all_user_reference_photos
        refs = load_all_user_reference_photos(db, max_per_user=3)
        new_keys = set()
        for uname, _uid, rbytes in refs:
            h = hashlib.sha1(rbytes[:4096]).hexdigest()[:12]
            new_keys.add((uname, len(rbytes), h))
        if new_keys == self._ref_cache_keys and self.ref_count > 0:
            return self.ref_count

        built: Dict[str, List[np.ndarray]] = {}
        for uname, _uid, rbytes in refs:
            bgr = await jpeg_to_bgr(rbytes, YUNET_W, YUNET_H)
            if bgr is None:
                continue
            dets = await asyncio.to_thread(yunet.detect_with_kps, bgr, 0.45, 0.3)
            if not dets:
                continue
            best = max(dets, key=lambda d: (d[2] - d[0]) * (d[3] - d[1]))
            face_112 = align_face_112_bgr(bgr, best[5], best[:5])
            emb = await asyncio.to_thread(self.get_embedding, face_112)
            if emb is not None:
                built.setdefault(uname, []).append(emb)
        self._ref_embeddings = built
        self._ref_cache_keys = new_keys
        logger.info(f"[INTERCOM] SFace synced {self.ref_count} reference face(s) for {list(built.keys())}")
        return self.ref_count

    def match(self, face_112_bgr: np.ndarray, target_person: str = "") -> Tuple[str, float]:
        if not self.ready or not self._ref_embeddings:
            return "", 0.0
        emb = self.get_embedding(face_112_bgr)
        if emb is None:
            return "", 0.0
        tp = (target_person or "").strip().lower()
        best_name = ""
        best_score = -1.0
        for uname, embs in self._ref_embeddings.items():
            if tp and tp not in uname.lower():
                continue
            for ref in embs:
                sc = float(np.dot(emb, ref))
                if sc > best_score:
                    best_score = sc
                    best_name = uname
        return best_name, max(0.0, best_score)


from watchers_base import PersistentWatcherBase


AUTO_WATCH_MODES = ("off", "on_leave_30m", "while_away", "always")


def normalize_auto_watch_mode(options: Optional[Dict[str, Any]]) -> str:
    opts = options or {}
    raw = str(opts.get("intercom_auto_watch_mode") or "").strip().lower()
    if raw in AUTO_WATCH_MODES:
        return raw
    if bool(opts.get("intercom_auto_watch_on_leave", False)):
        return "on_leave_30m"
    return "off"


class IntercomWatcher(PersistentWatcherBase):
    """Фоновый вотчер домофона: живой HLS -> YuNet локально -> Gemini верификация -> открытие + фото-отчёт."""

    kv_key = "intercom_active_watch"

    def __init__(self):
        super().__init__()
        self.detector = YuNetFaceDetector()
        self.sface = SFaceRecognizer()
        self._task: Optional[asyncio.Task] = None
        self._gemini_task: Optional[asyncio.Task] = None
        self._gemini_opened: bool = False
        self.state: str = "idle"  # idle | waiting_delay | watching
        self.started_at: float = 0.0
        self.expires_at: float = 0.0
        self.delay_until: float = 0.0
        self.target_person: str = ""
        self.dry_run: bool = False
        self.debug_tg: bool = False
        self.continuous: bool = False
        self.auto_started: bool = False
        self._post_open_cooldown_until: float = 0.0
        self.notify_target: str = "denis"
        self.stats: Dict[str, Any] = {
            "frames": 0,
            "faces_detected": 0,
            "near_misses": 0,
            "max_face_pct": 0.0,
            "max_yunet_score": 0.0,
            "sface_checks": 0,
            "max_sface_cos": 0.0,
            "last_sface": "",
            "gemini_checks": 0,
            "stream_source": "",
            "stream_errors": 0,
            "last_event": "",
        }
        self._ffmpeg_proc: Optional[asyncio.subprocess.Process] = None
        self._stream_reload_requested: bool = False
        self._ha_api = None
        self._active_cfg: Dict[str, Any] = {}
        self.ring_sensor_entity: str = "sensor.pixel_9_last_notification"
        self._last_ring_ts: float = 0.0
        self._last_ring_updated: str = ""

    def apply_config_update(self, options: Dict[str, Any]) -> None:
        """Hot-reloads intercom settings into a running watcher without stopping it."""
        new_cfg = self.get_config(options)
        old_cfg = dict(self._active_cfg or {})
        self._active_cfg = dict(new_cfg)
        self.ring_sensor_entity = new_cfg["intercom_ring_sensor"]
        if self.state != "idle":
            self.dry_run = new_cfg["intercom_dry_run"]
            self.debug_tg = new_cfg["intercom_debug_tg"]
            if (
                old_cfg
                and (
                    old_cfg.get("intercom_camera_entity") != new_cfg.get("intercom_camera_entity")
                    or old_cfg.get("intercom_fps") != new_cfg.get("intercom_fps")
                )
            ):
                self._stream_reload_requested = True
                if self._ffmpeg_proc and self._ffmpeg_proc.returncode is None:
                    try:
                        self._ffmpeg_proc.kill()
                    except Exception:
                        pass
            logger.info(
                f"[INTERCOM] Live config updated: sface_thr={new_cfg['intercom_sface_threshold']}, "
                f"min_face={new_cfg['intercom_min_face_pct']}%, yunet={new_cfg['intercom_yunet_score']}, "
                f"gemini={new_cfg['intercom_require_gemini']}, dry_run={self.dry_run}"
            )

    def get_config(self, options: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "intercom_camera_entity": str(options.get("intercom_camera_entity") or "camera.251_vol_nyj_11").strip(),
            "intercom_switch_entity": str(options.get("intercom_switch_entity") or "switch.251_vol_nyj_11").strip(),
            "intercom_min_face_pct": float(options.get("intercom_min_face_pct") or 9.5),
            "intercom_yunet_score": float(options.get("intercom_yunet_score") or 0.72),
            "intercom_gemini_confidence": float(options.get("intercom_gemini_confidence") or 0.90),
            "intercom_fps": float(options.get("intercom_fps") or 1.5),
            "intercom_debug_tg": bool(options.get("intercom_debug_tg", False)),
            "intercom_dry_run": bool(options.get("intercom_dry_run", False)),
            "intercom_ring_sensor": str(options.get("intercom_ring_sensor") or "sensor.pixel_9_last_notification").strip(),
            "intercom_open_on_ring": bool(options.get("intercom_open_on_ring", False)),
            "intercom_auto_watch_mode": normalize_auto_watch_mode(options),
            "intercom_require_gemini": bool(options.get("intercom_require_gemini", True)),
            "intercom_sface_threshold": float(options.get("intercom_sface_threshold") or 0.38),
        }

    def get_status(self, options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        now = time.time()
        rem_s = max(0, int(self.expires_at - now)) if self.state != "idle" else 0
        delay_rem_s = max(0, int(self.delay_until - now)) if self.state == "waiting_delay" else 0
        res: Dict[str, Any] = {
            "state": self.state,
            "active": self.state != "idle",
            "remaining_seconds": rem_s,
            "delay_remaining_seconds": delay_rem_s,
            "target_person": self.target_person or "любой жилец",
            "dry_run": self.dry_run,
            "debug_tg": self.debug_tg,
            "continuous": self.continuous,
            "auto_started": self.auto_started,
            "yunet_ready": self.detector.ready,
            "yunet_error": self.detector.error,
            "sface_ready": self.sface.ready,
            "sface_refs": self.sface.ref_count,
            "stats": dict(self.stats),
        }
        if options is not None:
            res["config"] = self.get_config(options)
        return res

    async def stop(self, reason: str = "stopped") -> Dict[str, Any]:
        if self._gemini_task and not self._gemini_task.done():
            self._gemini_task.cancel()
            try:
                await self._gemini_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._gemini_task = None
        self._gemini_opened = False
        if self._ffmpeg_proc and self._ffmpeg_proc.returncode is None:
            try:
                self._ffmpeg_proc.kill()
            except Exception:
                pass
            self._ffmpeg_proc = None
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._task = None
        self.state = "idle"
        self.stats["last_event"] = reason
        if reason != "restarted":
            self._clear_persisted_state()
        logger.info(f"[INTERCOM] Watcher stopped ({reason})")
        return self.get_status()

    def _save_persisted_state(self) -> None:
        self.save_persisted_state(
            {
                "expires_at": self.expires_at,
                "delay_until": self.delay_until,
                "target_person": self.target_person,
                "dry_run": self.dry_run,
                "debug_tg": self.debug_tg,
                "continuous": self.continuous,
                "auto_started": self.auto_started,
                "notify_target": self.notify_target,
            }
        )

    def _clear_persisted_state(self) -> None:
        self.clear_persisted_state()

    async def restore_if_active(self, ha_api, options: Dict[str, Any]) -> bool:
        saved = self.load_persisted_state()
        if not isinstance(saved, dict):
            return False
        now = time.time()
        exp = float(saved.get("expires_at") or 0.0)
        del_u = float(saved.get("delay_until") or 0.0)
        is_cont = bool(saved.get("continuous", False))
        is_auto = bool(saved.get("auto_started", False))
        if not is_cont and exp <= now + 10.0:
            self._clear_persisted_state()
            return False
        rem_delay = max(0.0, del_u - now)
        rem_dur_m = 60.0 if is_cont else max(1.0, (exp - max(now, del_u)) / 60.0)
        await self.start(
            ha_api,
            options,
            duration_minutes=rem_dur_m,
            delay_seconds=rem_delay,
            target_person=str(saved.get("target_person") or ""),
            dry_run=saved.get("dry_run"),
            debug_tg=saved.get("debug_tg"),
            notify_target=str(saved.get("notify_target") or "denis"),
            continuous=is_cont,
            auto_started=is_auto,
        )
        if not is_cont:
            self.expires_at = exp
            self._save_persisted_state()
        logger.info(
            f"[INTERCOM] Restored active watch after restart (continuous={is_cont}, rem={'inf' if is_cont else f'{int(exp - now)}s'})"
        )
        return True

    async def start(
        self,
        ha_api,
        options: Dict[str, Any],
        duration_minutes: float = 15.0,
        delay_seconds: float = 0.0,
        target_person: str = "",
        dry_run: Optional[bool] = None,
        debug_tg: Optional[bool] = None,
        notify_target: str = "denis",
        continuous: bool = False,
        auto_started: bool = False,
    ) -> Dict[str, Any]:
        await self.stop("restarted")
        cfg = self.get_config(options)
        dur_m = max(1.0, min(60.0, float(duration_minutes or 15.0)))
        del_s = max(0.0, min(300.0, float(delay_seconds or 0.0)))

        now = time.time()
        self.started_at = now
        self.delay_until = now + del_s
        self.expires_at = now + del_s + dur_m * 60.0
        self.target_person = (target_person or "").strip()
        self.dry_run = cfg["intercom_dry_run"] if dry_run is None else bool(dry_run)
        self.debug_tg = cfg["intercom_debug_tg"] if debug_tg is None else bool(debug_tg)
        self.continuous = bool(continuous)
        self.auto_started = bool(auto_started)
        self._post_open_cooldown_until = 0.0
        self._stream_reload_requested = False
        self.notify_target = (notify_target or "denis").strip() or "denis"
        self._ha_api = ha_api
        self._active_cfg = dict(cfg)
        self.ring_sensor_entity = cfg["intercom_ring_sensor"]
        self.stats = {
            "frames": 0,
            "faces_detected": 0,
            "near_misses": 0,
            "max_face_pct": 0.0,
            "max_yunet_score": 0.0,
            "sface_checks": 0,
            "max_sface_cos": 0.0,
            "last_sface": "",
            "gemini_checks": 0,
            "stream_source": "",
            "stream_errors": 0,
            "last_event": "started",
        }
        self.state = "waiting_delay" if del_s > 0 else "watching"

        self._task = asyncio.create_task(self._run_loop(ha_api, options, cfg))
        self._save_persisted_state()
        logger.info(
            f"[INTERCOM] Started: cam={cfg['intercom_camera_entity']} sw={cfg['intercom_switch_entity']} "
            f"dur={dur_m}m delay={del_s}s dry_run={self.dry_run} debug_tg={self.debug_tg}"
        )
        return self.get_status(options)

    async def reconcile_auto_watch(
        self,
        presence_proxy: Any,
        ha_api: Any,
        options: Dict[str, Any],
    ) -> bool:
        mode = normalize_auto_watch_mode(options)
        if not ha_api:
            return False
        anyone_away = bool(presence_proxy.is_anyone_away()) if presence_proxy else False
        if mode == "always":
            if self.state == "idle" or (not self.continuous and self.auto_started):
                logger.info("[INTERCOM] Auto-watch started (continuous 24/7 mode)")
                await self.start(
                    ha_api,
                    options,
                    duration_minutes=60.0,
                    delay_seconds=0.0,
                    target_person="",
                    notify_target="denis",
                    continuous=True,
                    auto_started=True,
                )
                return True
            return False
        if mode == "while_away":
            if anyone_away:
                if self.state == "idle" or (not self.continuous and self.auto_started):
                    logger.info("[INTERCOM] Auto-watch started (continuous while_away mode)")
                    await self.start(
                        ha_api,
                        options,
                        duration_minutes=60.0,
                        delay_seconds=0.0,
                        target_person="",
                        notify_target="denis",
                        continuous=True,
                        auto_started=True,
                    )
                    return True
                return False
            if self.state != "idle" and self.auto_started:
                await self.stop("all_home")
                return True
            return False
        if mode == "on_leave_30m":
            if not anyone_away and self.state != "idle" and self.auto_started:
                await self.stop("all_home")
                return True
            if self.state != "idle" and self.auto_started and self.continuous:
                await self.stop("mode_changed")
                return True
            return False
        if mode == "off":
            if self.state != "idle" and self.auto_started:
                await self.stop("mode_off")
                return True
            return False
        return False

    async def on_user_presence_changed(
        self,
        user: Dict[str, Any],
        new_state: str,
        old_state: str,
        presence_proxy: Any,
        ha_api: Any,
        options: Dict[str, Any],
    ) -> bool:
        mode = normalize_auto_watch_mode(options)
        if mode in ("always", "while_away", "off"):
            return await self.reconcile_auto_watch(presence_proxy, ha_api, options)
        if mode == "on_leave_30m":
            if old_state == "home" and new_state == "not_home":
                if not ha_api:
                    return False
                dur_m = 30.0
                uname = str(user.get("name") or user.get("id") or "жилец").strip()
                if self.state != "idle":
                    new_exp = time.time() + dur_m * 60.0
                    if new_exp > self.expires_at:
                        self.expires_at = new_exp
                        self._save_persisted_state()
                    logger.info(
                        f"[INTERCOM] Auto-watch extended ({dur_m:.0f}m): {uname} left home ({old_state} -> {new_state})"
                    )
                    return True
                logger.info(
                    f"[INTERCOM] Auto-watch started ({dur_m:.0f}m): {uname} left home ({old_state} -> {new_state})"
                )
                await self.start(
                    ha_api,
                    options,
                    duration_minutes=dur_m,
                    delay_seconds=0.0,
                    target_person="",
                    notify_target="denis",
                    continuous=False,
                    auto_started=True,
                )
                return True
            if new_state == "home":
                return await self.reconcile_auto_watch(presence_proxy, ha_api, options)
        return False

    async def on_ha_event(self, entity_id: str, new_state: Dict[str, Any]) -> None:
        if (
            self.state != "watching"
            or not self._ha_api
            or not self._active_cfg.get("intercom_open_on_ring", True)
            or entity_id != self.ring_sensor_entity
        ):
            return
        st_val = str(new_state.get("state") or "").strip()
        if st_val.lower() in ("", "unknown", "unavailable", "none"):
            return
        last_upd = str(new_state.get("last_updated") or "")
        now = time.time()
        if (last_upd and last_upd == self._last_ring_updated) or (now - self._last_ring_ts) < 5.0:
            return

        attrs = new_state.get("attributes") or {}
        pkg = str(attrs.get("package") or "").strip()
        title = str(attrs.get("android.title") or attrs.get("title") or "").strip()
        body = str(attrs.get("android.text") or st_val).strip()
        combined = f"{title} {body}".lower()

        if not (
            re.search(r"rt|key|domofon|intercom", pkg, re.I)
            or re.search(r"звон|вызов|домофон|вход|call|ring|intercom|двер", combined, re.I)
        ):
            return

        self._last_ring_ts = now
        self._last_ring_updated = last_upd
        logger.info(f"[INTERCOM] Ring event on {entity_id}: pkg={pkg!r} title={title!r} text={body!r}")

        snap = None
        try:
            snap = await self._ha_api.get_camera_snapshot(self._active_cfg["intercom_camera_entity"], timeout_s=2.5)
        except Exception:
            pass

        label = f"{title or pkg or 'домофон'}: {body}".strip(": ")
        if self.dry_run:
            await self._send_tg_notice(
                self._ha_api,
                f"🧪 [DRY RUN] Звонок в домофон ({label}), дверь НЕ открывал.",
                photo_bytes=snap,
            )
            return

        await self._ha_api.call_service(
            "switch", "turn_on", {"entity_id": self._active_cfg["intercom_switch_entity"]}
        )
        await self._send_tg_notice(
            self._ha_api,
            f"🔔 Позвонили в домофон ({label}) — открыл дверь!",
            photo_bytes=snap,
        )
        if self.continuous:
            self._post_open_cooldown_until = time.time() + 30.0
            logger.info("[INTERCOM] Continuous mode: opened by ring, cooldown 30s")
            return
        await self.stop("opened_by_ring")

    async def _send_tg_notice(self, ha_api, text: str, photo_bytes: Optional[bytes] = None) -> None:
        try:
            from db import db_singleton
            from plugins.telegram_bot import TelegramBotPlugin

            prov = db_singleton.get_provider("builtin.telegram_bot", mask_secrets=False)
            if photo_bytes:
                await TelegramBotPlugin.send_photo(
                    db=db_singleton,
                    provider=prov,
                    ha_api=ha_api,
                    target=self.notify_target,
                    photo_bytes=photo_bytes,
                    caption=text,
                    filename="intercom_match.jpg",
                )
            else:
                await TelegramBotPlugin.send_message(
                    db=db_singleton,
                    provider=prov,
                    ha_api=ha_api,
                    target=self.notify_target,
                    text=text,
                )
        except Exception as e:
            logger.warning(f"[INTERCOM] Telegram notify failed: {e}")

    async def _verify_with_gemini(
        self,
        full_bgr: np.ndarray,
        face_box: Tuple[float, float, float, float, float],
        options: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], bytes]:
        from google import genai
        from google.genai import types
        from db import db_singleton
        from media_utils import load_all_user_reference_photos
        from config import get_active_api_key

        crop_bgr = enhance_face_crop_bgr(full_bgr, face_box)
        full_jpg, crop_jpg = await asyncio.gather(
            bgr_to_jpeg(full_bgr, quality=4),
            bgr_to_jpeg(crop_bgr, quality=3),
        )

        refs = load_all_user_reference_photos(db_singleton, max_per_user=2)
        if self.target_person:
            tp = self.target_person.lower()
            filtered = [r for r in refs if tp in r[0].lower() or tp in r[1].lower()]
            if filtered:
                refs = filtered

        if not refs:
            return {"matched": False, "person": "", "confidence": 0.0, "reason": "Нет эталонных фото"}, crop_jpg

        api_key = get_active_api_key(str(options.get("gemini_api_key") or "").strip())
        if not api_key:
            return {"matched": False, "person": "", "confidence": 0.0, "reason": "Нет gemini_api_key"}, crop_jpg

        models_to_try: List[str] = []
        m_main = str(options.get("gemini_model") or "models/gemini-3.1-flash-live-preview").strip()
        m_fb = str(options.get("gemini_fallback_model") or "").strip()
        if m_main:
            models_to_try.append(m_main)
        if m_fb and m_fb not in models_to_try:
            models_to_try.append(m_fb)

        names: List[str] = []
        content_parts: List[Any] = []
        for uname, _uid, rbytes in refs:
            if uname not in names:
                names.append(uname)
            content_parts.append(types.Part.from_text(text=f"Эталонное фото жильца: {uname}"))
            content_parts.append(types.Part.from_bytes(data=rbytes, mime_type="image/jpeg"))

        content_parts.append(types.Part.from_text(text="Общий кадр с домофона:"))
        content_parts.append(types.Part.from_bytes(data=full_jpg, mime_type="image/jpeg"))
        content_parts.append(types.Part.from_text(text="Увеличенный кроп лица:"))
        content_parts.append(types.Part.from_bytes(data=crop_jpg, mime_type="image/jpeg"))

        prompt = (
            f"БЕЗОПАСНОСТЬ: это замок входной двери! По умолчанию считай, что перед дверью ЧУЖОЙ человек.\n"
            f"Эталонные жильцы: {', '.join(names)}.\n"
            f"Учти: камера уличная, с розовым ИК-оттенком и ярким фоном; человек может быть в шапке или капюшоне.\n"
            f"При малейших сомнениях — темнота, размытие, шапка/капюшон, неудачный ракурс, просто похожий типаж/борода/очки — отвечай СТРОГО «ЧУЖОЙ»!\n"
            f"Отвечай ОЧЕНЬ КОРОТКО. Только если на крупном кадре чётко видны глаза, нос, брови и овал лица и ты на 95%+ уверен, "
            f"что это именно один из жильцов, скажи строго: «СВОЙ <Имя> <процент>» (например: «СВОЙ Денис 95»).\n"
            f"Иначе — скажи строго: «ЧУЖОЙ <краткая причина>»."
        )
        content_parts.append(types.Part.from_text(text=prompt))

        from kernel import porfiriy_kernel_singleton

        live_res = await porfiriy_kernel_singleton.run_single_shot_live(
            parts=content_parts,
            options=options,
            collect_audio=False,
            collect_text=True,
            timeout_s=12.0,
        )
        transcript = live_res.get("text") or ""
        model_used = live_res.get("model_used") or ""
        last_err = live_res.get("error") or ""

        if not transcript:
            return {"matched": False, "person": "", "confidence": 0.0, "reason": last_err or "empty live transcript"}, crop_jpg

        up = transcript.upper()
        matched = False
        person = ""
        conf = 0.0
        if not any(neg in up for neg in ("ЧУЖОЙ", "НЕ ПОХОЖ", "НЕИЗВЕСТН", "НЕТ")):
            if "СВОЙ" in up:
                for nm in names:
                    if nm.lower() in transcript.lower():
                        person = nm
                        matched = True
                        break
                if matched:
                    m_pct = re.search(r"(\d{2,3})", transcript)
                    if m_pct:
                        conf = min(1.0, max(0.0, int(m_pct.group(1)) / 100.0))
                    else:
                        conf = 0.92

        logger.info(
            f"[INTERCOM] Live verify ({model_used}): transcript={transcript!r} -> matched={matched} person={person} conf={conf:.2f}"
        )
        return {"matched": matched, "person": person, "confidence": conf, "reason": transcript}, crop_jpg

    async def _run_loop(self, ha_api, options: Dict[str, Any], cfg: Dict[str, Any]) -> None:
        cam_eid = cfg["intercom_camera_entity"]
        sw_eid = cfg["intercom_switch_entity"]
        min_face_pct = cfg["intercom_min_face_pct"]
        yunet_thr = cfg["intercom_yunet_score"]
        min_conf = cfg["intercom_gemini_confidence"]
        fps = max(0.5, min(3.0, cfg["intercom_fps"]))

        try:
            while self.state == "waiting_delay" and time.time() < self.delay_until:
                await asyncio.sleep(1.0)
            if not self.continuous and time.time() >= self.expires_at:
                self.state = "idle"
                return

            self.state = "watching"
            try:
                from db import db_singleton
                if await self.sface.ensure_model():
                    await self.sface.sync_reference_embeddings(db_singleton, self.detector)
            except Exception as e_sf:
                logger.debug(f"[INTERCOM] SFace init skipped: {e_sf}")
            in_w = self.detector.input_w
            in_h = self.detector.input_h
            frame_bytes_len = in_w * in_h * 3
            last_gemini_ts = 0.0
            last_nearmiss_ts = 0.0
            gemini_window: List[float] = []
            hls_failures = 0
            direct_failures = 0
            prev_gray: Optional[np.ndarray] = None
            backoff_state: Dict[str, float] = {
                "consec_rejects": 0,
                "last_face_seen_ts": 0.0,
                "last_reject_h": 0.0,
                "last_reject_sc": 0.0,
            }
            self._gemini_opened = False
            best_cand: Dict[str, Any] = {
                "ts": 0.0, "score": -1.0, "bgr": None, "box": None, "face_h": 0.0, "face_sc": 0.0,
            }

            async def _read_latest_frame(stdout, nbytes: int, timeout: float = 10.0) -> bytes:
                raw_f = await asyncio.wait_for(stdout.readexactly(nbytes), timeout=timeout)
                buf = getattr(stdout, "_buffer", None)
                while buf is not None and len(buf) >= nbytes:
                    raw_f = await stdout.readexactly(nbytes)
                return raw_f

            crash_streak = 0
            while self.continuous or time.time() < self.expires_at:
              try:
                cur_cfg = self._active_cfg or cfg
                cam_eid = cur_cfg["intercom_camera_entity"]
                sw_eid = cur_cfg["intercom_switch_entity"]
                min_face_pct = cur_cfg["intercom_min_face_pct"]
                yunet_thr = cur_cfg["intercom_yunet_score"]
                min_conf = cur_cfg["intercom_gemini_confidence"]
                fps = max(0.5, min(4.0, cur_cfg["intercom_fps"]))
                self._stream_reload_requested = False
                stream_url = None
                is_direct = False
                if direct_failures < 2 and hasattr(ha_api, "get_direct_camera_stream_url"):
                    stream_url = await ha_api.get_direct_camera_stream_url(cam_eid)
                    if stream_url:
                        is_direct = True
                if not stream_url and hls_failures < 3:
                    stream_url = await ha_api.get_camera_stream_url(cam_eid)

                if stream_url:
                    self.stats["stream_source"] = "direct_mp4" if is_direct else "hls"
                    logger.info(
                        f"[INTERCOM] Stream connected via {'DIRECT MP4' if is_direct else 'HLS'} ({cam_eid})"
                    )
                    cmd = ["ffmpeg", "-loglevel", "error", "-fflags", "nobuffer+discardcorrupt", "-flags", "low_delay", "-probesize", "512000", "-analyzeduration", "500000"]
                    if not is_direct:
                        _ha_tok = getattr(ha_api, "supervisor_token", None) or getattr(ha_api, "fallback_token", "") or ""
                        cmd.extend(["-live_start_index", "-1", "-headers", f"Authorization: Bearer {_ha_tok}\r\n"])
                    cmd.extend([
                        "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3",
                        "-i", stream_url,
                        "-vf", f"fps={fps},scale={in_w}:{in_h}:force_original_aspect_ratio=decrease,pad={in_w}:{in_h}:(ow-iw)/2:(oh-ih)/2",
                        "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
                    ])
                    self._ffmpeg_proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    got_frame_in_stream = False
                    while self.continuous or time.time() < self.expires_at:
                        if self._stream_reload_requested:
                            self._stream_reload_requested = False
                            break
                        if self._gemini_opened:
                            if self._gemini_task and not self._gemini_task.done():
                                self._gemini_task.cancel()
                            if self.continuous:
                                self._gemini_opened = False
                                self._post_open_cooldown_until = time.time() + 30.0
                                logger.info("[INTERCOM] Continuous mode: door opened, cooldown 30s")
                                continue
                            logger.info("[INTERCOM] Watcher stopped (opened)")
                            self.state = "idle"
                            self._clear_persisted_state()
                            return
                        try:
                            raw = await _read_latest_frame(self._ffmpeg_proc.stdout, frame_bytes_len, timeout=10.0)
                            got_frame_in_stream = True
                            crash_streak = 0
                            if is_direct:
                                direct_failures = 0
                            else:
                                hls_failures = 0
                        except Exception:
                            break

                        if time.time() < self._post_open_cooldown_until:
                            continue

                        cur_cfg = self._active_cfg or cfg
                        sw_eid = cur_cfg["intercom_switch_entity"]
                        min_face_pct = cur_cfg["intercom_min_face_pct"]
                        yunet_thr = cur_cfg["intercom_yunet_score"]
                        min_conf = cur_cfg["intercom_gemini_confidence"]
                        bgr = np.frombuffer(raw, dtype=np.uint8).reshape((in_h, in_w, 3))
                        last_gemini_ts_ref = [last_gemini_ts]
                        last_nm_ref = [last_nearmiss_ts]
                        prev_gray_ref = [prev_gray]
                        opened = await self._process_frame(
                            bgr, ha_api, options, sw_eid, min_face_pct, yunet_thr, min_conf,
                            gemini_window, last_gemini_ts_ref, last_nm_ref, prev_gray_ref,
                            backoff_state, best_cand=best_cand,
                        )
                        last_gemini_ts = last_gemini_ts_ref[0]
                        last_nearmiss_ts = last_nm_ref[0]
                        prev_gray = prev_gray_ref[0]
                        if opened or self._gemini_opened:
                            if self._gemini_task and not self._gemini_task.done():
                                self._gemini_task.cancel()
                            if self.continuous:
                                self._gemini_opened = False
                                self._post_open_cooldown_until = time.time() + 30.0
                                logger.info("[INTERCOM] Continuous mode: door opened, cooldown 30s")
                                continue
                            logger.info("[INTERCOM] Watcher stopped (opened)")
                            self.state = "idle"
                            self._clear_persisted_state()
                            return

                    if self._ffmpeg_proc:
                        if self._ffmpeg_proc.returncode is None:
                            try:
                                self._ffmpeg_proc.kill()
                            except Exception:
                                pass
                        try:
                            err_b = await asyncio.wait_for(self._ffmpeg_proc.stderr.read(), timeout=1.0)
                            if err_b:
                                err_s = err_b.decode("utf-8", errors="ignore").strip()[:200]
                                if err_s:
                                    self.stats["stream_errors"] += 1
                                    logger.warning(f"[INTERCOM] ffmpeg stderr: {err_s}")
                        except Exception:
                            pass
                    self._ffmpeg_proc = None
                    if not got_frame_in_stream:
                        if is_direct:
                            direct_failures += 1
                        else:
                            hls_failures += 1
                    await asyncio.sleep(1.0)
                else:
                    # Fallback на snapshot
                    self.stats["stream_source"] = "snapshot"
                    snap = await ha_api.get_camera_snapshot(cam_eid, timeout_s=5.0)
                    if snap:
                        proc = await asyncio.create_subprocess_exec(
                            "ffmpeg", "-y", "-loglevel", "error", "-i", "pipe:0",
                            "-vf", f"scale={in_w}:{in_h}:force_original_aspect_ratio=decrease,pad={in_w}:{in_h}:(ow-iw)/2:(oh-ih)/2",
                            "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
                            stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        try:
                            raw, _ = await asyncio.wait_for(proc.communicate(input=snap), timeout=8.0)
                        except (asyncio.TimeoutError, Exception) as e_sn:
                            if proc.returncode is None:
                                try:
                                    proc.kill()
                                except Exception:
                                    pass
                                try:
                                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                                except Exception:
                                    pass
                            logger.warning(f"[INTERCOM] Snapshot ffmpeg failed ({type(e_sn).__name__}): {e_sn!r}")
                            raw = b""
                        if raw and len(raw) == frame_bytes_len:
                            crash_streak = 0
                            if time.time() < self._post_open_cooldown_until:
                                await asyncio.sleep(2.0)
                                continue
                            cur_cfg = self._active_cfg or cfg
                            sw_eid = cur_cfg["intercom_switch_entity"]
                            min_face_pct = cur_cfg["intercom_min_face_pct"]
                            yunet_thr = cur_cfg["intercom_yunet_score"]
                            min_conf = cur_cfg["intercom_gemini_confidence"]
                            bgr = np.frombuffer(raw, dtype=np.uint8).reshape((in_h, in_w, 3))
                            last_gemini_ts_ref = [last_gemini_ts]
                            last_nm_ref = [last_nearmiss_ts]
                            prev_gray_ref = [prev_gray]
                            opened = await self._process_frame(
                                bgr, ha_api, options, sw_eid, min_face_pct, yunet_thr, min_conf,
                                gemini_window, last_gemini_ts_ref, last_nm_ref, prev_gray_ref,
                                backoff_state,
                            )
                            last_gemini_ts = last_gemini_ts_ref[0]
                            last_nearmiss_ts = last_nm_ref[0]
                            prev_gray = prev_gray_ref[0]
                            if opened or self._gemini_opened:
                                if self.continuous:
                                    self._gemini_opened = False
                                    self._post_open_cooldown_until = time.time() + 30.0
                                    logger.info("[INTERCOM] Continuous mode: door opened, cooldown 30s")
                                    await asyncio.sleep(2.0)
                                    continue
                                logger.info("[INTERCOM] Watcher stopped (opened)")
                                self.state = "idle"
                                self._clear_persisted_state()
                                return
                    await asyncio.sleep(2.0)
              except asyncio.CancelledError:
                raise
              except Exception as e_iter:
                crash_streak += 1
                self.stats["stream_errors"] = int(self.stats.get("stream_errors", 0)) + 1
                self.stats["last_event"] = f"retry ({type(e_iter).__name__})"
                logger.exception(f"[INTERCOM] Watcher loop error ({type(e_iter).__name__}): {e_iter!r}")
                if self._ffmpeg_proc:
                    if self._ffmpeg_proc.returncode is None:
                        try:
                            self._ffmpeg_proc.kill()
                        except Exception:
                            pass
                    self._ffmpeg_proc = None
                await asyncio.sleep(min(15.0, 3.0 * crash_streak))

            self.state = "idle"
            self._clear_persisted_state()
            self.stats["last_event"] = "timeout"
            if self.debug_tg:
                await self._send_tg_notice(
                    ha_api,
                    f"🐛 [INTERCOM ИТОГ] Таймаут: кадров={self.stats['frames']} ({self.stats['stream_source'] or '-'}), "
                    f"макс.лицо={self.stats['max_face_pct']:.1f}% (YuNet {self.stats['max_yunet_score']:.2f}), "
                    f"near-miss={self.stats['near_misses']}, SFace={self.stats.get('sface_checks', 0)} (max={self.stats.get('max_sface_cos', 0.0):.2f}), проверок Gemini={self.stats['gemini_checks']}",
                )
            elif not self.auto_started and not self.continuous:
                await self._send_tg_notice(ha_api, "⏱ Ожидание у домофона завершено (таймер истёк).")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if self._ffmpeg_proc:
                if self._ffmpeg_proc.returncode is None:
                    try:
                        self._ffmpeg_proc.kill()
                    except Exception:
                        pass
                self._ffmpeg_proc = None
            logger.exception(f"[INTERCOM] Watcher crashed ({type(e).__name__}): {e!r}")
            self.state = "idle"
            self.stats["last_event"] = f"error ({type(e).__name__}): {e!r}"

    async def _process_frame(
        self,
        bgr: np.ndarray,
        ha_api,
        options: Dict[str, Any],
        sw_eid: str,
        min_face_pct: float,
        yunet_thr: float,
        min_conf: float,
        gemini_window: List[float],
        last_gemini_ts_ref: List[float],
        last_nm_ref: List[float],
        prev_gray_ref: List[Optional[np.ndarray]],
        backoff_state: Dict[str, float],
        best_cand: Optional[Dict[str, Any]] = None,
    ) -> bool:
        self.stats["frames"] += 1
        qualifying_box = None
        qualifying_kps = None
        best_nearmiss = None

        if self.detector.ready:
            det_thr = min(0.50, yunet_thr) if self.debug_tg else yunet_thr
            dets = await asyncio.to_thread(self.detector.detect_with_kps, bgr, det_thr)
            active_h = float(self.detector.input_w) * 9.0 / 16.0
            in_h_f = float(self.detector.input_h)
            for det in dets:
                x1, y1, x2, y2, sc, kps = det
                box = (x1, y1, x2, y2, sc)
                face_h_pct = (y2 - y1) / active_h * 100.0
                cy_norm = ((y1 + y2) * 0.5) / in_h_f
                if not (0.05 <= cy_norm <= 0.90):
                    continue
                if face_h_pct > self.stats["max_face_pct"]:
                    self.stats["max_face_pct"] = round(face_h_pct, 1)
                if sc > self.stats["max_yunet_score"]:
                    self.stats["max_yunet_score"] = round(sc, 2)
                if face_h_pct >= min_face_pct and sc >= yunet_thr:
                    qualifying_box = box
                    qualifying_kps = kps
                    break
                if self.debug_tg and face_h_pct >= 5.0 and sc >= 0.50 and best_nearmiss is None:
                    best_nearmiss = (box, face_h_pct, sc)
        else:
            # Простой motion fallback если ONNX недоступен
            gray = bgr.mean(axis=2)
            prev = prev_gray_ref[0]
            prev_gray_ref[0] = gray
            if prev is not None and float(np.mean(np.abs(gray - prev))) > 12.0:
                qualifying_box = (YUNET_W * 0.25, YUNET_H * 0.15, YUNET_W * 0.75, YUNET_H * 0.85, 0.5)

        now = time.time()
        if not qualifying_box:
            if (
                backoff_state["consec_rejects"] > 0
                and backoff_state["last_face_seen_ts"] > 0
                and (now - backoff_state["last_face_seen_ts"]) >= 2.0
            ):
                backoff_state["consec_rejects"] = 0
                backoff_state["last_reject_h"] = 0.0
                backoff_state["last_reject_sc"] = 0.0
            if best_nearmiss is not None and (now - last_nm_ref[0]) >= 3.0:
                last_nm_ref[0] = now
                self.stats["near_misses"] += 1
                _, nm_h, nm_sc = best_nearmiss
                logger.info(
                    f"[INTERCOM] Near-miss face: h={nm_h:.1f}% score={nm_sc:.2f} "
                    f"(need h>={min_face_pct}%, s>={yunet_thr})"
                )
                try:
                    nm_jpg = await bgr_to_jpeg(bgr, quality=4)
                    if nm_jpg:
                        _save_debug_jpeg(nm_jpg, f"nearmiss_h{nm_h:.1f}_s{nm_sc:.2f}")
                except Exception as e_nm:
                    logger.debug(f"[INTERCOM] Near-miss JPEG failed: {e_nm}")
            return False

        self.stats["faces_detected"] += 1
        face_h_pct = (qualifying_box[3] - qualifying_box[1]) / (float(self.detector.input_w) * 9.0 / 16.0) * 100.0
        face_sc = float(qualifying_box[4])
        if backoff_state["consec_rejects"] > 0 and (
            (backoff_state["last_face_seen_ts"] > 0 and (now - backoff_state["last_face_seen_ts"]) >= 2.0)
            or abs(face_h_pct - backoff_state["last_reject_h"]) >= 4.0
            or (face_sc - backoff_state["last_reject_sc"]) >= 0.10
        ):
            backoff_state["consec_rejects"] = 0
            backoff_state["last_reject_h"] = 0.0
            backoff_state["last_reject_sc"] = 0.0
        backoff_state["last_face_seen_ts"] = now

        active_cfg = self._active_cfg or options or {}
        sf_thr = float(active_cfg.get("intercom_sface_threshold") or 0.38)
        require_gemini = bool(active_cfg.get("intercom_require_gemini", True))
        sf_person = ""
        sf_score = 0.0
        if self.sface.ready and self.sface.ref_count > 0:
            face_112 = align_face_112_bgr(bgr, qualifying_kps, qualifying_box)
            sf_person, sf_score = await asyncio.to_thread(self.sface.match, face_112, self.target_person)
            self.stats["sface_checks"] = int(self.stats.get("sface_checks", 0)) + 1
            if sf_score > float(self.stats.get("max_sface_cos", 0.0)):
                self.stats["max_sface_cos"] = round(sf_score, 3)
            self.stats["last_sface"] = f"{sf_person or '?'} {sf_score:.2f}"
            if sf_score >= sf_thr:
                self.stats["last_event"] = f"SFace match {sf_person} cos={sf_score:.2f}"
                logger.info(f"[INTERCOM] SFace MATCH: person={sf_person} cos={sf_score:.3f} >= {sf_thr:.2f} (fast-path)")
                backoff_state["consec_rejects"] = 0
                if not self.dry_run:
                    await ha_api.call_service("switch", "turn_on", {"entity_id": sw_eid})
                    logger.info(f"[INTERCOM] OPENED {sw_eid} for {sf_person} via SFace (cos={sf_score:.2f}, face={face_h_pct:.1f}%)")
                crop_bgr = enhance_face_crop_bgr(bgr, qualifying_box)
                crop_jpg = await bgr_to_jpeg(crop_bgr, quality=3)
                if self.dry_run:
                    await self._send_tg_notice(
                        ha_api,
                        f"🧪 [DRY RUN] SFace узнал {sf_person or 'жильца'} у домофона (cos={sf_score:.2f}, лицо {face_h_pct:.1f}%), дверь НЕ открывал.",
                        photo_bytes=crop_jpg,
                    )
                    return True
                await self._send_tg_notice(
                    ha_api,
                    f"🔓 Открыл домофон для <b>{sf_person or 'жильца'}</b> (SFace cos={sf_score:.2f}, лицо {face_h_pct:.1f}%).",
                    photo_bytes=crop_jpg,
                )
                return True
            if not require_gemini:
                self.stats["last_event"] = f"SFace reject {sf_person} cos={sf_score:.2f}"
                if self.debug_tg and (now - last_nm_ref[0]) >= 3.0:
                    last_nm_ref[0] = now
                    logger.info(f"[INTERCOM] SFace reject: best={sf_person} cos={sf_score:.3f} < {sf_thr:.2f}")
                return False
            if sf_score < max(0.32, sf_thr - 0.08):
                self.stats["last_event"] = f"SFace pre-reject {sf_person} cos={sf_score:.2f}"
                if (now - last_nm_ref[0]) >= 3.0:
                    last_nm_ref[0] = now
                    logger.info(f"[INTERCOM] SFace pre-reject: best={sf_person} cos={sf_score:.3f} (skipping Gemini)")
                return False

        cooldown = 9.0 if backoff_state["consec_rejects"] >= 3 else 4.0
        if now - last_gemini_ts_ref[0] < cooldown:
            return False

        if self._gemini_task and not self._gemini_task.done():
            return False

        if best_cand is not None:
            if best_cand["ts"] == 0.0:
                best_cand.update({
                    "ts": now, "score": sf_score, "bgr": bgr.copy(),
                    "box": qualifying_box, "face_h": face_h_pct, "face_sc": face_sc,
                })
                return False
            if (sf_score > best_cand["score"]) or (sf_score == best_cand["score"] and face_h_pct > best_cand["face_h"]):
                best_cand.update({
                    "score": sf_score, "bgr": bgr.copy(),
                    "box": qualifying_box, "face_h": face_h_pct, "face_sc": face_sc,
                })
            if now - best_cand["ts"] < 0.5:
                return False
            cand_bgr = best_cand["bgr"]
            cand_box = best_cand["box"]
            cand_face_h = best_cand["face_h"]
            cand_face_sc = best_cand["face_sc"]
            cand_sf_score = float(best_cand["score"])
            best_cand.update({"ts": 0.0, "score": -1.0, "bgr": None, "box": None, "face_h": 0.0, "face_sc": 0.0})
        else:
            cand_bgr, cand_box, cand_face_h, cand_face_sc, cand_sf_score = bgr.copy(), qualifying_box, face_h_pct, face_sc, float(sf_score)

        gemini_window[:] = [t for t in gemini_window if now - t < 60.0]
        if len(gemini_window) >= 10:
            return False

        last_gemini_ts_ref[0] = now
        gemini_window.append(now)
        self.stats["gemini_checks"] += 1

        async def _bg_gemini_verify(c_bgr, c_box, c_h, c_sc, c_sf):
            try:
                parsed, crop_jpg = await self._verify_with_gemini(c_bgr, c_box, options)
                matched = bool(parsed.get("matched", False))
                person = str(parsed.get("person") or "").strip()
                try:
                    conf = float(parsed.get("confidence") or 0.0)
                except Exception:
                    conf = 0.0
                reason = str(parsed.get("reason") or "").strip()
                self.stats["last_event"] = f"face={c_h:.1f}% sf={c_sf:.2f} matched={matched} person={person} conf={conf:.2f}"
                logger.info(f"[INTERCOM] Gemini verify: {self.stats['last_event']} reason={reason}")
                if matched and conf >= min_conf:
                    backoff_state["consec_rejects"] = 0
                    if self.dry_run:
                        await self._send_tg_notice(
                            ha_api,
                            f"🧪 [DRY RUN] Узнал {person or 'жильца'} у домофона (Gemini {int(conf * 100)}%, SFace cos={c_sf:.2f}, лицо {c_h:.1f}%), дверь НЕ открывал.\n{reason}",
                            photo_bytes=crop_jpg,
                        )
                        return
                    await ha_api.call_service("switch", "turn_on", {"entity_id": sw_eid})
                    self._gemini_opened = True
                    logger.info(f"[INTERCOM] OPENED {sw_eid} for {person or 'жильца'} (Gemini conf={conf:.2f}, SFace cos={c_sf:.2f}, face={c_h:.1f}%)")
                    await self._send_tg_notice(
                        ha_api,
                        f"🔓 Узнал {person or 'жильца'} у домофона (Gemini {int(conf * 100)}%, SFace cos={c_sf:.2f}, лицо {c_h:.1f}%), открыл дверь!\n{reason}",
                        photo_bytes=crop_jpg,
                    )
                    return
                backoff_state["consec_rejects"] = int(backoff_state["consec_rejects"]) + 1
                backoff_state["last_reject_h"] = c_h
                backoff_state["last_reject_sc"] = c_sc
                if self.debug_tg:
                    _save_debug_jpeg(crop_jpg, f"gemini_m{int(matched)}_c{int(conf * 100)}")
                    await self._send_tg_notice(
                        ha_api,
                        f"🐛 [DEBUG] Лицо {c_h:.1f}% (YuNet {c_box[4]:.2f}, SFace {c_sf:.2f})\nmatched={matched}, person={person or '-'}, conf={conf:.2f}\n{reason}",
                        photo_bytes=crop_jpg,
                    )
            except asyncio.CancelledError:
                pass
            except Exception as e_bg:
                logger.warning(f"[INTERCOM] Background Gemini verify error: {e_bg}")

        self._gemini_task = asyncio.create_task(_bg_gemini_verify(cand_bgr, cand_box, cand_face_h, cand_face_sc, cand_sf_score))
        return False


intercom_watcher_singleton = IntercomWatcher()
