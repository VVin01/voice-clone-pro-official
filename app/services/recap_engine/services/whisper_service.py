from __future__ import annotations

import os
import sys
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

# Ensure UTF-8 output on Windows console
if sys.platform == "win32":
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

def _safe_print(*args: Any, **kwargs: Any) -> None:
    try:
        print(*args, **kwargs)
    except Exception:
        try:
            clean = [str(a).encode("ascii", "replace").decode("ascii") for a in args]
            print(*clean, **kwargs)
        except Exception:
            pass

# The Whisper model download goes through plain HTTP into the Hugging Face cache, so its size
# can be shown while it downloads (the newer "xet" transfer gave no visible progress; same speed).
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

# Audit fix E: shared Groq key-rotation health (rotating start + 429
# cooldown memory), shared with app/services/transcriber.py. This file
# is also loaded standalone by file path, so the import is defensive:
# without the app package, Groq keys are used in their configured order
# exactly as before.
try:
    from app.services import key_rotation as _key_rotation
except Exception:  # pragma: no cover - standalone load
    _key_rotation = None

# Final-audit batch M: bound the Groq pre-compression ffmpeg pass
# (16 kHz mono is many-times-realtime; a wedged encode must fail
# through the surrounding try/except, never hang the transcription).
GROQ_PRECOMPRESS_TIMEOUT_SECONDS = 300

# Groq Whisper 413 fix (2026-12-07): Groq enforces a 25 MB upload cap.
# Files <= 24 MB stay on the single-upload path; larger files are split
# with ffmpeg's segment muxer (stream copy, no re-encode) targeting
# ~20 MB per chunk, clamped to [600s, 2400s].
GROQ_UPLOAD_LIMIT_BYTES = 24 * 1024 * 1024
GROQ_CHUNK_TARGET_BYTES = 20 * 1024 * 1024
GROQ_CHUNK_MIN_SECONDS = 600
GROQ_CHUNK_MAX_SECONDS = 2400


class NoUsableSpeechError(RuntimeError):
    """Source downloaded correctly, but Recap cannot obtain usable speech."""


