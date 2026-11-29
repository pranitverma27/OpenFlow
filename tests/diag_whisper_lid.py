"""
OpenFlow Candidate B Benchmark: Whisper `tiny` (Multilingual) Offline LID
Diagnostic & benchmark script ONLY — does not touch production modules.

Usage:
  python tests/diag_whisper_lid.py --offline
  python tests/diag_whisper_lid.py --mic
"""
import argparse
import ctypes
import os
import sys
import time
from typing import Tuple, Dict, Any

import numpy as np
import soundfile as sf
from faster_whisper import WhisperModel

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_DIR = os.path.join(PROJECT_ROOT, "models", "tiny")
LIVE_SAMPLES_DIR = os.path.join(PROJECT_ROOT, "tests", "live_samples")
SAMPLE_RATE = 16000


def get_process_rss_mb() -> float:
    """Return current process Working Set (RSS) in MB without external dependencies."""
    try:
        import psutil
        return psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024)
    except Exception:
        pass

    try:
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.K32GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL

        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        handle = kernel32.GetCurrentProcess()
        if kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            return pmc.WorkingSetSize / (1024 * 1024)
    except Exception:
        pass
    return -1.0


def load_audio_16k(filepath: str) -> np.ndarray:
    """Load WAV audio and resample to 16 kHz float32 mono."""
    data, sr = sf.read(filepath)
    if data.ndim > 1:
        data = data[:, 0]
    data = data.astype(np.float32)
    if sr != SAMPLE_RATE and len(data) > 0:
        n_out = int(len(data) * SAMPLE_RATE / sr)
        data = np.interp(
            np.linspace(0, len(data) - 1, n_out),
            np.arange(len(data)),
            data,
        ).astype(np.float32)
    return data


def trim_leading_silence(
    wav: np.ndarray,
    sr: int = SAMPLE_RATE,
    frame_ms: int = 50,
    thresh: float = 0.005,
    preroll_s: float = 0.1,
) -> np.ndarray:
    """Strip leading noise floor while preserving a short pre-roll."""
    frame_len = int(sr * frame_ms / 1000)
    for i in range(0, max(0, len(wav) - frame_len), frame_len):
        rms = float(np.sqrt(np.mean(wav[i : i + frame_len] ** 2)))
        if rms > thresh:
            start = max(0, i - int(preroll_s * sr))
            return wav[start:]
    return wav


def detect_language_whisper(
    model: WhisperModel,
    audio_16k: np.ndarray,
    max_probe_seconds: float = 4.0,
    en_threshold: float = 0.75,
) -> Dict[str, Any]:
    """
    Run Whisper `tiny` detect_language() on first `max_probe_seconds` of active speech.
    Routing policy:
      - 'en' with prob >= en_threshold -> 'en'
      - 'hi', 'ur', non-English Indian languages, or low-confidence 'en' -> 'hinglish'
    """
    active = trim_leading_silence(audio_16k)
    max_samples = int(max_probe_seconds * SAMPLE_RATE)
    probe_wav = active[:max_samples] if len(active) > max_samples else active
    probed_sec = len(probe_wav) / SAMPLE_RATE

    t0 = time.perf_counter()
    lang, prob, all_probs = model.detect_language(probe_wav)
    probe_ms = (time.perf_counter() - t0) * 1000.0

    routed_mode = "en" if (lang == "en" and prob >= en_threshold) else "hinglish"
    top3 = ", ".join(f"{l}:{p*100:.1f}%" for l, p in all_probs[:3])

    return {
        "lang": lang,
        "prob": float(prob),
        "probe_ms": probe_ms,
        "probed_sec": probed_sec,
        "routed_mode": routed_mode,
        "top3": top3,
    }


def load_tiny_model(threads: int = 4) -> Tuple[WhisperModel, float, float, float]:
    """Load local models/tiny and return (model, load_ms, rss_before_mb, rss_after_mb)."""
    if not os.path.isdir(MODEL_DIR):
        raise FileNotFoundError(f"Local Whisper tiny model not found at: {MODEL_DIR}")

    rss_before = get_process_rss_mb()
    t0 = time.perf_counter()
    model = WhisperModel(
        MODEL_DIR,
        device="cpu",
        compute_type="int8",
        cpu_threads=threads,
        local_files_only=True,
    )
    load_ms = (time.perf_counter() - t0) * 1000.0
    rss_after = get_process_rss_mb()
    return model, load_ms, rss_before, rss_after


