"""
OpenFlow Spoken Language Identification (LID) & Auto-Mode Test Suite
Tests Whisper `tiny` (multilingual) binary English vs. Hindi/Hinglish LanguageDetector:
1. Language configuration & manual mode preservation.
2. Binary en vs (hi+ur) renormalization & threshold boundaries (ignoring non-target languages).
3. Exact AudioRecorder format compatibility on live_samples/*.wav + all repository WAVs.
"""
import os
import sys
import time
import unittest
from unittest.mock import MagicMock
import numpy as np

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from language_config import LanguageMode, get_language_profile, LANGUAGE_LABELS, LANGUAGE_PROFILES
from engine_lid import LanguageDetector, LIDDecision
from engine_shruti import ShrutiTranscriptionEngine
from engine_transcription import TranscriptionEngine
from engine_transliterate import transliterate_to_hinglish
from engine_corrections import apply_corrections


def load_audio_file(filepath: str) -> np.ndarray:
    """Helper to load WAV audio and resample to 16kHz float32 mono format."""
    try:
        import soundfile as sf
        data, sr = sf.read(filepath)
        if data.ndim > 1:
            data = data[:, 0]
        data = data.astype(np.float32)
        if sr != 16000 and len(data) > 0:
            n_out = int(len(data) * 16000 / sr)
            data = np.interp(
                np.linspace(0, len(data) - 1, n_out),
                np.arange(len(data)),
                data,
            ).astype(np.float32)
        return np.ascontiguousarray(data, dtype=np.float32)
    except Exception:
        import wave
        with wave.open(filepath, 'rb') as wf:
            sr = wf.getframerate()
            n_channels = wf.getnchannels()
            n_frames = wf.getnframes()
            frames = wf.readframes(n_frames)
            data = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
            if n_channels > 1:
                data = data[::n_channels]
            if sr != 16000 and len(data) > 0:
                n_out = int(len(data) * 16000 / sr)
                data = np.interp(
                    np.linspace(0, len(data) - 1, n_out),
                    np.arange(len(data)),
                    data,
                ).astype(np.float32)
            return np.ascontiguousarray(data, dtype=np.float32)


class TestLanguageConfigAndModes(unittest.TestCase):
    def test_auto_mode_enum_and_profile(self):
        self.assertEqual(LanguageMode.AUTO.value, "auto")
        self.assertIn("auto", LANGUAGE_LABELS)
        self.assertIn("auto", LANGUAGE_PROFILES)

        profile = get_language_profile("auto")
        self.assertEqual(profile["engine"], "auto")
        self.assertEqual(profile["lid_en_threshold"], 0.55)
        self.assertEqual(profile["lid_probe_max_seconds"], 4.0)
        self.assertEqual(profile["fallback_mode"], "hinglish")

    def test_manual_modes_preserved(self):
        en_prof = get_language_profile("en")
        self.assertEqual(en_prof["engine"], "english")

        hi_prof = get_language_profile("hi")
        self.assertEqual(hi_prof["engine"], "shruti")
        self.assertEqual(hi_prof["language"], "hi")
        self.assertFalse(hi_prof["transliterate"])

        hgl_prof = get_language_profile("hinglish")
        self.assertEqual(hgl_prof["engine"], "shruti")
        self.assertIsNone(hgl_prof["language"])
        self.assertTrue(hgl_prof["transliterate"])

    def test_unknown_fallback(self):
        unknown_prof = get_language_profile("non_existent_mode")
        self.assertEqual(unknown_prof["engine"], "english")


