#!/usr/bin/env python3
"""
porfiriy_stationd.py -- Нативный демон локального вейкворда и аудио-моста для Яндекс Станции 2.

Функции:
  1. Захват 16-канального PDM потока hw:0,2 (48 кГц S16_LE):
     - ch 0, 2, 4, 7: 4 микрофона
     - ch 8, 9: аппаратно синхронизированный feedback динамика
  2. DSP-цепочка: DC-блокер (IIR HPF) -> децимация 48->16 кГц -> программный NLMS AEC по ch 8/9 -> усиление.
  3. Локальный openWakeWord ONNX (1 поток, ~42 мс на 80 мс блок, ~14% CPU):
     melspectrogram.onnx -> embedding_model.onnx -> porfiriy.onnx.
  4. WebSocket клиент к Porfiriy Add-on (:8765):
     - Отправка wake_word_detected + pre-roll (0.8с) + голос в Gemini Live API.
     - Приём 24 кГц PCM ответов и earcons -> воспроизведение через aplay -D default (Master).
     - Локальный авто-дакинг музыки (amixer set 'Music' 25% / 100%).
     - Телеметрия ww_score / peak / rms_dbfs / infer_ms и 3-секундный WAV дамп после AEC.
  5. Управление LED-панелью Станции 2 (/dev/fb0 89x1 32bpp + /sys/class/backlight/fb0/brightness).
"""

import asyncio
import base64
import collections
import ctypes
import io
import json
import math
import os
import queue
import re
import signal
import struct
import subprocess
import sys
import threading
import time
import wave

import numpy as np
import onnxruntime as ort
import websockets

CHUNK_SAMPLES_16K = 1280  # 80 ms @ 16 kHz
CHUNK_FRAMES_48K = CHUNK_SAMPLES_16K * 3  # 3840 frames @ 48 kHz
NUM_CHANNELS_HW = 16
BYTES_PER_BLOCK_48K = CHUNK_FRAMES_48K * NUM_CHANNELS_HW * 2  # 122880 bytes

STATIOND_BASE = "/data/opt/porfiriy-stationd"
LOCAL_CONFIG_PATH = os.path.join(STATIOND_BASE, "config.json")
LOCAL_CONFIG_BAK_PATH = LOCAL_CONFIG_PATH + ".bak"
WIFI_SERVERS_PATH = os.path.join(STATIOND_BASE, "wifi_servers.json")

_SYSTEM_ONNX_FILES = {"melspectrogram.onnx", "embedding_model.onnx", "silero_vad.onnx", "porfiriy.onnx"}
_TS_RE = re.compile(r"(20\d{6}_\d{6})")

PERSISTED_KEYS = (
    "ww_model",
    "ww_threshold",
    "ww_capture_enabled",
    "ww_capture_threshold",
    "ww_vad_threshold",
    "ww_patience",
    "pdm_gain",
    "mic_gain",
    "mic_channel",
    "dc_blocker_enabled",
    "aec_enabled",
    "barge_in_enabled",
    "silence_timeout_ms",
    "max_utterance_s",
    "listen_timeout_s",
    "eos_snr_gate_enabled",
    "eos_snr_margin_db",
    "eos_vad_keep_threshold",
    "led_brightness",
    "led_mode_idle",
    "led_color_idle",
    "led_mode_listen",
    "led_color_listen",
    "led_mode_think",
    "led_color_think",
    "led_mode_work",
    "led_color_work",
    "led_mode_speak",
    "led_color_speak",
)


def _compute_eos_gate_dbfs(bg_dbfs: float, ref_dbfs: float, margin_db: float) -> float:
    """Вычисляет порог громкости для удержания речи поверх фона ТВ."""
    if bg_dbfs < -45.0:
        return -90.0
    raw_gate = bg_dbfs + float(margin_db)
    cap = max(bg_dbfs + 1.0, ref_dbfs - 3.0)
    return min(raw_gate, cap)