def run_offline_benchmark(probe_sec: float, en_threshold: float):
    print(f"\n=== Loading local Whisper tiny from: {MODEL_DIR} ===")
    model, load_ms, rss_before, rss_after = load_tiny_model()
    ram_delta = (rss_after - rss_before) if (rss_before > 0 and rss_after > 0) else -1.0
    print(
        f"Model loaded in {load_ms:.1f} ms | "
        f"RSS before={rss_before:.1f} MB | RSS after={rss_after:.1f} MB | "
        f"RAM overhead=+{ram_delta:.1f} MB"
    )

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
    ]

    print(f"\n=== Offline Whisper tiny LID Benchmark (probe_sec={probe_sec:.1f}s, en_thr={en_threshold:.2f}) ===")
    print("=" * 112)
    print(
        f"{'File':<18} | {'Dur(s)':<6} | {'Probed(s)':<9} | {'Lang':<6} | "
        f"{'Prob(%)':<7} | {'Probe(ms)':<9} | {'Routed':<9} | Top-3"
    )
    print("=" * 112)

    for filename in candidates:
        path = os.path.join(PROJECT_ROOT, filename)
        if not os.path.exists(path):
            print(f"{filename:<18} | MISSING")
            continue

        audio = load_audio_16k(path)
        dur_s = len(audio) / SAMPLE_RATE
        res = detect_language_whisper(
            model, audio, max_probe_seconds=probe_sec, en_threshold=en_threshold
        )
        print(
            f"{filename:<18} | {dur_s:<6.2f} | {res['probed_sec']:<9.2f} | "
            f"{res['lang']:<6} | {res['prob']*100:<7.1f} | {res['probe_ms']:<9.1f} | "
            f"{res['routed_mode']:<9} | {res['top3']}"
        )

    print("=" * 112)


def run_mic_benchmark(probe_sec: float, en_threshold: float):
    import sounddevice as sd

    os.makedirs(LIVE_SAMPLES_DIR, exist_ok=True)
    print(f"\n=== Loading local Whisper tiny from: {MODEL_DIR} ===")
    model, load_ms, rss_before, rss_after = load_tiny_model()
    print(f"Model ready in {load_ms:.1f} ms (RSS={rss_after:.1f} MB). Saving clips to: {LIVE_SAMPLES_DIR}")

    prompts = [
        ("live_1_english.wav", "Pure English", "Example: 'OpenFlow provides fast offline dictation on Windows.'"),
        ("live_2_hinglish_hindi.wav", "Pure Hinglish / Hindi", "Example: 'Aaj shaam ko ghar jaldi jaana hai kyunki kaafi kaam baaki hai.'"),
        ("live_3_code_switched.wav", "Code-Switched Hinglish", "Example: 'Kal morning mein client call schedule kar dena at 10 AM.'"),
    ]

    record_sec = 5.0
    for fname, label, example in prompts:
        print(f"\n--- Clip: {label} ({record_sec:.0f}s) ---")
        print(example)
        input("Press ENTER to start recording...")
        print("Recording... speak now!")
        rec = sd.rec(int(record_sec * SAMPLE_RATE), samplerate=SAMPLE_RATE, channels=1, dtype="float32")
        sd.wait()
        audio = rec[:, 0].astype(np.float32)

        out_path = os.path.join(LIVE_SAMPLES_DIR, fname)
        sf.write(out_path, audio, SAMPLE_RATE)

        res = detect_language_whisper(
            model, audio, max_probe_seconds=probe_sec, en_threshold=en_threshold
        )
        print(
            f"Saved: {out_path}\n"
            f"  Detected Lang : {res['lang']} ({res['prob']*100:.1f}%)\n"
            f"  Probe Latency : {res['probe_ms']:.1f} ms\n"
            f"  Routed Mode   : {res['routed_mode']}\n"
            f"  Top-3 Probs   : {res['top3']}"
        )


def main():
    parser = argparse.ArgumentParser(description="Benchmark Whisper tiny multilingual as offline LID")
    parser.add_argument("--offline", action="store_true", help="Run benchmark on repository WAV files")
    parser.add_argument("--mic", action="store_true", help="Record 3 live 5s microphone clips and test LID")
    parser.add_argument("--probe-sec", type=float, default=4.0, help="Max active speech seconds to probe (default: 4.0)")
    parser.add_argument("--threshold", type=float, default=0.75, help="Minimum en probability to route to 'en' (default: 0.75)")
    args = parser.parse_args()

    if not args.offline and not args.mic:
        args.offline = True

    if args.offline:
        run_offline_benchmark(args.probe_sec, args.threshold)
    if args.mic:
        run_mic_benchmark(args.probe_sec, args.threshold)


if __name__ == "__main__":
    main()
