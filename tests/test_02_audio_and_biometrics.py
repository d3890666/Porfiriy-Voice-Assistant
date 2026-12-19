import os
import struct
import sys
import tempfile
import unittest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from audio_utils import (
    EARCON_CATALOG,
    analyze_pcm16,
    calculate_pcm_rms,
    compute_earcon_volume,
    compute_response_voice_gain,
    get_earcon_pcm,
    get_earcon_wav,
    is_simple_smarthome_action,
    measure_speech_dbfs,
    pcm16_to_wav,
    rms_to_dbfs,
    scale_pcm16,
)
from harness.fakes import make_sine_pcm16
from voiceprint import VoiceprintEngine, compute_fbank_80
from ww_capture import WakeWordCaptureStore


class Test02AudioAndBiometrics(unittest.TestCase):
    def test_voice_gain_and_earcon_volume_invariants(self):
        dev_cfg = {
            "speaker_volume": 0.50,
            "earcon_volume_scale": 0.70,
            "adaptive_volume_mode": "medium",
        }
        opts = {"quiet_mode_volume": 0.15}

        # Normal daytime voice gain respects speaker_volume and adaptive factor
        gain_day = compute_response_voice_gain(-22.0, dev_cfg, opts, quiet_active=False)
        self.assertGreater(gain_day, 0.10)
        self.assertLessEqual(gain_day, 0.55)

        # Quiet mode strictly caps voice gain to quiet_mode_volume ceiling
        gain_night = compute_response_voice_gain(-22.0, dev_cfg, opts, quiet_active=True)
        self.assertLessEqual(gain_night, 0.15 + 1e-6)

        # Earcon volume scales proportionally with earcon_volume_scale and quiet_mode
        ear_day = compute_earcon_volume(gain_day, dev_cfg, opts, quiet_active=False)
        ear_night = compute_earcon_volume(gain_night, dev_cfg, opts, quiet_active=True)
        self.assertLess(ear_night, ear_day)
        self.assertGreater(ear_day, 0.0)

        # Scale is clamped to [0.15, 1.50]; muting voice_gain=0.0 yields 0.0
        dev_min_scale = dict(dev_cfg, earcon_volume_scale=0.0)
        self.assertAlmostEqual(compute_earcon_volume(gain_day, dev_min_scale, opts, quiet_active=False), round(gain_day * 0.15, 2), places=2)
        self.assertEqual(compute_earcon_volume(0.0, dev_cfg, opts, quiet_active=False), 0.0)

    def test_scale_pcm16_clipping_and_earcon_catalog(self):
        raw = make_sine_pcm16(freq_hz=500.0, duration_s=0.25, sr=24000, amp=0.8)
        rms_orig = calculate_pcm_rms(raw)
        scaled_half = scale_pcm16(raw, 0.5)
        rms_half = calculate_pcm_rms(scaled_half)
        self.assertAlmostEqual(rms_half / rms_orig, 0.5, delta=0.03)

        # Hard clipping protection on boost
        boosted = scale_pcm16(raw, 5.0)
        samples = struct.unpack(f"<{len(boosted)//2}h", boosted)
        self.assertLessEqual(max(samples), 32767)
        self.assertGreaterEqual(min(samples), -32768)

        # Every category and preset in EARCON_CATALOG builds valid 24kHz PCM & WAV ('off' returns empty bytes)
        for cat, presets in EARCON_CATALOG.items():
            for preset in presets:
                pcm = get_earcon_pcm(cat, preset, sample_rate=24000, volume=0.35)
                if preset in ("off", "none"):
                    self.assertEqual(len(pcm), 0)
                else:
                    self.assertGreater(len(pcm), 400)
                    self.assertEqual(len(pcm) % 2, 0)
                    wav = get_earcon_wav(cat, preset, sample_rate=24000)
                    self.assertTrue(wav.startswith(b"RIFF"))

        self.assertTrue(is_simple_smarthome_action("light", "turn_on"))
        self.assertTrue(is_simple_smarthome_action("media_player", "media_pause"))
        self.assertFalse(is_simple_smarthome_action("moscow_transport", "get_arrivals"))

        stats = analyze_pcm16(make_sine_pcm16(duration_s=0.5, sr=16000, amp=0.3), sample_rate=16000)
        self.assertLess(stats["rms_dbfs"], 0.0)
        self.assertGreater(measure_speech_dbfs(make_sine_pcm16(duration_s=0.5, sr=16000, amp=0.3)), -40.0)

    def test_voiceprint_fbank_80_and_centroid_matching(self):
        # Too short (<1s = 32000 bytes) returns None
        short_pcm = make_sine_pcm16(duration_s=0.3, sr=16000)
        self.assertIsNone(compute_fbank_80(short_pcm))

        valid_pcm = make_sine_pcm16(freq_hz=220.0, duration_s=1.3, sr=16000, amp=0.35)
        fbank = compute_fbank_80(valid_pcm)
        self.assertIsNotNone(fbank)
        # Shape is (n_frames, 80) or (80, n_frames) depending on orientation -> verify 80 mel bins & >=20 frames
        self.assertIn(80, fbank.shape)
        self.assertGreaterEqual(max(fbank.shape), 20)

        with tempfile.TemporaryDirectory() as tmp:
            vp = VoiceprintEngine(base_dir=tmp)
            # Test centroid cosine matcher with deterministic fake embeddings
            import numpy as np
            emb_denis = np.zeros(192, dtype=np.float32)
            emb_denis[0] = 1.0
            emb_sveta = np.zeros(192, dtype=np.float32)
            emb_sveta[1] = 1.0

            for uid, vec in (("denis", emb_denis), ("sveta", emb_sveta)):
                pdir = os.path.join(tmp, uid)
                os.makedirs(pdir, exist_ok=True)
                vp._save_profile_meta(uid, {"user_id": uid, "samples": [{"filename": "s1.wav", "embedding": vec.tolist()}]})

            self.assertTrue(vp.has_enrolled_users())
            # Monkeypatch extract_embedding to test identify threshold & margin rules deterministically
            vp._model_check_override = True
            vp.is_model_ready = lambda: True
            vp.extract_embedding = lambda pcm: emb_denis.copy()
            res_ok = vp.identify(valid_pcm, threshold=0.55, margin=0.06)
            self.assertTrue(res_ok["confident"])
            self.assertEqual(res_ok["user_id"], "denis")

            # Ambiguous vector equally close to both -> rejected by margin!
            ambig = (emb_denis + emb_sveta) / np.linalg.norm(emb_denis + emb_sveta)
            vp.extract_embedding = lambda pcm: ambig
            res_amb = vp.identify(valid_pcm, threshold=0.55, margin=0.06)
            self.assertFalse(res_amb["confident"])

    def test_ww_capture_store_ring_prune_outcome_and_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            import datetime as _dt
            from unittest.mock import patch
            store = WakeWordCaptureStore(base_dir=tmp, max_files=20)
            wav_bytes = pcm16_to_wav(make_sine_pcm16(duration_s=0.4, sr=16000), sample_rate=16000)
            ids = []
            base_dt = _dt.datetime(2026, 12, 18, 12, 0, 0)
            for i in range(25):
                with patch("ww_capture.datetime") as mock_dt:
                    mock_dt.now.return_value = base_dt + _dt.timedelta(seconds=i * 2)
                    rec = store.save_clip(
                        mac="b8:87:6e:59:fb:38",
                        device_name="Гостиная",
                        wav_bytes=wav_bytes,
                        score=0.91 + (i % 5) * 0.01,
                        threshold=0.85,
                        capture_threshold=0.55,
                        rms_dbfs=-24.0,
                        model="porfiriy_v2.onnx",
                        kind="trigger" if i % 2 == 0 else "near_miss",
                        mode="station_native",
                    )
                    ids.append(rec["id"])

            # Pruned to max_files=20
            clips_resp = store.list_clips(limit=50)
            self.assertEqual(clips_resp["total_count"], 20)
            self.assertEqual(len(clips_resp["clips"]), 20)
            store.update_outcome(ids[-1], "answered", "включи свет на кухне")
            updated = [c for c in store.list_clips(limit=50)["clips"] if c["id"] == ids[-1]][0]
            self.assertEqual(updated["outcome"], "answered")
            self.assertIn("включи свет", updated["transcript"])

            zip_data = store.build_zip_bytes()
            self.assertTrue(zip_data.startswith(b"PK"))


if __name__ == "__main__":
    unittest.main()