def _atomic_write_json(path: str, payload: dict) -> None:
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def _fsync_dir(dir_path: str) -> None:
    try:
        dfd = os.open(dir_path, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except Exception:
        pass


def pick_latest_ww_model(models_dir: str, fallback: str = "porfiriy.onnx") -> str:
    """Выбирает самую свежую кастомную .onnx модель по timestamp в имени файла (и mtime как запасной критерий)."""
    try:
        if not os.path.isdir(models_dir):
            return fallback
        candidates = []
        for fname in os.listdir(models_dir):
            low = fname.lower()
            if not low.endswith(".onnx") or low in _SYSTEM_ONNX_FILES:
                continue
            fpath = os.path.join(models_dir, fname)
            if not (os.path.isfile(fpath) and os.path.getsize(fpath) > 0):
                continue
            m = _TS_RE.search(fname)
            ts_key = m.group(1) if m else ""
            is_custom = 1 if low.startswith("custom_") else 0
            try:
                mtime = os.path.getmtime(fpath)
            except Exception:
                mtime = 0.0
            candidates.append((is_custom, ts_key, mtime, fname))
        if candidates:
            candidates.sort(reverse=True)
            return candidates[0][3]
    except Exception as e:
        print(f"[STATIOND] Failed to scan models dir: {e}", flush=True)
    return fallback


def load_local_config() -> dict:
    for path in (LOCAL_CONFIG_PATH, LOCAL_CONFIG_BAK_PATH):
        try:
            if os.path.exists(path) and os.path.getsize(path) > 0:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data:
                    if path == LOCAL_CONFIG_BAK_PATH:
                        print("[STATIOND] Recovered local config from config.json.bak!", flush=True)
                        save_local_config(data, force=True)
                    return data
        except Exception as e:
            print(f"[STATIOND] Failed to read {os.path.basename(path)}: {e}", flush=True)
    return {}


def save_local_config(cfg: dict, force: bool = False) -> None:
    try:
        clean = {k: cfg[k] for k in PERSISTED_KEYS if k in cfg and cfg[k] is not None}
        if not force and os.path.exists(LOCAL_CONFIG_PATH) and os.path.getsize(LOCAL_CONFIG_PATH) > 0:
            try:
                with open(LOCAL_CONFIG_PATH, "r", encoding="utf-8") as f:
                    existing = json.load(f)
                if isinstance(existing, dict) and existing == clean and os.path.exists(LOCAL_CONFIG_BAK_PATH) and os.path.getsize(LOCAL_CONFIG_BAK_PATH) > 0:
                    return
            except Exception:
                pass
        os.makedirs(STATIOND_BASE, exist_ok=True)
        _atomic_write_json(LOCAL_CONFIG_PATH, clean)
        _atomic_write_json(LOCAL_CONFIG_BAK_PATH, clean)
        _fsync_dir(STATIOND_BASE)
    except Exception as e:
        print(f"[STATIOND] Failed to save local config.json: {e}", flush=True)


def get_current_ssid() -> str:
    try:
        out = subprocess.check_output(
            ["wpa_cli", "-i", "wlan0", "status"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
        for line in out.splitlines():
            if line.startswith("ssid="):
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


def resolve_server_for_ssid(ssid: str, fallback_host: str, fallback_port: int = 8765):
    """Определяет IP сервера Порфирия для текущего Wi-Fi SSID из wifi_servers.json."""
    try:
        if ssid and os.path.exists(WIFI_SERVERS_PATH):
            with open(WIFI_SERVERS_PATH, "r", encoding="utf-8") as f:
                mapping = json.load(f)
            if isinstance(mapping, dict) and ssid in mapping:
                entry = mapping[ssid]
                if isinstance(entry, dict) and entry.get("server_ip"):
                    host = str(entry["server_ip"]).strip()
                    port = int(entry.get("ws_port", fallback_port))
                    return host, port
    except Exception as e:
        print(f"[STATIOND] wifi_servers.json parse note: {e}", flush=True)
    return fallback_host, fallback_port


def sync_squeezelite_server(server_ip: str) -> None:
    """Если сервер изменился (например, при переезде на дачу), обновляет SQUEEZELITE_SERVER и перезапускает squeezelite."""
    env_path = "/data/opt/squeezelite/squeezelite.env"
    if not server_ip or not os.path.exists(env_path):
        return
    try:
        content = open(env_path, "r", encoding="utf-8").read()
        target_line = f'SQUEEZELITE_SERVER="{server_ip}"'
        if f"SQUEEZELITE_SERVER={server_ip}" in content or target_line in content:
            return
        new_lines = []
        replaced = False
        for line in content.splitlines():
            if line.startswith("SQUEEZELITE_SERVER="):
                new_lines.append(target_line)
                replaced = True
            else:
                new_lines.append(line)
        if not replaced:
            new_lines.append(target_line)
        with open(env_path, "w", encoding="utf-8") as f:
            f.write("\n".join(new_lines) + "\n")
        subprocess.Popen(["sh", "/data/opt/squeezelite/service", "restart"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"[STATIOND] Updated Squeezelite server to {server_ip} for current Wi-Fi", flush=True)
    except Exception as e:
        print(f"[STATIOND] Squeezelite sync note: {e}", flush=True)


class StationLEDController:
    """Управление LED-панелью Яндекс Станции 2 через /dev/fb0 (89x1, 32bpp) и backlight."""

    FB_PATH = "/dev/fb0"
    BL_PATH = "/sys/class/backlight/fb0/brightness"
    PIXELS = 89

    def __init__(self):
        self.state = "idle"
        self.running = False
        self.cfg = {
            "led_brightness": 80,
            "led_mode_idle": 0,
            "led_color_idle": "#000000",
            "led_mode_listen": 1,
            "led_color_listen": "#0088ff",
            "led_mode_think": 2,
            "led_color_think": "#ffaa00",
            "led_mode_work": 2,
            "led_color_work": "#dc143c",
            "led_mode_speak": 1,
            "led_color_speak": "#00ff88",
        }
        self._lock = threading.Lock()
        self._thread = None

    def update_config(self, new_cfg: dict):
        with self._lock:
            for k in list(self.cfg.keys()):
                if k in new_cfg and new_cfg[k] is not None:
                    self.cfg[k] = new_cfg[k]

    def set_state(self, state: str):
        with self._lock:
            self.state = state

    @staticmethod
    def _parse_hex(hex_str: str):
        s = str(hex_str or "#000000").lstrip("#")
        if len(s) != 6:
            return 0, 0, 0
        try:
            return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
        except Exception:
            return 0, 0, 0

    def _write_frame(self, r: int, g: int, b: int, brightness: int):
        if not os.path.exists(self.FB_PATH):
            return
        try:
            if os.path.exists(self.BL_PATH):
                with open(self.BL_PATH, "w") as bf:
                    bf.write(str(max(0, min(255, int(brightness)))))
            # BGRA 32-bit pixel format for Linux fb0
            px = struct.pack("<BBBB", b, g, r, 0xFF)
            frame = px * self.PIXELS
            with open(self.FB_PATH, "wb") as fb:
                fb.write(frame)
        except Exception:
            pass

    def _loop(self):
        while self.running:
            with self._lock:
                st = self.state
                c = dict(self.cfg)
            mode_key = {
                "idle": "led_mode_idle",
                "listening": "led_mode_listen",
                "thinking": "led_mode_think",
                "working": "led_mode_work",
                "speaking": "led_mode_speak",
            }.get(st, "led_mode_idle")
            col_key = {
                "idle": "led_color_idle",
                "listening": "led_color_listen",
                "thinking": "led_color_think",
                "working": "led_color_work",
                "speaking": "led_color_speak",
            }.get(st, "led_color_idle")

            mode = int(c.get(mode_key, 0))
            bright = int(c.get("led_brightness", 80))
            if mode == 0 or bright <= 0:
                self._write_frame(0, 0, 0, 0)
            else:
                r, g, b = self._parse_hex(c.get(col_key, "#0088ff"))
                if mode == 2:  # Breathing
                    t = time.monotonic()
                    factor = 0.20 + 0.80 * (0.5 + 0.5 * math.sin(t * math.pi * 1.4))
                    self._write_frame(int(r * factor), int(g * factor), int(b * factor), bright)
                else:  # Solid
                    self._write_frame(r, g, b, bright)
            time.sleep(0.06)

    def start(self):
        if self.running:
            return
        self.running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self.running = False
        self._write_frame(0, 0, 0, 0)


class Speex2ChAEC:
    """Нативный 2-канальный C-эхоподавитель (libspeexdsp) + Residual Echo Suppressor + Noise Suppressor."""

    FRAME = 160       # 10 ms @ 16 kHz
    FILTER_LEN = 2048 # 128 ms эхо-хвост комнаты
    SR = 16000

    def __init__(self, lib_path: str = "/data/opt/porfiriy-stationd/lib64/libspeexdsp.so.1"):
        self.ready = False
        self._lib = None
        self._echo = None
        self._pp = None
        try:
            lib = ctypes.CDLL(lib_path)
            lib.speex_echo_state_init_mc.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
            lib.speex_echo_state_init_mc.restype = ctypes.c_void_p
            lib.speex_echo_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            lib.speex_echo_ctl.restype = ctypes.c_int
            lib.speex_echo_cancellation.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            lib.speex_echo_cancellation.restype = None
            lib.speex_preprocess_state_init.argtypes = [ctypes.c_int, ctypes.c_int]
            lib.speex_preprocess_state_init.restype = ctypes.c_void_p
            lib.speex_preprocess_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            lib.speex_preprocess_ctl.restype = ctypes.c_int
            lib.speex_preprocess_run.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            lib.speex_preprocess_run.restype = ctypes.c_int

            echo_st = lib.speex_echo_state_init_mc(self.FRAME, self.FILTER_LEN, 1, 2)
            sr_val = ctypes.c_int(self.SR)
            lib.speex_echo_ctl(echo_st, 24, ctypes.byref(sr_val))  # SPEEX_ECHO_SET_SAMPLING_RATE

            pp_st = lib.speex_preprocess_state_init(self.FRAME, self.SR)
            denoise = ctypes.c_int(1)
            lib.speex_preprocess_ctl(pp_st, 0, ctypes.byref(denoise))  # SPEEX_PREPROCESS_SET_DENOISE
            lib.speex_preprocess_ctl(pp_st, 24, ctypes.c_void_p(echo_st))  # SPEEX_PREPROCESS_SET_ECHO_STATE
            sup = ctypes.c_int(-35)
            sup_act = ctypes.c_int(-12)
            lib.speex_preprocess_ctl(pp_st, 20, ctypes.byref(sup))  # SPEEX_PREPROCESS_SET_ECHO_SUPPRESS
            lib.speex_preprocess_ctl(pp_st, 22, ctypes.byref(sup_act))  # SPEEX_PREPROCESS_SET_ECHO_SUPPRESS_ACTIVE

            self._lib = lib
            self._echo = echo_st
            self._pp = pp_st
            self.ready = True
            print("[STATIOND] Loaded native 2-ch SpeexDSP AEC + Residual Echo Suppressor (128ms tail)", flush=True)
        except Exception as e:
            print(f"[STATIOND] SpeexDSP not available ({e}), AEC will be bypassed", flush=True)

    def process(self, mic_i16: np.ndarray, fb_l_i16: np.ndarray, fb_r_i16: np.ndarray) -> np.ndarray:
        if not self.ready:
            return mic_i16
        n = len(mic_i16)
        out = np.empty(n, dtype=np.int16)
        # Масштабируем аппаратный feedback (ch 8/9) в 4x под динамический диапазон микрофона
        fb_l = np.clip(fb_l_i16.astype(np.int32) * 4, -32767, 32767).astype(np.int16)
        fb_r = np.clip(fb_r_i16.astype(np.int32) * 4, -32767, 32767).astype(np.int16)
        ref_blk = np.empty(self.FRAME * 2, dtype=np.int16)
        e_blk = np.empty(self.FRAME, dtype=np.int16)
        for off in range(0, n - self.FRAME + 1, self.FRAME):
            m_blk = np.ascontiguousarray(mic_i16[off : off + self.FRAME], dtype=np.int16)
            ref_blk[0::2] = fb_l[off : off + self.FRAME]
            ref_blk[1::2] = fb_r[off : off + self.FRAME]
            self._lib.speex_echo_cancellation(self._echo, m_blk.ctypes.data, ref_blk.ctypes.data, e_blk.ctypes.data)
            self._lib.speex_preprocess_run(self._pp, e_blk.ctypes.data)
            out[off : off + self.FRAME] = e_blk
        return out


class DSPProcessor:
    """DC-блокер + децимация 48->16 кГц + 2-канальный SpeexDSP AEC по ch 8/9 + мягкий лимитер."""

    def __init__(self):
        self.dc_blocker_enabled = True
        self.aec_enabled = True
        self.mic_gain = 3.0
        self.mic_channel = 2

        # Состояние IIR DC-блокера (R = 0.985 @ 16kHz -> cutoff ~38 Hz) для mic, fbL, fbR
        self._dc_state = {"mic": [0.0, 0.0], "fbl": [0.0, 0.0], "fbr": [0.0, 0.0]}
        self.aec = Speex2ChAEC()

    def _dc_block(self, x: np.ndarray, key: str) -> np.ndarray:
        if len(x) == 0:
            return x
        x = x - np.mean(x)
        r = 0.985
        x1, y1 = self._dc_state[key]
        out = np.empty_like(x)
        for i in range(len(x)):
            xi = float(x[i])
            yi = xi - x1 + r * y1
            x1 = xi
            y1 = yi
            out[i] = yi
        self._dc_state[key][0] = x1
        self._dc_state[key][1] = y1
        return out

    def process_48k_16ch(self, raw_bytes: bytes) -> np.ndarray:
        arr = np.frombuffer(raw_bytes, dtype=np.int16).reshape(-1, NUM_CHANNELS_HW)
        # Выбор 1 микрофона (по умолчанию ch2) устраняет гребенчатый фильтр на согласных 2-7 кГц;
        # -1 включает усреднение всех 4 PDM-микрофонов (ch 0, 2, 4, 7)
        if self.mic_channel in (0, 2, 4, 7):
            mic_48k = arr[:, self.mic_channel].astype(np.float32)
        else:
            mic_48k = (
                arr[:, 0].astype(np.float32)
                + arr[:, 2].astype(np.float32)
                + arr[:, 4].astype(np.float32)
                + arr[:, 7].astype(np.float32)
            ) * 0.25
        fb_l_48k = arr[:, 8].astype(np.float32)
        fb_r_48k = arr[:, 9].astype(np.float32)

        # Децимация 48 кГц -> 16 кГц
        n16 = len(mic_48k) // 3
        mic_16k = mic_48k[: n16 * 3].reshape(n16, 3).mean(axis=1)
        fbl_16k = fb_l_48k[: n16 * 3].reshape(n16, 3).mean(axis=1)
        fbr_16k = fb_r_48k[: n16 * 3].reshape(n16, 3).mean(axis=1)

        if self.dc_blocker_enabled:
            mic_16k = self._dc_block(mic_16k, "mic")
            fbl_16k = self._dc_block(fbl_16k, "fbl")
            fbr_16k = self._dc_block(fbr_16k, "fbr")

        # 2-канальный нативный SpeexDSP AEC + Residual Echo Suppressor (вычитает музыку до -29 дБ!)
        if self.aec_enabled and self.aec.ready and n16 == CHUNK_SAMPLES_16K:
            mic_i16 = np.clip(mic_16k, -32767.0, 32767.0).astype(np.int16)
            fbl_i16 = np.clip(fbl_16k, -32767.0, 32767.0).astype(np.int16)
            fbr_i16 = np.clip(fbr_16k, -32767.0, 32767.0).astype(np.int16)
            mic_16k = self.aec.process(mic_i16, fbl_i16, fbr_i16).astype(np.float32)

        if self.mic_gain != 1.0:
            mic_16k = mic_16k * float(self.mic_gain)

        # Мягкий лимитер (soft-knee tanh выше 24000) для защиты от клиппинга при высоком усилении
        peak = float(np.max(np.abs(mic_16k))) if len(mic_16k) else 0.0
        if peak > 24000.0:
            mic_16k = np.tanh(mic_16k / 28000.0) * 30000.0

        np.clip(mic_16k, -32767.0, 32767.0, out=mic_16k)
        return mic_16k.astype(np.int16)


class LocalOWW:
    """Локальный движок вейкворда на 1 потоке ONNX Runtime.
    Автоматически распознаёт формат модели:
    - LiveKit WakeWord v2 standalone stateful streaming ONNX (chunk [1, 1280] + state caches -> score + *_out, ~19 мс)
    - Классический openWakeWord (melspectrogram.onnx + embedding_model.onnx + классификатор [1, N, 96], ~42 мс)
    """

    def __init__(self, models_dir: str, ww_model: str = "porfiriy.onnx", threads: int = 1):
        self.models_dir = models_dir
        self.ww_model = ww_model
        self.threads = threads
        self.backend_mode = "oww"
        self.mel_sess = None
        self.emb_sess = None
        self.state_specs = []
        self.state_tensors = {}
        self._load()

    def _load(self):
        so = ort.SessionOptions()
        so.intra_op_num_threads = self.threads
        so.inter_op_num_threads = 1
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        ww_path = self.ww_model if os.path.isabs(self.ww_model) else os.path.join(self.models_dir, self.ww_model)
        self.ww_sess = ort.InferenceSession(ww_path, sess_options=so, providers=["CPUExecutionProvider"])
        ww_inputs = self.ww_sess.get_inputs()
        ww_outputs = self.ww_sess.get_outputs()

        # Автодетект LiveKit WakeWord v2 standalone stateful ONNX (вход chunk [1, 1280] + state-кэши)
        first_shape = ww_inputs[0].shape if ww_inputs else []
        is_stateful_v2 = (
            len(ww_inputs) > 1
            and len(ww_inputs) == len(ww_outputs)
            and (ww_inputs[0].name == "chunk" or (len(first_shape) == 2 and first_shape[1] == CHUNK_SAMPLES_16K))
        )
        if is_stateful_v2:
            self.backend_mode = "livekit_v2"
            self.ww_in = ww_inputs[0].name
            self.state_specs = [
                (
                    inp.name,
                    [d if isinstance(d, int) and d > 0 else 1 for d in inp.shape],
                    np.int64 if "int64" in inp.type else np.float32,
                )
                for inp in ww_inputs[1:]
            ]
            print(
                f"[STATIOND] Loaded LiveKit v2 standalone streaming WW model: {os.path.basename(ww_path)} "
                f"(states={len(self.state_specs)}, input={self.ww_in}{first_shape})",
                flush=True,
            )
            self.reset()
            return

        # Классический 3-ступенчатый openWakeWord
        self.backend_mode = "oww"
        mel_path = os.path.join(self.models_dir, "melspectrogram.onnx")
        emb_path = os.path.join(self.models_dir, "embedding_model.onnx")

        self.mel_sess = ort.InferenceSession(mel_path, sess_options=so, providers=["CPUExecutionProvider"])
        self.emb_sess = ort.InferenceSession(emb_path, sess_options=so, providers=["CPUExecutionProvider"])

        self.mel_in = self.mel_sess.get_inputs()[0].name
        self.emb_in = self.emb_sess.get_inputs()[0].name
        self.ww_in = ww_inputs[0].name
        ww_shape = ww_inputs[0].shape
        self.emb_window = int(ww_shape[1]) if len(ww_shape) >= 2 and isinstance(ww_shape[1], int) else 16
        print(
            f"[STATIOND] Loaded openWakeWord model: {os.path.basename(ww_path)} (window={self.emb_window})",
            flush=True,
        )
        self.reset()

    def reset(self):
        if self.backend_mode == "livekit_v2":
            self.state_tensors = {
                name: np.zeros(shape, dtype=dtype)
                for name, shape, dtype in self.state_specs
            }
            return
        self.raw_tail = np.zeros(480, dtype=np.int16)
        self.mel_buffer = np.ones((76, 32), dtype=np.float32)
        self.emb_buffer = np.zeros((self.emb_window, 96), dtype=np.float32)
        self.frames_seen = 0

    def predict(self, samples_i16: np.ndarray) -> float:
        if self.backend_mode == "livekit_v2":
            chunk_f32 = (samples_i16.astype(np.float32) / 32768.0)[None, :]
            feed = {self.ww_in: chunk_f32}
            feed.update(self.state_tensors)
            outs = self.ww_sess.run(None, feed)
            for idx, (name, _, _) in enumerate(self.state_specs, start=1):
                self.state_tensors[name] = outs[idx]
            return float(np.squeeze(outs[0]))

        audio_in = np.concatenate([self.raw_tail, samples_i16]).astype(np.float32)[None, :]
        self.raw_tail = samples_i16[-480:].copy()

        mel = np.squeeze(self.mel_sess.run(None, {self.mel_in: audio_in})[0])
        if mel.ndim == 1:
            mel = mel[None, :]
        mel = mel / 10.0 + 2.0

        n_new = mel.shape[0]
        if n_new >= 76:
            self.mel_buffer = mel[-76:].astype(np.float32)
        else:
            self.mel_buffer = np.roll(self.mel_buffer, -n_new, axis=0)
            self.mel_buffer[-n_new:] = mel.astype(np.float32)

        self.frames_seen += n_new
        if self.frames_seen < 76:
            return 0.0

        emb = self.emb_sess.run(None, {self.emb_in: self.mel_buffer[None, :, :, None]})[0].reshape(96)
        self.emb_buffer = np.roll(self.emb_buffer, -1, axis=0)
        self.emb_buffer[-1] = emb

        ww_out = self.ww_sess.run(None, {self.ww_in: self.emb_buffer[None, :, :]})[0]
        return float(np.squeeze(ww_out))


class LocalSileroVAD:
    """Нейросетевой детектор человеческой речи Silero VAD v5 (ONNX, ~4мс/фрейм @ 16кГц).
    Отличает реальную речь от стука посуды, воды, хлопков и бытового шума."""

    WINDOW = 512   # 32 ms @ 16 kHz
    CONTEXT = 64   # 4 ms context (Silero VAD v5)
    SR = 16000

    def __init__(self, models_dir: str, model_name: str = "silero_vad.onnx", threads: int = 1):
        self.ready = False
        self.sess = None
        path = os.path.join(models_dir, model_name)
        if not os.path.exists(path):
            print(f"[STATIOND] Silero VAD not found at {path}, using RMS fallback", flush=True)
            return
        try:
            so = ort.SessionOptions()
            so.intra_op_num_threads = threads
            so.inter_op_num_threads = 1
            so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            self.sess = ort.InferenceSession(path, sess_options=so, providers=["CPUExecutionProvider"])
            self._sr = np.array(self.SR, dtype=np.int64)
            self.reset()
            self.ready = True
            print("[STATIOND] Loaded Silero VAD v5 ONNX (neural speech endpointing)", flush=True)
        except Exception as e:
            print(f"[STATIOND] Silero VAD load failed ({e}), using RMS fallback", flush=True)

    def reset(self):
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, self.CONTEXT), dtype=np.float32)
        self._buf = np.empty(0, dtype=np.float32)

    def process_chunk(self, samples_i16: np.ndarray) -> float:
        """Возвращает максимальную вероятность человеческой речи (0.0..1.0) в текущем чанке."""
        if not self.ready:
            return -1.0
        f32 = samples_i16.astype(np.float32) * (1.0 / 32768.0)
        if len(self._buf):
            f32 = np.concatenate([self._buf, f32])
        max_prob = 0.0
        pos = 0
        n = len(f32)
        while pos + self.WINDOW <= n:
            chunk = f32[pos : pos + self.WINDOW][None, :]
            x = np.concatenate([self._context, chunk], axis=1)
            self._context = x[:, -self.CONTEXT:]
            out, self._state = self.sess.run(None, {"input": x, "state": self._state, "sr": self._sr})
            p = float(out[0][0])
            if p > max_prob:
                max_prob = p
            pos += self.WINDOW
        self._buf = f32[pos:]
        return max_prob


class NonBlockingAudioPlayer:
    """Фоновый неблокирующий плеер для aplay (24 кГц PCM).
    Никогда не блокирует asyncio event loop (устраняет keepalive ping timeout на длинных ответах)
    и гарантированно доигрывает буфер до конца перед переходом в idle / follow_up."""

    def __init__(self):
        self._q: queue.Queue = queue.Queue()
        self._proc = None
        self._playing = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    @property
    def is_playing(self) -> bool:
        with self._lock:
            return self._playing or not self._q.empty()

    def write(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        with self._lock:
            self._playing = True
        self._q.put(("pcm", pcm_bytes))

    def finish_turn(self, loop, on_done) -> None:
        self._q.put(("eof", loop, on_done))

    def stop_now(self) -> None:
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        with self._lock:
            self._playing = False
            proc = self._proc
            self._proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.kill()
            except Exception:
                pass

    def _ensure_proc(self):
        if self._proc is None or self._proc.poll() is not None:
            aplay_cmd = (
                ["/data/opt/shairport-sync/bin/aplay64", "-t", "raw", "-f", "S16_LE", "-c", "1", "-r", "24000", "-q"]
                if os.path.exists("/data/opt/shairport-sync/bin/aplay64")
                else ["aplay", "-D", "default", "-t", "raw", "-f", "S16_LE", "-c", "1", "-r", "24000", "-q"]
            )
            self._proc = subprocess.Popen(
                aplay_cmd,
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        return self._proc

    def _close_proc_graceful(self):
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=45.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _worker(self):
        while True:
            item = self._q.get()
            kind = item[0]
            if kind == "pcm":
                try:
                    p = self._ensure_proc()
                    p.stdin.write(item[1])
                    p.stdin.flush()
                except Exception:
                    self._close_proc_graceful()
            elif kind == "eof":
                _, loop, on_done = item
                self._close_proc_graceful()
                with self._lock:
                    self._playing = False
                if loop and on_done and not loop.is_closed():
                    try:
                        loop.call_soon_threadsafe(on_done)
                    except Exception:
                        pass


MASTER_VOICE_BASE_PCT = 62
MUSIC_VOL_STATE_PATH = "/tmp/porfiriy_music_vol"
_music_vol_state = {"pct": 100, "ducked": False}


def _load_music_vol() -> int:
    try:
        if os.path.exists(MUSIC_VOL_STATE_PATH):
            val = int(open(MUSIC_VOL_STATE_PATH).read().strip())
            _music_vol_state["pct"] = max(10, min(100, val))
    except Exception:
        pass
    return _music_vol_state["pct"]


def _save_music_vol(pct: int) -> None:
    try:
        with open(MUSIC_VOL_STATE_PATH, "w") as f:
            f.write(str(int(pct)))
    except Exception:
        pass


def _ensure_master_voice_baseline() -> None:
    try:
        subprocess.run(["amixer", "set", "Master", f"{MASTER_VOICE_BASE_PCT}%"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0)
        print(f"[STATIOND] Master voice baseline -> {MASTER_VOICE_BASE_PCT}%", flush=True)
    except Exception:
        pass


def duck_music(enable: bool):
    if enable and (os.path.exists("/data/opt/disable_ducking") or os.path.exists("/tmp/disable_ducking")):
        return
    _music_vol_state["ducked"] = bool(enable)
    cur_pct = _music_vol_state["pct"]
    target = min(25, cur_pct) if enable else cur_pct
    subprocess.Popen(["amixer", "set", "Music", f"{target}%"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def pcm16_to_wav_bytes(pcm: bytes, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return buf.getvalue()


def get_station_mac() -> str:
    env_mac = os.environ.get("PORFIRIY_MAC", "").strip().lower()
    if env_mac:
        return env_mac
    for iface in ("wlan0", "eth0"):
        p = f"/sys/class/net/{iface}/address"
        if os.path.exists(p):
            try:
                return open(p).read().strip().lower()
            except Exception:
                pass
    return "yandex_station_native"


def get_station_ip() -> str:
    try:
        out = subprocess.check_output("ip route get 1 | awk '{print $NF;exit}'", shell=True, text=True).strip()
        if out:
            return out
    except Exception:
        pass
    return "127.0.0.1"


def _apply_music_volume(level=None, delta=None) -> int:
    """Регулирует громкость музыки через ALSA Music (не трогая Master для голоса/шиммеров)."""
    cur_pct = _music_vol_state["pct"]
    try:
        if level is not None:
            v = float(level)
            pct = int(round(v * 100)) if v <= 1.0 else int(round(v))
        elif delta is not None:
            d = float(delta)
            step = int(round(d * 100)) if abs(d) <= 1.0 else int(round(d))
            pct = cur_pct + step
        else:
            return cur_pct
        pct = max(10, min(100, pct))
        _music_vol_state["pct"] = pct
        _save_music_vol(pct)
        apply_pct = min(25, pct) if _music_vol_state["ducked"] else pct
        subprocess.run(["amixer", "set", "Music", f"{apply_pct}%"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0)
        print(f"[STATIOND] Volume Music -> {pct}% (applied={apply_pct}%)", flush=True)
        return pct
    except Exception as e:
        print(f"[STATIOND] Volume Music error: {e}", flush=True)
        return cur_pct


class ShairportMetadataDacp:
    """Lightweight reader for /tmp/shairport-sync-metadata + direct DACP HTTP client."""

    PIPE_PATH = "/tmp/shairport-sync-metadata"
    STATE_FILE = "/tmp/porfiriy_airplay_meta.json"
    TAGS = {"daid", "acre", "pbeg", "pend", "pvol", "clip", "minm", "asar", "asal"}
    ACTION_MAP = {
        "pause": "pause",
        "play": "play",
        "stop": "stop",
        "next": "nextitem",
        "previous": "previtem",
        "volume_up": "volumeup",
        "volume_down": "volumedown",
    }

    def __init__(self):
        self._lock = threading.Lock()
        self._state = {
            "session_active": False,
            "dacp_id": "",
            "active_remote": "",
            "client_ip": "",
            "pvol_db": None,
            "title": "",
            "artist": "",
            "album": "",
            "updated_at": 0.0,
        }
        self._endpoint_cache = {}
        self._thread = None
        self._stop_event = threading.Event()
        self._load_state()

    def _load_state(self):
        try:
            if os.path.exists(self.STATE_FILE):
                with open(self.STATE_FILE, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                if isinstance(saved, dict):
                    with self._lock:
                        for k in ("session_active", "dacp_id", "active_remote", "client_ip", "pvol_db", "title", "artist", "album", "updated_at"):
                            if k in saved:
                                self._state[k] = saved[k]
        except Exception:
            pass

    def _save_state(self):
        try:
            tmp = self.STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._state, f)
            os.replace(tmp, self.STATE_FILE)
        except Exception:
            pass

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._reader_loop, name="shairport_meta", daemon=True)
        self._thread.start()

    def _reader_loop(self):
        import base64
        import re as _re

        item_re = _re.compile(
            r"<item><type>([0-9a-fA-F]+)</type><code>([0-9a-fA-F]+)</code><length>(\d+)</length>\s*"
            r"(?:<data encoding=\"base64\">\s*(.*?)\s*</data>)?\s*</item>",
            _re.S,
        )
        buf = ""
        while not self._stop_event.is_set():
            if not os.path.exists(self.PIPE_PATH):
                time.sleep(1.0)
                continue
            try:
                with open(self.PIPE_PATH, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if self._stop_event.is_set():
                            break
                        buf += line
                        while True:
                            m = item_re.search(buf)
                            if not m:
                                if len(buf) > 65536:
                                    buf = buf[-16384:]
                                break
                            buf = buf[m.end():]
                            try:
                                code = bytes.fromhex(m.group(2)).decode("ascii", errors="replace")
                            except Exception:
                                continue
                            if code not in self.TAGS:
                                continue
                            b64 = (m.group(4) or "").strip()
                            val = ""
                            if b64:
                                try:
                                    val = base64.b64decode(b64).decode("utf-8", errors="replace")
                                except Exception:
                                    val = ""
                            self._apply_tag(code, val)
            except Exception:
                time.sleep(1.0)

    def _apply_tag(self, code: str, val: str):
        with self._lock:
            now = time.time()
            self._state["updated_at"] = now
            if code == "pbeg":
                self._state["session_active"] = True
            elif code == "pend":
                self._state["session_active"] = False
            elif code == "daid":
                clean = val.strip()
                if clean and clean != self._state["dacp_id"]:
                    self._endpoint_cache.pop(self._state["dacp_id"], None)
                    self._state["dacp_id"] = clean
            elif code == "acre":
                self._state["active_remote"] = val.strip()
            elif code == "clip":
                self._state["client_ip"] = val.strip()
            elif code == "pvol":
                try:
                    self._state["pvol_db"] = float(val.split(",")[0].strip())
                except Exception:
                    pass
            elif code == "minm":
                self._state["title"] = val.strip()
            elif code == "asar":
                self._state["artist"] = val.strip()
            elif code == "asal":
                self._state["album"] = val.strip()
            if code in ("daid", "acre", "clip", "pbeg", "pend", "minm", "asar", "asal"):
                self._save_state()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "session_active": bool(self._state["session_active"]),
                "client_ip": self._state["client_ip"],
                "dacp_ready": bool(self._state["dacp_id"] and self._state["active_remote"]),
                "title": self._state["title"],
                "artist": self._state["artist"],
                "album": self._state["album"],
                "pvol_db": self._state["pvol_db"],
            }

    def _resolve_dacp_endpoint(self, dacp_id: str):
        import socket
        import struct
        if not dacp_id:
            return None, None
        q = b"\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x05_dacp\x04_tcp\x05local\x00\x00\x0c\x00\x01"
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.settimeout(2.0)
            s.sendto(q, ("224.0.0.251", 5353))
            target = dacp_id.lower().encode("ascii", errors="ignore")
            while True:
                try:
                    data, addr = s.recvfrom(4096)
                except socket.timeout:
                    break
                if target in data.lower():
                    idx = data.find(b"\x00\x21\x00\x01")
                    port = None
                    if idx != -1 and idx + 16 <= len(data):
                        port = struct.unpack("!H", data[idx + 14:idx + 16])[0]
                    if port:
                        return addr[0], port
        except Exception:
            pass
        finally:
            try:
                s.close()
            except Exception:
                pass
        return None, None

    def send_dacp(self, action: str, level=None) -> dict:
        import urllib.request

        act = str(action or "").strip().lower()
        if act != "volume_set":
            cmd = self.ACTION_MAP.get(act)
            if not cmd:
                return {"ok": False, "via": "none", "status": None, "error": f"Unknown action: {act}"}
        else:
            cmd = None

        with self._lock:
            dacp_id = self._state["dacp_id"]
            acre = self._state["active_remote"]
            pvol_db = self._state["pvol_db"]
            cached = self._endpoint_cache.get(dacp_id) if dacp_id else None

        if dacp_id and acre:
            steps = 2 if act in ("volume_up", "volume_down") else 1
            step_delay = 0.12
            if act == "volume_set":
                try:
                    raw_l = float(level if level is not None else 50.0)
                    target_pct = max(0.0, min(100.0, raw_l * 100.0 if raw_l <= 1.0 else raw_l))
                except (TypeError, ValueError):
                    return {"ok": False, "via": "dacp", "status": None, "error": f"Invalid level: {level}"}
                cur_pct = (
                    50.0 if pvol_db is None
                    else (0.0 if pvol_db <= -100.0 else max(0.0, min(100.0, (pvol_db + 30.0) / 30.0 * 100.0)))
                )
                diff_steps = max(-12, min(12, int(round((target_pct - cur_pct) / 6.25))))
                if diff_steps == 0:
                    return {"ok": True, "via": "dacp", "status": 200, "error": None}
                cmd = "volumeup" if diff_steps > 0 else "volumedown"
                steps = abs(diff_steps)
                step_delay = 0.08
            ip, port = cached if cached else self._resolve_dacp_endpoint(dacp_id)
            if ip and port:
                with self._lock:
                    self._endpoint_cache[dacp_id] = (ip, port)
                last_status = None
                for attempt in range(2):
                    try:
                        for idx in range(steps):
                            url = f"http://{ip}:{port}/ctrl-int/1/{cmd}"
                            req = urllib.request.Request(url, headers={"Active-Remote": acre})
                            with urllib.request.urlopen(req, timeout=2.5) as resp:
                                last_status = resp.status
                            if idx + 1 < steps:
                                time.sleep(step_delay)
                        return {"ok": True, "via": "dacp", "status": last_status, "error": None}
                    except Exception as e_http:
                        if attempt == 0:
                            ip, port = self._resolve_dacp_endpoint(dacp_id)
                            if ip and port:
                                with self._lock:
                                    self._endpoint_cache[dacp_id] = (ip, port)
                                continue
                        if act not in ("stop", "pause"):
                            return {"ok": False, "via": "dacp", "status": last_status, "error": str(e_http)}
                        break

        if act in ("stop", "pause"):
            try:
                subprocess.run(
                    ["/bin/sh", "/etc/init.d/S98shairport-sync", "restart"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                    check=False,
                )
                with self._lock:
                    self._state["session_active"] = False
                return {"ok": True, "via": "shairport_restart", "status": 200, "error": None}
            except Exception as e_rst:
                return {"ok": False, "via": "shairport_restart", "status": None, "error": str(e_rst)}

        return {"ok": False, "via": "none", "status": None, "error": "DACP unavailable for current AirPlay session"}


def _is_airplay_playing(player_obj=None) -> bool:
    try:
        if player_obj is not None and getattr(player_obj, "_proc", None) is not None and player_obj._proc.poll() is None:
            return False
        with open("/proc/asound/card0/pcm0p/sub0/status", "r") as f:
            return "RUNNING" in f.read()
    except Exception:
        return False


def _cleanup_hung_arecord_hw02() -> int:
    """Safely terminate only hung `arecord` processes holding `hw:0,2` (never touches `S40adc` / `hw:0,1`)."""
    my_pid = os.getpid()
    matched_pids = []
    try:
        entries = os.listdir("/proc")
    except Exception:
        return 0
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
        except Exception:
            continue
        if not raw:
            continue
        args = [part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part]
        if not args:
            continue
        exe_base = os.path.basename(args[0])
        is_arecord = (exe_base == "arecord") or any(os.path.basename(a) == "arecord" for a in args[:2])
        if not is_arecord:
            continue
        has_hw02 = any("hw:0,2" in a for a in args)
        has_hw01 = any("hw:0,1" in a for a in args)
        if has_hw02 and not has_hw01:
            matched_pids.append(pid)
    if not matched_pids:
        return 0
    signalled = []
    for pid in matched_pids:
        try:
            os.kill(pid, signal.SIGTERM)
            signalled.append(pid)
        except ProcessLookupError:
            pass
        except Exception as exc:
            print(f"[STATIOND] Failed to SIGTERM orphan arecord pid={pid}: {exc}", flush=True)
    if signalled:
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            alive = [p for p in signalled if os.path.exists(f"/proc/{p}")]
            if not alive:
                break
            time.sleep(0.05)
        for pid in signalled:
            if os.path.exists(f"/proc/{pid}"):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except Exception as exc:
                    print(f"[STATIOND] Failed to SIGKILL orphan arecord pid={pid}: {exc}", flush=True)
        print(f"[STATIOND] Cleaned up orphan arecord hw:0,2 pids: {signalled}", flush=True)
    return len(signalled)


async def _stop_arecord_proc(proc) -> None:
    if not proc or proc.returncode is not None:
        return
    try:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            print("[STATIOND] arecord did not exit after SIGTERM within 2s, sending SIGKILL...", flush=True)
            try:
                proc.kill()
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
    except ProcessLookupError:
        pass
    except Exception as exc:
        print(f"[STATIOND] Error stopping arecord: {exc}", flush=True)


async def _read_arecord_stderr(proc) -> str:
    if not proc or not getattr(proc, "stderr", None):
        return ""
    try:
        data = await asyncio.wait_for(proc.stderr.read(1024), timeout=0.5)
        return data.decode("utf-8", errors="ignore").replace("\n", " ").strip()
    except Exception:
        return ""


async def run_daemon():
    _load_music_vol()
    _ensure_master_voice_baseline()
    fallback_host = os.environ.get("PORFIRIY_HOST", "").strip()
    if not fallback_host and os.path.exists("/data/opt/porfiriy_host"):
        fallback_host = open("/data/opt/porfiriy_host").read().strip()
    fallback_port = int(os.environ.get("PORFIRIY_WS_PORT", "8765"))
    models_dir = os.environ.get("PORFIRIY_MODELS_DIR", "/data/opt/porfiriy-stationd/models")
    default_ww_model = os.environ.get("PORFIRIY_WW_MODEL", "").strip()
    saved = load_local_config()
    chosen_ww_model = str(saved.get("ww_model") or default_ww_model or "").strip()
    chosen_ww_path = (
        chosen_ww_model if (chosen_ww_model and os.path.isabs(chosen_ww_model))
        else (os.path.join(models_dir, chosen_ww_model) if chosen_ww_model else "")
    )
    if not (chosen_ww_model and os.path.exists(chosen_ww_path) and os.path.getsize(chosen_ww_path) > 0):
        latest_ww = pick_latest_ww_model(models_dir, fallback="porfiriy.onnx")
        if chosen_ww_model:
            print(f"[STATIOND] Configured ww_model '{chosen_ww_model}' missing/empty, using latest available: {latest_ww}", flush=True)
        else:
            print(f"[STATIOND] No ww_model in local config, selected latest model: {latest_ww}", flush=True)
        chosen_ww_model = latest_ww
    print(f"[STATIOND] Using wake word model: {chosen_ww_model}", flush=True)

    mac = get_station_mac()
    shairport_meta = ShairportMetadataDacp()
    shairport_meta.start()
    led = StationLEDController()
    led.start()
    dsp = DSPProcessor()
    oww = LocalOWW(models_dir, ww_model=chosen_ww_model, threads=1)
    vad = LocalSileroVAD(models_dir, threads=1)

    state = {
        "mode": "idle",  # idle | listening | thinking | speaking
        "ww_threshold": 0.90,
        "ww_capture_enabled": False,
        "ww_capture_threshold": 0.55,
        "ww_vad_threshold": 0.35,   # VAD-гейт: пик speech_prob за окно >= порога (0 = выкл)
        "ww_vad_window_s": 1.0,
        "ww_patience": 2,           # чанков (по 80 мс) подряд скор >= порога
        "ww_hits": 0,
        "vad_hist": [],
        "capture_cooldown_until": 0.0,
        "nm_active": False,
        "nm_peak_score": 0.0,
        "nm_peak_rms": -60.0,
        "nm_start_time": 0.0,
        "nm_mode": "idle",
        "pdm_gain": 40,
        "barge_in_enabled": False,
        "silence_timeout_ms": 1600,
        "max_utterance_s": 20.0,
        "listen_timeout_s": 7.0,
        "eos_snr_gate_enabled": False,
        "eos_snr_margin_db": 3.5,
        "eos_vad_keep_threshold": 0.35,
        "eos_bg_dbfs": -60.0,
        "eos_speaker_ref_dbfs": -20.0,
        "eos_gate_dbfs": -90.0,
        "cooldown_until": 0.0,
        "listen_start": 0.0,
        "speech_start": 0.0,
        "last_speech": 0.0,
        "user_spoke": False,
        "speech_frames": 0,
        "is_follow_up": False,
        "follow_up_timeout_s": 5.0,
        "noise_floor_rms": 120.0,
        "peak_score": 0.0,
        "peak_time": 0.0,
        "last_tel_time": 0.0,
    }

    local_cfg = {
        "ww_model": chosen_ww_model,
        "ww_threshold": 0.90,
        "ww_capture_enabled": False,
        "ww_capture_threshold": 0.55,
        "ww_vad_threshold": 0.35,
        "ww_patience": 2,
        "pdm_gain": 40,
        "mic_gain": 4.0,
        "dc_blocker_enabled": True,
        "aec_enabled": True,
        "barge_in_enabled": False,
        "silence_timeout_ms": 1600,
        "max_utterance_s": 20,
        "listen_timeout_s": 7,
        "eos_snr_gate_enabled": False,
        "eos_snr_margin_db": 3.5,
        "eos_vad_keep_threshold": 0.35,
        "led_brightness": 80,
        "led_mode_idle": 0,
        "led_color_idle": "#000000",
        "led_mode_listen": 1,
        "led_color_listen": "#0088ff",
        "led_mode_think": 2,
        "led_color_think": "#ffaa00",
        "led_mode_speak": 1,
        "led_color_speak": "#00ff88",
    }

    def ww_gate(score: float, vad_p: float, now: float, threshold_override: float = None, min_patience: int = None):
        """Подтверждение срабатывания: patience (N чанков подряд) + пик Silero VAD за окно.
        Поток в openWakeWord НЕ режется — VAD работает параллельно и только подтверждает."""
        hist = state["vad_hist"]
        if vad_p >= 0.0:
            hist.append((now, vad_p))
        cutoff = now - state["ww_vad_window_s"]
        while hist and hist[0][0] < cutoff:
            hist.pop(0)
        eff_thr = threshold_override if threshold_override is not None else state["ww_threshold"]
        req_patience = max(int(state["ww_patience"]), int(min_patience)) if min_patience is not None else state["ww_patience"]
        if score >= eff_thr:
            state["ww_hits"] += 1
        else:
            state["ww_hits"] = 0
            return False, ""
        if state["ww_hits"] < req_patience:
            return False, "patience"
        vthr = state["ww_vad_threshold"]
        if vad.ready and vthr > 0.0:
            peak = max((p for _, p in hist), default=0.0)
            if peak < vthr:
                if state["ww_hits"] == req_patience:
                    print(f"[STATIOND] WW rejected by VAD gate: score={score:.3f} vad_peak={peak:.2f} < {vthr:.2f}", flush=True)
                return False, "vad"
        state["ww_hits"] = 0
        return True, ""

    def apply_config(cfg: dict, persist: bool = True):
        nonlocal oww, chosen_ww_model
        req_model = str(cfg.get("ww_model") or "").strip()
        if req_model and req_model != chosen_ww_model:
            req_path = req_model if os.path.isabs(req_model) else os.path.join(models_dir, req_model)
            if os.path.exists(req_path) and os.path.getsize(req_path) > 0:
                try:
                    new_oww = LocalOWW(models_dir, ww_model=req_model, threads=1)
                    oww = new_oww
                    chosen_ww_model = req_model
                    local_cfg["ww_model"] = req_model
                    print(f"[STATIOND] Switched wake word model via config -> {req_model}", flush=True)
                except Exception as e_sw:
                    print(f"[STATIOND] Failed to switch ww_model to '{req_model}': {e_sw}", flush=True)
        if "ww_threshold" in cfg and cfg["ww_threshold"] is not None:
            state["ww_threshold"] = float(cfg["ww_threshold"])
            local_cfg["ww_threshold"] = state["ww_threshold"]
        if "ww_capture_enabled" in cfg and cfg["ww_capture_enabled"] is not None:
            state["ww_capture_enabled"] = bool(cfg["ww_capture_enabled"])
            local_cfg["ww_capture_enabled"] = state["ww_capture_enabled"]
            if not state["ww_capture_enabled"]:
                state["nm_active"] = False
        if "ww_capture_threshold" in cfg and cfg["ww_capture_threshold"] is not None:
            cap_thr = max(0.05, min(0.99, float(cfg["ww_capture_threshold"])))
            state["ww_capture_threshold"] = cap_thr
            local_cfg["ww_capture_threshold"] = cap_thr
        if "ww_vad_threshold" in cfg and cfg["ww_vad_threshold"] is not None:
            state["ww_vad_threshold"] = max(0.0, min(0.9, float(cfg["ww_vad_threshold"])))
            local_cfg["ww_vad_threshold"] = state["ww_vad_threshold"]
        if "ww_patience" in cfg and cfg["ww_patience"] is not None:
            state["ww_patience"] = max(1, min(6, int(cfg["ww_patience"])))
            local_cfg["ww_patience"] = state["ww_patience"]
        if "dc_blocker_enabled" in cfg and cfg["dc_blocker_enabled"] is not None:
            dsp.dc_blocker_enabled = bool(cfg["dc_blocker_enabled"])
            local_cfg["dc_blocker_enabled"] = dsp.dc_blocker_enabled
        if "aec_enabled" in cfg and cfg["aec_enabled"] is not None:
            dsp.aec_enabled = bool(cfg["aec_enabled"])
            local_cfg["aec_enabled"] = dsp.aec_enabled
        if "barge_in_enabled" in cfg and cfg["barge_in_enabled"] is not None:
            state["barge_in_enabled"] = bool(cfg["barge_in_enabled"])
            local_cfg["barge_in_enabled"] = state["barge_in_enabled"]
        if "silence_timeout_ms" in cfg and cfg["silence_timeout_ms"] is not None:
            sil_ms = max(400, min(4000, int(cfg["silence_timeout_ms"])))
            state["silence_timeout_ms"] = sil_ms
            local_cfg["silence_timeout_ms"] = sil_ms
        if "max_utterance_s" in cfg and cfg["max_utterance_s"] is not None:
            max_u = max(6.0, min(35.0, float(cfg["max_utterance_s"])))
            state["max_utterance_s"] = max_u
            local_cfg["max_utterance_s"] = int(round(max_u))
        if "listen_timeout_s" in cfg and cfg["listen_timeout_s"] is not None:
            l_to = max(3.0, min(20.0, float(cfg["listen_timeout_s"])))
            state["listen_timeout_s"] = l_to
            local_cfg["listen_timeout_s"] = int(round(l_to))
        if "eos_snr_gate_enabled" in cfg and cfg["eos_snr_gate_enabled"] is not None:
            state["eos_snr_gate_enabled"] = bool(cfg["eos_snr_gate_enabled"])
            local_cfg["eos_snr_gate_enabled"] = state["eos_snr_gate_enabled"]
        if "eos_snr_margin_db" in cfg and cfg["eos_snr_margin_db"] is not None:
            m_db = max(1.0, min(12.0, float(cfg["eos_snr_margin_db"])))
            state["eos_snr_margin_db"] = m_db
            local_cfg["eos_snr_margin_db"] = m_db
        if "eos_vad_keep_threshold" in cfg and cfg["eos_vad_keep_threshold"] is not None:
            v_keep = max(0.35, min(0.85, float(cfg["eos_vad_keep_threshold"])))
            state["eos_vad_keep_threshold"] = v_keep
            local_cfg["eos_vad_keep_threshold"] = v_keep
        if "mic_gain" in cfg and cfg["mic_gain"] is not None:
            dsp.mic_gain = max(0.2, min(20.0, float(cfg["mic_gain"])))
            local_cfg["mic_gain"] = dsp.mic_gain
        if "mic_channel" in cfg and cfg["mic_channel"] is not None:
            ch_val = int(cfg["mic_channel"])
            dsp.mic_channel = ch_val if ch_val in (0, 2, 4, 7, -1) else 2
            local_cfg["mic_channel"] = dsp.mic_channel
        if "pdm_gain" in cfg and cfg["pdm_gain"] is not None:
            pdm_val = max(0, min(48, int(cfg["pdm_gain"])))
            state["pdm_gain"] = pdm_val
            local_cfg["pdm_gain"] = pdm_val
            subprocess.Popen(
                ["amixer", "cset", "numid=42", str(pdm_val)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        led.update_config(cfg)
        for k in PERSISTED_KEYS:
            if k.startswith("led_") and k in cfg and cfg[k] is not None:
                local_cfg[k] = cfg[k]
        if persist:
            save_local_config(local_cfg)

    # Применяем сохранённый локальный конфиг сразу при старте (ещё до подключения к серверу!)
    if saved:
        apply_config(saved, persist=False)
        print(f"[STATIOND] Loaded local config.json: model={chosen_ww_model} thr={state['ww_threshold']:.2f} pdm={state['pdm_gain']} gain={dsp.mic_gain:.1f}x", flush=True)
    else:
        apply_config(local_cfg, persist=True)

    duck_music(False)

    preroll = collections.deque(maxlen=6)    # ~0.48s @ 80ms
    debug_ring = collections.deque(maxlen=38)  # ~3.0s @ 80ms
    bg_dbfs_ring = collections.deque(maxlen=70)  # ~5.6s @ 80ms
    player = NonBlockingAudioPlayer()
    loop = asyncio.get_running_loop()

    def _snapshot_eos_context(current_dbfs: float) -> None:
        # Исключаем последние 8 чанков (~0.64с), чтобы сам вейкворд не попал в оценку фона
        bg_vals = list(bg_dbfs_ring)
        older = bg_vals[:-8] if len(bg_vals) > 12 else bg_vals
        if len(older) >= 5:
            s_vals = sorted(older)
            bg_p80 = float(s_vals[min(len(s_vals) - 1, int(len(s_vals) * 0.80))])
        else:
            bg_p80 = round(20.0 * math.log10(max(1.0, state["noise_floor_rms"]) / 32768.0), 1)
        state["eos_bg_dbfs"] = round(bg_p80, 1)

        ref_vals = [float(current_dbfs)]
        for pr in list(preroll):
            if pr:
                pr_i16 = np.frombuffer(pr, dtype=np.int16)
                if len(pr_i16):
                    pr_rms = float(np.sqrt(np.mean(pr_i16.astype(np.float32) ** 2)))
                    ref_vals.append(20.0 * math.log10(max(1.0, pr_rms) / 32768.0))
        wake_ref = max(ref_vals) if ref_vals else float(current_dbfs)
        state["eos_speaker_ref_dbfs"] = round(max(bg_p80 + 3.0, wake_ref), 1)

    def _go_idle_after_playback():
        duck_music(False)
        oww.reset()
        state["mode"] = "idle"
        state["is_follow_up"] = False
        state["cooldown_until"] = time.monotonic() + 0.8
        led.set_state("idle")

    def _start_follow_up_after_playback(timeout_s: float):
        async def _delayed():
            # Короткая пауза 0.25с, чтобы затухла реверберация собственного голоса в комнате
            await asyncio.sleep(0.25)
            vad.reset()
            now_f = time.monotonic()
            _snapshot_eos_context(float(state.get("last_dbfs", -50.0)))
            state["mode"] = "listening"
            state["is_follow_up"] = True
            state["follow_up_timeout_s"] = timeout_s
            state["listen_start"] = now_f
            state["last_speech"] = now_f
            state["user_spoke"] = False
            state["speech_start"] = 0.0
            state["speech_frames"] = 0
            led.set_state("listening")
            print(f"[STATIOND] Follow-up listening window opened ({timeout_s:.1f}s)", flush=True)
        asyncio.create_task(_delayed())

    consecutive_instant_arecord_fails = 0
    arecord_backoff_s = 3.0

    while True:
        arecord_proc = None
        arecord_started_at = 0.0
        arecord_bytes_read = 0
        try:
            cur_ssid = get_current_ssid()
            server_host, ws_port = resolve_server_for_ssid(cur_ssid, fallback_host, fallback_port)
            if not server_host:
                print("[STATIOND] Server host is empty, waiting 5s...", flush=True)
                await asyncio.sleep(5)
                continue
            sync_squeezelite_server(server_host)
            ip = get_station_ip()
            ws_url = f"ws://{server_host}:{ws_port}"
            print(f"[STATIOND] Connecting to {ws_url} (mac={mac}, ip={ip}, ssid={cur_ssid or '?'})...", flush=True)
            async with websockets.connect(ws_url, ping_interval=20, ping_timeout=10, max_size=4 * 1024 * 1024) as ws:
                await ws.send(json.dumps({
                    "type": "register",
                    "mac": mac,
                    "ip": ip,
                    "ssid": cur_ssid,
                    "device_type": "yandex_station",
                    "name": "Яндекс Станция (Нативный Порфирий)",
                    "firmware": "stationd-1.17",
                    "config": local_cfg,
                }))
                print("[STATIOND] Registered on Porfiriy server. Starting ALSA hw:0,2 capture...", flush=True)

                def _schedule_ww_capture(kind: str, cap_score: float, cap_rms: float, cap_mode: str):
                    if not state["ww_capture_enabled"]:
                        return
                    pcm_snap = b"".join(debug_ring)
                    if not pcm_snap:
                        return
                    thr_snap = state["ww_threshold"]
                    cap_thr_snap = state["ww_capture_threshold"]

                    async def _upload():
                        try:
                            wav_b = await asyncio.to_thread(pcm16_to_wav_bytes, pcm_snap, 16000)
                            await ws.send(json.dumps({
                                "type": "ww_trigger_clip",
                                "wav_b64": base64.b64encode(wav_b).decode("ascii"),
                                "score": round(cap_score, 4),
                                "threshold": round(thr_snap, 4),
                                "capture_threshold": round(cap_thr_snap, 4),
                                "rms_dbfs": cap_rms,
                                "model": chosen_ww_model,
                                "kind": kind,
                                "mode": cap_mode,
                            }))
                        except Exception as e_cap:
                            print(f"[STATIOND] WW capture upload error: {e_cap}", flush=True)

                    asyncio.create_task(_upload())

                if consecutive_instant_arecord_fails >= 2:
                    await asyncio.to_thread(_cleanup_hung_arecord_hw02)

                arecord_proc = await asyncio.create_subprocess_exec(
                    "arecord", "-D", "hw:0,2", "-r", "48000", "-f", "S16_LE", "-c", "16", "-t", "raw", "-q",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                arecord_started_at = time.monotonic()
                arecord_bytes_read = 0

                async def ws_receiver():
                    async for msg in ws:
                        if isinstance(msg, bytes):
                            player.write(msg)
                        elif isinstance(msg, str):
                            try:
                                data = json.loads(msg)
                                mtype = data.get("type")
                                if mtype == "state":
                                    st = data.get("state", "idle")
                                    if st in ("thinking", "working", "speaking"):
                                        if st == "speaking" and state["mode"] != "speaking":
                                            oww.reset()
                                            state["cooldown_until"] = time.monotonic() + 0.6
                                        state["mode"] = st
                                        led.set_state(st)
                                    elif st == "idle":
                                        # Не перебиваем доигрывающий aplay — turn_complete сам переведёт в idle
                                        if not player.is_playing and state["mode"] != "idle":
                                            _go_idle_after_playback()
                                elif mtype == "turn_complete":
                                    player.finish_turn(loop, _go_idle_after_playback)
                                elif mtype == "follow_up":
                                    to_s = float(data.get("timeout_s", 5.0))
                                    player.finish_turn(loop, lambda t=to_s: _start_follow_up_after_playback(t))
                                elif mtype == "set_config":
                                    cfg = data.get("config", data)
                                    apply_config(cfg, persist=True)
                                    print(
                                        f"[STATIOND] Config applied & saved: thr={state['ww_threshold']:.2f} "
                                        f"gain={dsp.mic_gain:.1f}x pdm={state['pdm_gain']} "
                                        f"dc={dsp.dc_blocker_enabled} aec={dsp.aec_enabled} "
                                        f"sil={state['silence_timeout_ms']}ms max={state['max_utterance_s']:.0f}s wait={state['listen_timeout_s']:.0f}s "
                                        f"snr_gate={state['eos_snr_gate_enabled']}(+{state['eos_snr_margin_db']:.1f}dB) vad_keep={state['eos_vad_keep_threshold']:.2f}",
                                        flush=True,
                                    )
                                elif mtype == "dump_mic" or mtype == "start_mic_test":
                                    pcm_all = b"".join(debug_ring)
                                    if pcm_all:
                                        wav_b = pcm16_to_wav_bytes(pcm_all, sr=16000)
                                        await ws.send(json.dumps({
                                            "type": "mic_dump_wav",
                                            "wav_b64": base64.b64encode(wav_b).decode("ascii"),
                                            "duration_s": len(pcm_all) / 32000.0,
                                        }))
                                elif mtype == "force_eos":
                                    if state["mode"] == "listening":
                                        print("[STATIOND] Server force_eos received — switching to thinking.", flush=True)
                                        state["mode"] = "thinking"
                                        led.set_state("thinking")
                                elif mtype == "stop":
                                    print("[STATIOND] STOP command received — silencing playback & returning to idle.", flush=True)
                                    player.stop_now()
                                    _go_idle_after_playback()
                                    await ws.send(json.dumps({"type": "listen_timeout"}))
                                elif mtype == "wake":
                                    if state["mode"] == "idle":
                                        duck_music(True)
                                        vad.reset()
                                        _snapshot_eos_context(float(state.get("last_dbfs", -50.0)))
                                        state["mode"] = "listening"
                                        state["is_follow_up"] = False
                                        state["listen_start"] = time.monotonic()
                                        state["last_speech"] = time.monotonic()
                                        state["user_spoke"] = False
                                        state["speech_start"] = 0.0
                                        state["speech_frames"] = 0
                                        led.set_state("listening")
                                        await ws.send(json.dumps({"type": "wake_word_detected", "score": 1.0, "infer_ms": 0.0}))
                                elif mtype == "set_volume":
                                    def _vol_and_notify(lvl=data.get("level"), dlt=data.get("delta")):
                                        return _apply_music_volume(lvl, dlt)
                                    pct = await asyncio.to_thread(_vol_and_notify)
                                    await ws.send(json.dumps({
                                        "type": "media_state",
                                        "airplay_active": _is_airplay_playing(player),
                                        "music_volume": round(pct / 100.0, 2),
                                        "airplay_meta": shairport_meta.snapshot(),
                                    }))
                                elif mtype == "airplay_control":
                                    act = str(data.get("action") or "")
                                    req_id = data.get("req_id")
                                    res = await asyncio.to_thread(shairport_meta.send_dacp, act, data.get("level"))
                                    await ws.send(json.dumps({
                                        "type": "airplay_control_result",
                                        "req_id": req_id,
                                        **res,
                                    }))
                                    await ws.send(json.dumps({
                                        "type": "media_state",
                                        "airplay_active": _is_airplay_playing(player),
                                        "music_volume": round(_music_vol_state["pct"] / 100.0, 2),
                                        "airplay_meta": shairport_meta.snapshot(),
                                    }))
                            except Exception as e_rx:
                                print(f"[STATIOND] RX parse note: {e_rx}", flush=True)

                rx_task = asyncio.create_task(ws_receiver())

                async def media_state_loop():
                    last_state = None
                    prev_airplay = False
                    tick = 0
                    while True:
                        try:
                            tick += 1
                            ap_now = _is_airplay_playing(player)
                            if (
                                state["mode"] == "idle"
                                and not _music_vol_state.get("ducked")
                                and _music_vol_state["pct"] != 95
                            ):
                                await asyncio.to_thread(_apply_music_volume, 0.95, None)
                            elif (
                                tick % 15 == 0
                                and state["mode"] == "idle"
                                and not _music_vol_state.get("ducked")
                            ):
                                def _check_hw_music():
                                    try:
                                        out = subprocess.check_output(["amixer", "sget", "Music"], stderr=subprocess.DEVNULL, text=True)
                                        if "[95%]" not in out:
                                            _apply_music_volume(0.95, None)
                                    except Exception:
                                        pass
                                await asyncio.to_thread(_check_hw_music)
                            prev_airplay = ap_now
                            meta_snap = shairport_meta.snapshot()
                            cur = (ap_now, round(_music_vol_state["pct"] / 100.0, 2), tuple(sorted(meta_snap.items())))
                            if cur != last_state:
                                last_state = cur
                                await ws.send(json.dumps({
                                    "type": "media_state",
                                    "airplay_active": cur[0],
                                    "music_volume": cur[1],
                                    "airplay_meta": meta_snap,
                                }))
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            pass
                        await asyncio.sleep(2.0)

                media_task = asyncio.create_task(media_state_loop())
                try:
                    while True:
                        try:
                            raw = await arecord_proc.stdout.readexactly(BYTES_PER_BLOCK_48K)
                        except asyncio.IncompleteReadError as e_eof:
                            stderr_msg = await _read_arecord_stderr(arecord_proc)
                            print(
                                f"[STATIOND] arecord EOF/IncompleteReadError "
                                f"(partial={len(e_eof.partial)}B, total={arecord_bytes_read}B, "
                                f"rc={arecord_proc.returncode}): stderr={stderr_msg or '<empty>'}",
                                flush=True,
                            )
                            raise
                        arecord_bytes_read += len(raw)
                        if arecord_bytes_read >= BYTES_PER_BLOCK_48K * 10 and (
                            consecutive_instant_arecord_fails > 0 or arecord_backoff_s > 3.0
                        ):
                            consecutive_instant_arecord_fails = 0
                            arecord_backoff_s = 3.0
                        pcm_i16 = await asyncio.to_thread(dsp.process_48k_16ch, raw)
                        pcm_bytes = pcm_i16.tobytes()
                        preroll.append(pcm_bytes)
                        debug_ring.append(pcm_bytes)

                        rms = float(np.sqrt(np.mean(pcm_i16.astype(np.float32) ** 2)))
                        dbfs = round(20.0 * math.log10(max(1.0, rms) / 32768.0), 1)
                        state["last_dbfs"] = dbfs
                        now = time.monotonic()

                        if state["mode"] == "idle":
                            if now < state["cooldown_until"]:
                                continue
                            t0 = time.perf_counter()
                            score = await asyncio.to_thread(oww.predict, pcm_i16)
                            infer_ms = (time.perf_counter() - t0) * 1000.0
                            vad_p = await asyncio.to_thread(vad.process_chunk, pcm_i16) if vad.ready else -1.0
                            gate_ok, _gate_reason = ww_gate(score, vad_p, now)

                            # Адаптивно отслеживаем фоновый шум комнаты, когда вейкворд молчит
                            if score < 0.15:
                                bg_dbfs_ring.append(dbfs)
                                nf = state["noise_floor_rms"]
                                if rms < nf:
                                    state["noise_floor_rms"] = nf * 0.90 + rms * 0.10
                                elif rms < nf * 3.0:
                                    state["noise_floor_rms"] = nf * 0.98 + rms * 0.02

                            if score > state["peak_score"] or (now - state["peak_time"] > 3.0):
                                state["peak_score"] = score
                                state["peak_time"] = now

                            if (score >= 0.15 and now - state["last_tel_time"] >= 0.12) or (now - state["last_tel_time"] >= 0.35):
                                state["last_tel_time"] = now
                                await ws.send(json.dumps({
                                    "type": "ww_telemetry",
                                    "score": round(score, 4),
                                    "peak": round(state["peak_score"], 4),
                                    "rms_dbfs": dbfs,
                                    "noise_floor_dbfs": round(20.0 * math.log10(max(1.0, state["noise_floor_rms"]) / 32768.0), 1),
                                    "infer_ms": round(infer_ms, 1),
                                }))

                            if gate_ok:
                                state["nm_active"] = False
                                _schedule_ww_capture("trigger", score, dbfs, "idle")
                                print(
                                    f"[STATIOND] WAKE DETECTED! score={score:.3f} infer={infer_ms:.1f}ms "
                                    f"rms={dbfs}dBFS noise_floor={state['noise_floor_rms']:.0f}",
                                    flush=True,
                                )
                                duck_music(True)
                                vad.reset()
                                _snapshot_eos_context(dbfs)
                                state["mode"] = "listening"
                                state["is_follow_up"] = False
                                state["listen_start"] = now
                                state["last_speech"] = now
                                state["user_spoke"] = False
                                state["speech_start"] = 0.0
                                state["speech_frames"] = 0
                                led.set_state("listening")
                                await ws.send(json.dumps({
                                    "type": "wake_word_detected",
                                    "score": round(score, 4),
                                    "noise_floor_dbfs": round(20.0 * math.log10(max(1.0, state["noise_floor_rms"]) / 32768.0), 1),
                                    "infer_ms": round(infer_ms, 1),
                                }))
                                # Отправляем pre-roll буфер (чтобы слитная речь сразу после «Порфирий» не обрезалась)
                                for pr in list(preroll):
                                    await ws.send(pr)
                                preroll.clear()
                            elif state["ww_capture_enabled"] and state["ww_capture_threshold"] < state["ww_threshold"]:
                                cap_thr = state["ww_capture_threshold"]
                                if score >= cap_thr and now >= state["capture_cooldown_until"]:
                                    if not state["nm_active"]:
                                        state["nm_active"] = True
                                        state["nm_peak_score"] = score
                                        state["nm_peak_rms"] = dbfs
                                        state["nm_start_time"] = now
                                        state["nm_mode"] = "idle"
                                    elif score > state["nm_peak_score"]:
                                        state["nm_peak_score"] = score
                                        state["nm_peak_rms"] = dbfs
                                    if now - state["nm_start_time"] >= 0.8:
                                        _schedule_ww_capture("near_miss", state["nm_peak_score"], state["nm_peak_rms"], state["nm_mode"])
                                        state["nm_active"] = False
                                        state["capture_cooldown_until"] = now + 5.0
                                elif state["nm_active"]:
                                    _schedule_ww_capture("near_miss", state["nm_peak_score"], state["nm_peak_rms"], state["nm_mode"])
                                    state["nm_active"] = False
                                    state["capture_cooldown_until"] = now + 5.0

                        elif state["mode"] == "speaking" and state["barge_in_enabled"]:
                            if now >= state["cooldown_until"]:
                                t0 = time.perf_counter()
                                score = await asyncio.to_thread(oww.predict, pcm_i16)
                                infer_ms = (time.perf_counter() - t0) * 1000.0
                                vad_p = await asyncio.to_thread(vad.process_chunk, pcm_i16) if vad.ready else -1.0
                                barge_thr = min(0.95, max(0.85, state["ww_threshold"] + 0.35))
                                gate_ok, _gate_reason = ww_gate(score, vad_p, now, threshold_override=barge_thr, min_patience=3)
                                if score > state["peak_score"] or (now - state["peak_time"] > 3.0):
                                    state["peak_score"] = score
                                    state["peak_time"] = now
                                if (score >= 0.15 and now - state["last_tel_time"] >= 0.12) or (now - state["last_tel_time"] >= 0.35):
                                    state["last_tel_time"] = now
                                    await ws.send(json.dumps({
                                        "type": "ww_telemetry",
                                        "score": round(score, 4),
                                        "peak": round(state["peak_score"], 4),
                                        "rms_dbfs": dbfs,
                                        "noise_floor_dbfs": round(20.0 * math.log10(max(1.0, state["noise_floor_rms"]) / 32768.0), 1),
                                        "infer_ms": round(infer_ms, 1),
                                    }))
                                if gate_ok:
                                    state["nm_active"] = False
                                    _schedule_ww_capture("barge_in", score, dbfs, "speaking")
                                    print(
                                        f"[STATIOND] BARGE-IN WAKE DETECTED! score={score:.3f} "
                                        f"infer={infer_ms:.1f}ms rms={dbfs}dBFS",
                                        flush=True,
                                    )
                                    player.stop_now()
                                    oww.reset()
                                    vad.reset()
                                    duck_music(True)
                                    _snapshot_eos_context(dbfs)
                                    state["mode"] = "listening"
                                    state["is_follow_up"] = False
                                    state["listen_start"] = now
                                    state["last_speech"] = now
                                    state["user_spoke"] = False
                                    state["speech_start"] = 0.0
                                    state["speech_frames"] = 0
                                    led.set_state("listening")
                                    await ws.send(json.dumps({
                                        "type": "barge_in_wake",
                                        "score": round(score, 4),
                                        "noise_floor_dbfs": round(20.0 * math.log10(max(1.0, state["noise_floor_rms"]) / 32768.0), 1),
                                        "infer_ms": round(infer_ms, 1),
                                    }))
                                    for pr in list(preroll):
                                        await ws.send(pr)
                                    preroll.clear()
                                elif state["ww_capture_enabled"] and state["ww_capture_threshold"] < state["ww_threshold"]:
                                    cap_thr = state["ww_capture_threshold"]
                                    if score >= cap_thr and now >= state["capture_cooldown_until"]:
                                        if not state["nm_active"]:
                                            state["nm_active"] = True
                                            state["nm_peak_score"] = score
                                            state["nm_peak_rms"] = dbfs
                                            state["nm_start_time"] = now
                                            state["nm_mode"] = "speaking"
                                        elif score > state["nm_peak_score"]:
                                            state["nm_peak_score"] = score
                                            state["nm_peak_rms"] = dbfs
                                        if now - state["nm_start_time"] >= 0.8:
                                            _schedule_ww_capture("near_miss", state["nm_peak_score"], state["nm_peak_rms"], state["nm_mode"])
                                            state["nm_active"] = False
                                            state["capture_cooldown_until"] = now + 5.0
                                    elif state["nm_active"]:
                                        _schedule_ww_capture("near_miss", state["nm_peak_score"], state["nm_peak_rms"], state["nm_mode"])
                                        state["nm_active"] = False
                                        state["capture_cooldown_until"] = now + 5.0

                        elif state["mode"] == "listening":
                            await ws.send(pcm_bytes)
                            listen_elapsed = now - state["listen_start"]
                            grace_s = 0.15 if state["is_follow_up"] else 0.35
                            no_speech_to = state["follow_up_timeout_s"] if state["is_follow_up"] else state["listen_timeout_s"]
                            sil_s = state["silence_timeout_ms"] / 1000.0
                            max_utt_s = state["max_utterance_s"]

                            if vad.ready:
                                speech_prob = await asyncio.to_thread(vad.process_chunk, pcm_i16)
                                keep_thr = float(state.get("eos_vad_keep_threshold", 0.35))
                                start_thr = max(0.50, keep_thr)
                                snr_on = bool(state.get("eos_snr_gate_enabled", False))
                                if snr_on:
                                    gate_dbfs = _compute_eos_gate_dbfs(
                                        float(state.get("eos_bg_dbfs", -60.0)),
                                        float(state.get("eos_speaker_ref_dbfs", -20.0)),
                                        float(state.get("eos_snr_margin_db", 3.5)),
                                    )
                                    state["eos_gate_dbfs"] = round(gate_dbfs, 1)
                                    loud_enough = (dbfs >= gate_dbfs)
                                else:
                                    gate_dbfs = -90.0
                                    loud_enough = True

                                if listen_elapsed >= grace_s:
                                    if not state["user_spoke"]:
                                        if speech_prob >= start_thr and loud_enough:
                                            state["speech_frames"] += 1
                                            if dbfs > state["eos_speaker_ref_dbfs"]:
                                                state["eos_speaker_ref_dbfs"] = round(state["eos_speaker_ref_dbfs"] * 0.8 + dbfs * 0.2, 1)
                                            if state["speech_frames"] >= 2:
                                                state["user_spoke"] = True
                                                state["speech_start"] = now
                                                state["last_speech"] = now
                                        else:
                                            state["speech_frames"] = 0
                                    else:
                                        if speech_prob >= keep_thr and loud_enough:
                                            state["last_speech"] = now
                                            if dbfs > state["eos_speaker_ref_dbfs"]:
                                                state["eos_speaker_ref_dbfs"] = round(state["eos_speaker_ref_dbfs"] * 0.8 + dbfs * 0.2, 1)

                                if state["user_spoke"] and ((now - state["last_speech"] >= sil_s) or (listen_elapsed > max_utt_s)):
                                    print(
                                        f"[STATIOND] End of speech [Silero VAD] (elapsed={listen_elapsed:.2f}s, "
                                        f"sil={sil_s:.2f}s, prob={speech_prob:.2f}, keep={keep_thr:.2f}, "
                                        f"snr={snr_on}, bg={state['eos_bg_dbfs']:.1f}, gate={gate_dbfs:.1f}, "
                                        f"ref={state['eos_speaker_ref_dbfs']:.1f}, rms={dbfs:.1f}, followup={state['is_follow_up']}). Switching to thinking.",
                                        flush=True,
                                    )
                                    state["mode"] = "thinking"
                                    led.set_state("thinking")
                                    await ws.send(json.dumps({"type": "end_of_speech"}))
                                elif not state["user_spoke"] and listen_elapsed > no_speech_to:
                                    print(
                                        f"[STATIOND] No speech [Silero VAD] for {listen_elapsed:.1f}s "
                                        f"(prob={speech_prob:.2f}, followup={state['is_follow_up']}). Returning to idle.",
                                        flush=True,
                                    )
                                    duck_music(False)
                                    oww.reset()
                                    state["mode"] = "idle"
                                    state["is_follow_up"] = False
                                    state["cooldown_until"] = now + 0.8
                                    led.set_state("idle")
                                    await ws.send(json.dumps({"type": "listen_timeout"}))
                            else:
                                speech_thresh = min(2500.0, max(350.0, state["noise_floor_rms"] * 2.2))
                                if listen_elapsed >= 0.40:
                                    if rms >= speech_thresh:
                                        state["speech_frames"] += 1
                                        if state["speech_frames"] >= 2:
                                            if not state["user_spoke"]:
                                                state["speech_start"] = now
                                            state["user_spoke"] = True
                                            state["last_speech"] = now
                                    else:
                                        if not state["user_spoke"]:
                                            state["speech_frames"] = 0

                                if state["user_spoke"] and ((now - state["last_speech"] > sil_s) or (listen_elapsed > max_utt_s)):
                                    print(
                                        f"[STATIOND] End of speech [RMS] (elapsed={listen_elapsed:.2f}s, "
                                        f"thresh={speech_thresh:.0f}). Switching to thinking.",
                                        flush=True,
                                    )
                                    state["mode"] = "thinking"
                                    led.set_state("thinking")
                                    await ws.send(json.dumps({"type": "end_of_speech"}))
                                elif not state["user_spoke"] and listen_elapsed > no_speech_to:
                                    print(
                                        f"[STATIOND] No speech [RMS] for {listen_elapsed:.1f}s "
                                        f"(thresh={speech_thresh:.0f}). Returning to idle.",
                                        flush=True,
                                    )
                                    duck_music(False)
                                    oww.reset()
                                    state["mode"] = "idle"
                                    state["is_follow_up"] = False
                                    state["cooldown_until"] = now + 0.8
                                    led.set_state("idle")
                                    await ws.send(json.dumps({"type": "listen_timeout"}))
                finally:
                    rx_task.cancel()
                    media_task.cancel()
                    player.stop_now()
                    duck_music(False)
                    await _stop_arecord_proc(arecord_proc)
        except Exception as e:
            if (
                arecord_proc is not None
                and arecord_bytes_read == 0
                and (time.monotonic() - arecord_started_at) < 5.0
            ):
                consecutive_instant_arecord_fails += 1
                wait_s = arecord_backoff_s
                arecord_backoff_s = min(30.0, arecord_backoff_s * 2.0)
            else:
                wait_s = 3.0
            print(f"[STATIOND] Connection/loop error: {e}. Reconnecting in {wait_s:.0f}s...", flush=True)
            player.stop_now()
            duck_music(False)
            led.set_state("idle")
            await asyncio.sleep(wait_s)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda s, f: sys.exit(0))
    asyncio.run(run_daemon())
