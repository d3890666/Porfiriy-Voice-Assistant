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
STREAM_W = 1280
STREAM_H = 720
STRIDES = (8, 16, 32)
SFACE_MODEL_NAME = "face_recognition_sface_2021dec.onnx"
SFACE_MODEL_URL = "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx"
MINIFASNET_MODEL_NAME = "minifasnet_v2.onnx"
MINIFASNET_MODEL_URL = "https://huggingface.co/danelcsb/face/resolve/main/minifasnet_v2.onnx"

FACE_MODEL_CATALOG: Dict[str, Dict[str, Any]] = {
    "w600k_r50": {
        "filename": "w600k_r50.onnx",
        "urls": [
            "https://huggingface.co/maze/faceX/resolve/e010b5098c3685fd00b22dd2aec6f37320e3d850/w600k_r50.onnx",
            "https://huggingface.co/fofr/comfyui/resolve/b24971859a2d244d5f746ce707c3dfa4dd574108/insightface/models/buffalo_l/w600k_r50.onnx",
            "https://huggingface.co/facefusion/models-3.0.0/resolve/728b9659bd9691bf32cbf7f61af478d94b7ba81e/arcface_w600k_r50.onnx",
        ],
        "rgb": True,
        "normalize": "arcface",
        "dim": 512,
        "default_threshold": 0.48,
        "min_bytes": 50_000_000,
    },
    "w600k_mbf": {
        "filename": "w600k_mbf.onnx",
        "urls": [
            "https://huggingface.co/deepghs/insightface/resolve/main/buffalo_s/w600k_mbf.onnx",
        ],
        "rgb": True,
        "normalize": "arcface",
        "dim": 512,
        "default_threshold": 0.48,
        "min_bytes": 5_000_000,
    },
    "sface": {
        "filename": SFACE_MODEL_NAME,
        "urls": [SFACE_MODEL_URL],
        "rgb": False,
        "normalize": "none",
        "dim": 128,
        "default_threshold": 0.38,
        "min_bytes": 1_000_000,
    },
}

