"""Persistent warm CPU HTTP sidecar for Nara Mini v1 ONNX synthesis.

Adapted under Apache License 2.0 from YeeNyunn/nara-mini-v1 (`synthesize.py`),
holding pre-loaded ONNX Runtime sessions and running single-pass synthesis
ONLY (no internal 200-char split_speech — caller owns pre-chunking and
crossfade seam assembly). See THIRD_PARTY_NOTICES.md and
licenses/nara-mini-v1/{LICENSE,NOTICE}.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import io
import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
from typing import Optional
import wave

import numpy as np
import onnxruntime as ort
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

_SIDECAR_DIR = Path(__file__).resolve().parent
if str(_SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(_SIDECAR_DIR))

from frontend.english import to_tokens  # noqa: E402
from frontend.my_numbers import verbalize  # noqa: E402
from frontend.nara_frontend import phonemize, prepare_names  # noqa: E402

logger = logging.getLogger("nara_tts_sidecar")

CANONICAL_VOICES = ("shoon", "thazin", "ko-banyar", "htet-myat")
VOICE_ALIASES = {
    "shoon": "shoon",
    "thazin": "thazin",
    "kobanyar": "ko-banyar",
    "ko-banyar": "ko-banyar",
    "ko_banyar": "ko-banyar",
    "htetmyat": "htet-myat",
    "htet-myat": "htet-myat",
    "htet_myat": "htet-myat",
}

MAX_PHONEME_TOKENS = 508
SAMPLE_RATE_HZ = 24000


def _env_int(name: str, default: int, *, low: int, high: int) -> int:
    try:
        val = int(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        val = default
    return max(low, min(high, val))


def _resolve_model_root() -> Path:
    raw = os.getenv("NARA_MODEL_DIR", "/opt/nara-mini-v1").strip() or "/opt/nara-mini-v1"
    return Path(raw)


def _voice_folder_for(model_root: Path, voice_id: str) -> Optional[Path]:
    canon = VOICE_ALIASES.get(str(voice_id or "").strip().lower())
    if not canon:
        return None
    for cand in (model_root / "onnx" / canon, model_root / canon):
        if (cand / "encoder.onnx").is_file() and (cand / "decoder.onnx").is_file() and (cand / "voice.json").is_file():
            return cand
    return None


def _available_voices(model_root: Path) -> list[str]:
    return [v for v in CANONICAL_VOICES if _voice_folder_for(model_root, v) is not None]


def _process_rss_mb() -> Optional[float]:
    try:
        with open("/proc/self/statm", "r", encoding="utf-8") as fh:
            fields = fh.read().split()
        if len(fields) >= 2:
            pages = int(fields[1])
            page_kb = os.sysconf("SC_PAGE_SIZE") / 1024.0
            return round((pages * page_kb) / 1024.0, 1)
    except Exception:
        pass
    try:
        import ctypes
        import ctypes.wintypes as wt

        class _PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wt.DWORD),
                ("PageFaultCount", wt.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        hproc = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(hproc, ctypes.byref(pmc), pmc.cb):
            return round(pmc.WorkingSetSize / (1024.0 * 1024.0), 1)
    except Exception:
        pass
    return None


class PhonemeLimitExceededError(ValueError):
    def __init__(self, tokens: int, limit: int = MAX_PHONEME_TOKENS):
        super().__init__(f"Passage produced {tokens} phonemes (> {limit} limit)")
        self.tokens = tokens
        self.limit = limit


class EmptyPhonemesError(ValueError):
    pass


class InvalidSynthesisError(RuntimeError):
    pass


class _VoiceSessionEntry:
    def __init__(self, voice: str, folder: Path, intra_threads: int, inter_threads: int):
        self.voice = voice
        self.folder = folder
        self.metadata = json.loads((folder / "voice.json").read_text(encoding="utf-8"))
        self.centers = np.asarray(self.metadata["centers"])
        self.styles = self.metadata["styles"]
        self.vocab = self.metadata["vocab"]
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = intra_threads
        opts.inter_op_num_threads = inter_threads
        self.encoder = ort.InferenceSession(
            str(folder / "encoder.onnx"), opts, providers=["CPUExecutionProvider"]
        )
        self.decoder = ort.InferenceSession(
            str(folder / "decoder.onnx"), opts, providers=["CPUExecutionProvider"]
        )
        # ORT sessions run inference concurrently or guarded cleanly; one lock per
        # voice prevents thread oversubscription inside the bounded worker pool.
        self.lock = threading.Lock()


class NaraSidecarRuntime:
    def __init__(
        self,
        *,
        model_root: Optional[Path] = None,
        cache_slots: Optional[int] = None,
        max_workers: Optional[int] = None,
        intra_threads: Optional[int] = None,
        inter_threads: Optional[int] = None,
    ):
        self.model_root = model_root or _resolve_model_root()
        self.cache_slots = cache_slots if cache_slots is not None else _env_int("NARA_SESSION_CACHE_SLOTS", 4, low=1, high=4)
        self.max_workers = max_workers if max_workers is not None else _env_int("NARA_MAX_WORKERS", 1, low=1, high=2)
        self.intra_threads = intra_threads if intra_threads is not None else _env_int("NARA_INTRA_OP_THREADS", 2, low=1, high=4)
        self.inter_threads = inter_threads if inter_threads is not None else _env_int("NARA_INTER_OP_THREADS", 1, low=1, high=2)
        self._sessions: OrderedDict[str, _VoiceSessionEntry] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="nara-ort")
        self._worker_sem = asyncio.Semaphore(self.max_workers)
        self.boot_ready = False

    def available_voices(self) -> list[str]:
        return _available_voices(self.model_root)

    def loaded_voices(self) -> list[str]:
        with self._cache_lock:
            return list(self._sessions.keys())

    def _get_or_load_session(self, canonical_voice: str) -> _VoiceSessionEntry:
        with self._cache_lock:
            hit = self._sessions.get(canonical_voice)
            if hit is not None:
                self._sessions.move_to_end(canonical_voice)
                return hit

        folder = _voice_folder_for(self.model_root, canonical_voice)
        if folder is None:
            raise FileNotFoundError(f"Voice weights missing for {canonical_voice} under {self.model_root}")

        entry = _VoiceSessionEntry(canonical_voice, folder, self.intra_threads, self.inter_threads)
        with self._cache_lock:
            existing = self._sessions.get(canonical_voice)
            if existing is not None:
                self._sessions.move_to_end(canonical_voice)
                return existing
            self._sessions[canonical_voice] = entry
            while len(self._sessions) > self.cache_slots:
                self._sessions.popitem(last=False)
            return entry

    def warmup(self, *, run_probe: bool = True) -> None:
        avail = self.available_voices()
        for v in avail[: self.cache_slots]:
            sess = self._get_or_load_session(v)
            if run_probe:
                try:
                    self.synthesize_single_pass_pcm16(v, "မင်္ဂလာပါ။", normalize_numbers=True, _session=sess)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Nara warmup probe skipped for %s: %s", v, exc)
        try:
            from frontend.english import _en_g2p  # type: ignore

            _en_g2p()
        except Exception as en_exc:  # noqa: BLE001
            logger.debug("English G2P warmup skipped: %s", en_exc)
        self.boot_ready = True

    def close(self) -> None:
        self._executor.shutdown(wait=False)
        with self._cache_lock:
            self._sessions.clear()

    def synthesize_single_pass_pcm16(
        self,
        voice: str,
        text: str,
        *,
        normalize_numbers: bool = True,
        _session: Optional[_VoiceSessionEntry] = None,
    ) -> tuple[bytes, int, int, float, float]:
        """Single-pass inference ONLY (no internal 200-char splitting).

        Returns (wav_bytes, token_count, num_samples, duration_s, synth_ms).
        """
        canon = VOICE_ALIASES.get(str(voice or "").strip().lower())
        if not canon:
            raise KeyError(f"Unknown voice: {voice}")
        clean_text = str(text or "").strip()
        if not clean_text:
            raise EmptyPhonemesError("Text must contain speech")

        entry = _session or self._get_or_load_session(canon)
        t0 = time.perf_counter()

        spoken = verbalize(clean_text) if normalize_numbers else clean_text
        prepared = prepare_names(spoken)
        tokens_text = to_tokens(prepared)
        chars = phonemize(tokens_text)
        tokens = [entry.vocab[ch] for ch in chars if ch in entry.vocab]

        if not tokens:
            raise EmptyPhonemesError("Passage produced no phonemes")
        if len(tokens) > MAX_PHONEME_TOKENS:
            raise PhonemeLimitExceededError(len(tokens), MAX_PHONEME_TOKENS)

        index = int(np.argmin(np.abs(entry.centers - len(tokens))))
        style = np.asarray([entry.styles[index]], dtype=np.float32)

        with entry.lock:
            durations, prosody, encoded_text = entry.encoder.run(
                ["durations", "prosody", "text"],
                {"tokens": np.asarray([[0, *tokens, 0]], dtype=np.int64), "style": style},
            )
            if durations.min() < 1 or not (1 <= int(durations.sum()) <= 20000):
                raise InvalidSynthesisError("Invalid predicted duration")
            samples = entry.decoder.run(
                None,
                {
                    "prosody": np.repeat(prosody, durations[0], axis=2),
                    "text": np.repeat(encoded_text, durations[0], axis=2),
                    "style": style,
                },
            )[0].reshape(-1)

        if samples.size < 2400 or not np.isfinite(samples).all():
            raise InvalidSynthesisError("Model produced invalid audio")

        clipped = np.clip(samples, -1.0, 1.0)
        pcm16 = (clipped * 32767.0).astype("<i2")
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE_HZ)
            wf.writeframes(pcm16.tobytes())

        synth_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        duration_s = round(pcm16.size / float(SAMPLE_RATE_HZ), 3)
        return buf.getvalue(), len(tokens), int(pcm16.size), duration_s, synth_ms


class SynthesizeRequest(BaseModel):
    voice: str = Field(..., min_length=1, max_length=64)
    text: str = Field(..., min_length=1, max_length=2000)
    normalize_numbers: bool = True


_runtime: Optional[NaraSidecarRuntime] = None


def get_runtime() -> NaraSidecarRuntime:
    global _runtime
    if _runtime is None:
        _runtime = NaraSidecarRuntime()
    return _runtime


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    rt = get_runtime()
    warm = (os.getenv("NARA_WARMUP_ON_BOOT", "1") or "1").strip().lower() not in ("0", "false", "no")
    if rt.available_voices() and warm:
        await asyncio.get_running_loop().run_in_executor(rt._executor, rt.warmup)
    else:
        rt.boot_ready = True
    try:
        yield
    finally:
        rt.close()


app = FastAPI(title="VCP Local CPU Voice Sidecar", version="1.0.0", lifespan=_lifespan)


@app.get("/health")
async def health():
    rt = get_runtime()
    avail = rt.available_voices()
    loaded = rt.loaded_voices()
    ok = bool(avail)
    payload = {
        "ok": ok,
        "status": "warm" if (ok and loaded) else ("ready" if ok else "unconfigured"),
        "voices_loaded": loaded,
        "available_voices": avail,
        "rss_mb": _process_rss_mb(),
        "max_workers": rt.max_workers,
        "intra_op_threads": rt.intra_threads,
        "cache_slots": rt.cache_slots,
        "model_dir": str(rt.model_root),
    }
    return JSONResponse(payload, status_code=200 if ok else 503)


@app.post("/synthesize")
async def synthesize(req: SynthesizeRequest):
    canon = VOICE_ALIASES.get(str(req.voice or "").strip().lower())
    if not canon:
        return JSONResponse(
            {"code": "UNKNOWN_VOICE", "detail": f"Unsupported voice '{req.voice}'"},
            status_code=400,
        )
    if not str(req.text or "").strip():
        return JSONResponse(
            {"code": "EMPTY_TEXT", "detail": "Text must not be empty"},
            status_code=400,
        )

    rt = get_runtime()
    loop = asyncio.get_running_loop()
    async with rt._worker_sem:
        try:
            wav_bytes, token_count, _samples, duration_s, synth_ms = await loop.run_in_executor(
                rt._executor,
                lambda: rt.synthesize_single_pass_pcm16(
                    canon, req.text, normalize_numbers=bool(req.normalize_numbers)
                ),
            )
        except PhonemeLimitExceededError as exc:
            return JSONResponse(
                {
                    "code": "PHONEME_LIMIT_EXCEEDED",
                    "detail": str(exc),
                    "tokens": exc.tokens,
                    "max_tokens": exc.limit,
                },
                status_code=422,
            )
        except EmptyPhonemesError as exc:
            return JSONResponse(
                {"code": "EMPTY_PHONEMES", "detail": str(exc)},
                status_code=400,
            )
        except FileNotFoundError as exc:
            return JSONResponse(
                {"code": "MODEL_MISSING", "detail": str(exc)},
                status_code=503,
            )
        except InvalidSynthesisError as exc:
            return JSONResponse(
                {"code": "SYNTHESIS_INVALID", "detail": str(exc)},
                status_code=422,
            )
        except ImportError as exc:
            return JSONResponse(
                {"code": "DEPENDENCY_MISSING", "detail": str(exc)},
                status_code=503,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Sidecar synthesis failure for voice=%s", canon)
            return JSONResponse(
                {"code": "INTERNAL_ERROR", "detail": str(exc)},
                status_code=500,
            )

    return Response(
        content=wav_bytes,
        media_type="audio/wav",
        headers={
            "X-Nara-Voice": canon,
            "X-Nara-Synth-Ms": str(synth_ms),
            "X-Nara-Duration-S": str(duration_s),
            "X-Nara-Phoneme-Tokens": str(token_count),
        },
    )