class TestBinaryEnVsHiRenormalization(unittest.TestCase):
    def setUp(self):
        self.detector = LanguageDetector(threshold=0.55)
        self.detector._is_loaded = True
        self.detector._model = MagicMock()
        t = np.linspace(0, 1.0, 16000, dtype=np.float32)
        self.test_audio = (0.2 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)

    def test_ignores_unrelated_languages_like_ml_and_te(self):
        # Simulates live Indian-accented English where 99-way softmax puts ml=54.4%, te=18.8%, en=12.9%, hi=1.0%
        self.detector._model.detect_language.return_value = (
            "ml",
            0.544,
            [("ml", 0.544), ("te", 0.188), ("en", 0.129), ("hi", 0.010)],
        )
        dec = self.detector.detect_language(self.test_audio, threshold=0.55)
        self.assertEqual(dec.routed_mode, "en")
        self.assertEqual(dec.detected_lang, "en")
        self.assertAlmostEqual(dec.en_score, 0.129 / (0.129 + 0.010), places=4)

    def test_threshold_boundaries(self):
        # en_score = 0.56 -> en
        self.detector._model.detect_language.return_value = ("en", 0.56, [("en", 0.56), ("hi", 0.44)])
        self.assertEqual(self.detector.detect_language(self.test_audio, threshold=0.55).routed_mode, "en")

        # en_score = 0.55 -> en
        self.detector._model.detect_language.return_value = ("en", 0.55, [("en", 0.55), ("hi", 0.45)])
        self.assertEqual(self.detector.detect_language(self.test_audio, threshold=0.55).routed_mode, "en")

        # en_score = 0.54 -> hinglish
        self.detector._model.detect_language.return_value = ("en", 0.54, [("en", 0.54), ("hi", 0.46)])
        self.assertEqual(self.detector.detect_language(self.test_audio, threshold=0.55).routed_mode, "hinglish")

        # hi + ur combined vs en
        self.detector._model.detect_language.return_value = ("hi", 0.40, [("hi", 0.40), ("en", 0.35), ("ur", 0.25)])
        # en_score = 0.35 / (0.35 + 0.65) = 0.35 -> hinglish
        self.assertEqual(self.detector.detect_language(self.test_audio, threshold=0.55).routed_mode, "hinglish")

    def test_zero_division_defaults_safely_to_hinglish(self):
        self.detector._model.detect_language.return_value = ("ml", 0.90, [("ml", 0.90), ("te", 0.10)])
        dec = self.detector.detect_language(self.test_audio, threshold=0.55)
        self.assertEqual(dec.routed_mode, "hinglish")
        self.assertEqual(dec.en_score, 0.0)


class TestBackgroundMidRecordingProbe(unittest.TestCase):
    def _make_api_stub(self):
        import threading
        from main import OpenFlowAPI

        api = OpenFlowAPI.__new__(OpenFlowAPI)
        api._recording_session_id = 1
        api._bg_probe_state = None
        api.recorder = MagicMock()
        api.detector = MagicMock()
        api.detector._trim_leading_silence = LanguageDetector._trim_leading_silence
        return api

    def test_background_probe_reused_zero_post_record_wait(self):
        import threading
        api = self._make_api_stub()
        t = np.linspace(0, 4.0, 64000, dtype=np.float32)
        active_audio = (0.2 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)

        api.recorder.is_recording = True
        api.recorder.get_current_audio_snapshot.return_value = active_audio
        expected = LIDDecision(
            routed_mode="en", detected_lang="en", prob=0.95,
            probe_ms=600.0, audio_sec=4.0, probed_sec=4.0, en_score=0.95
        )
        api.detector.detect_language.return_value = expected

        bg_state = {
            "session_id": 1,
            "cancel_ev": threading.Event(),
            "started_ev": threading.Event(),
            "done_ev": threading.Event(),
            "result": None,
        }
        api._run_background_lid_probe(bg_state)

        self.assertTrue(bg_state["started_ev"].is_set())
        self.assertTrue(bg_state["done_ev"].is_set())

        dec, bg_used, wait_ms = api._resolve_auto_lid(active_audio, bg_probe_state=bg_state)
        self.assertTrue(bg_used)
        self.assertLess(wait_ms, 50.0, "Completed background probe must add ~0 ms post-record wait")
        self.assertEqual(dec.routed_mode, "en")
        self.assertEqual(api.detector.detect_language.call_count, 1)

    def test_short_recording_falls_back_to_sync_probe(self):
        import threading
        api = self._make_api_stub()
        t = np.linspace(0, 2.0, 32000, dtype=np.float32)
        short_audio = (0.2 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)

        api.recorder.is_recording = False
        expected = LIDDecision(
            routed_mode="hinglish", detected_lang="hi", prob=0.88,
            probe_ms=500.0, audio_sec=2.0, probed_sec=2.0, en_score=0.12
        )
        api.detector.detect_language.return_value = expected

        bg_state = {
            "session_id": 1,
            "cancel_ev": threading.Event(),
            "started_ev": threading.Event(),
            "done_ev": threading.Event(),
            "result": None,
        }
        bg_state["cancel_ev"].set()
        api._run_background_lid_probe(bg_state)

        self.assertFalse(bg_state["started_ev"].is_set())
        dec, bg_used, _ = api._resolve_auto_lid(short_audio, bg_probe_state=bg_state)
        self.assertFalse(bg_used)
        self.assertEqual(dec.routed_mode, "hinglish")
        self.assertEqual(api.detector.detect_language.call_count, 1)

    def test_session_isolation_no_stale_decision_leak(self):
        import threading
        api = self._make_api_stub()
        t = np.linspace(0, 4.0, 64000, dtype=np.float32)
        active_audio = (0.2 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)

        # Session 1 finishes with hinglish
        api._recording_session_id = 1
        bg_state_1 = {
            "session_id": 1,
            "cancel_ev": threading.Event(),
            "started_ev": threading.Event(),
            "done_ev": threading.Event(),
            "result": None,
        }
        api.recorder.is_recording = True
        api.recorder.get_current_audio_snapshot.return_value = active_audio
        api.detector.detect_language.return_value = LIDDecision(
            routed_mode="hinglish", detected_lang="hi", prob=0.90,
            probe_ms=500.0, audio_sec=4.0, probed_sec=4.0, en_score=0.10
        )
        api._run_background_lid_probe(bg_state_1)

        # Session 2 starts with fresh state; simulate old session trying to write after session_id bumped
        api._recording_session_id = 2
        stale_state = {
            "session_id": 1,
            "cancel_ev": threading.Event(),
            "started_ev": threading.Event(),
            "done_ev": threading.Event(),
            "result": None,
        }
        api._run_background_lid_probe(stale_state)
        self.assertIsNone(stale_state["result"], "Stale session must never store result after new session starts")

        # Session 2 resolves its own decision ('en')
        bg_state_2 = {
            "session_id": 2,
            "cancel_ev": threading.Event(),
            "started_ev": threading.Event(),
            "done_ev": threading.Event(),
            "result": None,
        }
        api.detector.detect_language.return_value = LIDDecision(
            routed_mode="en", detected_lang="en", prob=0.92,
            probe_ms=500.0, audio_sec=4.0, probed_sec=4.0, en_score=0.92
        )
        api._run_background_lid_probe(bg_state_2)
        dec2, bg_used2, _ = api._resolve_auto_lid(active_audio, bg_probe_state=bg_state_2)
        self.assertTrue(bg_used2)
        self.assertEqual(dec2.routed_mode, "en")