FACE_MODELS_SUPPORTED = tuple(FACE_MODEL_CATALOG.keys())
DEFAULT_FACE_MODEL = "w600k_r50"
SECURITY_PROFILES = ("normal", "strict")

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
        fh, fw, _ = bgr.shape
        scale_back_x = 1.0
        scale_back_y = 1.0
        pad_top = 0.0
        pad_left_val = 0.0
        det_bgr = bgr
        if fw != self.input_w or fh != self.input_h:
            # Быстрый путь 1280x720 -> 640x360 с вертикальным pad до 640x640 (2x чётче кроп для ArcFace!)
            if fw == self.input_w * 2 and fh <= self.input_h * 2:
                small = bgr[::2, ::2]
                sh, sw, _ = small.shape
                if sh <= self.input_h and sw == self.input_w:
                    pad_top = float((self.input_h - sh) // 2)
                    buf = np.zeros((self.input_h, self.input_w, 3), dtype=np.uint8)
                    pt_i = int(pad_top)
                    buf[pt_i:pt_i + sh, 0:sw] = small
                    det_bgr = buf
                    scale_back_x = 2.0
                    scale_back_y = 2.0
                else:
                    return []
            else:
                # Универсальный letterbox для произвольных размеров (например, фото со сканера)
                r = min(self.input_w / max(1.0, float(fw)), self.input_h / max(1.0, float(fh)))
                nw = max(1, int(round(fw * r)))
                nh = max(1, int(round(fh * r)))
                ys = np.linspace(0, fh - 1, nh, dtype=np.float32)
                xs = np.linspace(0, fw - 1, nw, dtype=np.float32)
                gy, gx = np.meshgrid(ys, xs, indexing="ij")
                x0 = np.floor(gx).astype(np.int32)
                y0 = np.floor(gy).astype(np.int32)
                resized = bgr[y0, x0]
                buf = np.zeros((self.input_h, self.input_w, 3), dtype=np.uint8)
                pad_top = float((self.input_h - nh) // 2)
                pad_left_val = float((self.input_w - nw) // 2)
                pt_i, pl_i = int(pad_top), int(pad_left_val)
                buf[pt_i:pt_i + nh, pl_i:pl_i + nw] = resized
                det_bgr = buf
                scale_back_x = float(fw) / float(nw)
                scale_back_y = float(fh) / float(nh)

        inp = np.transpose(det_bgr.astype(np.float32), (2, 0, 1))[None, ...]  # (1, 3, H, W)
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
            rx1 = float(np.clip((b[0] - pad_left_val) * scale_back_x, 0.0, float(fw)))
            ry1 = float(np.clip((b[1] - pad_top) * scale_back_y, 0.0, float(fh)))
            rx2 = float(np.clip((b[2] - pad_left_val) * scale_back_x, 0.0, float(fw)))
            ry2 = float(np.clip((b[3] - pad_top) * scale_back_y, 0.0, float(fh)))
            rkp = None
            if kp_i is not None:
                rkp = kp_i.copy()
                rkp[:, 0] = np.clip((rkp[:, 0] - pad_left_val) * scale_back_x, 0.0, float(fw))
                rkp[:, 1] = np.clip((rkp[:, 1] - pad_top) * scale_back_y, 0.0, float(fh))
            keep.append((rx1, ry1, rx2, ry2, float(scores[i]), rkp))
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


def compute_laplacian_sharpness(face_bgr: np.ndarray) -> float:
    """Оценка резкости по дисперсии дискретного лапласиана 3x3 в оттенках серого (чистый NumPy)."""
    if face_bgr is None or face_bgr.size == 0:
        return 0.0
    gray = (
        0.114 * face_bgr[..., 0].astype(np.float32)
        + 0.587 * face_bgr[..., 1].astype(np.float32)
        + 0.299 * face_bgr[..., 2].astype(np.float32)
    )
    if gray.shape[0] < 3 or gray.shape[1] < 3:
        return 0.0
    lap = (
        gray[:-2, 1:-1]
        + gray[2:, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
        - 4.0 * gray[1:-1, 1:-1]
    )
    return float(np.var(lap))


def estimate_face_pose(kps: Optional[np.ndarray]) -> Tuple[float, float, str]:
    """Оценивает yaw/pitch и тег ракурса по 5 ключевым точкам YuNet (глаза, нос, уголки рта)."""
    if kps is None or not isinstance(kps, np.ndarray) or kps.shape != (5, 2):
        return 0.0, 0.0, "front"
    le, re_pt, nose, lm, rm = kps.astype(np.float32)
    eye_mid_x = float((le[0] + re_pt[0]) * 0.5)
    eye_mid_y = float((le[1] + re_pt[1]) * 0.5)
    mouth_mid_y = float((lm[1] + rm[1]) * 0.5)
    eye_dist = max(1.0, float(np.hypot(re_pt[0] - le[0], re_pt[1] - le[1])))
    face_v = max(1.0, mouth_mid_y - eye_mid_y)
    yaw = float((nose[0] - eye_mid_x) / eye_dist)
    pitch = float(((nose[1] - eye_mid_y) / face_v) - 0.5)
    if yaw < -0.22:
        pose_tag = "left"
    elif yaw > 0.22:
        pose_tag = "right"
    elif pitch < -0.14:
        pose_tag = "up"
    elif pitch > 0.14:
        pose_tag = "down"
    else:
        pose_tag = "front"
    return yaw, pitch, pose_tag


def estimate_face_quality(
    bgr: np.ndarray,
    box: Tuple[float, float, float, float, float],
    kps: Optional[np.ndarray],
    *,
    min_face_px: float = 42.0,
    min_sharpness: float = 45.0,
    max_abs_yaw: float = 0.65,
    face_112_bgr: Optional[np.ndarray] = None,
) -> Dict[str, Any]:
    """Quality Gate: резкость, минимальный размер лица и отсев экстремальных профилей."""
    face_px_h = float(max(0.0, box[3] - box[1]))
    yaw, pitch, pose_tag = estimate_face_pose(kps)
    aligned = face_112_bgr if face_112_bgr is not None else align_face_112_bgr(bgr, kps, box)
    sharpness = compute_laplacian_sharpness(aligned)
    reject_reason = ""
    if face_px_h < min_face_px:
        reject_reason = f"small_face({face_px_h:.0f}px)"
    elif sharpness < min_sharpness:
        reject_reason = f"blur({sharpness:.0f})"
    elif abs(yaw) > max_abs_yaw:
        reject_reason = f"extreme_yaw({yaw:.2f})"
    return {
        "sharpness": round(sharpness, 1),
        "face_px_h": round(face_px_h, 1),
        "yaw": round(yaw, 3),
        "pitch": round(pitch, 3),
        "pose_tag": pose_tag,
        "ok": not bool(reject_reason),
        "reject_reason": reject_reason,
    }


def _bilinear_resize_bgr(img: np.ndarray, out_w: int, out_h: int) -> np.ndarray:
    ch, cw, _ = img.shape
    ys = np.linspace(0, max(0, ch - 1), out_h, dtype=np.float32)
    xs = np.linspace(0, max(0, cw - 1), out_w, dtype=np.float32)
    gy, gx = np.meshgrid(ys, xs, indexing="ij")
    x0 = np.floor(gx).astype(np.int32)
    y0 = np.floor(gy).astype(np.int32)
    x1c = np.clip(x0 + 1, 0, max(0, cw - 1))
    y1c = np.clip(y0 + 1, 0, max(0, ch - 1))
    dx = (gx - x0)[..., None]
    dy = (gy - y0)[..., None]
    out = (
        img[y0, x0].astype(np.float32) * (1.0 - dx) * (1.0 - dy)
        + img[y0, x1c].astype(np.float32) * dx * (1.0 - dy)
        + img[y1c, x0].astype(np.float32) * (1.0 - dx) * dy
        + img[y1c, x1c].astype(np.float32) * dx * dy
    )
    return np.clip(out, 0.0, 255.0).astype(np.uint8)


class MiniFASNetLiveness:
    """Лёгкий ONNX антиспуфинг MiniFASNetV2 (защита от фото/экранов)."""

    def __init__(self, model_path: Optional[str] = None):
        self.model_path = model_path or os.path.join(SFACE_MODEL_DIR, MINIFASNET_MODEL_NAME)
        self.session = None
        self.input_name = "input"
        self.input_h = 80
        self.input_w = 80
        self.ready = False
        self.error = ""
        self._load_lock = asyncio.Lock()

    def _load_sync(self) -> None:
        if not os.path.exists(self.model_path) or os.path.getsize(self.model_path) < 300_000:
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
            out_meta = self.session.get_outputs()[0]
            self.input_name = inp_meta.name
            inp_shape = getattr(inp_meta, "shape", None) or []
            if len(inp_shape) >= 4:
                if isinstance(inp_shape[2], int) and inp_shape[2] > 0:
                    self.input_h = int(inp_shape[2])
                if isinstance(inp_shape[3], int) and inp_shape[3] > 0:
                    self.input_w = int(inp_shape[3])
            self.ready = True
            self.error = ""
            logger.info(
                f"[INTERCOM] MiniFASNetV2 loaded: {os.path.basename(self.model_path)} "
                f"in={inp_meta.name}{inp_shape} out={out_meta.name}{getattr(out_meta, 'shape', None)}"
            )
        except Exception as e:
            self.error = str(e)
            logger.warning(f"[INTERCOM] Failed to load MiniFASNetV2: {e}")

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

                logger.info(f"[INTERCOM] Downloading MiniFASNetV2 -> {self.model_path} ...")
                async with aiohttp.ClientSession() as sess:
                    async with sess.get(MINIFASNET_MODEL_URL, timeout=aiohttp.ClientTimeout(total=120)) as resp:
                        if resp.status != 200:
                            self.error = f"HTTP {resp.status}"
                            logger.warning(f"[INTERCOM] MiniFASNetV2 download failed: {self.error}")
                            return False
                        with open(tmp_path, "wb") as f:
                            async for chunk in resp.content.iter_chunked(65536):
                                f.write(chunk)
                os.replace(tmp_path, self.model_path)
                self._load_sync()
                return self.ready
            except Exception as e:
                self.error = str(e)
                logger.warning(f"[INTERCOM] MiniFASNetV2 download error: {e}")
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass
                return False

    def predict_live_score(self, bgr: np.ndarray, box: Tuple[float, float, float, float, float], scale: float = 2.7) -> float:
        """Возвращает вероятность живого лица (0..1). При неготовности модели возвращает 1.0."""
        if not self.ready or self.session is None:
            return 1.0
        h, w, _ = bgr.shape
        x1, y1, x2, y2, _ = box
        bw = max(16.0, x2 - x1)
        bh = max(16.0, y2 - y1)
        cx = (x1 + x2) * 0.5
        cy = (y1 + y2) * 0.5
        side_x = min(float(w - 1), bw * scale)
        side_y = min(float(h - 1), bh * scale)
        ix1 = max(0, int(round(cx - side_x * 0.5)))
        iy1 = max(0, int(round(cy - side_y * 0.5)))
        ix2 = min(w, int(round(cx + side_x * 0.5)))
        iy2 = min(h, int(round(cy + side_y * 0.5)))
        crop = bgr[iy1:iy2, ix1:ix2]
        if crop.size == 0:
            return 0.0
        resized = _bilinear_resize_bgr(crop, self.input_w, self.input_h)
        inp = np.transpose(resized.astype(np.float32), (2, 0, 1))[None, ...]
        logits = self.session.run(None, {self.input_name: inp})[0].reshape(-1).astype(np.float32)
        if logits.size == 0:
            return 0.0
        shifted = logits - float(np.max(logits))
        probs = np.exp(shifted)
        probs /= max(1e-9, float(np.sum(probs)))
        # Silent-Face-Anti-Spoofing 3-class: [0=fake_paper, 1=real, 2=fake_screen]
        if probs.size >= 2:
            return float(probs[1])
        return float(probs[0])


def _normalize_face_model_name(name: Optional[str]) -> str:
    raw = str(name or "").strip().lower()
    if raw in FACE_MODEL_CATALOG:
        return raw
    return DEFAULT_FACE_MODEL


class FaceEmbeddingRecognizer:
    """Локальный ONNX-распознаватель лиц: ArcFace w600k_r50 (512-d) / w600k_mbf (512-d) / SFace (128-d)."""

    def __init__(self, model_name: str = DEFAULT_FACE_MODEL, model_path: Optional[str] = None):
        self.model_name = _normalize_face_model_name(model_name)
        self._explicit_model_path = model_path
        meta = FACE_MODEL_CATALOG[self.model_name]
        self.model_path = model_path or os.path.join(SFACE_MODEL_DIR, meta["filename"])
        self.session = None
        self.input_name = "data"
        self.ready = False
        self.error = ""
        self._ref_embeddings: Dict[str, List[np.ndarray]] = {}
        self._ref_user_ids: Dict[str, str] = {}
        self._ref_cache_key: Tuple[Any, ...] = ()
        self._load_lock = asyncio.Lock()

    @property
    def spec(self) -> Dict[str, Any]:
        return FACE_MODEL_CATALOG[self.model_name]

    @property
    def default_threshold(self) -> float:
        return float(self.spec["default_threshold"])

    @property
    def ref_count(self) -> int:
        return sum(len(v) for v in self._ref_embeddings.values())

    def switch_model(self, model_name: str) -> bool:
        target = _normalize_face_model_name(model_name)
        if target == self.model_name:
            return False
        logger.info(f"[INTERCOM] Switching face model: {self.model_name} -> {target}")
        self.model_name = target
        meta = FACE_MODEL_CATALOG[self.model_name]
        self.model_path = self._explicit_model_path or os.path.join(SFACE_MODEL_DIR, meta["filename"])
        self.session = None
        self.ready = False
        self.error = ""
        self._ref_embeddings = {}
        self._ref_user_ids = {}
        self._ref_cache_key = ()
        return True

    def _load_sync(self) -> None:
        min_bytes = int(self.spec.get("min_bytes", 1_000_000))
        if not os.path.exists(self.model_path) or os.path.getsize(self.model_path) < min_bytes:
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
            out_meta = self.session.get_outputs()[0]
            self.input_name = inp_meta.name
            self.ready = True
            self.error = ""
            logger.info(
                f"[INTERCOM] Face ONNX loaded: {self.model_name} ({os.path.basename(self.model_path)}) "
                f"in={inp_meta.name}{getattr(inp_meta, 'shape', None)} out={out_meta.name}{getattr(out_meta, 'shape', None)}"
            )
        except Exception as e:
            self.error = str(e)
            logger.warning(f"[INTERCOM] Failed to load face ONNX {self.model_name}: {e}")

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
            urls: List[str] = list(self.spec.get("urls") or [])
            min_bytes = int(self.spec.get("min_bytes", 1_000_000))
            last_err = ""
            import aiohttp

            for url in urls:
                try:
                    logger.info(f"[INTERCOM] Downloading {self.model_name} from {url} -> {self.model_path} ...")
                    async with aiohttp.ClientSession() as sess:
                        async with sess.get(url, timeout=aiohttp.ClientTimeout(total=300)) as resp:
                            if resp.status != 200:
                                last_err = f"HTTP {resp.status}"
                                logger.warning(f"[INTERCOM] {self.model_name} download failed ({last_err}): {url}")
                                continue
                            with open(tmp_path, "wb") as f:
                                async for chunk in resp.content.iter_chunked(131072):
                                    f.write(chunk)
                    sz = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
                    if sz < min_bytes:
                        last_err = f"file too small ({sz} bytes)"
                        logger.warning(f"[INTERCOM] {self.model_name} {last_err}: {url}")
                        continue
                    os.replace(tmp_path, self.model_path)
                    self._load_sync()
                    if self.ready:
                        return True
                    last_err = self.error or "load failed"
                except Exception as e:
                    last_err = str(e)
                    logger.warning(f"[INTERCOM] {self.model_name} download error ({url}): {e}")
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except Exception:
                            pass
            self.error = last_err or "all mirrors failed"
            return False

    def get_embedding(self, face_112_bgr: np.ndarray) -> Optional[np.ndarray]:
        if not self.ready or self.session is None:
            return None
        img = face_112_bgr.astype(np.float32)
        if self.spec.get("rgb"):
            img = img[..., ::-1]  # BGR -> RGB
        if self.spec.get("normalize") == "arcface":
            img = (img - 127.5) / 127.5
        inp = np.transpose(img, (2, 0, 1))[None, ...]
        out = self.session.run(None, {self.input_name: inp})[0]
        emb = out.reshape(-1).astype(np.float32)
        norm = float(np.linalg.norm(emb))
        if norm < 1e-6:
            return None
        return emb / norm

    async def sync_reference_embeddings(self, db: Any, yunet: YuNetFaceDetector, *, force: bool = False) -> int:
        if not self.ready:
            return self.ref_count
        import hashlib
        from media_utils import (
            decode_template_embedding,
            get_all_face_templates,
            load_all_user_reference_photos,
        )

        # 1. Кластерные шаблоны (face_templates_v1, shared)
        all_tpl = get_all_face_templates(db)
        users_map: Dict[str, str] = {}
        try:
            for u in db.list_users(active_only=True):
                uid = str(u.get("id") or "").strip().lower()
                uname = str(u.get("name") or uid).strip()
                if uid:
                    users_map[uid] = uname
        except Exception:
            pass

        tpl_key_parts: List[Tuple[Any, ...]] = []
        for uid in sorted(all_tpl.keys()):
            entry = all_tpl.get(uid) or {}
            tpl_key_parts.append((uid, entry.get("model"), entry.get("updated_at"), len(entry.get("templates") or [])))

        refs = load_all_user_reference_photos(db, max_per_user=6)
        photo_keys = tuple(
            sorted((uname, uid, len(rbytes), hashlib.sha1(rbytes[:4096]).hexdigest()[:12]) for uname, uid, rbytes in refs)
        )
        new_cache_key = (self.model_name, tuple(tpl_key_parts), photo_keys)
        if not force and new_cache_key == self._ref_cache_key and self.ref_count > 0:
            return self.ref_count

        built: Dict[str, List[np.ndarray]] = {}
        uid_map: Dict[str, str] = {}
        expected_dim = int(self.spec.get("dim", 512))

        for uid, entry in all_tpl.items():
            if uid not in users_map:
                continue
            if str((entry or {}).get("model") or "") != self.model_name:
                continue
            uname = users_map[uid]
            for t in (entry.get("templates") or []):
                vec = decode_template_embedding(str(t.get("emb_f16_b64") or ""))
                if vec is not None and vec.size == expected_dim:
                    built.setdefault(uname, []).append(vec)
                    uid_map[uname] = uid

        # 2. Эталонные фото (на случай отсутствия скана или переключения модели)
        if yunet.ready:
            for uname, uid, rbytes in refs:
                bgr = await jpeg_to_bgr(rbytes, YUNET_W, YUNET_H)
                if bgr is None:
                    continue
                dets = await asyncio.to_thread(yunet.detect_with_kps, bgr, 0.45, 0.3)
                if not dets:
                    continue
                best = max(dets, key=lambda d: (d[2] - d[0]) * (d[3] - d[1]))
                face_112 = align_face_112_bgr(bgr, best[5], best[:5])
                emb = await asyncio.to_thread(self.get_embedding, face_112)
                if emb is not None and emb.size == expected_dim:
                    existing = built.setdefault(uname, [])
                    if not any(float(np.dot(emb, e)) > 0.98 for e in existing):
                        existing.append(emb)
                    uid_map[uname] = uid

        self._ref_embeddings = built
        self._ref_user_ids = uid_map
        self._ref_cache_key = new_cache_key
        logger.info(
            f"[INTERCOM] {self.model_name} synced {self.ref_count} reference embedding(s) for {list(built.keys())}"
        )
        return self.ref_count

    def match_with_margin(
        self, face_112_bgr: np.ndarray, target_person: str = ""
    ) -> Tuple[str, str, float, float, float]:
        """Возвращает (best_name, best_uid, best_score, second_score, margin)."""
        if not self.ready or not self._ref_embeddings:
            return "", "", 0.0, 0.0, 0.0
        emb = self.get_embedding(face_112_bgr)
        if emb is None:
            return "", "", 0.0, 0.0, 0.0
        tp = (target_person or "").strip().lower()
        per_user: List[Tuple[float, str, str]] = []
        for uname, embs in self._ref_embeddings.items():
            if tp and tp not in uname.lower():
                continue
            sims = [float(np.dot(emb, ref)) for ref in embs if ref.shape == emb.shape]
            if not sims:
                continue
            sims.sort(reverse=True)
            if len(sims) >= 2:
                top_k = sims[: min(3, len(sims))]
                user_score = 0.65 * sims[0] + 0.35 * (sum(top_k) / float(len(top_k)))
            else:
                user_score = sims[0]
            per_user.append((max(0.0, user_score), uname, self._ref_user_ids.get(uname, "")))

        if not per_user:
            return "", "", 0.0, 0.0, 0.0
        per_user.sort(key=lambda x: x[0], reverse=True)
        best_sc, best_name, best_uid = per_user[0]
        if len(per_user) >= 2:
            second_sc = per_user[1][0]
            margin = max(0.0, best_sc - second_sc)
        else:
            second_sc = 0.0
            margin = best_sc
        return best_name, best_uid, best_sc, second_sc, margin

    def match(self, face_112_bgr: np.ndarray, target_person: str = "") -> Tuple[str, float]:
        best_name, _uid, best_score, _second, _margin = self.match_with_margin(face_112_bgr, target_person=target_person)
        return best_name, best_score


# Обратная совместимость имени
SFaceRecognizer = FaceEmbeddingRecognizer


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
        self.sface = FaceEmbeddingRecognizer(DEFAULT_FACE_MODEL)
        self.liveness = MiniFASNetLiveness()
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
        self._model_reload_requested: bool = False
        self._consensus_hits: List[Dict[str, Any]] = []
        self.notify_target: str = "denis"
        self.stats: Dict[str, Any] = {
            "frames": 0,
            "faces_detected": 0,
            "near_misses": 0,
            "quality_rejects": 0,
            "liveness_rejects": 0,
            "max_face_pct": 0.0,
            "max_yunet_score": 0.0,
            "sface_checks": 0,
            "max_sface_cos": 0.0,
            "last_sface": "",
            "last_liveness": None,
            "last_sharpness": 0.0,
            "consensus_progress": "0/3",
            "face_model": DEFAULT_FACE_MODEL,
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
        if new_cfg["intercom_face_model"] != self.sface.model_name:
            self.sface.switch_model(new_cfg["intercom_face_model"])
            self._model_reload_requested = True
            self._consensus_hits.clear()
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
                f"[INTERCOM] Live config updated: model={new_cfg['intercom_face_model']}, "
                f"profile={new_cfg['intercom_security_profile']}, thr={new_cfg['intercom_sface_threshold']}, "
                f"consensus={new_cfg['intercom_consensus_frames']}, live={new_cfg['intercom_liveness_enabled']}, "
                f"min_face={new_cfg['intercom_min_face_pct']}%, yunet={new_cfg['intercom_yunet_score']}, "
                f"gemini={new_cfg['intercom_require_gemini']}, dry_run={self.dry_run}"
            )

    def get_config(self, options: Dict[str, Any]) -> Dict[str, Any]:
        face_model = _normalize_face_model_name(options.get("intercom_face_model"))
        default_thr = float(FACE_MODEL_CATALOG[face_model]["default_threshold"])
        profile = str(options.get("intercom_security_profile") or "normal").strip().lower()
        if profile not in SECURITY_PROFILES:
            profile = "normal"
        raw_thr = options.get("intercom_sface_threshold")
        thr_val = float(raw_thr) if raw_thr is not None and str(raw_thr).strip() != "" else default_thr
        raw_cons = options.get("intercom_consensus_frames")
        cons_val = int(raw_cons) if raw_cons is not None and str(raw_cons).strip() != "" else 3
        cons_val = max(1, min(5, cons_val))
        raw_live_thr = options.get("intercom_liveness_threshold")
        live_thr = float(raw_live_thr) if raw_live_thr is not None and str(raw_live_thr).strip() != "" else 0.55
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
            "intercom_sface_threshold": thr_val,
            "intercom_face_model": face_model,
            "intercom_security_profile": profile,
            "intercom_consensus_frames": cons_val,
            "intercom_liveness_enabled": bool(options.get("intercom_liveness_enabled", True)),
            "intercom_liveness_threshold": max(0.2, min(0.95, live_thr)),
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
            "face_model": self.sface.model_name,
            "face_model_ready": self.sface.ready,
            "face_model_error": self.sface.error,
            "face_templates_count": self.sface.ref_count,
            "liveness_ready": self.liveness.ready,
            "liveness_error": self.liveness.error,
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
            self._consensus_hits.clear()
            try:
                from db import db_singleton
                self.sface.switch_model(cfg["intercom_face_model"])
                if await self.sface.ensure_model():
                    await self.sface.sync_reference_embeddings(db_singleton, self.detector)
                if cfg.get("intercom_liveness_enabled", True):
                    await self.liveness.ensure_model()
                self.stats["face_model"] = self.sface.model_name
            except Exception as e_sf:
                logger.warning(f"[INTERCOM] Face/Liveness model init warning: {e_sf}")
            # Декодируем поток в 1280x720: YuNet получает быстрый downscale 2x (640x360),
            # а ArcFace и MiniFASNet вырезают лицо из чёткого полного 1280x720 кадра!
            in_w = STREAM_W
            in_h = STREAM_H
            frame_bytes_len = in_w * in_h * 3
            last_gemini_ts = 0.0
            last_nearmiss_ts = 0.0
            gemini_window: List[float] = []
            hls_failures = 0
            direct_failures = 0
            last_stream_retry_ts = 0.0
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
                if direct_failures >= 2 and hls_failures >= 3:
                    now_sr = time.time()
                    if last_stream_retry_ts == 0.0:
                        last_stream_retry_ts = now_sr
                    elif (now_sr - last_stream_retry_ts) >= 120.0:
                        direct_failures = 0
                        hls_failures = 0
                        last_stream_retry_ts = now_sr
                        logger.info("[INTERCOM] Periodic stream recovery: retrying direct_mp4/hls from snapshot fallback")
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
                        if self._model_reload_requested:
                            self._model_reload_requested = False
                            try:
                                from db import db_singleton
                                if await self.sface.ensure_model():
                                    await self.sface.sync_reference_embeddings(db_singleton, self.detector, force=True)
                                if cur_cfg.get("intercom_liveness_enabled", True):
                                    await self.liveness.ensure_model()
                                self.stats["face_model"] = self.sface.model_name
                            except Exception as e_mr:
                                logger.warning(f"[INTERCOM] Hot model reload failed: {e_mr}")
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
                            last_stream_retry_ts = 0.0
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
                    if last_stream_retry_ts == 0.0:
                        last_stream_retry_ts = time.time()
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
        fh, fw, _ = bgr.shape
        # Для 16:9 (1280x720) высота активного кадра = fh; для старого 640x640 с letterbox = fw * 9/16
        active_h = float(fh) if (fw > fh) else (float(fw) * 9.0 / 16.0)
        in_h_f = float(fh)

        if self.detector.ready:
            det_thr = min(0.50, yunet_thr) if self.debug_tg else yunet_thr
            dets = await asyncio.to_thread(self.detector.detect_with_kps, bgr, det_thr)
            for det in dets:
                x1, y1, x2, y2, sc, kps = det
                box = (x1, y1, x2, y2, sc)
                face_h_pct = (y2 - y1) / max(1.0, active_h) * 100.0
                cy_norm = ((y1 + y2) * 0.5) / max(1.0, in_h_f)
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
                qualifying_box = (fw * 0.25, fh * 0.15, fw * 0.75, fh * 0.85, 0.5)

        now = time.time()
        # Очищаем устаревшие хиты консенсуса (окно 4.0 с)
        self._consensus_hits = [h for h in self._consensus_hits if (now - float(h.get("ts") or 0.0)) <= 4.0]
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
        face_h_pct = (qualifying_box[3] - qualifying_box[1]) / max(1.0, active_h) * 100.0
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

        active_cfg = self._active_cfg or self.get_config(options or {})
        sf_thr = float(active_cfg.get("intercom_sface_threshold") or self.sface.default_threshold)
        require_gemini = bool(active_cfg.get("intercom_require_gemini", True))
        profile = str(active_cfg.get("intercom_security_profile") or "normal").strip().lower()
        req_frames = max(1, min(5, int(active_cfg.get("intercom_consensus_frames") or 3)))
        if profile == "strict":
            req_frames = max(req_frames, 3)
        liveness_enabled = bool(active_cfg.get("intercom_liveness_enabled", True))
        liveness_thr = float(active_cfg.get("intercom_liveness_threshold") or 0.55)

        sf_person = ""
        sf_score = 0.0
        sf_margin = 0.0
        live_score: Optional[float] = None
        face_112 = None
        q_sharp = 0.0
        force_strict_gemini = False

        if self.sface.ready and self.sface.ref_count > 0:
            face_112 = align_face_112_bgr(bgr, qualifying_kps, qualifying_box)
            # Quality Gate до тяжёлого инференса (~1 мс)
            min_px = 42.0 if fw <= 640 else 56.0
            q_info = estimate_face_quality(
                bgr,
                qualifying_box,
                qualifying_kps,
                min_face_px=min_px,
                min_sharpness=45.0,
                max_abs_yaw=0.65,
                face_112_bgr=face_112,
            )
            q_sharp = float(q_info["sharpness"])
            self.stats["last_sharpness"] = q_sharp
            if not q_info["ok"]:
                self.stats["quality_rejects"] = int(self.stats.get("quality_rejects", 0)) + 1
                self.stats["last_event"] = f"Quality reject: {q_info['reject_reason']}"
                if self.debug_tg and (now - last_nm_ref[0]) >= 3.0:
                    last_nm_ref[0] = now
                    logger.info(f"[INTERCOM] Quality reject: {q_info['reject_reason']} (face={face_h_pct:.1f}%)")
                return False

            sf_person, _sf_uid, sf_score, _sf_second, sf_margin = await asyncio.to_thread(
                self.sface.match_with_margin, face_112, self.target_person
            )
            self.stats["sface_checks"] = int(self.stats.get("sface_checks", 0)) + 1
            if sf_score > float(self.stats.get("max_sface_cos", 0.0)):
                self.stats["max_sface_cos"] = round(sf_score, 3)
            self.stats["last_sface"] = f"{sf_person or '?'} {sf_score:.2f}"
            self.stats["face_model"] = self.sface.model_name

            eff_thr = max(sf_thr, 0.54) if (profile == "strict" and not require_gemini) else sf_thr
            margin_ok = True
            if profile == "strict" and len(self.sface._ref_embeddings) >= 2 and sf_margin < 0.06:
                margin_ok = False

            if sf_score >= eff_thr and margin_ok:
                # Liveness / Anti-Spoofing запускаем ТОЛЬКО для кадров, уже прошедших ArcFace!
                live_ok = True
                if liveness_enabled and self.liveness.ready:
                    live_score = await asyncio.to_thread(self.liveness.predict_live_score, bgr, qualifying_box)
                    self.stats["last_liveness"] = round(live_score, 3)
                    eff_live_thr = max(liveness_thr, 0.65) if (profile == "strict" and not require_gemini) else liveness_thr
                    if live_score < eff_live_thr:
                        live_ok = False
                        self.stats["liveness_rejects"] = int(self.stats.get("liveness_rejects", 0)) + 1
                        self.stats["last_event"] = f"Liveness reject {sf_person} live={live_score:.2f}"
                        logger.warning(
                            f"[INTERCOM] LIVENESS REJECT: person={sf_person} cos={sf_score:.3f} live={live_score:.3f} < {eff_live_thr:.2f}"
                        )
                        if self.debug_tg and (now - last_nm_ref[0]) >= 3.0:
                            last_nm_ref[0] = now
                            crop_bgr = enhance_face_crop_bgr(bgr, qualifying_box)
                            crop_jpg = await bgr_to_jpeg(crop_bgr, quality=3)
                            await self._send_tg_notice(
                                ha_api,
                                f"🛡 [ANTI-SPOOF] Отклонён кандидат <b>{sf_person}</b> (cos={sf_score:.2f}, live={live_score:.2f} &lt; {eff_live_thr:.2f}, резк={q_sharp:.0f})",
                                photo_bytes=crop_jpg,
                            )
                        return False
                elif liveness_enabled and profile == "strict" and not self.liveness.ready:
                    # В строгом режиме без антиспуфинга не открываем fast-path
                    force_strict_gemini = True

                self._consensus_hits.append({
                    "ts": now,
                    "person": sf_person,
                    "cos": sf_score,
                    "margin": sf_margin,
                    "live": live_score,
                    "sharp": q_sharp,
                    "bgr": bgr.copy(),
                    "box": qualifying_box,
                    "face_h": face_h_pct,
                    "face_sc": face_sc,
                })
                hits_for_user = [h for h in self._consensus_hits if h["person"] == sf_person]
                self.stats["consensus_progress"] = f"{len(hits_for_user)}/{req_frames}"

                if len(hits_for_user) < req_frames:
                    logger.info(
                        f"[INTERCOM] Consensus {len(hits_for_user)}/{req_frames}: {sf_person} "
                        f"cos={sf_score:.3f} live={f'{live_score:.2f}' if live_score is not None else '-'} sharp={q_sharp:.0f}"
                    )
                    return False

                best_hit = max(hits_for_user, key=lambda h: float(h.get("sharp") or 0.0))
                self._consensus_hits.clear()
                backoff_state["consec_rejects"] = 0

                if profile == "strict" and (require_gemini or force_strict_gemini):
                    # В строгом режиме после консенсуса обязательно второе подтверждение через Gemini Live
                    logger.info(
                        f"[INTERCOM] Strict consensus {len(hits_for_user)}/{req_frames} for {sf_person} "
                        f"cos={best_hit['cos']:.3f} -> requiring Gemini verification"
                    )
                    if self._gemini_task and not self._gemini_task.done():
                        return False
                    bgr = best_hit["bgr"]
                    qualifying_box = best_hit["box"]
                    face_h_pct = best_hit["face_h"]
                    face_sc = best_hit["face_sc"]
                    sf_score = best_hit["cos"]
                    live_score = best_hit["live"]
                    q_sharp = best_hit["sharp"]
                    force_strict_gemini = True
                else:
                    avg_cos = sum(float(h["cos"]) for h in hits_for_user) / float(len(hits_for_user))
                    live_txt = f", live={live_score:.2f}" if live_score is not None else ""
                    model_tag = self.sface.model_name
                    self.stats["last_event"] = (
                        f"{model_tag} match {sf_person} cos={avg_cos:.2f} ({len(hits_for_user)}/{req_frames})"
                    )
                    logger.info(
                        f"[INTERCOM] MATCH ({model_tag}): person={sf_person} avg_cos={avg_cos:.3f} "
                        f"margin={sf_margin:.3f}{live_txt} sharp={q_sharp:.0f} frames={len(hits_for_user)}/{req_frames}"
                    )
                    if not self.dry_run:
                        await ha_api.call_service("switch", "turn_on", {"entity_id": sw_eid})
                        logger.info(f"[INTERCOM] OPENED {sw_eid} for {sf_person} via {model_tag}")
                    crop_bgr = enhance_face_crop_bgr(best_hit["bgr"], best_hit["box"])
                    crop_jpg = await bgr_to_jpeg(crop_bgr, quality=3)
                    if self.dry_run:
                        await self._send_tg_notice(
                            ha_api,
                            f"🧪 [DRY RUN] {model_tag} узнал {sf_person or 'жильца'} "
                            f"(cos={avg_cos:.2f}, {len(hits_for_user)}/{req_frames}{live_txt}, резк={q_sharp:.0f}, лицо {best_hit['face_h']:.1f}%), дверь НЕ открывал.",
                            photo_bytes=crop_jpg,
                        )
                        return True
                    await self._send_tg_notice(
                        ha_api,
                        f"🔓 Открыл домофон для <b>{sf_person or 'жильца'}</b> "
                        f"({model_tag} cos={avg_cos:.2f}, {len(hits_for_user)}/{req_frames}{live_txt}, резк={q_sharp:.0f}).",
                        photo_bytes=crop_jpg,
                    )
                    return True
            else:
                if not require_gemini:
                    self.stats["last_event"] = f"{self.sface.model_name} reject {sf_person} cos={sf_score:.2f}"
                    if self.debug_tg and (now - last_nm_ref[0]) >= 3.0:
                        last_nm_ref[0] = now
                        logger.info(
                            f"[INTERCOM] {self.sface.model_name} reject: best={sf_person} cos={sf_score:.3f} margin={sf_margin:.3f} < {eff_thr:.2f}"
                        )
                    return False
                if sf_score < max(0.30, sf_thr - 0.10):
                    self.stats["last_event"] = f"{self.sface.model_name} pre-reject {sf_person} cos={sf_score:.2f}"
                    if (now - last_nm_ref[0]) >= 3.0:
                        last_nm_ref[0] = now
                        logger.info(f"[INTERCOM] {self.sface.model_name} pre-reject: best={sf_person} cos={sf_score:.3f} (skipping Gemini)")
                    return False

        cooldown = 9.0 if backoff_state["consec_rejects"] >= 3 else 4.0
        if not force_strict_gemini and (now - last_gemini_ts_ref[0] < cooldown):
            return False

        if self._gemini_task and not self._gemini_task.done():
            return False

        if not force_strict_gemini and best_cand is not None:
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

    async def enroll_face_frames(
        self,
        db: Any,
        user_id: str,
        jpeg_frames: List[bytes],
        *,
        options: Optional[Dict[str, Any]] = None,
        source: str = "scan",
        replace: bool = False,
    ) -> Dict[str, Any]:
        """Сканирование лица: извлекает качественные 512-d шаблоны по ракурсам и сохраняет в shared kv_store."""
        from media_utils import (
            encode_template_embedding,
            save_user_face_templates,
            save_user_photo,
            summarize_face_poses,
        )

        if not jpeg_frames:
            return {"success": False, "error": "Не переданы кадры для сканирования"}
        if not self.detector.ready:
            return {"success": False, "error": f"YuNet детектор не готов: {self.detector.error}"}

        cfg = self.get_config(options or {})
        self.sface.switch_model(cfg["intercom_face_model"])
        ok_model = await self.sface.ensure_model()
        if not ok_model:
            return {"success": False, "error": f"Модель {self.sface.model_name} не загружена: {self.sface.error}"}

        if cfg.get("intercom_liveness_enabled", True) and not self.liveness.ready:
            asyncio.create_task(self.liveness.ensure_model())

        accepted_items: List[Dict[str, Any]] = []
        pose_best_photo: Dict[str, Tuple[float, bytes]] = {}
        rejected_reasons: Dict[str, int] = {}

        for raw_jpg in jpeg_frames[:30]:
            if not raw_jpg:
                continue
            bgr = await jpeg_to_bgr(raw_jpg, YUNET_W, YUNET_H)
            if bgr is None:
                rejected_reasons["decode"] = rejected_reasons.get("decode", 0) + 1
                continue
            dets = await asyncio.to_thread(self.detector.detect_with_kps, bgr, 0.55, 0.3)
            if not dets:
                rejected_reasons["no_face"] = rejected_reasons.get("no_face", 0) + 1
                continue
            dets_sorted = sorted(dets, key=lambda d: (d[2] - d[0]) * (d[3] - d[1]), reverse=True)
            best = dets_sorted[0]
            if len(dets_sorted) >= 2:
                area0 = (dets_sorted[0][2] - dets_sorted[0][0]) * (dets_sorted[0][3] - dets_sorted[0][1])
                area1 = (dets_sorted[1][2] - dets_sorted[1][0]) * (dets_sorted[1][3] - dets_sorted[1][1])
                if area1 > area0 * 0.45:
                    rejected_reasons["multi_face"] = rejected_reasons.get("multi_face", 0) + 1
                    continue
            box = best[:5]
            kps = best[5]
            face_112 = align_face_112_bgr(bgr, kps, box)
            q_info = estimate_face_quality(
                bgr,
                box,
                kps,
                min_face_px=60.0,
                min_sharpness=35.0,
                max_abs_yaw=0.72,
                face_112_bgr=face_112,
            )
            if not q_info["ok"]:
                rk = q_info["reject_reason"].split("(")[0]
                rejected_reasons[rk] = rejected_reasons.get(rk, 0) + 1
                continue
            emb = await asyncio.to_thread(self.sface.get_embedding, face_112)
            if emb is None:
                rejected_reasons["embed"] = rejected_reasons.get("embed", 0) + 1
                continue

            pose_tag = str(q_info["pose_tag"])
            sharp = float(q_info["sharpness"])
            accepted_items.append({
                "pose": pose_tag,
                "sharpness": sharp,
                "yaw": q_info["yaw"],
                "pitch": q_info["pitch"],
                "source": source,
                "emb_f16_b64": encode_template_embedding(emb),
            })
            prev_best = pose_best_photo.get(pose_tag)
            if prev_best is None or sharp > prev_best[0]:
                pose_best_photo[pose_tag] = (sharp, raw_jpg)

        if not accepted_items:
            return {
                "success": False,
                "accepted": 0,
                "rejected": sum(rejected_reasons.values()),
                "rejected_reasons": rejected_reasons,
                "model": self.sface.model_name,
                "error": "Ни один кадр не прошёл проверку качества. Попробуйте лучшее освещение и держите лицо ближе.",
            }

        entry = save_user_face_templates(
            db,
            user_id,
            self.sface.model_name,
            accepted_items,
            replace=replace,
        )

        # Сохраняем до 3 лучших разных ракурсов как эталонные фото (для Gemini Live и переобучения при смене модели)
        saved_photos = 0
        for p_key in ("front", "left", "right", "up", "down"):
            if saved_photos >= 3:
                break
            bp = pose_best_photo.get(p_key)
            if bp:
                try:
                    await save_user_photo(user_id, bp[1])
                    saved_photos += 1
                except Exception:
                    pass

        await self.sface.sync_reference_embeddings(db, self.detector, force=True)
        tpls = entry.get("templates") or []
        avg_sharp = round(sum(float(x.get("sharpness") or 0.0) for x in accepted_items) / float(len(accepted_items)), 1)
        poses = summarize_face_poses(tpls)
        logger.info(
            f"[INTERCOM] Enrolled face for {user_id}: model={self.sface.model_name} "
            f"accepted={len(accepted_items)} total={len(tpls)} poses={poses} avg_sharp={avg_sharp}"
        )
        return {
            "success": True,
            "user_id": user_id,
            "model": self.sface.model_name,
            "accepted": len(accepted_items),
            "rejected": sum(rejected_reasons.values()),
            "rejected_reasons": rejected_reasons,
            "total_templates": len(tpls),
            "poses": poses,
            "avg_sharpness": avg_sharp,
            "photos_saved": saved_photos,
        }

    async def enroll_face_video(
        self,
        db: Any,
        user_id: str,
        video_bytes: bytes,
        *,
        options: Optional[Dict[str, Any]] = None,
        replace: bool = False,
    ) -> Dict[str, Any]:
        """Извлекает до 25 кадров (2.5 FPS) из короткого видео/кружка и запускает enroll_face_frames."""
        import glob as _glob
        import tempfile as _tempfile
        from media_utils import _run_ffmpeg_cmd

        if not video_bytes:
            return {"success": False, "error": "Пустой видеофайл"}
        frames: List[bytes] = []
        with _tempfile.TemporaryDirectory(prefix="porfiriy_facescan_") as tmpdir:
            in_path = os.path.join(tmpdir, "scan.mp4")
            with open(in_path, "wb") as f:
                f.write(video_bytes)
            vf = "fps=2.5,scale='if(gt(iw,ih),min(768,iw),-2)':'if(gt(iw,ih),-2,min(768,ih))'"
            pattern = os.path.join(tmpdir, "f_%03d.jpg")
            rc, _, stderr_b = await _run_ffmpeg_cmd(
                ["-y", "-i", in_path, "-vf", vf, "-frames:v", "25", "-q:v", "3", pattern],
                timeout_s=30.0,
            )
            if rc != 0:
                err_s = stderr_b.decode("utf-8", errors="ignore")[-200:]
                return {"success": False, "error": f"Не удалось разобрать видео (ffmpeg): {err_s}"}
            for fp in sorted(_glob.glob(os.path.join(tmpdir, "f_*.jpg"))):
                try:
                    data = open(fp, "rb").read()
                    if data:
                        frames.append(data)
                except Exception:
                    pass
        if not frames:
            return {"success": False, "error": "Не удалось извлечь кадры из видео"}
        return await self.enroll_face_frames(
            db, user_id, frames, options=options, source="video", replace=replace
        )


intercom_watcher_singleton = IntercomWatcher()