class WhisperTimestampService:
    """
    STT order: Groq Whisper first (key rotation, GROQ_WHISPER_MODEL),
    then local Whisper for word timestamps. If neither works, transcribe()
    raises a clear error — never a silent wrong transcript.
    Local Whisper timestamp engine.

    Preferred backend: faster-whisper (fast, low VRAM, accurate segment/word timestamps)
    Fallback backend: openai-whisper

    Gemini never invents timestamps in V4. This service is the local timing source of truth.
    """

    def __init__(
        self,
        model_size: Optional[str] = None,
        backend: str = "auto",
        device: Optional[str] = None,
        compute_type: Optional[str] = None,
        language: Optional[str] = None,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.model_size = model_size or os.getenv("WHISPER_MODEL", "base")
        self.backend = (backend or os.getenv("WHISPER_BACKEND", "auto")).lower()
        self.device = device or os.getenv("WHISPER_DEVICE", "cpu")
        self.compute_type = compute_type or os.getenv("WHISPER_COMPUTE_TYPE", "int8")
        raw_lang = language or os.getenv("WHISPER_LANGUAGE") or None
        self.language = None if (not raw_lang or str(raw_lang).lower().strip() in ("auto", "none")) else str(raw_lang).strip()
        self.log = log
        self._model: Any = None
        self._active_backend: Optional[str] = None

    def _log_msg(self, msg: str) -> None:
        _safe_print(msg)
        if self.log:
            try:
                self.log(msg)
            except Exception:
                pass

    def _download_model_once(self) -> None:
        """First run on a PC: the model (~460 MB for small.en) comes from huggingface.co.

        faster-whisper downloads it with its progress bar switched off, so the log looked frozen
        after "You are sending unauthenticated requests to the HF Hub" (only a warning: no
        account or HF_TOKEN is needed). The downloaded size is printed every 5 seconds instead.
        """
        try:
            from faster_whisper.utils import _MODELS, download_model
        except Exception:
            return
        repo = _MODELS.get(str(self.model_size))
        if not repo:
            return  # a local folder or another repo id: faster-whisper handles it
        try:
            download_model(str(self.model_size), local_files_only=True)
            return  # already on this PC
        except Exception:
            pass
        import threading

        from huggingface_hub import constants

        folder = Path(constants.HF_HUB_CACHE) / ("models--" + repo.replace("/", "--"))
        _safe_print(
            f"⬇️ First run only: downloading the Whisper model '{self.model_size}' (~460 MB) from huggingface.co. "
            "No account is needed — the HF_TOKEN warning can be ignored.",
            flush=True,
        )
        done = threading.Event()

        def report() -> None:
            while not done.wait(5.0):
                files = (folder / "blobs") if (folder / "blobs").is_dir() else folder
                size = sum(f.stat().st_size for f in files.rglob("*") if f.is_file()) if files.is_dir() else 0
                _safe_print(f"⬇️ Whisper model: {size / 1_000_000:.0f} MB downloaded...", flush=True)

        threading.Thread(target=report, daemon=True).start()
        try:
            for attempt in range(1, 4):  # a dropped connection is tried again; the download resumes
                try:
                    download_model(str(self.model_size))
                    break
                except Exception as exc:
                    if attempt == 3:
                        raise RuntimeError(
                            f"Could not download the Whisper model from huggingface.co "
                            f"({' '.join(str(exc).split())[:200]}). Check the internet. If huggingface.co does not "
                            "open on this PC, use a VPN, or put HF_ENDPOINT=https://hf-mirror.com in the .env file "
                            "and start again."
                        ) from exc
                    _safe_print(f"⚠️ Whisper model download interrupted ({' '.join(str(exc).split())[:120]}); "
                          f"trying again {attempt + 1}/3...", flush=True)
                    time.sleep(5 * attempt)
        finally:
            done.set()
        _safe_print("✅ Whisper model downloaded (kept on this PC for next time)", flush=True)

    def _load_faster_whisper(self) -> bool:
        try:
            from faster_whisper import WhisperModel
        except Exception:
            return False

        self._download_model_once()
        try:
            _safe_print(
                f"🧠 Loading faster-whisper: model={self.model_size}, "
                f"device={self.device}, compute={self.compute_type}"
            )
            self._model = WhisperModel(
                self.model_size,
                device=self.device,
                compute_type=self.compute_type,
            )
            self._active_backend = "faster-whisper"
            return True
        except Exception as exc:
            _safe_print(f"⚠️ faster-whisper GPU load failed: {exc}")
            if self.device != "cpu":
                try:
                    _safe_print("↩️ faster-whisper CPU fallback (int8)")
                    self._model = WhisperModel(self.model_size, device="cpu", compute_type="int8")
                    self._active_backend = "faster-whisper"
                    self.device = "cpu"
                    self.compute_type = "int8"
                    return True
                except Exception as cpu_exc:
                    _safe_print(f"⚠️ faster-whisper CPU fallback failed: {cpu_exc}")
            return False

    def _load_openai_whisper(self) -> bool:
        try:
            import whisper
        except Exception:
            return False

        try:
            _safe_print(f"🧠 Loading openai-whisper: model={self.model_size}, device={self.device}")
            self._model = whisper.load_model(self.model_size, device=self.device)
            self._active_backend = "openai-whisper"
            return True
        except Exception as exc:
            _safe_print(f"⚠️ openai-whisper GPU load failed: {exc}")
            if self.device != "cpu":
                try:
                    self._model = whisper.load_model(self.model_size, device="cpu")
                    self._active_backend = "openai-whisper"
                    self.device = "cpu"
                    return True
                except Exception as cpu_exc:
                    _safe_print(f"⚠️ openai-whisper CPU fallback failed: {cpu_exc}")
            return False

    def _ensure_model(self) -> None:
        if self._model is not None:
            return

        backends = []
        if self.backend in {"auto", "faster", "faster-whisper"}:
            backends.append("faster")
        if self.backend in {"auto", "openai", "openai-whisper", "whisper"}:
            backends.append("openai")

        for backend in backends:
            if backend == "faster" and self._load_faster_whisper():
                return
            if backend == "openai" and self._load_openai_whisper():
                return

        raise RuntimeError(
            "Local Whisper backend မတွေ့ပါ။ faster-whisper သို့မဟုတ် openai-whisper "
            "install/config ကိုစစ်ပါ။"
        )

    @staticmethod
    def _clean_text(text: str) -> str:
        return " ".join((text or "").strip().split())

    @staticmethod
    def _fmt_clock(seconds: float) -> str:
        seconds = max(0, int(seconds or 0))
        h, rem = divmod(seconds, 3600)
        m, sec = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"

    def _transcribe_faster(self, media_path: str, vad_filter: bool = True, media_duration: Optional[float] = None) -> dict[str, Any]:
        # FAST-SYNC profile: keep word timestamps, but avoid expensive beam search.
        # Language is explicitly supplied by the planner: English uses small.en/en.
        kwargs: dict[str, Any] = {
            "beam_size": 1,
            "best_of": 1,
            "vad_filter": bool(vad_filter),
            "word_timestamps": True,
            "condition_on_previous_text": False,
            "temperature": 0.0,
        }
        if self.language:
            kwargs["language"] = self.language

        segments_iter, info = self._model.transcribe(media_path, **kwargs)
        segments: list[dict[str, Any]] = []
        words_total = 0
        avg_logprob_values: list[float] = []
        no_speech_values: list[float] = []
        compression_ratio_values: list[float] = []
        next_progress = 5
        total_duration = float(media_duration or 0.0)
        for idx, seg in enumerate(segments_iter):
            text = self._clean_text(getattr(seg, "text", ""))
            start = float(getattr(seg, "start", 0.0) or 0.0)
            end = float(getattr(seg, "end", 0.0) or 0.0)
            if total_duration > 0 and end > 0:
                pct = min(99, int((end / total_duration) * 100))
                if pct >= next_progress:
                    _safe_print(
                        f"⏳ Whisper {pct:02d}% | "
                        f"{self._fmt_clock(end)} / {self._fmt_clock(total_duration)}",
                        flush=True,
                    )
                    next_progress = ((pct // 5) + 1) * 5
            if not text or end <= start:
                continue
            words = []
            for word in getattr(seg, "words", None) or []:
                w_text = self._clean_text(getattr(word, "word", ""))
                w_start = float(getattr(word, "start", start) or start)
                w_end = float(getattr(word, "end", w_start) or w_start)
                if not w_text or w_end <= w_start:
                    continue
                words.append({
                    "start": round(w_start, 3),
                    "end": round(w_end, 3),
                    "text": w_text,
                })
            words_total += len(words)

            avg_logprob = getattr(seg, "avg_logprob", None)
            no_speech_prob = getattr(seg, "no_speech_prob", None)
            compression_ratio = getattr(seg, "compression_ratio", None)
            try:
                if avg_logprob is not None:
                    avg_logprob_values.append(float(avg_logprob))
            except Exception:
                pass
            try:
                if no_speech_prob is not None:
                    no_speech_values.append(float(no_speech_prob))
            except Exception:
                pass
            try:
                if compression_ratio is not None:
                    compression_ratio_values.append(float(compression_ratio))
            except Exception:
                pass

            segments.append({
                "id": len(segments),
                "start": round(start, 3),
                "end": round(end, 3),
                "text": text,
                "words": words,
            })

        return {
            "backend": "faster-whisper",
            "model": self.model_size,
            "language": getattr(info, "language", self.language or "") or "",
            "language_probability": float(getattr(info, "language_probability", 0.0) or 0.0),
            "segments": segments,
            "word_count": words_total,
            "avg_logprob": (sum(avg_logprob_values) / len(avg_logprob_values)) if avg_logprob_values else None,
            "avg_no_speech_prob": (sum(no_speech_values) / len(no_speech_values)) if no_speech_values else None,
            "avg_compression_ratio": (sum(compression_ratio_values) / len(compression_ratio_values)) if compression_ratio_values else None,
        }

    def _transcribe_openai(self, media_path: str) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "verbose": False,
            "word_timestamps": True,
            "fp16": self.device != "cpu",
        }
        if self.language:
            kwargs["language"] = self.language
        result = self._model.transcribe(media_path, **kwargs)

        segments: list[dict[str, Any]] = []
        words_total = 0
        for raw in result.get("segments") or []:
            text = self._clean_text(raw.get("text", ""))
            start = float(raw.get("start", 0.0) or 0.0)
            end = float(raw.get("end", 0.0) or 0.0)
            if not text or end <= start:
                continue
            words = []
            for word in raw.get("words") or []:
                w_text = self._clean_text(word.get("word", ""))
                w_start = float(word.get("start", start) or start)
                w_end = float(word.get("end", w_start) or w_start)
                if not w_text or w_end <= w_start:
                    continue
                words.append({
                    "start": round(w_start, 3),
                    "end": round(w_end, 3),
                    "text": w_text,
                })
            words_total += len(words)
            segments.append({
                "id": len(segments),
                "start": round(start, 3),
                "end": round(end, 3),
                "text": text,
                "words": words,
            })

        return {
            "backend": "openai-whisper",
            "model": self.model_size,
            "language": result.get("language") or self.language or "",
            "language_probability": None,
            "segments": segments,
            "word_count": words_total,
        }

    @staticmethod
    def _probe_audio_stream(media_path: str) -> Optional[bool]:
        """Return True/False when ffprobe is available, otherwise None."""
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            return None
        try:
            result = subprocess.run(
                [
                    ffprobe,
                    "-v", "error",
                    "-protocol_whitelist", "file,pipe",
                    "-select_streams", "a:0",
                    "-show_entries", "stream=index",
                    "-of", "csv=p=0",
                    media_path,
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except Exception:
            return None
        if result.returncode != 0:
            return None
        return bool((result.stdout or "").strip())

    @staticmethod
    def _probe_media_duration(media_path: str) -> Optional[float]:
        """Return media duration in seconds via ffprobe, or None if unavailable."""
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            return None
        try:
            result = subprocess.run(
                [
                    ffprobe,
                    "-v", "error",
                    "-protocol_whitelist", "file,pipe",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    media_path,
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except Exception:
            return None
        if result.returncode != 0:
            return None
        raw = (result.stdout or "").strip()
        if not raw:
            return None
        try:
            dur = float(raw.splitlines()[0].strip())
            return dur if dur > 0 else None
        except Exception:
            return None

    @staticmethod
    def _split_audio_chunks(
        ff: str,
        source_path: Path,
        segment_seconds: float,
        prefix: str,
    ) -> list[Path]:
        """Split an audio file with ffmpeg's segment muxer (stream copy, no re-encode)."""
        ext = source_path.suffix.lower() or ".mp3"
        pattern = source_path.parent / f"{prefix}%03d{ext}"
        seg_arg = (
            str(int(segment_seconds))
            if float(segment_seconds).is_integer()
            else f"{float(segment_seconds):.2f}"
        )
        cmd = [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "file,pipe",
            "-i", str(source_path),
            "-f", "segment",
            "-segment_time", seg_arg,
            "-c", "copy",
            "-reset_timestamps", "1",
            str(pattern),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=GROQ_PRECOMPRESS_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            _safe_print(f"⚠️ Groq chunk split failed: {exc}")
            return []
        if proc.returncode != 0:
            err_tail = (proc.stderr or "").strip()[:200]
            _safe_print(f"⚠️ Groq chunk split exited {proc.returncode}: {err_tail}")
            return []
        chunks = sorted(
            p for p in source_path.parent.glob(f"{prefix}*{ext}")
            if p.is_file() and p.stat().st_size > 0
        )
        return chunks

    def _parse_groq_response(
        self,
        raw_json: dict[str, Any],
        *,
        time_offset: float = 0.0,
        fallback_duration: Optional[float] = None,
    ) -> tuple[list[dict[str, Any]], int, str, int]:
        """Parse one Groq verbose_json response, shifting timestamps by `time_offset`.

        Returns ``(segments, words_total, language, fallback_text_words)``.
        """
        raw_segments = raw_json.get("segments") or []
        if not raw_segments and raw_json.get("text"):
            dur = float(raw_json.get("duration") or fallback_duration or 1.0)
            raw_segments = [{"id": 0, "start": 0.0, "end": dur, "text": raw_json.get("text")}]

        top_words = raw_json.get("words") or []
        segments: list[dict[str, Any]] = []
        words_total = 0
        for s_idx, seg in enumerate(raw_segments):
            text = self._clean_text(str(seg.get("text") or ""))
            start = float(seg.get("start", 0.0) or 0.0)
            end = float(seg.get("end", 0.0) or 0.0)
            if not text or end <= start:
                continue

            seg_words = seg.get("words") or []
            no_speech_val = float(seg.get("no_speech_prob") or 0.0)
            avg_lp_val = float(seg.get("avg_logprob") or 0.0)
            if no_speech_val >= 0.90 and avg_lp_val <= -1.2 and not seg_words:
                continue
            if not seg_words and top_words:
                seg_words = [
                    w for w in top_words
                    if start - 0.05 <= float(w.get("start", 0.0) or 0.0) <= end + 0.05
                ]

            words = []
            for word in seg_words:
                w_text = self._clean_text(word.get("word") or word.get("text") or "")
                w_start = float(word.get("start", start) or start)
                w_end = float(word.get("end", w_start) or w_start)
                if not w_text or w_end <= w_start:
                    continue
                words.append({
                    "start": round(w_start + time_offset, 3),
                    "end": round(w_end + time_offset, 3),
                    "text": w_text,
                })
            words_total += len(words)
            segments.append({
                "id": s_idx,
                "start": round(start + time_offset, 3),
                "end": round(end + time_offset, 3),
                "duration": round(max(0.0, end - start), 3),
                "text": text,
                "words": words,
                "avg_logprob": round(float(seg.get("avg_logprob") or 0.0), 3),
                "no_speech_prob": round(float(seg.get("no_speech_prob") or 0.0), 3),
                "compression_ratio": round(float(seg.get("compression_ratio") or 0.0), 3),
            })

        language = str(raw_json.get("language") or "")
        fallback_text_words = len((raw_json.get("text") or "").split())
        return segments, words_total, language, fallback_text_words

    def _build_groq_result(
        self,
        *,
        groq_model: str,
        language: str,
        segments: list[dict[str, Any]],
        word_count: int,
    ) -> dict[str, Any]:
        n = max(1, len(segments))
        return {
            "backend": "groq-whisper",
            "model": groq_model,
            "language": language or self.language or "en",
            "language_probability": 1.0,
            "segments": segments,
            "word_count": word_count,
            "avg_logprob": round(float(sum(s.get("avg_logprob", 0.0) for s in segments) / n), 3),
            "avg_no_speech_prob": round(float(sum(s.get("no_speech_prob", 0.0) for s in segments) / n), 3),
            "compression_ratio": round(float(sum(s.get("compression_ratio", 0.0) for s in segments) / n), 3),
        }


    @staticmethod
    def _assess_vad_fallback_quality(result: dict[str, Any]) -> dict[str, Any]:
        """Conservatively decide whether a VAD-OFF rescue looks like real speech.

        This guard runs ONLY after VAD=ON returned zero segments. In that state,
        tiny/repetitive VAD-OFF transcripts are commonly music/noise hallucinations.
        """
        segments = result.get("segments") or []
        transcript = " ".join(str(seg.get("text") or "") for seg in segments).strip()
        tokens = [
            token.strip(".,!?;:'\"()[]{}<>-_—–…").lower()
            for token in transcript.split()
        ]
        tokens = [token for token in tokens if token]
        meaningful = [token for token in tokens if any(ch.isalnum() for ch in token)]
        unique_ratio = (len(set(meaningful)) / len(meaningful)) if meaningful else 0.0

        spoken_seconds = 0.0
        for seg in segments:
            try:
                start = float(seg.get("start", 0.0) or 0.0)
                end = float(seg.get("end", 0.0) or 0.0)
                if end > start:
                    spoken_seconds += end - start
            except Exception:
                pass

        media_duration = float(result.get("media_duration") or 0.0)
        coverage = (spoken_seconds / media_duration) if media_duration > 0 else None
        language_probability = result.get("language_probability")
        try:
            language_probability = float(language_probability) if language_probability is not None else None
        except Exception:
            language_probability = None

        avg_logprob = result.get("avg_logprob")
        avg_no_speech_prob = result.get("avg_no_speech_prob")
        try:
            avg_logprob = float(avg_logprob) if avg_logprob is not None else None
        except Exception:
            avg_logprob = None
        try:
            avg_no_speech_prob = float(avg_no_speech_prob) if avg_no_speech_prob is not None else None
        except Exception:
            avg_no_speech_prob = None

        reasons: list[str] = []
        min_words = max(4, int(os.getenv("WHISPER_FALLBACK_MIN_WORDS", "10")))
        min_spoken_seconds = max(1.0, float(os.getenv("WHISPER_FALLBACK_MIN_SPEECH_SECONDS", "5.0")))
        # Scale fallback thresholds proportionally for ultra-short clips (< 6s)
        # so legitimate 2–5s voiceovers aren't falsely rejected as too short.
        if 0.0 < media_duration < 6.0:
            scale = media_duration / 6.0
            min_words = max(2, int(round(min_words * scale)))
            min_spoken_seconds = max(0.8, round(min_spoken_seconds * scale, 2))
        min_unique_ratio = min(1.0, max(0.0, float(os.getenv("WHISPER_FALLBACK_MIN_UNIQUE_RATIO", "0.42"))))
        min_language_probability = min(1.0, max(0.0, float(os.getenv("WHISPER_FALLBACK_MIN_LANGUAGE_PROB", "0.35"))))
        min_coverage = min(1.0, max(0.0, float(os.getenv("WHISPER_FALLBACK_MIN_COVERAGE", "0.08"))))
        max_no_speech_prob = min(1.0, max(0.0, float(os.getenv("WHISPER_FALLBACK_MAX_NO_SPEECH_PROB", "0.65"))))
        min_avg_logprob = float(os.getenv("WHISPER_FALLBACK_MIN_AVG_LOGPROB", "-1.20"))

        if len(meaningful) < min_words:
            reasons.append(f"too_few_words={len(meaningful)}<{min_words}")
        if spoken_seconds < min_spoken_seconds:
            reasons.append(f"speech_seconds={spoken_seconds:.2f}<{min_spoken_seconds:.2f}")
        if len(meaningful) >= 6 and unique_ratio < min_unique_ratio:
            reasons.append(f"repetitive_unique_ratio={unique_ratio:.2f}<{min_unique_ratio:.2f}")
        if language_probability is not None and language_probability > 0 and language_probability < min_language_probability:
            reasons.append(f"language_probability={language_probability:.2f}<{min_language_probability:.2f}")
        if coverage is not None and media_duration >= 20.0 and coverage < min_coverage:
            reasons.append(f"speech_coverage={coverage:.2f}<{min_coverage:.2f}")
        if avg_no_speech_prob is not None and avg_no_speech_prob > max_no_speech_prob:
            reasons.append(f"avg_no_speech={avg_no_speech_prob:.2f}>{max_no_speech_prob:.2f}")
        if avg_logprob is not None and avg_logprob < min_avg_logprob:
            reasons.append(f"avg_logprob={avg_logprob:.2f}<{min_avg_logprob:.2f}")

        return {
            "usable": not reasons,
            "reasons": reasons,
            "word_count": len(meaningful),
            "spoken_seconds": round(spoken_seconds, 3),
            "speech_coverage": round(coverage, 4) if coverage is not None else None,
            "unique_ratio": round(unique_ratio, 4),
            "language_probability": language_probability,
            "avg_logprob": avg_logprob,
            "avg_no_speech_prob": avg_no_speech_prob,
        }

    def _transcribe_groq(self, media_path: str, media_duration: Optional[float] = None) -> Optional[dict[str, Any]]:
        """Transcribe audio via Groq Cloud Whisper API for ultra-fast (sub-2s), zero-RAM processing.

        Falls back to None if no keys configured or if all Groq attempts fail.
        """
        raw_keys = os.getenv("GROQ_API_KEYS", "") or os.getenv("GROQ_API_KEY", "")
        raw_api_keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
        if not raw_api_keys:
            return None

        # Audit fix E: rotate the starting key across calls and skip keys
        # in cooldown (a rate-limited key #1 used to cost a 429 round-trip
        # on every transcription).
        groq_health = _key_rotation.health_for("groq") if _key_rotation is not None else None
        local_key_cursor = 0

        def _next_keys() -> list[str]:
            nonlocal local_key_cursor
            if groq_health is not None:
                return groq_health.order(raw_api_keys)
            n = len(raw_api_keys)
            start = local_key_cursor % n
            local_key_cursor += 1
            return raw_api_keys[start:] + raw_api_keys[:start]

        try:
            import requests
        except ImportError:
            self._log_msg("⚠️ 'requests' module not available for Groq API call")
            return None

        path = Path(media_path)
        upload_path = path

        # Pre-compress to lightweight mono 64k MP3 for lightning-fast network upload if file is >8MB or not mp3
        temp_audio: Optional[Path] = None
        chunk_temp_files: list[Path] = []
        chunk_temp_prefixes: list[tuple[Path, str]] = []
        ff = shutil.which("ffmpeg")
        if ff and (path.suffix.lower() != ".mp3" or path.stat().st_size > 8 * 1024 * 1024):
            try:
                temp_audio = path.parent / f"_groq_fast_{path.stem}_{int(time.time())}.mp3"
                cmd = [
                    ff, "-y", "-hide_banner", "-loglevel", "error",
                    "-protocol_whitelist", "file,pipe",
                    "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "64k",
                    str(temp_audio)
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=GROQ_PRECOMPRESS_TIMEOUT_SECONDS)
                if proc.returncode == 0 and temp_audio.is_file() and temp_audio.stat().st_size > 0:
                    upload_path = temp_audio
            except Exception as comp_err:
                _safe_print(f"⚠️ Audio pre-compression skipped: {comp_err}")

        # Batch BS: resolve through the shared helper — dynamic
        # setting > env > default. This file is also loaded
        # standalone by file path, so the import stays defensive
        # with the historical env-only read as the fallback.
        try:
            from app.config.settings import get_groq_whisper_model

            groq_model = get_groq_whisper_model()
        except Exception:
            groq_model = os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo")

        def _post_file(target_path: Path, candidate_keys: list[str], *, log_header: bool = True) -> tuple[str, Optional[dict[str, Any]], float]:
            """POST one audio file across `candidate_keys`.

            Returns ``(status, raw_json, elapsed)`` where ``status`` is one of:
            - ``"ok"``: HTTP 200 with parsed JSON
            - ``"too_large"``: HTTP 413 (file fact, not key fact; no key cooldown, no key retry)
            - ``"failed"``: all candidate keys failed
            """
            for idx, key in enumerate(candidate_keys, 1):
                # Audit fix G: log only the non-reversible key digest —
                # first-7/last-4 fragments of a real key must never reach logs.
                key_label = f"key #{_key_rotation.key_id(key)}" if _key_rotation is not None else "key"
                try:
                    if log_header:
                        self._log_msg(f"⚡ [1/4] Groq Cloud Whisper Turbo active ({key_label}, model={groq_model})...")
                    t0 = time.time()
                    with open(target_path, "rb") as f:
                        files = {"file": (target_path.name, f, "audio/mpeg" if target_path.suffix == ".mp3" else "audio/wav")}
                        data: dict[str, Any] = {
                            "model": groq_model,
                            "response_format": "verbose_json",
                            "temperature": "0.0",
                            "timestamp_granularities[]": ["word", "segment"],
                        }
                        if self.language:
                            data["language"] = self.language

                        resp = requests.post(
                            "https://api.groq.com/openai/v1/audio/transcriptions",
                            headers={"Authorization": f"Bearer {key}"},
                            files=files,
                            data=data,
                            timeout=90,
                        )

                    elapsed = time.time() - t0
                    if resp.status_code == 200:
                        if groq_health is not None:
                            groq_health.mark_success(key)
                        return "ok", resp.json(), elapsed
                    if resp.status_code == 413:
                        # 413 is a file fact, not a key fact: never cool the key
                        # down and never retry the same oversized payload on other keys.
                        resp_text = (getattr(resp, "text", None) or "")[:200]
                        self._log_msg(f"⚠️ Groq Whisper HTTP 413 (payload too large for {target_path.name}): {resp_text}")
                        return "too_large", None, elapsed
                    # Audit fix G: auth failures (401/403 — revoked or
                    # invalid key) cool the key down too, mirroring the
                    # HF triggers from audit fix E; otherwise a dead key
                    # stays in rotation and burns an attempt on every call.
                    if resp.status_code in (429, 401, 403) and groq_health is not None:
                        groq_health.mark_failure(key)
                    resp_text = (getattr(resp, "text", None) or "")[:200]
                    self._log_msg(f"⚠️ Groq Whisper key {idx} HTTP {resp.status_code}: {resp_text}")
                except Exception as exc:
                    self._log_msg(f"⚠️ Groq Whisper key {idx} failed: {exc}")
            return "failed", None, 0.0

        try:
            try:
                upload_size = upload_path.stat().st_size
            except OSError:
                upload_size = 0

            # Small files (<= 24 MB): single-file path unchanged.
            if upload_size <= GROQ_UPLOAD_LIMIT_BYTES:
                status, raw_json, elapsed = _post_file(upload_path, _next_keys(), log_header=True)
                if status == "ok" and raw_json is not None:
                    segments, words_total, lang, fallback_text_words = self._parse_groq_response(
                        raw_json,
                        time_offset=0.0,
                        fallback_duration=media_duration,
                    )
                    self._log_msg(f"⚡ Groq Cloud Whisper succeeded in {elapsed:.2f}s ({len(segments)} segments, {words_total} words)")
                    return self._build_groq_result(
                        groq_model=groq_model,
                        language=lang,
                        segments=segments,
                        word_count=words_total or fallback_text_words,
                    )
                if status == "too_large":
                    self._log_msg("↩️ Groq Whisper rejected payload with HTTP 413 — falling back to local Neural Whisper...")
                    return None
                self._log_msg("↩️ All Groq keys exhausted or unavailable — falling back to local Neural Whisper...")
                return None

            # Large files (> 24 MB): split compressed audio into <= ~20 MB chunks via stream copy.
            if not ff:
                self._log_msg("⚠️ Groq Whisper payload > 24 MB but ffmpeg is unavailable for chunking — falling back to local Neural Whisper...")
                return None

            total_duration: Optional[float] = (
                float(media_duration)
                if (media_duration is not None and float(media_duration) > 0)
                else None
            )
            if total_duration is None:
                total_duration = self._probe_media_duration(str(upload_path))

            if total_duration is not None and total_duration > 0:
                byte_rate = upload_size / total_duration
                raw_chunk_seconds = (
                    GROQ_CHUNK_TARGET_BYTES / byte_rate
                    if byte_rate > 0
                    else float(GROQ_CHUNK_MAX_SECONDS)
                )
                chunk_seconds = int(
                    max(
                        GROQ_CHUNK_MIN_SECONDS,
                        min(GROQ_CHUNK_MAX_SECONDS, raw_chunk_seconds),
                    )
                )
            else:
                chunk_seconds = GROQ_CHUNK_MIN_SECONDS

            chunk_prefix = f"_groq_chunk_{path.stem}_{int(time.time())}_"
            chunk_temp_prefixes.append((upload_path.parent, chunk_prefix))
            chunk_paths = self._split_audio_chunks(ff, upload_path, chunk_seconds, chunk_prefix)
            chunk_temp_files.extend(chunk_paths)
            if not chunk_paths:
                self._log_msg("⚠️ Groq chunk split produced no chunks — falling back to local Neural Whisper...")
                return None

            self._log_msg(
                f"⚡ [1/4] Groq Cloud Whisper chunked mode: {upload_size / (1024 * 1024):.1f} MB > 24 MB "
                f"→ {len(chunk_paths)} chunks ({chunk_seconds}s target, model={groq_model})..."
            )

            merged_segments: list[dict[str, Any]] = []
            merged_words_total = 0
            merged_fallback_text_words = 0
            merged_language = ""
            chunk_offset = 0.0
            t_all = time.time()

            for chunk_idx, chunk_path in enumerate(chunk_paths, 1):
                est_chunk_dur = float(chunk_seconds)
                if total_duration is not None and total_duration > 0:
                    remaining_dur = total_duration - chunk_offset
                    if remaining_dur > 0:
                        est_chunk_dur = min(float(chunk_seconds), remaining_dur)

                start_offset = chunk_offset
                status, raw_json, elapsed = _post_file(chunk_path, _next_keys(), log_header=False)

                if status == "ok" and raw_json is not None:
                    c_segs, c_words, c_lang, c_fallback_words = self._parse_groq_response(
                        raw_json,
                        time_offset=start_offset,
                        fallback_duration=est_chunk_dur,
                    )
                    merged_segments.extend(c_segs)
                    merged_words_total += c_words
                    merged_fallback_text_words += c_fallback_words
                    if not merged_language and c_lang:
                        merged_language = c_lang
                    raw_dur = raw_json.get("duration")
                    try:
                        actual_dur = float(raw_dur) if raw_dur is not None else 0.0
                    except (TypeError, ValueError):
                        actual_dur = 0.0
                    chunk_offset += actual_dur if actual_dur > 0 else est_chunk_dur
                    self._log_msg(
                        f"⚡ Groq chunk {chunk_idx}/{len(chunk_paths)} done in {elapsed:.2f}s "
                        f"(offset={self._fmt_clock(start_offset)}, +{len(c_segs)} segments)"
                    )
                    continue

                if status == "too_large":
                    # Chunk 413: split this chunk in half ONCE and transcribe the halves.
                    probed_chunk_dur = self._probe_media_duration(str(chunk_path))
                    if probed_chunk_dur is not None and probed_chunk_dur > 0 and probed_chunk_dur <= est_chunk_dur * 1.5:
                        split_source_dur = probed_chunk_dur
                    else:
                        split_source_dur = est_chunk_dur
                    half_seconds = (
                        float(int(split_source_dur // 2) + 1)
                        if split_source_dur > 10.0
                        else max(1.0, round(split_source_dur / 2.0, 2))
                    )
                    half_prefix = f"{chunk_prefix}c{chunk_idx:03d}_half_"
                    chunk_temp_prefixes.append((chunk_path.parent, half_prefix))
                    sub_chunks = self._split_audio_chunks(ff, chunk_path, half_seconds, half_prefix)
                    chunk_temp_files.extend(sub_chunks)
                    if len(sub_chunks) < 2:
                        self._log_msg(
                            f"⚠️ Groq chunk {chunk_idx}/{len(chunk_paths)} half-split failed — "
                            "falling back to local Neural Whisper..."
                        )
                        return None

                    est_sub_dur = split_source_dur / len(sub_chunks)
                    for sub_idx, sub_path in enumerate(sub_chunks, 1):
                        sub_start_offset = chunk_offset
                        sub_status, sub_json, sub_elapsed = _post_file(sub_path, _next_keys(), log_header=False)
                        if sub_status != "ok" or sub_json is None:
                            self._log_msg(
                                f"↩️ Groq chunk {chunk_idx}/{len(chunk_paths)} half {sub_idx}/{len(sub_chunks)} "
                                f"failed ({sub_status}) — falling back to local Neural Whisper..."
                            )
                            return None
                        s_segs, s_words, s_lang, s_fallback_words = self._parse_groq_response(
                            sub_json,
                            time_offset=sub_start_offset,
                            fallback_duration=est_sub_dur,
                        )
                        merged_segments.extend(s_segs)
                        merged_words_total += s_words
                        merged_fallback_text_words += s_fallback_words
                        if not merged_language and s_lang:
                            merged_language = s_lang
                        sub_raw_dur = sub_json.get("duration")
                        try:
                            sub_actual_dur = float(sub_raw_dur) if sub_raw_dur is not None else 0.0
                        except (TypeError, ValueError):
                            sub_actual_dur = 0.0
                        chunk_offset += sub_actual_dur if sub_actual_dur > 0 else est_sub_dur
                        self._log_msg(
                            f"⚡ Groq chunk {chunk_idx}/{len(chunk_paths)} half {sub_idx}/{len(sub_chunks)} "
                            f"done in {sub_elapsed:.2f}s (offset={self._fmt_clock(sub_start_offset)}, +{len(s_segs)} segments)"
                        )
                    continue

                # Any chunk failing on all keys -> never return a partial transcript.
                self._log_msg(
                    f"↩️ Groq chunk {chunk_idx}/{len(chunk_paths)} failed on all keys — "
                    "falling back to local Neural Whisper..."
                )
                return None

            for new_id, seg in enumerate(merged_segments):
                seg["id"] = new_id

            total_elapsed = time.time() - t_all
            self._log_msg(
                f"⚡ Groq Cloud Whisper chunked succeeded in {total_elapsed:.2f}s "
                f"({len(chunk_paths)} chunks, {len(merged_segments)} segments, {merged_words_total} words)"
            )
            return self._build_groq_result(
                groq_model=groq_model,
                language=merged_language,
                segments=merged_segments,
                word_count=merged_words_total or merged_fallback_text_words,
            )
        finally:
            for chunk_file in chunk_temp_files:
                try:
                    if chunk_file.is_file():
                        chunk_file.unlink(missing_ok=True)
                except Exception:
                    pass
            for cleanup_dir, cleanup_prefix in chunk_temp_prefixes:
                try:
                    for leftover in cleanup_dir.glob(f"{cleanup_prefix}*"):
                        if leftover.is_file():
                            leftover.unlink(missing_ok=True)
                except Exception:
                    pass
            if temp_audio and temp_audio.is_file():
                try:
                    temp_audio.unlink(missing_ok=True)
                except Exception:
                    pass

    def transcribe(self, media_path: str, media_duration: Optional[float] = None) -> dict[str, Any]:
        path = Path(media_path).resolve()
        if not path.exists() or not path.is_file():
            raise FileNotFoundError(f"Whisper input မတွေ့ပါ: {path}")

        audio_probe = self._probe_audio_stream(str(path))
        if audio_probe is False:
            raise NoUsableSpeechError("NO_USABLE_SPEECH: ffprobe found no audio stream in source media.")

        # Try Groq Cloud Whisper first if configured
        groq_result = self._transcribe_groq(str(path), media_duration=media_duration)
        if groq_result and groq_result.get("segments"):
            result = groq_result
        else:
            self._ensure_model()
            self._log_msg(f"🎙️ Local Whisper timestamp transcription: {path.name}")

            if self._active_backend == "faster-whisper":
                try:
                    result = self._transcribe_faster(str(path), vad_filter=True, media_duration=media_duration)
                except RuntimeError as exc:
                    # An NVIDIA GPU without the CUDA 12 libraries (cublas64_12.dll / cuDNN) loads the
                    # model but fails on the first audio: finish on the CPU instead of stopping.
                    text = str(exc).lower()
                    if self.device == "cpu" or not any(word in text for word in ("cublas", "cudnn", "cuda", ".dll")):
                        raise
                    _safe_print(f"⚠️ GPU Whisper failed ({exc}); using the CPU instead (slower)")
                    self._model = None
                    self.device, self.compute_type = "cpu", "int8"
                    self._ensure_model()
                    result = self._transcribe_faster(str(path), vad_filter=True, media_duration=media_duration)
                if not result.get("segments"):
                    _safe_print("⚠️ Whisper VAD=ON returned 0 segments — retrying SAME source once with VAD=OFF...")
                    result = self._transcribe_faster(str(path), vad_filter=False, media_duration=media_duration)
                    result["vad_fallback_used"] = True
            elif self._active_backend == "openai-whisper":
                result = self._transcribe_openai(str(path))
            else:
                raise RuntimeError("Whisper backend မရွေးရသေးပါ။")

        if not result.get("segments"):
            raise NoUsableSpeechError(
                "NO_USABLE_SPEECH: Whisper returned 0 usable transcript segments after fallback."
            )

        if media_duration is not None:
            result["media_duration"] = round(float(media_duration), 3)
        else:
            result["media_duration"] = round(float(result["segments"][-1]["end"]), 3)

        result["text"] = " ".join(seg["text"] for seg in result["segments"]).strip()

        if bool(result.get("vad_fallback_used")):
            quality = self._assess_vad_fallback_quality(result)
            result["vad_fallback_quality"] = quality
            if not bool(quality.get("usable")):
                reasons = ", ".join(quality.get("reasons") or ["low_confidence_fallback_transcript"])
                _safe_print(
                    "🎵 VAD-OFF rescue rejected as likely music/noise or too-thin speech → "
                    f"{reasons}"
                )
                raise NoUsableSpeechError(
                    "MUSIC_ONLY_OR_TRANSCRIPT_TOO_THIN: " + reasons
                )
            _safe_print(
                "✅ VAD-OFF rescue passed speech-quality guard → "
                f"words={quality.get('word_count')}, "
                f"speech={quality.get('spoken_seconds')}s, "
                f"unique={quality.get('unique_ratio')}"
            )

        _safe_print(
            f"✅ Whisper done: {len(result['segments'])} segments, "
            f"language={result.get('language') or 'auto'}"
        )
        return result