class TestDefaultStartupMode(unittest.TestCase):
    def test_default_startup_mode_is_auto_and_manual_switching_works(self):
        from unittest.mock import patch
        import main as app_main

        with patch.object(app_main, "FloatingOverlay"), \
             patch.object(app_main, "AudioRecorder"), \
             patch.object(app_main, "TranscriptionEngine"), \
             patch.object(app_main, "ShrutiTranscriptionEngine"), \
             patch.object(app_main, "LanguageDetector"), \
             patch.object(app_main.OpenFlowAPI, "_preload_default_model"):
            api = app_main.OpenFlowAPI()

        self.assertEqual(api.get_language_mode(), "auto")
        self.assertEqual(api._active_session_mode, "auto")

        # Manual switching to en, hi, hinglish, and back to auto must work
        for mode in ("en", "hi", "hinglish", "auto"):
            self.assertTrue(api.set_language_mode(mode), f"Switching to {mode} must succeed")
            self.assertEqual(api.get_language_mode(), mode)

        self.assertFalse(api.set_language_mode("invalid_mode"))

    def test_startup_preload_loads_all_auto_models(self):
        from main import OpenFlowAPI

        api = OpenFlowAPI.__new__(OpenFlowAPI)
        api.transcriber_en = MagicMock()
        api.detector = MagicMock()
        api.detector.is_loaded.return_value = False
        api.transcriber_shruti = MagicMock()
        api.transcriber_shruti.is_loaded.return_value = False

        api._preload_default_model()

        api.transcriber_en.load.assert_called_once()
        api.detector.preload.assert_called_once()
        api.transcriber_shruti.load.assert_called_once()

    def test_index_html_defaults_to_auto_tab(self):
        html_path = os.path.join(PROJECT_ROOT, "index.html")
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()

        self.assertIn('class="lang-tab active" id="tabAuto"', html)
        self.assertIn('class="lang-tab" id="tabEn"', html)
        self.assertIn('Auto Detect (English / Hinglish)', html)
        self.assertIn("let currentLanguage = 'auto';", html)
        self.assertIn("userExplicitlySelectedMode", html)


class TestEmpiricalWavFiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        print("\n=== Initializing Engines for Binary Whisper tiny Auto-LID Evaluation ===")
        cls.detector = LanguageDetector(threshold=0.55, max_probe_seconds=4.0)
        cls.detector.preload()
        cls.shruti = ShrutiTranscriptionEngine()
        cls.shruti.load()
        cls.whisper = TranscriptionEngine()
        cls.whisper.load()

    def test_audio_recorder_format_and_all_wavs(self):
        candidates = [
            "test_en_5s.wav",
            "test_en_10s.wav",
            "test_hi_5s.wav",
            "test_hi_10s.wav",
            "test_hgl_5s.wav",
            "test_hgl_10s.wav",
            "sample_hindi.wav",
            "speech_5s.wav",
            "speech_10s.wav",
            os.path.join("tests", "live_samples", "live_1_english.wav"),
            os.path.join("tests", "live_samples", "live_2_hinglish_hindi.wav"),
            os.path.join("tests", "live_samples", "live_3_code_switched.wav"),
        ]

        print("\n" + "=" * 116)
        print(f"{'File':<28} | {'Dur(s)':<6} | {'Prb(s)':<6} | {'en(%)':<6} | {'hi(%)':<6} | {'EnScr':<6} | {'Prb(ms)':<8} | {'Routed':<8} | Text")
        print("=" * 116)

        decisions = {}
        for relpath in candidates:
            filepath = os.path.join(PROJECT_ROOT, relpath)
            if not os.path.exists(filepath):
                continue

            audio = load_audio_file(filepath)
            # Simulate exact AudioRecorder.stop() chunked output: list of (1024, 1) float32 -> concatenate().flatten()
            chunks = [audio[i:i + 1024].reshape(-1, 1) for i in range(0, len(audio), 1024)]
            recorder_audio = np.concatenate(chunks, axis=0).flatten()

            dur_s = len(recorder_audio) / 16000.0
            dec = self.detector.detect_language(recorder_audio)
            decisions[relpath] = dec.routed_mode

            if dec.routed_mode == "en":
                raw_text = self.whisper.transcribe(recorder_audio, language="en")
                final_text = apply_corrections(raw_text)
            else:
                raw_text = self.shruti.transcribe(recorder_audio, language=None, beams=5)
                final_text = apply_corrections(transliterate_to_hinglish(raw_text))

            print(
                f"{relpath:<28} | {dur_s:<6.2f} | {dec.probed_sec:<6.2f} | "
                f"{dec.prob_en*100:<6.1f} | {dec.prob_hi*100:<6.1f} | {dec.en_score*100:<6.1f} | "
                f"{dec.probe_ms:<8.1f} | {dec.routed_mode:<8} | {final_text[:35]}"
            )

        print("=" * 116)

        # Repo Hindi clips MUST route to hinglish
        for hi_file in ["test_hi_5s.wav", "test_hi_10s.wav", "sample_hindi.wav"]:
            if hi_file in decisions:
                self.assertEqual(decisions[hi_file], "hinglish", f"{hi_file} must route to 'hinglish'")

        # Repo English clips MUST route to en
        for en_file in ["test_en_5s.wav", "test_en_10s.wav", "test_hgl_5s.wav", "speech_5s.wav", "speech_10s.wav"]:
            if en_file in decisions:
                self.assertEqual(decisions[en_file], "en", f"{en_file} must route to 'en'")

        # Live recorded microphone clips MUST route accurately
        live_en = os.path.join("tests", "live_samples", "live_1_english.wav")
        live_hi = os.path.join("tests", "live_samples", "live_2_hinglish_hindi.wav")
        live_cs = os.path.join("tests", "live_samples", "live_3_code_switched.wav")

        self.assertEqual(decisions.get(live_en), "en", "live_1_english.wav must route to 'en'")
        self.assertEqual(decisions.get(live_hi), "hinglish", "live_2_hinglish_hindi.wav must route to 'hinglish'")
        self.assertEqual(decisions.get(live_cs), "hinglish", "live_3_code_switched.wav must route to 'hinglish'")


if __name__ == "__main__":
    unittest.main()
