from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional

import aiohttp
import numpy as np

from audio_utils import pcm16_to_wav

logger = logging.getLogger("voiceprint")

VOICEPRINT_DIR = (
    "/data/voiceprint"
    if os.path.exists("/data")
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), "voiceprint")
)
MODEL_NAME = "wespeaker_en_voxceleb_CAM++.onnx"
MODEL_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/wespeaker_en_voxceleb_CAM%2B%2B.onnx"
MAX_VOICE_SAMPLES = 5


def _safe_user_id(user_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "", (user_id or "").strip().lower())[:48]


def _hz_to_mel(hz: np.ndarray) -> np.ndarray:
    return 2595.0 * np.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _build_mel_filterbank(sr: int = 16000, n_fft: int = 512, n_mels: int = 80, f_min: float = 20.0, f_max: float = 7600.0) -> np.ndarray:
    n_freqs = n_fft // 2 + 1
    fft_freqs = np.linspace(0.0, sr / 2.0, n_freqs)
    mel_pts = np.linspace(_hz_to_mel(np.array([f_min]))[0], _hz_to_mel(np.array([f_max]))[0], n_mels + 2)
    hz_pts = _mel_to_hz(mel_pts)
    fb = np.zeros((n_mels, n_freqs), dtype=np.float32)
    for m in range(n_mels):
        f_l, f_c, f_r = hz_pts[m], hz_pts[m + 1], hz_pts[m + 2]
        if f_c > f_l:
            up = (fft_freqs - f_l) / (f_c - f_l)
            fb[m] = np.maximum(0.0, np.minimum(up, (f_r - fft_freqs) / max(1e-6, f_r - f_c)))
    return fb


_MEL_FB = _build_mel_filterbank()


