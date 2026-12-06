"""
transcriber.py - AI Audio/Video Transcription to SRT Subtitles
Uses faster-whisper (CTranslate2) for fast, lightweight, and offline transcription.
"""

import os
import time
import shutil
import subprocess
import logging
import threading
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

try:
    from app.services import key_rotation as _key_rotation
except Exception:  # pragma: no cover - app package unavailable
    _key_rotation = None  # type: ignore[assignment]

_whisper_model = None
_current_model_size = None
_WHISPER_MODEL_LOCK = threading.Lock()
_WHISPER_MODELS_BY_SIZE: dict[str, object] = {}

# Final-audit batch M: bound the Groq pre-compression ffmpeg pass
# (16 kHz mono is many-times-realtime; a wedged encode must fail
# through the surrounding try/except, never hang the transcription).
GROQ_PRECOMPRESS_TIMEOUT_SECONDS = 300


def format_srt_timestamp(seconds: float) -> str:
    """Convert float seconds to standard SRT timestamp format: HH:MM:SS,mmm"""
    if seconds < 0:
        seconds = 0.0
    millis = int(round(seconds * 1000))
    secs, ms = divmod(millis, 1000)
    mins, s = divmod(secs, 60)
    hrs, m = divmod(mins, 60)
    return f"{hrs:02d}:{m:02d}:{s:02d},{ms:03d}"


def _transcribe_with_groq_srt(
    audio_file_path: str,
    output_srt_path: str,
    language: Optional[str] = None
) -> Optional[Tuple[str, str, float]]:
    """Transcribe audio to SRT via Groq Cloud Whisper API for ultra-fast (sub-3s) processing.

    Falls back to None if no keys configured or if all Groq attempts fail.
    """
    raw_keys = os.getenv("GROQ_API_KEYS", "") or os.getenv("GROQ_API_KEY", "")
    api_keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
    if not api_keys:
        return None

    # Audit fix E: rotate the starting key across calls and skip keys in
    # cooldown, so a rate-limited key #1 no longer costs a 429 round-trip
    # on every transcription. Shared with the recap Whisper service.
    groq_health = _key_rotation.health_for("groq") if _key_rotation is not None else None
    if groq_health is not None:
        api_keys = groq_health.order(api_keys)

    try:
        import requests
    except ImportError:
        logger.warning("⚠️ 'requests' module not available for Groq API call")
        return None

    path = Path(audio_file_path)
    upload_path = path
    temp_mp3: Optional[Path] = None

    try:
        ff = shutil.which("ffmpeg")
        # Pre-compress to lightweight mono 64k MP3 for rapid network transfer if not already small mp3
        if ff and (path.suffix.lower() != ".mp3" or path.stat().st_size > 8 * 1024 * 1024):
            try:
                temp_mp3 = path.parent / f"_groq_srt_{path.stem}_{int(time.time())}.mp3"
                cmd = [
                    str(ff), "-y", "-hide_banner", "-loglevel", "error",
                    "-protocol_whitelist", "file,pipe",
                    "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "64k",
                    str(temp_mp3)
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=GROQ_PRECOMPRESS_TIMEOUT_SECONDS)
                if proc.returncode == 0 and temp_mp3.is_file() and temp_mp3.stat().st_size > 0:
                    upload_path = temp_mp3
            except Exception as comp_err:
                logger.warning(f"Audio pre-compression skipped: {comp_err}")

        # Batch BS: resolve through the shared helper — dynamic
        # setting > env > default. The old env-first read made the
        # admin-writable groq_whisper_model dynamic setting a dead
        # letter whenever the env var was present.
        from app.config.settings import get_groq_whisper_model

        groq_model = get_groq_whisper_model()

        for idx, key in enumerate(api_keys, 1):
            # Audit fix G: log only the non-reversible key digest —
            # first-7/last-4 fragments of a real key must never reach logs.
            key_label = f"key #{_key_rotation.key_id(key)}" if _key_rotation is not None else "key"
            try:
                logger.info(f"⚡ Attempting Groq Cloud Whisper SRT transcription ({key_label}, model={groq_model})...")
                t0 = time.time()
                with open(upload_path, "rb") as f:
                    files = {"file": (upload_path.name, f, "audio/mpeg" if upload_path.suffix == ".mp3" else "audio/wav")}
                    data: dict[str, str] = {
                        "model": groq_model,
                        "response_format": "verbose_json",
                        "temperature": "0.0",
                    }
                    if language and language != "auto":
                        data["language"] = language

                    resp = requests.post(
                        "https://api.groq.com/openai/v1/audio/transcriptions",
                        headers={"Authorization": f"Bearer {key}"},
                        files=files,
                        data=data,
                        timeout=90,
                    )

                if resp.status_code == 200:
                    if groq_health is not None:
                        groq_health.mark_success(key)
                    raw_json = resp.json()
                    segments = raw_json.get("segments") or []
                    detected_lang = raw_json.get("language") or language or "unknown"
                    prob = 1.0

                    srt_entries = []
                    idx_entry = 1
                    for seg in segments:
                        text = str(seg.get("text") or "").strip()
                        if not text:
                            continue
                        start_ts = format_srt_timestamp(float(seg.get("start", 0.0) or 0.0))
                        end_ts = format_srt_timestamp(float(seg.get("end", 0.0) or 0.0))
                        srt_entries.append(f"{idx_entry}\n{start_ts} --> {end_ts}\n{text}\n")
                        idx_entry += 1

                    os.makedirs(os.path.dirname(os.path.abspath(output_srt_path)), exist_ok=True)
                    with open(output_srt_path, "w", encoding="utf-8") as f:
                        if srt_entries:
                            f.write("\n".join(srt_entries) + "\n")
                        else:
                            f.write("1\n00:00:00,000 --> 00:00:05,000\n[No audible dialogue detected]\n")

                    elapsed = time.time() - t0
                    logger.info(f"⚡ Groq Cloud Whisper generated SRT in {elapsed:.2f}s ({len(srt_entries)} cues, lang={detected_lang})")
                    return output_srt_path, detected_lang, prob
                else:
                    # Audit fix G: auth failures (401/403 — revoked or
                    # invalid key) cool the key down too, mirroring the
                    # HF triggers from audit fix E; otherwise a dead key
                    # stays in rotation and burns an attempt on every call.
                    if resp.status_code in (429, 401, 403) and groq_health is not None:
                        groq_health.mark_failure(key)
                    logger.warning(f"Groq Whisper key {idx} HTTP {resp.status_code}: {resp.text[:200]}")
            except Exception as exc:
                logger.warning(f"Groq Whisper key {idx} failed: {exc}")
    finally:
        if temp_mp3 and temp_mp3.is_file():
            try:
                temp_mp3.unlink(missing_ok=True)
            except Exception:
                pass

    logger.info("↩️ Groq Whisper unavailable, falling back to local faster-whisper model...")
    return None


