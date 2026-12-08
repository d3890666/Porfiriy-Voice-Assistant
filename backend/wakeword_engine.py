"""
wakeword_engine.py -- Серверный детектор вейкворда (LiveKit WakeWord v2 + openWakeWord ONNX)
с параллельным Silero VAD v5 гейтом, patience-фильтром и сбором 3-секундных клипов.
"""

import os
import time
import logging
import collections
from typing import Dict, Optional

import numpy as np

logger = logging.getLogger("wakeword_engine")

CHUNK_SAMPLES = 1280
DEFAULT_COOLDOWN_S = 3.0
PREROLL_CHUNKS = 8
DEBUG_RING_CHUNKS = 38  # ~3.04 с @ 80 мс
VAD_WINDOW = 512        # 32 мс @ 16 кГц
VAD_CONTEXT = 64        # 4 мс контекст (Silero VAD v5)


class WakeWordEngine:
    def __init__(
        self,
        model_path: str,
        threshold: float = 0.94,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        vad_threshold: float = 0.35,
        patience: int = 2,
        capture_enabled: bool = False,
        capture_threshold: float = 0.55,
    ):
        self.threshold = max(0.05, min(1.0, float(threshold)))
        self.cooldown_s = float(cooldown_s)
        self.vad_threshold = max(0.0, min(0.9, float(vad_threshold)))
        self.patience = max(1, min(6, int(patience)))
        self.capture_enabled = bool(capture_enabled)
        self.capture_threshold = max(0.05, min(0.99, float(capture_threshold)))
        self.vad_window_s = 1.0

        self.model_path = model_path
        self.backend_mode: str = "oww"
        self._ww_sess = None
        self._mel_sess = None
        self._emb_sess = None
        self._ww_in: Optional[str] = None
        self._mel_in: Optional[str] = None
        self._emb_in: Optional[str] = None
        self._emb_window: int = 16
        self._state_specs = []

        self._vad_sess = None
        self._vad_sr = np.array(16000, dtype=np.int64)
        self.vad_ready: bool = False

        self._model_name: Optional[str] = None
        self.last_error: Optional[str] = None
        self._sources: Dict[str, dict] = {}
        self._load_model()

    def _resolve_file(self, rel_or_abs: str, extra_dirs: Optional[list] = None) -> Optional[str]:
        if not rel_or_abs:
            return None
        base_name = os.path.basename(rel_or_abs)
        base_dir = os.path.dirname(__file__)
        candidates = [
            rel_or_abs,
            os.path.join(base_dir, rel_or_abs),
            os.path.join(base_dir, base_name),
            os.path.join(base_dir, "models", base_name),
            os.path.join(base_dir, "..", rel_or_abs),
            os.path.join("/data", base_name),
            os.path.join("/backend", base_name),
            os.path.join("/backend/models", base_name),
            os.path.join("/", base_name),
        ]
        for d in (extra_dirs or []):
            candidates.append(os.path.join(d, base_name))
        for c in candidates:
            if c and os.path.exists(c):
                return os.path.abspath(c)
        return None

    def _load_silero_vad(self, ort, so) -> None:
        self._vad_sess = None
        self.vad_ready = False
        vad_path = self._resolve_file("silero_vad.onnx")
        if not vad_path:
            logger.info("[WW] silero_vad.onnx not found; server WW VAD gate disabled.")
            return
        try:
            self._vad_sess = ort.InferenceSession(vad_path, sess_options=so, providers=["CPUExecutionProvider"])
            self.vad_ready = True
            logger.info(f"[WW] Loaded Silero VAD v5 ONNX: {vad_path}")
        except Exception as e:
            logger.warning(f"[WW] Silero VAD load failed ({e}); VAD gate disabled.")

    def _load_model(self):
        try:
            import onnxruntime as ort

            resolved = self._resolve_file(self.model_path)
            if not resolved:
                err = f"Model not found: '{self.model_path}'"
                self.last_error = err
                logger.error(f"[WW] {err}. Server-side wake word DISABLED.")
                return

            so = ort.SessionOptions()
            so.intra_op_num_threads = 2
            so.inter_op_num_threads = 1
            so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

            self._ww_sess = ort.InferenceSession(resolved, sess_options=so, providers=["CPUExecutionProvider"])
            ww_inputs = self._ww_sess.get_inputs()
            ww_outputs = self._ww_sess.get_outputs()

            first_shape = ww_inputs[0].shape if ww_inputs else []
            is_stateful_v2 = (
                len(ww_inputs) > 1
                and len(ww_inputs) == len(ww_outputs)
                and (
                    ww_inputs[0].name == "chunk"
                    or (len(first_shape) == 2 and first_shape[1] == CHUNK_SAMPLES)
                )
            )

            self._mel_sess = None
            self._emb_sess = None
            self._state_specs = []

            if is_stateful_v2:
                self.backend_mode = "livekit_v2"
                self._ww_in = ww_inputs[0].name
                self._state_specs = [
                    (
                        inp.name,
                        [d if isinstance(d, int) and d > 0 else 1 for d in inp.shape],
                        np.int64 if "int64" in inp.type else np.float32,
                    )
                    for inp in ww_inputs[1:]
                ]
                self._model_name = os.path.splitext(os.path.basename(resolved))[0]
                self.last_error = None
                logger.info(
                    f"[WW] Loaded LiveKit v2 standalone streaming model: '{resolved}' "
                    f"(states={len(self._state_specs)}, threshold={self.threshold})"
                )
            else:
                self.backend_mode = "oww"
                mel_path = self._resolve_file("melspectrogram.onnx")
                emb_path = self._resolve_file("embedding_model.onnx")
                if not mel_path or not emb_path:
                    err = "Missing melspectrogram.onnx or embedding_model.onnx for openWakeWord"
                    self.last_error = err
                    self._ww_sess = None
                    logger.error(f"[WW] {err}")
                    return

                self._mel_sess = ort.InferenceSession(mel_path, sess_options=so, providers=["CPUExecutionProvider"])
                self._emb_sess = ort.InferenceSession(emb_path, sess_options=so, providers=["CPUExecutionProvider"])
                self._mel_in = self._mel_sess.get_inputs()[0].name
                self._emb_in = self._emb_sess.get_inputs()[0].name
                self._ww_in = ww_inputs[0].name
                ww_shape = ww_inputs[0].shape
                self._emb_window = int(ww_shape[1]) if len(ww_shape) >= 2 and isinstance(ww_shape[1], int) else 16
                self._model_name = os.path.splitext(os.path.basename(resolved))[0]
                self.last_error = None
                logger.info(
                    f"[WW] Loaded openWakeWord model: '{resolved}' "
                    f"(window={self._emb_window}, threshold={self.threshold})"
                )

            self._load_silero_vad(ort, so)
            self._sources.clear()
        except ImportError as e:
            self.last_error = f"onnxruntime not installed: {e}"
            logger.error(f"[WW] onnxruntime not installed: {e}. DISABLED.")
        except Exception as e:
            self.last_error = f"Load error: {e}"
            self._ww_sess = None
            logger.error(f"[WW] Load error: {e}")

    @property
    def is_ready(self) -> bool:
        return self._ww_sess is not None and self._model_name is not None

    @property
    def model_name(self) -> Optional[str]:
        return self._model_name

    def _get_source(self, device_id: str) -> dict:
        if device_id not in self._sources:
            self._sources[device_id] = {
                "last_trigger_time": 0.0,
                "triggered": False,
                "last_score": 0.0,
                "peak_score": 0.0,
                "peak_time": 0.0,
                "rms_dbfs": -60.0,
                "buffer": bytearray(),
                "preroll": collections.deque(maxlen=PREROLL_CHUNKS),
                "debug_ring": collections.deque(maxlen=DEBUG_RING_CHUNKS),
                "lk_states": {
                    name: np.zeros(shape, dtype=dtype)
                    for name, shape, dtype in self._state_specs
                },
                "raw_tail": np.zeros(480, dtype=np.int16),
                "mel_buffer": np.ones((76, 32), dtype=np.float32),
                "emb_buffer": np.zeros((self._emb_window, 96), dtype=np.float32),
                "frames_seen": 0,
                "vad_state": np.zeros((2, 1, 128), dtype=np.float32),
                "vad_context": np.zeros((1, VAD_CONTEXT), dtype=np.float32),
                "vad_buf": np.empty(0, dtype=np.float32),
                "vad_hist": [],
                "ww_hits": 0,
                "nm_active": False,
                "nm_peak_score": 0.0,
                "nm_peak_rms": -60.0,
                "nm_start_time": 0.0,
                "capture_cooldown_until": 0.0,
            }
        return self._sources[device_id]

    def _predict_chunk(self, src: dict, samples_i16: np.ndarray) -> float:
        if self.backend_mode == "livekit_v2":
            chunk_f32 = (samples_i16.astype(np.float32) / 32768.0)[None, :]
            feed = {self._ww_in: chunk_f32}
            feed.update(src["lk_states"])
            outs = self._ww_sess.run(None, feed)
            for idx, (name, _, _) in enumerate(self._state_specs, start=1):
                src["lk_states"][name] = outs[idx]
            return float(np.squeeze(outs[0]))

        audio_in = np.concatenate([src["raw_tail"], samples_i16]).astype(np.float32)[None, :]
        src["raw_tail"] = samples_i16[-480:].copy()

        mel = np.squeeze(self._mel_sess.run(None, {self._mel_in: audio_in})[0])
        if mel.ndim == 1:
            mel = mel[None, :]
        mel = mel / 10.0 + 2.0

        n_new = mel.shape[0]
        if n_new >= 76:
            src["mel_buffer"] = mel[-76:].astype(np.float32)
        else:
            src["mel_buffer"] = np.roll(src["mel_buffer"], -n_new, axis=0)
            src["mel_buffer"][-n_new:] = mel.astype(np.float32)

        src["frames_seen"] += n_new
        if src["frames_seen"] < 76:
            return 0.0

        emb = self._emb_sess.run(None, {self._emb_in: src["mel_buffer"][None, :, :, None]})[0].reshape(96)
        src["emb_buffer"] = np.roll(src["emb_buffer"], -1, axis=0)
        src["emb_buffer"][-1] = emb

        ww_out = self._ww_sess.run(None, {self._ww_in: src["emb_buffer"][None, :, :]})[0]
        return float(np.squeeze(ww_out))

    def _vad_chunk(self, src: dict, samples_i16: np.ndarray) -> float:
        if not self.vad_ready or self._vad_sess is None:
            return -1.0
        f32 = samples_i16.astype(np.float32) * (1.0 / 32768.0)
        if len(src["vad_buf"]):
            f32 = np.concatenate([src["vad_buf"], f32])
        max_prob = 0.0
        pos = 0
        n = len(f32)
        while pos + VAD_WINDOW <= n:
            chunk = f32[pos : pos + VAD_WINDOW][None, :]
            x = np.concatenate([src["vad_context"], chunk], axis=1)
            src["vad_context"] = x[:, -VAD_CONTEXT:]
            out, src["vad_state"] = self._vad_sess.run(
                None, {"input": x, "state": src["vad_state"], "sr": self._vad_sr}
            )
            p = float(out[0][0])
            if p > max_prob:
                max_prob = p
            pos += VAD_WINDOW
        src["vad_buf"] = f32[pos:]
        return max_prob

    def _ww_gate(self, src: dict, score: float, vad_p: float, now: float, thresh: float) -> bool:
        hist = src["vad_hist"]
        if vad_p >= 0.0:
            hist.append((now, vad_p))
        cutoff = now - self.vad_window_s
        while hist and hist[0][0] < cutoff:
            hist.pop(0)

        if score >= thresh:
            src["ww_hits"] += 1
        else:
            src["ww_hits"] = 0
            return False

        if src["ww_hits"] < self.patience:
            return False

        if self.vad_ready and self.vad_threshold > 0.0:
            peak_vad = max((p for _, p in hist), default=0.0)
            if peak_vad < self.vad_threshold:
                if src["ww_hits"] == self.patience:
                    logger.info(
                        f"[WW] Rejected by VAD gate: score={score:.3f} vad_peak={peak_vad:.2f} < {self.vad_threshold:.2f}"
                    )
                return False

        src["ww_hits"] = 0
        return True

    def _save_capture(
        self,
        src: dict,
        device_id: str,
        device_name: str,
        kind: str,
        score: float,
        thresh: float,
        rms_dbfs: float,
    ) -> None:
        if not self.capture_enabled:
            return
        pcm_snap = b"".join(src["debug_ring"])
        if not pcm_snap:
            return
        try:
            try:
                from .audio_utils import pcm16_to_wav
                from .ww_capture import ww_capture_store
            except ImportError:
                from audio_utils import pcm16_to_wav
                from ww_capture import ww_capture_store

            wav_bytes = pcm16_to_wav(pcm_snap, sample_rate=16000)
            ww_capture_store.save_clip(
                mac=device_id,
                device_name=device_name or device_id,
                wav_bytes=wav_bytes,
                score=float(score),
                threshold=float(thresh),
                capture_threshold=float(self.capture_threshold),
                rms_dbfs=float(rms_dbfs),
                model=os.path.basename(self.model_path or "porfiriy.onnx"),
                kind=kind,
                mode="server",
            )
        except Exception as e:
            logger.debug(f"[WW] Failed to save server capture clip ({kind}): {e}")

    def process_chunk(
        self,
        pcm_bytes: bytes,
        device_id: str,
        custom_threshold: Optional[float] = None,
        device_name: Optional[str] = None,
    ) -> tuple:
        """
        Обрабатывает кусок аудио произвольного размера.
        Сэмплы накапливаются в буфер, инференс вызывается блоками по 1280 сэмплов (2560 байт).
        Возвращает кортеж (score: float, peak_score: float, rms_dbfs: float).
        """
        if not self.is_ready or not pcm_bytes:
            return 0.0, 0.0, -60.0
        src = self._get_source(device_id)
        src["preroll"].append(pcm_bytes)
        now = time.time()
        thresh = custom_threshold if custom_threshold is not None else self.threshold
        dev_label = device_name or device_id

        if src["triggered"] or (now - src["last_trigger_time"]) < self.cooldown_s:
            return src["last_score"], src["peak_score"], src["rms_dbfs"]

        src["buffer"].extend(pcm_bytes)
        bytes_per_chunk = CHUNK_SAMPLES * 2  # 2560 байт

        if len(src["buffer"]) < bytes_per_chunk:
            if now - src["peak_time"] > 3.0:
                src["peak_score"] = max(0.0, src["peak_score"] * 0.92)
            return src["last_score"], src["peak_score"], src["rms_dbfs"]

        try:
            latest_score = src["last_score"]

            while len(src["buffer"]) >= bytes_per_chunk:
                chunk_bytes = bytes(src["buffer"][:bytes_per_chunk])
                del src["buffer"][:bytes_per_chunk]
                src["debug_ring"].append(chunk_bytes)

                chunk = np.frombuffer(chunk_bytes, dtype=np.int16)
                chunk_f = chunk.astype(np.float32)
                rms = float(np.sqrt(np.mean(chunk_f ** 2)))
                rms_dbfs = round(20.0 * np.log10(max(1.0, rms) / 32768.0), 1)
                src["rms_dbfs"] = rms_dbfs

                score = self._predict_chunk(src, chunk)
                vad_p = self._vad_chunk(src, chunk)
                latest_score = score
                src["last_score"] = score

                if score > src["peak_score"] or (now - src["peak_time"] > 3.0):
                    src["peak_score"] = score
                    src["peak_time"] = now
                else:
                    src["peak_score"] = max(score, src["peak_score"] * 0.97)

                last_log = src.get("last_log_time", 0.0)
                if (score >= 0.20 or score >= thresh) and (now - last_log >= 0.25):
                    src["last_log_time"] = now
                    logger.info(
                        f"[WW-DEBUG] [{device_id}] Score: {score:.3f} (Пик: {src['peak_score']:.3f}) "
                        f"| VAD: {vad_p:.2f} | RMS: {rms_dbfs} dBFS | Порог: {thresh:.2f}"
                    )

                if self._ww_gate(src, score, vad_p, now, thresh):
                    logger.info(
                        f"[WW-DETECTED] Вейкворд обнаружен! Устройство: {device_id} | "
                        f"Скор: {score:.4f} >= Порог: {thresh:.2f} (VAD={vad_p:.2f})"
                    )
                    src["nm_active"] = False
                    src["triggered"] = True
                    src["last_trigger_time"] = now
                    self._save_capture(src, device_id, dev_label, "trigger", score, thresh, rms_dbfs)
                    break
                elif self.capture_enabled and self.capture_threshold < thresh:
                    if score >= self.capture_threshold and now >= src["capture_cooldown_until"]:
                        if not src["nm_active"]:
                            src["nm_active"] = True
                            src["nm_peak_score"] = score
                            src["nm_peak_rms"] = rms_dbfs
                            src["nm_start_time"] = now
                        elif score > src["nm_peak_score"]:
                            src["nm_peak_score"] = score
                            src["nm_peak_rms"] = rms_dbfs
                        if now - src["nm_start_time"] >= 0.8:
                            self._save_capture(
                                src, device_id, dev_label, "near_miss",
                                src["nm_peak_score"], thresh, src["nm_peak_rms"],
                            )
                            src["nm_active"] = False
                            src["capture_cooldown_until"] = now + 5.0
                    elif src["nm_active"]:
                        self._save_capture(
                            src, device_id, dev_label, "near_miss",
                            src["nm_peak_score"], thresh, src["nm_peak_rms"],
                        )
                        src["nm_active"] = False
                        src["capture_cooldown_until"] = now + 5.0

            return latest_score, src["peak_score"], src["rms_dbfs"]
        except Exception as e:
            logger.error(f"[WW] Inference error: {e}")
            return 0.0, 0.0, -60.0

    def is_triggered(self, device_id: str) -> bool:
        src = self._sources.get(device_id)
        return bool(src and src.get("triggered"))

    def consume_preroll(self, device_id: str) -> bytes:
        src = self._sources.get(device_id)
        if not src:
            return b""
        preroll_data = b"".join(src["preroll"])
        src["preroll"].clear()
        src["triggered"] = False
        return preroll_data

    def reset(self, device_id: str):
        if device_id in self._sources:
            del self._sources[device_id]

    def reload_model(self, new_model_path: Optional[str] = None) -> bool:
        """Перезагружает ONNX-модель вейкворда (публичный API)."""
        if new_model_path:
            self.model_path = new_model_path
        self._ww_sess = None
        self._mel_sess = None
        self._emb_sess = None
        self._model_name = None
        self.last_error = None
        self._load_model()
        return self.is_ready

    def set_threshold(self, new_threshold: float):
        self.threshold = max(0.05, min(1.0, float(new_threshold)))
        logger.info(f"[WW] Threshold updated to {self.threshold}")

    def update_settings(
        self,
        threshold: Optional[float] = None,
        vad_threshold: Optional[float] = None,
        patience: Optional[int] = None,
        capture_enabled: Optional[bool] = None,
        capture_threshold: Optional[float] = None,
    ) -> None:
        if threshold is not None:
            self.threshold = max(0.05, min(1.0, float(threshold)))
        if vad_threshold is not None:
            self.vad_threshold = max(0.0, min(0.9, float(vad_threshold)))
        if patience is not None:
            self.patience = max(1, min(6, int(patience)))
        if capture_enabled is not None:
            self.capture_enabled = bool(capture_enabled)
        if capture_threshold is not None:
            self.capture_threshold = max(0.05, min(0.99, float(capture_threshold)))