def compute_fbank_80(pcm16_bytes: bytes, sr: int = 16000) -> Optional[np.ndarray]:
    """
    Чистый NumPy Kaldi-совместимый 80-канальный log-Mel Fbank экстрактор с простым VAD-фильтром тишины.
    Возвращает тензор формы (1, T, 80) float32 или None, если речи < 0.5 с.
    """
    if not pcm16_bytes or len(pcm16_bytes) < 16000:
        return None
    samples = np.frombuffer(pcm16_bytes[: (len(pcm16_bytes) // 2) * 2], dtype=np.int16).astype(np.float32) / 32768.0
    if samples.size < 8000:
        return None

    # Убираем тихие 20 мс кадры по адаптивному порогу энергии
    hop_vad = 320
    n_vad = samples.size // hop_vad
    if n_vad > 0:
        frames_vad = samples[: n_vad * hop_vad].reshape(n_vad, hop_vad)
        frame_rms = np.sqrt(np.mean(frames_vad * frames_vad, axis=1))
        global_rms = float(np.sqrt(np.mean(samples * samples)))
        thr = max(0.004, 0.15 * global_rms)
        active = frames_vad[frame_rms >= thr]
        if active.size >= 8000:
            samples = active.reshape(-1)
        elif global_rms < 0.004:
            return None

    if samples.size < 8000:
        return None

    # Pre-emphasis 0.97
    emphasized = np.empty_like(samples)
    emphasized[0] = samples[0]
    emphasized[1:] = samples[1:] - 0.97 * samples[:-1]

    win_len = 400   # 25 ms @ 16kHz
    hop_len = 160   # 10 ms @ 16kHz
    n_fft = 512
    if emphasized.size < win_len:
        return None

    n_frames = 1 + (emphasized.size - win_len) // hop_len
    if n_frames < 20:
        return None

    idx = np.arange(win_len)[None, :] + np.arange(n_frames)[:, None] * hop_len
    frames = emphasized[idx] * np.hamming(win_len).astype(np.float32)[None, :]
    spec = np.fft.rfft(frames, n=n_fft, axis=1)
    power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)
    mel = np.dot(power, _MEL_FB.T)
    log_mel = np.log(np.maximum(mel, 1e-10)).astype(np.float32)
    # CMVN (per-utterance mean normalization)
    log_mel -= log_mel.mean(axis=0, keepdims=True)
    return log_mel[None, :, :]


class VoiceprintEngine:
    """Локальный ONNX-движок голосовой биометрии (WeSpeaker CAM++)."""

    def __init__(self, base_dir: str = VOICEPRINT_DIR) -> None:
        self.base_dir = base_dir
        self.models_dir = os.path.join(self.base_dir, "models")
        self.profiles_dir = os.path.join(self.base_dir, "profiles")
        self.model_path = os.path.join(self.models_dir, MODEL_NAME)
        os.makedirs(self.models_dir, exist_ok=True)
        os.makedirs(self.profiles_dir, exist_ok=True)
        self._sess = None
        self._input_name: Optional[str] = None
        self._download_lock = asyncio.Lock()
        self._centroids_cache: Optional[Dict[str, np.ndarray]] = None

    def is_model_ready(self) -> bool:
        return os.path.isfile(self.model_path) and os.path.getsize(self.model_path) > 100_000

    async def ensure_model(self, timeout_s: float = 120.0) -> bool:
        if self.is_model_ready():
            return True
        async with self._download_lock:
            if self.is_model_ready():
                return True
            tmp_path = self.model_path + ".tmp"
            logger.info(f"[VOICEPRINT] Downloading {MODEL_NAME} from sherpa-onnx releases...")
            try:
                async with aiohttp.ClientSession() as sess:
                    async with sess.get(MODEL_URL, timeout=aiohttp.ClientTimeout(total=timeout_s)) as resp:
                        if resp.status != 200:
                            logger.warning(f"[VOICEPRINT] Model download HTTP {resp.status}")
                            return False
                        with open(tmp_path, "wb") as f:
                            async for chunk in resp.content.iter_chunked(65536):
                                if chunk:
                                    f.write(chunk)
                if os.path.getsize(tmp_path) < 100_000:
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass
                    return False
                os.replace(tmp_path, self.model_path)
                logger.info(f"[VOICEPRINT] Model downloaded: {self.model_path} ({os.path.getsize(self.model_path)} bytes)")
                return True
            except Exception as e:
                logger.warning(f"[VOICEPRINT] Model download failed: {e}")
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except Exception:
                    pass
                return False

    def _get_session(self):
        if self._sess is not None:
            return self._sess
        if not self.is_model_ready():
            return None
        try:
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = 2
            so.inter_op_num_threads = 1
            so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            self._sess = ort.InferenceSession(self.model_path, sess_options=so, providers=["CPUExecutionProvider"])
            self._input_name = self._sess.get_inputs()[0].name
            logger.info(f"[VOICEPRINT] Loaded ONNX model {MODEL_NAME} (input={self._input_name})")
            return self._sess
        except Exception as e:
            logger.warning(f"[VOICEPRINT] Failed to load ONNX session: {e}")
            return None

    def extract_embedding(self, pcm16_bytes: bytes) -> Optional[np.ndarray]:
        sess = self._get_session()
        if sess is None or not self._input_name:
            return None
        feats = compute_fbank_80(pcm16_bytes)
        if feats is None:
            return None
        try:
            out = sess.run(None, {self._input_name: feats})
            vec = np.asarray(out[0], dtype=np.float32).reshape(-1)
            norm = float(np.linalg.norm(vec))
            if norm < 1e-8:
                return None
            return vec / norm
        except Exception as e:
            logger.warning(f"[VOICEPRINT] Inference failed: {e}")
            return None

    def _profile_dir(self, user_id: str) -> str:
        return os.path.join(self.profiles_dir, _safe_user_id(user_id))

    def _load_profile_meta(self, user_id: str) -> Dict[str, Any]:
        uid = _safe_user_id(user_id)
        if not uid:
            return {"samples": [], "centroid": []}
        meta_path = os.path.join(self._profile_dir(uid), "embeddings.json")
        if not os.path.isfile(meta_path):
            return {"samples": [], "centroid": []}
        try:
            return json.loads(open(meta_path, "r", encoding="utf-8").read())
        except Exception:
            return {"samples": [], "centroid": []}

    def _save_profile_meta(self, user_id: str, meta: Dict[str, Any]) -> None:
        uid = _safe_user_id(user_id)
        pdir = self._profile_dir(uid)
        os.makedirs(pdir, exist_ok=True)
        samples = meta.get("samples") or []
        vecs = [np.asarray(s["embedding"], dtype=np.float32) for s in samples if s.get("embedding")]
        if vecs:
            centroid = np.mean(np.stack(vecs, axis=0), axis=0)
            norm = float(np.linalg.norm(centroid))
            if norm > 1e-8:
                centroid = centroid / norm
            meta["centroid"] = [round(float(x), 6) for x in centroid.tolist()]
        else:
            meta["centroid"] = []
        tmp = os.path.join(pdir, "embeddings.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(pdir, "embeddings.json"))
        self._centroids_cache = None

    def has_enrolled_users(self) -> bool:
        if not os.path.isdir(self.profiles_dir):
            return False
        for uid in os.listdir(self.profiles_dir):
            meta = self._load_profile_meta(uid)
            if meta.get("centroid"):
                return True
        return False

    def list_user_samples(self, user_id: str) -> List[Dict[str, Any]]:
        meta = self._load_profile_meta(user_id)
        out = []
        for s in meta.get("samples") or []:
            out.append({
                "filename": s.get("filename"),
                "created_at": s.get("created_at"),
                "duration_s": s.get("duration_s"),
            })
        return out

    async def enroll_pcm(self, user_id: str, pcm16_bytes: bytes) -> Dict[str, Any]:
        uid = _safe_user_id(user_id)
        if not uid:
            return {"success": False, "error": "Некорректный user_id"}
        if not pcm16_bytes or len(pcm16_bytes) < 16000:
            return {"success": False, "error": "Слишком короткая запись речи (нужно минимум 1–2 с)"}

        ok_model = await self.ensure_model()
        if not ok_model:
            return {"success": False, "error": "Не удалось загрузить ONNX-модель voiceprint"}

        emb = await asyncio.to_thread(self.extract_embedding, pcm16_bytes)
        if emb is None:
            return {"success": False, "error": "Не удалось выделить голос (слишком тихо или коротко)"}

        pdir = self._profile_dir(uid)
        os.makedirs(pdir, exist_ok=True)
        meta = self._load_profile_meta(uid)
        samples: List[Dict[str, Any]] = list(meta.get("samples") or [])
        while len(samples) >= MAX_VOICE_SAMPLES:
            oldest = samples.pop(0)
            old_fn = oldest.get("filename")
            if old_fn:
                try:
                    os.remove(os.path.join(pdir, os.path.basename(old_fn)))
                except Exception:
                    pass

        fname = f"sample_{int(time.time() * 1000)}.wav"
        with open(os.path.join(pdir, fname), "wb") as f:
            f.write(pcm16_to_wav(pcm16_bytes, sample_rate=16000))

        dur_s = round(len(pcm16_bytes) / 32000.0, 2)
        samples.append({
            "filename": fname,
            "created_at": int(time.time()),
            "duration_s": dur_s,
            "embedding": [round(float(x), 6) for x in emb.tolist()],
        })
        meta["samples"] = samples
        self._save_profile_meta(uid, meta)
        return {"success": True, "sample": {"filename": fname, "duration_s": dur_s}, "samples": self.list_user_samples(uid)}

    async def enroll_audio_bytes(self, user_id: str, raw_bytes: bytes) -> Dict[str, Any]:
        if not raw_bytes:
            return {"success": False, "error": "Пустой аудиофайл"}
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-i", "pipe:0", "-ar", "16000", "-ac", "1", "-f", "s16le", "pipe:1",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            pcm_out, _ = await asyncio.wait_for(proc.communicate(input=raw_bytes), timeout=20.0)
            if proc.returncode != 0 or not pcm_out:
                return {"success": False, "error": "Не удалось декодировать аудио через ffmpeg"}
            return await self.enroll_pcm(user_id, pcm_out)
        except Exception as e:
            return {"success": False, "error": f"Ошибка декодирования аудио: {e}"}

    def delete_sample(self, user_id: str, filename: str) -> bool:
        uid = _safe_user_id(user_id)
        safe_fn = os.path.basename((filename or "").strip())
        if not uid or not safe_fn:
            return False
        meta = self._load_profile_meta(uid)
        samples = meta.get("samples") or []
        new_samples = [s for s in samples if s.get("filename") != safe_fn]
        if len(new_samples) == len(samples):
            return False
        meta["samples"] = new_samples
        self._save_profile_meta(uid, meta)
        fpath = os.path.join(self._profile_dir(uid), safe_fn)
        try:
            if os.path.isfile(fpath):
                os.remove(fpath)
        except Exception:
            pass
        return True

    def invalidate_cache(self) -> None:
        self._centroids_cache = None

    def _get_centroids(self) -> Dict[str, np.ndarray]:
        if self._centroids_cache is not None:
            return self._centroids_cache
        centroids: Dict[str, np.ndarray] = {}
        if os.path.isdir(self.profiles_dir):
            for uid in os.listdir(self.profiles_dir):
                meta = self._load_profile_meta(uid)
                c = meta.get("centroid")
                if c:
                    vec = np.asarray(c, dtype=np.float32)
                    norm = float(np.linalg.norm(vec))
                    if norm > 1e-8:
                        centroids[uid] = vec / norm
        self._centroids_cache = centroids
        return centroids

    def identify(self, pcm16_bytes: bytes, threshold: float = 0.55, margin: float = 0.06) -> Dict[str, Any]:
        centroids = self._get_centroids()
        if not centroids:
            return {"confident": False, "user_id": "", "score": 0.0, "reason": "no_profiles"}
        emb = self.extract_embedding(pcm16_bytes)
        if emb is None:
            return {"confident": False, "user_id": "", "score": 0.0, "reason": "too_short_or_quiet"}

        scores: List[tuple[str, float]] = []
        for uid, cvec in centroids.items():
            if cvec.shape != emb.shape:
                continue
            sim = float(np.dot(emb, cvec))
            scores.append((uid, sim))
        if not scores:
            return {"confident": False, "user_id": "", "score": 0.0, "reason": "no_valid_profiles"}

        scores.sort(key=lambda x: x[1], reverse=True)
        best_uid, best_score = scores[0]
        second_score = scores[1][1] if len(scores) > 1 else -1.0
        confident = (best_score >= threshold) and ((len(scores) == 1) or ((best_score - second_score) >= margin))
        return {
            "confident": bool(confident),
            "user_id": best_uid if confident else "",
            "best_candidate": best_uid,
            "score": round(best_score, 4),
            "second_score": round(second_score, 4),
        }


voiceprint_singleton = VoiceprintEngine()