def get_whisper_model(model_size: Optional[str] = None):
    """
    Lazy-load and cache the WhisperModel singleton per target_size (C1-1: thread-safe, capped at 2 CPU threads).
    Default model is 'base' (can be overridden by WHISPER_MODEL in .env).
    """
    global _whisper_model, _current_model_size

    target_size = model_size or os.getenv("WHISPER_MODEL", "base").strip()

    with _WHISPER_MODEL_LOCK:
        if _whisper_model is None:
            _WHISPER_MODELS_BY_SIZE.clear()
        cached = _WHISPER_MODELS_BY_SIZE.get(target_size)
        if cached is not None:
            _whisper_model = cached
            _current_model_size = target_size
            return cached
        if _whisper_model is not None and _current_model_size == target_size:
            _WHISPER_MODELS_BY_SIZE[target_size] = _whisper_model
            return _whisper_model

        logger.info(f"Loading faster-whisper model '{target_size}' on CPU (int8)...")
        from faster_whisper import WhisperModel
        loaded = WhisperModel(
            target_size,
            device="cpu",
            compute_type="int8",
            cpu_threads=min(2, os.cpu_count() or 2),
        )
        _WHISPER_MODELS_BY_SIZE[target_size] = loaded
        _whisper_model = loaded
        _current_model_size = target_size
        logger.info(f"faster-whisper model '{target_size}' loaded successfully.")
        return loaded


def transcribe_to_srt(
    audio_file_path: str,
    output_srt_path: Optional[str] = None,
    model_size: Optional[str] = None,
    language: Optional[str] = None
) -> Tuple[str, str, float]:
    """
    Transcribes an audio or video file and saves as a standard .srt subtitle file.
    
    Returns:
        Tuple[output_srt_path, detected_language, language_probability]
    """
    if not os.path.exists(audio_file_path):
        raise FileNotFoundError(f"Audio file not found: {audio_file_path}")

    if not output_srt_path:
        base, _ = os.path.splitext(audio_file_path)
        output_srt_path = f"{base}_ai.srt"

    # 1. Fast path: Groq Cloud Whisper API (sub-3s zero RAM)
    groq_result = _transcribe_with_groq_srt(audio_file_path, output_srt_path, language=language)
    if groq_result:
        return groq_result

    # 2. Resilient fallback: Local faster-whisper on CPU
    model = get_whisper_model(model_size)

    beam_size = int(os.getenv("WHISPER_BEAM_SIZE", "2"))

    # Transcribe audio with speech-to-text
    # beam_size=2 balances speed and quality on CPU
    segments, info = model.transcribe(
        audio_file_path,
        language=language if language and language != "auto" else None,
        beam_size=beam_size,
        vad_filter=True, # Filter out silent portions
        vad_parameters=dict(min_silence_duration_ms=500)
    )

    detected_lang = info.language or "unknown"
    prob = info.language_probability or 0.0
    logger.info(f"Transcribing audio. Detected language: {detected_lang} (prob: {prob:.2f})")

    srt_entries = []
    index = 1

    for segment in segments:
        text = segment.text.strip()
        if not text:
            continue
        start_ts = format_srt_timestamp(segment.start)
        end_ts = format_srt_timestamp(segment.end)
        srt_entries.append(f"{index}\n{start_ts} --> {end_ts}\n{text}\n")
        index += 1

    # Ensure parent directory exists
    os.makedirs(os.path.dirname(os.path.abspath(output_srt_path)), exist_ok=True)

    with open(output_srt_path, "w", encoding="utf-8") as f:
        if srt_entries:
            f.write("\n".join(srt_entries) + "\n")
        else:
            # Fallback if no speech detected
            f.write("1\n00:00:00,000 --> 00:00:05,000\n[No audible dialogue detected]\n")

    return output_srt_path, detected_lang, prob
