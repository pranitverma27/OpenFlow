"""
OpenFlow Spoken Language Identification (LID) Engine
Offline Whisper `tiny` (multilingual) binary classifier locked strictly to
English ('en') vs. Hindi/Urdu ('hi' + 'ur') -> Hinglish.
Ignores all other 97 Whisper languages so Indian-accented English cannot be
misclassified as Malayalam/Telugu/etc.
"""
import os
import time
import threading
from dataclasses import dataclass
from typing import Optional

import numpy as np
from faster_whisper import WhisperModel

from utils_logger import log_info, log_error
from utils_paths import get_model_path
from language_config import get_language_profile

SAMPLE_RATE = 16000


@dataclass
class LIDDecision:
    routed_mode: str
    detected_lang: str
    prob: float
    probe_ms: float
    audio_sec: float
    probed_sec: float
    prob_en: float = 0.0
    prob_hi: float = 0.0
    en_score: float = 0.0


class LanguageDetector:
    """
    Offline Language Detector for Auto Mode using local Whisper `tiny` (multilingual).
    Extracts ONLY 'en' and ('hi' + 'ur') probabilities, renormalizes strictly between them:
      en_score = prob_en / (prob_en + prob_hi)
    Routes to:
    - 'en' (faster-whisper tiny.en) if en_score >= threshold (default 0.55)
    - 'hinglish' (Shruti + transliteration) otherwise
    """
    def __init__(self, threshold: float = 0.55, max_probe_seconds: float = 4.0, threads: int = 4):
        self.default_threshold = threshold
        self.default_max_probe_seconds = max_probe_seconds
        self.threads = threads
        self._model: Optional[WhisperModel] = None
        self._load_lock = threading.Lock()
        self._is_loaded = False

    def is_loaded(self) -> bool:
        return self._is_loaded

    def preload(self):
        """Thread-safe lazy loader + CTranslate2 warmup for local models/tiny."""
        if self._is_loaded:
            return

        with self._load_lock:
            if self._is_loaded:
                return

            model_path = get_model_path("tiny")
            if not os.path.isdir(model_path):
                err = FileNotFoundError(
                    f"Local Whisper tiny LID model directory not found: '{model_path}'"
                )
                log_error("[OpenFlow Auto-LID] Failed to locate models/tiny", err)
                raise err

            t0 = time.perf_counter()
            log_info(f"[OpenFlow Auto-LID] Loading Whisper tiny LID model from: {model_path}")
            self._model = WhisperModel(
                model_path,
                device="cpu",
                compute_type="int8",
                cpu_threads=self.threads,
                num_workers=1,
                local_files_only=True,
            )
            # Warm up CTranslate2 kernels in background so first live utterance is fast
            try:
                self._model.detect_language(np.zeros(SAMPLE_RATE, dtype=np.float32))
            except Exception:
                pass
            self._is_loaded = True
            load_ms = (time.perf_counter() - t0) * 1000.0
            log_info(f"[OpenFlow Auto-LID] Whisper tiny LID model loaded & warmed in {load_ms:.1f}ms")

    @staticmethod
    def _prepare_audio(audio_data: np.ndarray, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
        wav = np.asarray(audio_data, dtype=np.float32)
        if wav.ndim > 1:
            wav = wav[:, 0]
        if sample_rate != SAMPLE_RATE and len(wav) > 0:
            n_out = int(len(wav) * SAMPLE_RATE / sample_rate)
            wav = np.interp(
                np.linspace(0, len(wav) - 1, n_out),
                np.arange(len(wav)),
                wav,
            ).astype(np.float32)
        return np.ascontiguousarray(wav, dtype=np.float32)

    @staticmethod
    def _trim_leading_silence(
        wav: np.ndarray,
        sr: int = SAMPLE_RATE,
        frame_ms: int = 50,
        thresh: float = 0.005,
        preroll_s: float = 0.1,
    ) -> np.ndarray:
        frame_len = int(sr * frame_ms / 1000)
        for i in range(0, max(0, len(wav) - frame_len), frame_len):
            rms = float(np.sqrt(np.mean(wav[i : i + frame_len] ** 2)))
            if rms > thresh:
                start = max(0, i - int(preroll_s * sr))
                return wav[start:]
        return wav

    def detect_language(
        self,
        audio_data: np.ndarray,
        sample_rate: int = SAMPLE_RATE,
        threshold: Optional[float] = None,
        max_probe_seconds: Optional[float] = None,
    ) -> LIDDecision:
        """
        Detects spoken language on up to `max_probe_seconds` of active speech,
        scoring strictly between English ('en') and Hindi/Urdu ('hi' + 'ur').
        """
        profile = get_language_profile("auto")
        if threshold is None:
            threshold = profile.get("lid_en_threshold", self.default_threshold)
        if max_probe_seconds is None:
            max_probe_seconds = profile.get("lid_probe_max_seconds", self.default_max_probe_seconds)

        if audio_data is None or len(audio_data) == 0:
            return LIDDecision(
                routed_mode="en",
                detected_lang="en",
                prob=1.0,
                probe_ms=0.0,
                audio_sec=0.0,
                probed_sec=0.0,
                prob_en=1.0,
                prob_hi=0.0,
                en_score=1.0,
            )

        wav = self._prepare_audio(audio_data, sample_rate=sample_rate)
        audio_sec = float(len(wav) / SAMPLE_RATE)

        if float(np.abs(wav).max()) < 1e-4:
            return LIDDecision(
                routed_mode="en",
                detected_lang="en",
                prob=1.0,
                probe_ms=0.0,
                audio_sec=audio_sec,
                probed_sec=0.0,
                prob_en=1.0,
                prob_hi=0.0,
                en_score=1.0,
            )

        if not self._is_loaded:
            self.preload()

        active = self._trim_leading_silence(wav)
        if max_probe_seconds is not None and max_probe_seconds > 0.0:
            max_samples = int(max_probe_seconds * SAMPLE_RATE)
            probe_wav = active[:max_samples] if len(active) > max_samples else active
        else:
            probe_wav = active

        probed_sec = float(len(probe_wav) / SAMPLE_RATE)

        t0 = time.perf_counter()
        _, _, all_probs = self._model.detect_language(probe_wav)
        probe_ms = (time.perf_counter() - t0) * 1000.0

        # Lock decision strictly to English vs. Hindi/Urdu (ignore all other 97 languages)
        probs_map = dict(all_probs)
        prob_en = float(probs_map.get("en", 0.0))
        prob_hi = float(probs_map.get("hi", 0.0)) + float(probs_map.get("ur", 0.0))

        denom = prob_en + prob_hi
        if denom <= 0.0:
            en_score = 0.0
            routed_mode = "hinglish"
        else:
            en_score = prob_en / denom
            routed_mode = "en" if en_score >= threshold else "hinglish"

        detected_lang = "en" if routed_mode == "en" else "hi"
        binary_prob = en_score if routed_mode == "en" else (1.0 - en_score)

        log_info(
            f"[OpenFlow Auto-LID] Decision='{routed_mode}' | "
            f"en_score={en_score*100:.1f}% (thr={threshold*100:.0f}%) | "
            f"raw_en={prob_en*100:.1f}% | raw_hi={prob_hi*100:.1f}% | "
            f"audio_sec={audio_sec:.2f}s | probed_sec={probed_sec:.2f}s | "
            f"probe={probe_ms:.1f}ms"
        )

        return LIDDecision(
            routed_mode=routed_mode,
            detected_lang=detected_lang,
            prob=binary_prob,
            probe_ms=probe_ms,
            audio_sec=audio_sec,
            probed_sec=probed_sec,
            prob_en=prob_en,
            prob_hi=prob_hi,
            en_score=en_score,
        )
