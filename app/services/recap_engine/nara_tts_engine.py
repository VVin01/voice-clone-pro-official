"""Local CPU Burmese Neural TTS engine adapter (Nara HTTP sidecar).

Internal implementation wraps an isolated warm HTTP daemon running
``YeeNyunn/nara-mini-v1`` (Kokoro 82M ONNX checkpoints, Apache-2.0 — see
``THIRD_PARTY_NOTICES.md`` and ``licenses/nara-mini-v1/``).

Product boundary rules:
- All 4 synthetic preset voices (``shoon``, ``thazin``, ``ko-banyar``,
  ``htet-myat``) are generic Persona slots — never human donor clones and
  never branded "Nara" or "Kokoro" to end users.
- The sidecar runs single-pass inference ONLY (internal ``split_speech`` is
  disabled); this module owns all chunk planning, 422 recursive syllable
  halving, comfort-noise seam stitching (``concat_wav_files``), and single-pass
  ``loudnorm=I=-15:TP=-1.0:LRA=7`` mastering at 44,100 Hz mono pcm_s16le.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import wave
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import numpy as np

from app.config import settings
from app.services.audio import concat_wav_files
from app.services.key_rotation import (
    botsetting_sync_mutate,
    botsetting_sync_read,
    botsetting_sync_write,
)
from app.services.speed import DEFAULT_SPEED, resolve_speed, resolve_speed_rate, resolve_speed_tempo
from app.services.tts_service import _is_tts_combining_mark
from app.services.voice_chunking import BURMESE_SYLLABLE_BREAK

logger = logging.getLogger(__name__)

# ── Canonical catalog & acoustic constants ──────────────────────────────────

NARA_CANONICAL_VOICES: tuple[str, ...] = (
    "shoon",
    "thazin",
    "ko-banyar",
    "htet-myat",
)

NARA_SLUG_TO_CANONICAL: dict[str, str] = {
    "shoon": "shoon",
    "thazin": "thazin",
    "kobanyar": "ko-banyar",
    "ko-banyar": "ko-banyar",
    "htetmyat": "htet-myat",
    "htet-myat": "htet-myat",
}

NARA_CANONICAL_TO_SLUG: dict[str, str] = {
    "shoon": "shoon",
    "thazin": "thazin",
    "ko-banyar": "kobanyar",
    "htet-myat": "htetmyat",
}

NARA_DEFAULT_VOICE: str = "kobanyar"

# Live benchmark measurement across all 4 ONNX checkpoints at 1.0x speed
# (~104 MY chars -> 6.45s - 7.47s, mean ~14.7 chars/s at 1.00x).
NARA_CHARS_PER_SECOND: float = 14.7

# Relative input-level alignment measured across the 4 checkpoints in Task 753:
#   shoon=-19.7 LUFS, thazin=-20.0, ko-banyar=-20.5, htet-myat=-20.7 LUFS.
NARA_VOICE_RELATIVE_TRIM_DB: dict[str, float] = {
    "shoon": 0.0,
    "thazin": 0.3,
    "ko-banyar": 0.8,
    "htet-myat": 1.0,
}

# Pre-mastering fixed gain (when Recap skips per-segment loudnorm) bringing every
# voice directly near -15 LUFS prior to the single final concat master pass.
NARA_VOICE_MASTER_PREGAIN_DB: dict[str, float] = {
    "shoon": 4.7,
    "thazin": 5.0,
    "ko-banyar": 5.5,
    "htet-myat": 5.7,
}

NARA_RAW_SAMPLE_RATE: int = 24000
NARA_OUTPUT_SAMPLE_RATE: int = 44100

# Caller pre-chunker limits (well below Kokoro's 508 phoneme cap).
NARA_MAX_PURE_MY_CHARS: int = 165
NARA_MAX_MIXED_CHARS: int = 125
NARA_MIN_LATIN_DIGIT_RATIO: float = 0.25

# Grammar pauses bridged over -58 dBFS speech-shaped comfort noise.
NARA_PAUSE_MICRO_SEC: float = 0.06
NARA_PAUSE_CLAUSE_SEC: float = 0.15
NARA_PAUSE_SENTENCE_SEC: float = 0.30
NARA_PAUSE_PARAGRAPH_SEC: float = 0.45

# Circuit breaker, health cache, and state key.
NARA_STATE_STORE_KEY: str = "aj_nara:state"
BREAKER_FAILURE_THRESHOLD: int = 3
BREAKER_COOLDOWN_S: float = 45.0
HALF_OPEN_PROBE_TTL_S: float = 60.0
HEALTH_CACHE_TTL_S: float = 5.0
REQUEST_RETRY_BACKOFF_S: float = 1.5
NARA_RECAP_WORKERS: int = 2  # matches bounded sidecar 1-2 worker capacity

LogFn = Callable[[str], None]


def _noop(_msg: str) -> None:
    pass


class NaraTTSUnavailableError(RuntimeError):
    """Raised when the local CPU sidecar is down, circuit-open, or unconfigured.

    Callers MUST map this to gender-matched Edge TTS fallback with 0 voice-minute
    deduction and NEVER park the job in WAITING_CHOICE.
    """


class _NaraPhonemeLimitError(RuntimeError):
    """Internal signal for HTTP 422 PHONEME_LIMIT_EXCEEDED -> recursive halving."""

    def __init__(self, msg: str, tokens: int = 0) -> None:
        super().__init__(msg)
        self.tokens = tokens


class _NaraBadInputError(RuntimeError):
    """Deterministic client/input error (must NOT trip the circuit breaker)."""


# ── Dynamic gating & state store (`aj_nara:state`) ──────────────────────────

_STATE_LOCK = threading.RLock()
_MEM_STATE: dict[str, Any] = {}
_MEM_CLIENT: Optional[httpx.Client] = None
_MEM_CLIENT_BASE_URL: str = ""
_MEM_CLIENT_TIMEOUT_S: float = 0.0
_MEDIA_WHITELIST = "file,pipe,crypto,data"


def _yangon_day_str(ts: float | None = None) -> str:
    tz = timezone(timedelta(hours=6, minutes=30))
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=tz)
    return dt.strftime("%Y-%m-%d")


def _empty_by_voice_map() -> dict[str, dict[str, int]]:
    return {v: {"requests": 0, "failures": 0} for v in NARA_CANONICAL_VOICES}


def _normalize_by_voice_map(raw: Any) -> dict[str, dict[str, int]]:
    out = _empty_by_voice_map()
    if isinstance(raw, dict):
        for k, val in raw.items():
            canon = NARA_SLUG_TO_CANONICAL.get(str(k or "").strip().lower())
            if canon and isinstance(val, dict):
                out[canon] = {
                    "requests": int(val.get("requests") or 0),
                    "failures": int(val.get("failures") or 0),
                }
    return out


def _default_state(day: str | None = None) -> dict[str, Any]:
    return {
        "day": day or _yangon_day_str(),
        "consecutive_failures": 0,
        "breaker_open_until": 0.0,
        "half_open_probe_in_flight": False,
        "half_open_probe_started_at": 0.0,
        "last_error": "",
        "health": {
            "reachable": False,
            "status": "unknown",
            "voices_loaded": [],
            "rss_mb": None,
            "checked_at": 0.0,
        },
        "requests_today": 0,
        "jobs_standalone_today": 0,
        "jobs_recap_today": 0,
        "audio_seconds_today": 0.0,
        "latencies_ms": [],
        "queue_waits_ms": [],
        "rtf_sum": 0.0,
        "rtf_count": 0,
        "failures_today": 0,
        "edge_fallbacks_today": 0,
        "phoneme_splits_today": 0,
        "by_voice_today": _empty_by_voice_map(),
    }


def _clear_stale_half_open_probe_in_place(st: dict[str, Any], now: float | None = None) -> bool:
    if not st.get("half_open_probe_in_flight"):
        return False
    cur_t = now if now is not None else time.time()
    started_at = float(st.get("half_open_probe_started_at") or 0.0)
    if started_at <= 0.0 or (cur_t - started_at) > HALF_OPEN_PROBE_TTL_S:
        st["half_open_probe_in_flight"] = False
        st["half_open_probe_started_at"] = 0.0
        return True
    return False


def _roll_day_if_needed(st: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    today = _yangon_day_str(now)
    if st.get("day") != today:
        st["day"] = today
        st["requests_today"] = 0
        st["jobs_standalone_today"] = 0
        st["jobs_recap_today"] = 0
        st["audio_seconds_today"] = 0.0
        st["latencies_ms"] = []
        st["queue_waits_ms"] = []
        st["rtf_sum"] = 0.0
        st["rtf_count"] = 0
        st["failures_today"] = 0
        st["edge_fallbacks_today"] = 0
        st["phoneme_splits_today"] = 0
        st["by_voice_today"] = _empty_by_voice_map()
    else:
        st["by_voice_today"] = _normalize_by_voice_map(st.get("by_voice_today"))
        if not isinstance(st.get("queue_waits_ms"), list):
            st["queue_waits_ms"] = []
        st["phoneme_splits_today"] = int(st.get("phoneme_splits_today") or 0)
    return st


def _hydrate_state_dict(raw: str | None, fallback_mem: dict[str, Any] | None = None) -> dict[str, Any]:
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                base = _default_state(parsed.get("day"))
                base.update(parsed)
                base["by_voice_today"] = _normalize_by_voice_map(base.get("by_voice_today"))
                return base
        except Exception:
            pass
    if fallback_mem:
        cp = json.loads(json.dumps(fallback_mem))
        cp["by_voice_today"] = _normalize_by_voice_map(cp.get("by_voice_today"))
        return cp
    return _default_state()


def load_nara_state(*, force: bool = False, now: float | None = None) -> dict[str, Any]:
    stale_cleared = False
    payload_to_persist: str | None = None
    with _STATE_LOCK:
        if force or not _MEM_STATE:
            try:
                raw = botsetting_sync_read(NARA_STATE_STORE_KEY)
            except Exception:
                raw = None
            if raw:
                hydrated = _hydrate_state_dict(raw, None)
                _MEM_STATE.clear()
                _MEM_STATE.update(hydrated)
            elif not _MEM_STATE:
                _MEM_STATE.update(_default_state())
        _roll_day_if_needed(_MEM_STATE, now=now)
        if _clear_stale_half_open_probe_in_place(_MEM_STATE, now=now):
            stale_cleared = True
            payload_to_persist = json.dumps(_MEM_STATE, separators=(",", ":"), ensure_ascii=False)
        snap = json.loads(json.dumps(_MEM_STATE))
    if stale_cleared and payload_to_persist is not None:
        try:
            botsetting_sync_write(NARA_STATE_STORE_KEY, payload_to_persist)
        except Exception:
            logger.debug("Nara stale probe persist skipped", exc_info=True)
    return snap


def save_nara_state(st: dict[str, Any]) -> None:
    with _STATE_LOCK:
        _roll_day_if_needed(st)
        if st.get("half_open_probe_in_flight") and not st.get("half_open_probe_started_at"):
            st["half_open_probe_started_at"] = time.time()
        elif not st.get("half_open_probe_in_flight"):
            st["half_open_probe_started_at"] = 0.0
        _MEM_STATE.clear()
        _MEM_STATE.update(st)
        payload = json.dumps(st, separators=(",", ":"), ensure_ascii=False)
    try:
        botsetting_sync_write(NARA_STATE_STORE_KEY, payload)
    except Exception:
        logger.debug("Nara state DB persist skipped (in-memory mirror updated)", exc_info=True)


def _mutate_nara_state(
    mutator_fn: Callable[[dict[str, Any]], None],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Atomically read-modify-write `aj_nara:state` across threads and OS processes (E5-1)."""
    result_holder: dict[str, Any] = {}

    def _apply(cur_raw: str | None) -> str:
        st = _hydrate_state_dict(cur_raw, _MEM_STATE if _MEM_STATE else None)
        _roll_day_if_needed(st, now=now)
        _clear_stale_half_open_probe_in_place(st, now=now)
        mutator_fn(st)
        if st.get("half_open_probe_in_flight") and not st.get("half_open_probe_started_at"):
            st["half_open_probe_started_at"] = now if now is not None else time.time()
        elif not st.get("half_open_probe_in_flight"):
            st["half_open_probe_started_at"] = 0.0
        _MEM_STATE.clear()
        _MEM_STATE.update(st)
        result_holder["state"] = json.loads(json.dumps(st))
        return json.dumps(st, separators=(",", ":"), ensure_ascii=False)

    with _STATE_LOCK:
        try:
            botsetting_sync_mutate(
                NARA_STATE_STORE_KEY,
                _apply,
                read_fn=botsetting_sync_read,
                write_fn=botsetting_sync_write,
            )
        except Exception:
            logger.debug("Nara state atomic mutate fallback to in-memory mirror", exc_info=True)
            if "state" not in result_holder:
                _apply(None)
    return result_holder.get("state") or load_nara_state(now=now)


def reset_nara_state_for_tests() -> None:
    global _MEM_CLIENT, _MEM_CLIENT_BASE_URL, _MEM_CLIENT_TIMEOUT_S
    with _STATE_LOCK:
        _MEM_STATE.clear()
        _MEM_STATE.update(_default_state())
        if _MEM_CLIENT is not None:
            try:
                _MEM_CLIENT.close()
            except Exception:
                pass
            _MEM_CLIENT = None
            _MEM_CLIENT_BASE_URL = ""
            _MEM_CLIENT_TIMEOUT_S = 0.0


def get_nara_base_url() -> str:
    return str(getattr(settings, "nara_tts_url", "") or os.environ.get("NARA_TTS_URL") or "").strip().rstrip("/")


def get_nara_timeout_s() -> float:
    try:
        val = int(getattr(settings, "nara_request_timeout_s", 20) or 20)
        return float(max(1, min(180, val)))
    except (TypeError, ValueError):
        return 20.0


def canonicalize_nara_voice(voice_id: Optional[str]) -> Optional[str]:
    if not voice_id:
        return None
    low = str(voice_id).strip().lower()
    if low.startswith("voxcpm_"):
        low = low[len("voxcpm_"):]
    return NARA_SLUG_TO_CANONICAL.get(low)


def slugify_nara_voice(voice_id: Optional[str]) -> Optional[str]:
    canon = canonicalize_nara_voice(voice_id)
    if not canon:
        return None
    return NARA_CANONICAL_TO_SLUG.get(canon)


def parse_enabled_nara_voices() -> list[str]:
    raw = str(getattr(settings, "nara_enabled_voices", "shoon,thazin,kobanyar,htetmyat") or "")
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\s,;|]+", raw.strip()):
        slug = slugify_nara_voice(part)
        if slug and slug not in seen:
            seen.add(slug)
            out.append(slug)
    return out


def is_nara_voice_enabled(voice_id: Optional[str]) -> bool:
    slug = slugify_nara_voice(voice_id)
    if not slug:
        return False
    return slug in parse_enabled_nara_voices()


def nara_tts_mode() -> str:
    raw = str(getattr(settings, "nara_tts_mode", "off") or "off").strip().lower()
    return raw if raw in ("off", "admin", "canary", "free", "all") else "off"


def _parse_canary_user_ids() -> set[int]:
    raw = str(getattr(settings, "nara_canary_user_ids", "") or "")
    ids: set[int] = set()
    for tok in re.split(r"[\s,;|]+", raw.strip()):
        if tok.isdigit():
            ids.add(int(tok))
    return ids


def is_nara_enabled_for_user(user_id: int | None, *, is_vip: bool = False, is_admin: bool | None = None) -> bool:
    """Return True when the caller is eligible to see/use enabled Nara voices."""
    mode = nara_tts_mode()
    if mode == "off":
        return False
    adm = bool(settings.is_admin(user_id)) if (is_admin is None and user_id is not None) else bool(is_admin)
    if mode == "all":
        return True
    if adm:
        return True
    if user_id is not None and int(user_id) in _parse_canary_user_ids():
        return True
    if mode == "free":
        return not bool(is_vip)
    return False


def nara_tier_restructure_active() -> bool:
    return bool(getattr(settings, "nara_tier_restructure_enabled", False))


def set_nara_tier_cutover_ts(ts: float | None = None) -> float:
    val = float(ts if ts is not None else time.time())
    with _STATE_LOCK:
        st = load_nara_state()
        st["tier_cutover_ts"] = val
        save_nara_state(st)
    return val


def is_pre_cutover_job(created_at: Any) -> bool:
    """True if job was submitted before `nara_tier_restructure_enabled` flipped ON."""
    if not nara_tier_restructure_active():
        return True
    st = load_nara_state()
    cutover_ts = float(st.get("tier_cutover_ts") or 0.0)
    if cutover_ts <= 0.0 or created_at is None:
        return False
    if isinstance(created_at, (int, float)):
        return float(created_at) < cutover_ts
    try:
        dt = created_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() < cutover_ts
    except Exception:
        return False


def is_nara_curated_voice(voice_id: Optional[str]) -> bool:
    return canonicalize_nara_voice(voice_id) is not None


def is_nara_breaker_open(*, now: float | None = None) -> bool:
    cur_t = now if now is not None else time.time()
    st = load_nara_state(force=True, now=cur_t)
    return float(st.get("breaker_open_until") or 0.0) > cur_t


def _record_breaker_probe_reachable(*, now: float | None = None) -> None:
    """Record that a half-open probe proved the sidecar is reachable (e.g. HTTP 422)."""
    cur_t = now if now is not None else time.time()

    def _mut(st: dict[str, Any]) -> None:
        st["consecutive_failures"] = 0
        st["breaker_open_until"] = 0.0
        st["half_open_probe_in_flight"] = False
        st["half_open_probe_started_at"] = 0.0
        h = dict(st.get("health") or {})
        h["reachable"] = True
        h["status"] = "warm"
        h["checked_at"] = cur_t
        st["health"] = h

    _mutate_nara_state(_mut, now=cur_t)


def _record_phoneme_split() -> None:
    def _mut(st: dict[str, Any]) -> None:
        st["phoneme_splits_today"] = int(st.get("phoneme_splits_today") or 0) + 1

    _mutate_nara_state(_mut)


def _record_breaker_success(
    *,
    latency_ms: float,
    audio_duration_s: float,
    voice: str | None = None,
    synth_ms: float | None = None,
) -> None:
    now = time.time()
    canon = NARA_SLUG_TO_CANONICAL.get(str(voice or "").strip().lower())

    def _mut(st: dict[str, Any]) -> None:
        st["consecutive_failures"] = 0
        st["breaker_open_until"] = 0.0
        st["half_open_probe_in_flight"] = False
        st["half_open_probe_started_at"] = 0.0
        st["requests_today"] = int(st.get("requests_today") or 0) + 1
        st["audio_seconds_today"] = round(float(st.get("audio_seconds_today") or 0.0) + max(0.0, audio_duration_s), 3)
        if canon:
            by_v = _normalize_by_voice_map(st.get("by_voice_today"))
            by_v[canon]["requests"] = int(by_v[canon].get("requests") or 0) + 1
            st["by_voice_today"] = by_v
        lats = list(st.get("latencies_ms") or [])
        lats.append(round(float(latency_ms), 1))
        if len(lats) > 200:
            lats = lats[-200:]
        st["latencies_ms"] = lats
        if synth_ms is not None and synth_ms >= 0.0:
            q_wait = round(max(0.0, float(latency_ms) - float(synth_ms)), 1)
            q_waits = list(st.get("queue_waits_ms") or [])
            q_waits.append(q_wait)
            if len(q_waits) > 200:
                q_waits = q_waits[-200:]
            st["queue_waits_ms"] = q_waits
        if audio_duration_s > 0.01:
            rtf = (latency_ms / 1000.0) / audio_duration_s
            st["rtf_sum"] = round(float(st.get("rtf_sum") or 0.0) + rtf, 4)
            st["rtf_count"] = int(st.get("rtf_count") or 0) + 1
        h = dict(st.get("health") or {})
        h["reachable"] = True
        h["status"] = "warm"
        h["checked_at"] = now
        st["health"] = h

    _mutate_nara_state(_mut, now=now)


def _record_breaker_failure(reason: str, *, voice: str | None = None) -> bool:
    """Increment consecutive transport/5xx failure streak; returns True if breaker opened."""
    now = time.time()
    canon = NARA_SLUG_TO_CANONICAL.get(str(voice or "").strip().lower())
    opened_holder = [False]

    def _mut(st: dict[str, Any]) -> None:
        streak = int(st.get("consecutive_failures") or 0) + 1
        st["consecutive_failures"] = streak
        st["failures_today"] = int(st.get("failures_today") or 0) + 1
        if canon:
            by_v = _normalize_by_voice_map(st.get("by_voice_today"))
            by_v[canon]["failures"] = int(by_v[canon].get("failures") or 0) + 1
            st["by_voice_today"] = by_v
        st["last_error"] = str(reason or "")[:240]
        st["half_open_probe_in_flight"] = False
        st["half_open_probe_started_at"] = 0.0
        if streak >= BREAKER_FAILURE_THRESHOLD:
            st["breaker_open_until"] = now + BREAKER_COOLDOWN_S
            opened_holder[0] = True
        h = dict(st.get("health") or {})
        h["reachable"] = False
        h["status"] = "down"
        h["checked_at"] = now
        st["health"] = h

    _mutate_nara_state(_mut, now=now)
    return opened_holder[0]


def record_nara_job_outcome(*, kind: str, fell_back: bool = False) -> None:
    def _mut(st: dict[str, Any]) -> None:
        if kind == "recap":
            st["jobs_recap_today"] = int(st.get("jobs_recap_today") or 0) + 1
        else:
            st["jobs_standalone_today"] = int(st.get("jobs_standalone_today") or 0) + 1
        if fell_back:
            st["edge_fallbacks_today"] = int(st.get("edge_fallbacks_today") or 0) + 1

    _mutate_nara_state(_mut)


def record_nara_edge_fallback() -> None:
    def _mut(st: dict[str, Any]) -> None:
        st["edge_fallbacks_today"] = int(st.get("edge_fallbacks_today") or 0) + 1

    _mutate_nara_state(_mut)


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 1)
    k = (len(sorted_vals) - 1) * pct
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(sorted_vals[int(k)], 1)
    return round(sorted_vals[f] + (k - f) * (sorted_vals[c] - sorted_vals[f]), 1)


def get_nara_telemetry_snapshot(*, now: float | None = None) -> dict[str, Any]:
    cur_t = now if now is not None else time.time()
    st = load_nara_state(force=True, now=cur_t)
    base_url = get_nara_base_url()
    health = dict(st.get("health") or {})
    lats = sorted(float(x) for x in (st.get("latencies_ms") or []) if isinstance(x, (int, float)))
    q_waits = sorted(float(x) for x in (st.get("queue_waits_ms") or []) if isinstance(x, (int, float)))
    by_voice = _normalize_by_voice_map(st.get("by_voice_today"))
    rtf_cnt = int(st.get("rtf_count") or 0)
    avg_rtf = round(float(st.get("rtf_sum") or 0.0) / rtf_cnt, 3) if rtf_cnt > 0 else None
    breaker_until = float(st.get("breaker_open_until") or 0.0)
    return {
        "configured": bool(base_url),
        "mode": nara_tts_mode(),
        "canary_user_ids": str(getattr(settings, "nara_canary_user_ids", "") or ""),
        "enabled_voices": parse_enabled_nara_voices(),
        "tier_restructure_enabled": nara_tier_restructure_active(),
        "request_timeout_s": int(get_nara_timeout_s()),
        "health": {
            "reachable": bool(health.get("reachable")) and bool(base_url),
            "status": str(health.get("status") or ("unconfigured" if not base_url else "unknown")),
            "voices_loaded": list(health.get("voices_loaded") or []),
            "rss_mb": health.get("rss_mb"),
            "checked_at": float(health.get("checked_at") or 0.0),
        },
        "breaker": {
            "is_open": breaker_until > cur_t,
            "open_until": breaker_until,
            "consecutive_failures": int(st.get("consecutive_failures") or 0),
            "last_error": str(st.get("last_error") or ""),
        },
        "today": {
            "day": str(st.get("day") or _yangon_day_str(cur_t)),
            "requests": int(st.get("requests_today") or 0),
            "jobs_standalone": int(st.get("jobs_standalone_today") or 0),
            "jobs_recap": int(st.get("jobs_recap_today") or 0),
            "jobs_total": int(st.get("jobs_standalone_today") or 0) + int(st.get("jobs_recap_today") or 0),
            "audio_seconds": round(float(st.get("audio_seconds_today") or 0.0), 1),
            "warm_latency_p50_ms": _percentile(lats, 0.50),
            "warm_latency_p95_ms": _percentile(lats, 0.95),
            "queue_wait_ms_p95": _percentile(q_waits, 0.95),
            "avg_rtf": avg_rtf,
            "failures": int(st.get("failures_today") or 0),
            "edge_fallbacks": int(st.get("edge_fallbacks_today") or 0),
            "phoneme_splits_today": int(st.get("phoneme_splits_today") or 0),
            "by_voice": by_voice,
        },
    }


def probe_nara_health_sync(*, ttl: float = HEALTH_CACHE_TTL_S, base_url: str | None = None) -> dict[str, Any]:
    url = (base_url if base_url is not None else get_nara_base_url()).strip().rstrip("/")
    now = time.time()
    st = load_nara_state()
    health = dict(st.get("health") or {})
    if not url:
        health = {"reachable": False, "status": "unconfigured", "voices_loaded": [], "rss_mb": None, "checked_at": now}
        st["health"] = health
        save_nara_state(st)
        return health
    if ttl > 0 and (now - float(health.get("checked_at") or 0.0)) < ttl and health.get("status") != "unknown":
        return health
    try:
        with httpx.Client(timeout=min(5.0, get_nara_timeout_s())) as client:
            resp = client.get(f"{url}/health")
        data = resp.json() if resp.content else {}
        ok = resp.status_code == 200 and bool(data.get("ok"))
        health = {
            "reachable": ok,
            "status": str(data.get("status") or ("warm" if ok else f"http_{resp.status_code}")),
            "voices_loaded": list(data.get("voices_loaded") or []),
            "rss_mb": data.get("rss_mb"),
            "checked_at": now,
        }
        st["health"] = health
        if ok:
            st["consecutive_failures"] = 0
        else:
            st["last_error"] = f"/health returned {resp.status_code}"
    except Exception as exc:
        health = {"reachable": False, "status": "unreachable", "voices_loaded": [], "rss_mb": None, "checked_at": now}
        st["health"] = health
        st["last_error"] = f"{type(exc).__name__}: {exc}"[:240]
    save_nara_state(st)
    return health


async def probe_nara_health_async(*, ttl: float = 0.0, base_url: str | None = None) -> dict[str, Any]:
    url = (base_url if base_url is not None else get_nara_base_url()).strip().rstrip("/")
    now = time.time()
    st = load_nara_state()
    health = dict(st.get("health") or {})
    if not url:
        health = {"reachable": False, "status": "unconfigured", "voices_loaded": [], "rss_mb": None, "checked_at": now}
        st["health"] = health
        save_nara_state(st)
        return health
    if ttl > 0 and (now - float(health.get("checked_at") or 0.0)) < ttl and health.get("status") != "unknown":
        return health
    try:
        async with httpx.AsyncClient(timeout=min(5.0, get_nara_timeout_s())) as client:
            resp = await client.get(f"{url}/health")
        data = resp.json() if resp.content else {}
        ok = resp.status_code == 200 and bool(data.get("ok"))
        health = {
            "reachable": ok,
            "status": str(data.get("status") or ("warm" if ok else f"http_{resp.status_code}")),
            "voices_loaded": list(data.get("voices_loaded") or []),
            "rss_mb": data.get("rss_mb"),
            "checked_at": now,
        }
        st["health"] = health
        if ok:
            st["consecutive_failures"] = 0
        else:
            st["last_error"] = f"/health returned {resp.status_code}"
    except Exception as exc:
        health = {"reachable": False, "status": "unreachable", "voices_loaded": [], "rss_mb": None, "checked_at": now}
        st["health"] = health
        st["last_error"] = f"{type(exc).__name__}: {exc}"[:240]
    save_nara_state(st)
    return health


# ── Caller-Owned Single-Layer Pre-Chunker ───────────────────────────────────

@dataclass(frozen=True)
class NaraChunk:
    text: str
    pause_after_sec: float = 0.0


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[။!?])|(?<!\d)\.(?!\d)")


def _chunk_char_budget(text: str) -> int:
    stripped = [ch for ch in text if not ch.isspace()]
    if not stripped:
        return NARA_MAX_PURE_MY_CHARS
    latin_digits = sum(
        1 for ch in stripped
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9")
    )
    if (latin_digits / float(len(stripped))) >= NARA_MIN_LATIN_DIGIT_RATIO:
        return NARA_MAX_MIXED_CHARS
    return NARA_MAX_PURE_MY_CHARS


def _has_speakable_content(text: str) -> bool:
    for ch in text:
        if ch.isalnum() or ("\u1000" <= ch <= "\u109F"):
            return True
    return False


def _adjust_cut_off_combining_mark(text: str, cut: int) -> int:
    n = len(text)
    if cut <= 0:
        return 1
    if cut >= n:
        return n
    cur = cut
    while cur > 1 and _is_tts_combining_mark(text[cur]):
        cur -= 1
    if cur <= 1 and _is_tts_combining_mark(text[cur]):
        cur = cut
        while cur < n and _is_tts_combining_mark(text[cur]):
            cur += 1
    return max(1, min(n, cur))


def _choose_split_index_with_pause(text: str, max_chars: int) -> tuple[int, float]:
    """Pick the best linguistic boundary <= max_chars with grammar-appropriate seam pause (E1-1)."""
    n = len(text)
    if n <= max_chars:
        return n, 0.0
    min_floor = max(16, max_chars // 3)
    window = text[: max_chars + 1]

    # 1. Burmese minor stop (၊) -> clause pause (0.15 s)
    cut = window.rfind("၊")
    if cut >= min_floor:
        return _adjust_cut_off_combining_mark(text, cut + 1), NARA_PAUSE_CLAUSE_SEC

    # 2. English clause separators (, ; :) -> clause pause (0.15 s)
    best_punc = max(window.rfind(","), window.rfind(";"), window.rfind(":"))
    if best_punc >= min_floor:
        return _adjust_cut_off_combining_mark(text, best_punc + 1), NARA_PAUSE_CLAUSE_SEC

    # 3. Whitespace -> micro-bridge (0.06 s)
    best_ws = window.rfind(" ")
    if best_ws >= min_floor:
        return _adjust_cut_off_combining_mark(text, best_ws + 1), NARA_PAUSE_MICRO_SEC

    # 4. Burmese syllable boundary -> micro-bridge (0.06 s)
    syll_cuts = [m.start() for m in BURMESE_SYLLABLE_BREAK.finditer(text, 0, max_chars + 1) if m.start() >= min_floor]
    if syll_cuts:
        return _adjust_cut_off_combining_mark(text, syll_cuts[-1]), NARA_PAUSE_MICRO_SEC

    # Any syllable boundary before max_chars -> micro-bridge (0.06 s)
    any_syll = [m.start() for m in BURMESE_SYLLABLE_BREAK.finditer(text, 1, max_chars + 1)]
    if any_syll:
        return _adjust_cut_off_combining_mark(text, any_syll[-1]), NARA_PAUSE_MICRO_SEC

    return _adjust_cut_off_combining_mark(text, max_chars), NARA_PAUSE_MICRO_SEC


def _choose_split_index(text: str, max_chars: int) -> int:
    """Pick the best linguistic boundary <= max_chars without orphan combining marks."""
    cut, _pause = _choose_split_index_with_pause(text, max_chars)
    return cut


def _split_long_unit(text: str, *, pause_after_end: float) -> list[NaraChunk]:
    rem = text.strip()
    out: list[NaraChunk] = []
    while rem:
        budget = _chunk_char_budget(rem)
        if len(rem) <= budget:
            out.append(NaraChunk(text=rem, pause_after_sec=pause_after_end))
            break
        cut, split_pause = _choose_split_index_with_pause(rem, budget)
        left = rem[:cut].strip()
        right = rem[cut:].strip()
        if not left:
            cut = _adjust_cut_off_combining_mark(rem, min(len(rem), budget))
            split_pause = NARA_PAUSE_MICRO_SEC
            left = rem[:cut].strip()
            right = rem[cut:].strip()
        if not right:
            out.append(NaraChunk(text=left, pause_after_sec=pause_after_end))
            break
        out.append(NaraChunk(text=left, pause_after_sec=split_pause))
        rem = right
    return out


def halve_chunk_at_syllable(text: str) -> tuple[str, str]:
    """Split a chunk cleanly near its midpoint at whitespace/punctuation/syllable boundary."""
    s = str(text or "").strip()
    n = len(s)
    if n <= 1:
        raise _NaraBadInputError(f"Single-character input exceeded phoneme limit: {s!r}")
    mid = n // 2
    lo = max(1, n // 4)
    hi = min(n - 1, (3 * n) // 4)

    candidates: list[int] = []
    for sep in ("၊", ",", ";", ":", " "):
        idx = s.rfind(sep, lo, hi + 1)
        if idx >= lo:
            candidates.append(idx + 1)
    for m in BURMESE_SYLLABLE_BREAK.finditer(s, lo, hi + 1):
        if m.start() >= lo:
            candidates.append(m.start())

    if candidates:
        cut = min(candidates, key=lambda idx: abs(idx - mid))
    else:
        cut = mid
    cut = _adjust_cut_off_combining_mark(s, cut)
    if cut >= n:
        cut = max(1, mid)
    left = s[:cut].strip()
    right = s[cut:].strip()
    if not left or not right:
        # Forced raw fallback off combining mark
        for offset in range(0, mid):
            for cand in (mid - offset, mid + offset):
                if 0 < cand < n and not _is_tts_combining_mark(s[cand]):
                    left = s[:cand].strip()
                    right = s[cand:].strip()
                    if left and right:
                        return left, right
        return s[:mid], s[mid:]
    return left, right


def plan_nara_chunks(text: str, *, for_recap: bool = False) -> list[NaraChunk]:
    """Split input text cleanly into single-pass sidecar chunks with grammar pauses."""
    cleaned = unicodedata.normalize("NFC", str(text or "")).strip()
    if not cleaned:
        return []

    paragraphs = [p.strip() for p in re.split(r"\n+", cleaned) if p.strip()]
    planned: list[NaraChunk] = []

    for p_idx, para in enumerate(paragraphs):
        is_last_para = p_idx == len(paragraphs) - 1
        raw_sents = [s.strip() for s in _SENTENCE_SPLIT_RE.split(para) if s and s.strip()]
        # Merge punctuation-only fragments (e.g. lone `"."` or `"။"`) back onto neighbor.
        sents: list[str] = []
        for s in raw_sents:
            if not _has_speakable_content(s):
                if sents:
                    sents[-1] = (sents[-1] + " " + s).strip()
                continue
            sents.append(s)

        if not sents:
            continue

        sent_pause = 0.22 if for_recap else NARA_PAUSE_SENTENCE_SEC
        para_pause = 0.30 if for_recap else NARA_PAUSE_PARAGRAPH_SEC

        for s_idx, sent in enumerate(sents):
            is_last_sent = s_idx == len(sents) - 1
            pause_end = 0.0 if (is_last_para and is_last_sent) else (para_pause if is_last_sent else sent_pause)
            planned.extend(_split_long_unit(sent, pause_after_end=pause_end))

    if planned:
        # Guarantee zero trailing pause on the very final chunk.
        planned[-1] = NaraChunk(text=planned[-1].text, pause_after_sec=0.0)
    return [c for c in planned if _has_speakable_content(c.text)]


# ── Edge-trim helper & FFmpeg mastering ─────────────────────────────────────

def _trim_raw_chunk_edge_silence_in_place(
    wav_path: Path,
    threshold_db: float = -56.0,
    guard_pad_s: float = 0.015,
) -> None:
    """Trim dead digital-zero / leading & trailing silence down to 15ms guard edges (E1-1).

    Relaxed -56 dB threshold + 15ms guard pad protects soft Burmese aspirates/fricatives
    while guaranteeing raw sidecar padding does not leave digital-zero frames ahead of
    ``concat_wav_files``'s 35ms comfort fade.
    """
    with wave.open(str(wav_path), "rb") as reader:
        params = reader.getparams()
        raw = reader.readframes(params.nframes)
    rate = int(params.framerate or NARA_RAW_SAMPLE_RATE)
    if params.sampwidth != 2 or params.nchannels != 1 or not params.nframes:
        return
    samples = np.frombuffer(raw, dtype="<i2")
    win = max(1, rate // 200)  # 5 ms blocks
    count = samples.size // win
    if count < 4:
        return
    blocks = samples[: count * win].astype(np.float32).reshape(count, win)
    rms = np.sqrt(np.mean(blocks * blocks, axis=1)) / 32768.0
    loud = np.nonzero(rms > 10.0 ** (threshold_db / 20.0))[0]
    if not loud.size:
        return
    pad = int(round(rate * max(0.0, float(guard_pad_s))))
    start = max(0, int(loud[0]) * win - pad)
    end = min(samples.size, int(loud[-1] + 1) * win + pad)
    if end - start < int(rate * 0.06):
        return
    if start == 0 and end == samples.size:
        return
    partial = wav_path.with_name(wav_path.stem + ".trim.wav")
    with wave.open(str(partial), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(samples[start:end].tobytes())
    partial.replace(wav_path)


def _find_ffmpeg(ffmpeg: str = "") -> str:
    if ffmpeg and Path(ffmpeg).is_file():
        return ffmpeg
    cand = shutil.which("ffmpeg")
    if cand:
        return cand
    win_default = Path(r"C:\ffmpeg\bin\ffmpeg.exe")
    if win_default.is_file():
        return str(win_default)
    raise RuntimeError("ffmpeg binary is required for Nara TTS audio mastering")


def master_nara_wav(
    ffmpeg: str,
    src_wav: Path,
    dst_wav: Path,
    *,
    sample_rate: int = NARA_OUTPUT_SAMPLE_RATE,
    channels: int = 1,
    pre_filters: str = "",
) -> Path:
    """Apply single-pass -15 LUFS EBU R128 mastering cleanly onto dst_wav."""
    ff = _find_ffmpeg(ffmpeg)
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    af = f"{pre_filters}," if pre_filters else ""
    af += "loudnorm=I=-15:TP=-1.0:LRA=7"
    partial = dst_wav.with_name(f".master_{os.getpid()}_{threading.get_ident()}_{dst_wav.name}")
    try:
        cmd = [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", _MEDIA_WHITELIST,
            "-i", str(src_wav),
            "-af", af,
            "-ar", str(sample_rate),
            "-ac", str(channels),
            "-c:a", "pcm_s16le",
            str(partial),
        ]
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180)
        partial.replace(dst_wav)
    finally:
        partial.unlink(missing_ok=True)
    return dst_wav


def master_edge_fallback_wav(ffmpeg: str, src_wav: Path, dst_wav: Path | None = None) -> Path:
    """Normalize Recap Edge-fallback WAV to the exact 44.1 kHz mono -15 LUFS spec."""
    target = Path(dst_wav) if dst_wav is not None else Path(src_wav)
    return master_nara_wav(ffmpeg, Path(src_wav), target, sample_rate=NARA_OUTPUT_SAMPLE_RATE, channels=1)


# ── NaraTTSEngine ────────────────────────────────────────────────────────────

class NaraTTSEngine:
    """Synchronous, thread-safe local CPU sidecar TTS client + seam/loudnorm pipeline.

    Matches the ``generate_channel99_voice(text, voice)`` and ``fingerprint(voice)``
    interface expected by ``EdgeSmartSync`` alongside standalone Voice Studio callers.
    """

    def __init__(
        self,
        *,
        ffmpeg: str = "",
        work_dir: Path | str,
        rate: int | str = DEFAULT_SPEED,
        base_url: str | None = None,
        log: LogFn | None = None,
        timeout_s: float | None = None,
        http_post: Callable[[str, dict[str, Any], float], Any] | None = None,
        http_get: Callable[[str, float], Any] | None = None,
        normalize_numbers: bool = True,
    ) -> None:
        self.ffmpeg = ffmpeg or _find_ffmpeg("")
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.rate = resolve_speed_rate(rate)
        self.tempo = resolve_speed_tempo(rate)
        self.base_url = (base_url if base_url is not None else get_nara_base_url()).strip().rstrip("/")
        self.log = log or _noop
        self.timeout_s = float(timeout_s) if timeout_s is not None else get_nara_timeout_s()
        self._http_post = http_post
        self._http_get = http_get
        self.normalize_numbers = bool(normalize_numbers)
        self._synth_lock = threading.Lock()
        self.VOICE_DATABASE: dict[str, dict[str, Any]] = {}

    @staticmethod
    def canonical_voice(voice: Optional[str]) -> str:
        canon = canonicalize_nara_voice(voice)
        if canon:
            return canon
        raise _NaraBadInputError(f"Unsupported local persona voice: {voice!r}")

    def fingerprint(self, voice: str) -> str:
        canon = self.canonical_voice(voice)
        return f"nara|v1|{canon}|rate={self.rate}"

    def is_healthy(self, *, ttl: float = HEALTH_CACHE_TTL_S) -> bool:
        if is_nara_breaker_open():
            return False
        if not self.base_url and self._http_get is None:
            return False
        if self._http_get is not None:
            try:
                resp = self._http_get(f"{self.base_url}/health", min(5.0, self.timeout_s))
                code = int(getattr(resp, "status_code", 503))
                return code == 200 and bool((resp.json() or {}).get("ok"))
            except Exception:
                return False
        h = probe_nara_health_sync(ttl=ttl, base_url=self.base_url)
        return bool(h.get("reachable"))

    def _get_shared_client(self, timeout_s: float) -> httpx.Client:
        global _MEM_CLIENT, _MEM_CLIENT_BASE_URL, _MEM_CLIENT_TIMEOUT_S
        with _STATE_LOCK:
            if (
                _MEM_CLIENT is None
                or _MEM_CLIENT.is_closed
                or _MEM_CLIENT_BASE_URL != self.base_url
                or abs(_MEM_CLIENT_TIMEOUT_S - timeout_s) > 0.1
            ):
                if _MEM_CLIENT is not None:
                    try:
                        _MEM_CLIENT.close()
                    except Exception:
                        pass
                _MEM_CLIENT = httpx.Client(timeout=timeout_s)
                _MEM_CLIENT_BASE_URL = self.base_url
                _MEM_CLIENT_TIMEOUT_S = timeout_s
            return _MEM_CLIENT

    def _call_sidecar_synthesize(
        self,
        canonical_voice: str,
        text: str,
        *,
        normalize_numbers: bool = True,
    ) -> bytes:
        # Circuit breaker check with single half-open recovery slot + 60s staleness TTL (C2-1).
        now = time.time()
        half_open = False
        probe_claim_err: NaraTTSUnavailableError | None = None

        def _claim_slot(st: dict[str, Any]) -> None:
            nonlocal half_open, probe_claim_err
            until = float(st.get("breaker_open_until") or 0.0)
            if until > now:
                probe_claim_err = NaraTTSUnavailableError(
                    f"Local CPU voice breaker is open until {int(until)}"
                )
                return
            if until > 0.0 and not st.get("half_open_probe_in_flight"):
                st["half_open_probe_in_flight"] = True
                st["half_open_probe_started_at"] = now
                half_open = True
            elif until > 0.0 and st.get("half_open_probe_in_flight"):
                probe_claim_err = NaraTTSUnavailableError(
                    "Local CPU voice recovery probe already in progress"
                )

        _mutate_nara_state(_claim_slot, now=now)
        if probe_claim_err is not None:
            raise probe_claim_err

        try:
            url = f"{self.base_url}/synthesize"
            if not self.base_url and self._http_post is None:
                raise NaraTTSUnavailableError("NARA_TTS_URL is not configured")

            payload = {
                "voice": canonical_voice,
                "text": text,
                "normalize_numbers": bool(normalize_numbers),
            }
            last_exc: Exception | None = None
            max_attempts = 1 if half_open else 2
            for attempt in range(max_attempts):
                t0 = time.perf_counter()
                try:
                    if self._http_post is not None:
                        resp = self._http_post(url, payload, self.timeout_s)
                    else:
                        client = self._get_shared_client(self.timeout_s)
                        resp = client.post(url, json=payload, timeout=self.timeout_s)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    status = int(getattr(resp, "status_code", 500))

                    if status == 200:
                        wav_bytes = bytes(getattr(resp, "content", b""))
                        if len(wav_bytes) < 64 or wav_bytes[:4] != b"RIFF":
                            raise NaraTTSUnavailableError("Sidecar returned invalid WAV payload")
                        hdr = getattr(resp, "headers", {}) or {}
                        try:
                            dur_s = float(hdr.get("X-Nara-Duration-S") or 0.0)
                        except (TypeError, ValueError):
                            dur_s = 0.0
                        if dur_s <= 0.0:
                            dur_s = max(0.0, (len(wav_bytes) - 44) / float(NARA_RAW_SAMPLE_RATE * 2))
                        synth_ms_val: float | None = None
                        raw_synth_ms = hdr.get("X-Nara-Synth-Ms")
                        if raw_synth_ms is not None:
                            try:
                                synth_ms_val = float(raw_synth_ms)
                            except (TypeError, ValueError):
                                synth_ms_val = None
                        _record_breaker_success(
                            latency_ms=elapsed_ms,
                            audio_duration_s=dur_s,
                            voice=canonical_voice,
                            synth_ms=synth_ms_val,
                        )
                        return wav_bytes

                    err_data = {}
                    try:
                        err_data = resp.json() if getattr(resp, "content", None) else {}
                    except Exception:
                        err_data = {}
                    _detail_obj = err_data.get("detail") if isinstance(err_data, dict) else None
                    err_code = str(
                        (err_data.get("code") if isinstance(err_data, dict) else None)
                        or (_detail_obj.get("code") if isinstance(_detail_obj, dict) else None)
                        or ""
                    )
                    err_tokens = (
                        (err_data.get("tokens") if isinstance(err_data, dict) else None)
                        or (_detail_obj.get("tokens") if isinstance(_detail_obj, dict) else None)
                        or 0
                    )
                    err_detail = str(_detail_obj or f"HTTP {status}")

                    if status == 422 and err_code == "PHONEME_LIMIT_EXCEEDED":
                        # C2-1: HTTP 422 proves the sidecar is alive! Close any open/half-open breaker
                        # so recursive syllable halving can synthesize both halves immediately.
                        if half_open:
                            _record_breaker_probe_reachable()
                        raise _NaraPhonemeLimitError(err_detail, tokens=int(err_tokens or 0))
                    if 400 <= status < 500 and status != 429:
                        raise _NaraBadInputError(f"Sidecar input error ({status}): {err_detail}")

                    # 5xx or 429: transient server unavailability -> retry once then count toward breaker.
                    last_exc = NaraTTSUnavailableError(f"Sidecar HTTP {status}: {err_detail}")
                except (_NaraPhonemeLimitError, _NaraBadInputError):
                    raise
                except Exception as exc:
                    last_exc = exc if isinstance(exc, NaraTTSUnavailableError) else NaraTTSUnavailableError(
                        f"Sidecar transport error: {type(exc).__name__}: {exc}"
                    )

                if attempt + 1 < max_attempts:
                    time.sleep(REQUEST_RETRY_BACKOFF_S)

            assert last_exc is not None
            _record_breaker_failure(str(last_exc), voice=canonical_voice)
            raise last_exc
        finally:
            if half_open:
                def _ensure_probe_cleared(st: dict[str, Any]) -> None:
                    st["half_open_probe_in_flight"] = False
                    st["half_open_probe_started_at"] = 0.0

                _mutate_nara_state(_ensure_probe_cleared)

    def _synth_piece_recursive(
        self,
        canonical_voice: str,
        text: str,
        pause_after_sec: float,
        temp_dir: Path,
        counter: list[int],
        parts: list[tuple[Path, float]],
        *,
        normalize_numbers: bool = True,
    ) -> None:
        try:
            wav_bytes = self._call_sidecar_synthesize(
                canonical_voice,
                text,
                normalize_numbers=normalize_numbers,
            )
        except _NaraPhonemeLimitError:
            _record_phoneme_split()
            left, right = halve_chunk_at_syllable(text)
            left_pause = (
                NARA_PAUSE_CLAUSE_SEC
                if left.endswith(("၊", ",", ";", ":"))
                else NARA_PAUSE_MICRO_SEC
            )
            self._synth_piece_recursive(
                canonical_voice,
                left,
                left_pause,
                temp_dir,
                counter,
                parts,
                normalize_numbers=normalize_numbers,
            )
            self._synth_piece_recursive(
                canonical_voice,
                right,
                pause_after_sec,
                temp_dir,
                counter,
                parts,
                normalize_numbers=normalize_numbers,
            )
            return

        counter[0] += 1
        p = temp_dir / f"piece_{counter[0]:04d}.wav"
        p.write_bytes(wav_bytes)
        _trim_raw_chunk_edge_silence_in_place(p)
        parts.append((p, pause_after_sec))

    def _assemble_and_write(
        self,
        *,
        text: str,
        voice: str,
        out_path: Path,
        for_recap: bool,
        skip_mastering: bool,
        normalize_numbers: bool = True,
    ) -> Path:
        canon = self.canonical_voice(voice)
        chunks = plan_nara_chunks(text, for_recap=for_recap)
        if not chunks:
            raise _NaraBadInputError("Empty text passed to local neural TTS")

        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="nara_seg_", dir=str(self.work_dir)) as td:
            temp_dir = Path(td)
            parts: list[tuple[Path, float]] = []
            counter = [0]
            for ch in chunks:
                self._synth_piece_recursive(
                    canon,
                    ch.text,
                    ch.pause_after_sec,
                    temp_dir,
                    counter,
                    parts,
                    normalize_numbers=normalize_numbers,
                )

            if not parts:
                raise NaraTTSUnavailableError("No audio pieces synthesized")

            part_paths = [p for p, _ in parts]
            if len(part_paths) == 1:
                stitched = part_paths[0]
            else:
                stitched = temp_dir / "stitched.wav"
                pauses = [pause for _, pause in parts[:-1]]
                concat_wav_files(part_paths, stitched, boundary_pauses_sec=pauses)

            filters: list[str] = []
            gain_db = (
                NARA_VOICE_MASTER_PREGAIN_DB[canon]
                if skip_mastering
                else NARA_VOICE_RELATIVE_TRIM_DB[canon]
            )
            if abs(gain_db) > 0.01:
                filters.append(f"volume={gain_db:+.2f}dB")

            if abs(self.tempo - 1.0) > 0.005:
                filters.append(f"atempo={max(0.5, min(2.0, self.tempo)):.3f}")

            if for_recap:
                filters.append(
                    "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.08,"
                    "areverse,"
                    "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.22,"
                    "afade=t=in:st=0:d=0.010,"
                    "areverse,"
                    "afade=t=in:st=0:d=0.010"
                )

            if skip_mastering:
                filters.append("alimiter=limit=0.95")
                af_str = ",".join(filters)
                partial = out_path.with_name(f".seg_{os.getpid()}_{threading.get_ident()}_{out_path.name}")
                try:
                    cmd = [
                        self.ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-protocol_whitelist", _MEDIA_WHITELIST,
                        "-i", str(stitched),
                        "-af", af_str,
                        "-ar", str(NARA_OUTPUT_SAMPLE_RATE),
                        "-ac", "1",
                        "-c:a", "pcm_s16le",
                        str(partial),
                    ]
                    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=120)
                    partial.replace(out_path)
                finally:
                    partial.unlink(missing_ok=True)
            else:
                pre_af = ",".join(filters)
                master_nara_wav(
                    self.ffmpeg,
                    stitched,
                    out_path,
                    sample_rate=NARA_OUTPUT_SAMPLE_RATE,
                    channels=1,
                    pre_filters=pre_af,
                )
        return out_path

    def generate_channel99_voice(
        self,
        text: str,
        voice: str = NARA_DEFAULT_VOICE,
        *,
        output_path: Path | None = None,
        skip_mastering: bool = False,
        for_recap: bool = False,
        normalize_numbers: bool | None = None,
    ) -> Path:
        """Synthesize full passage synchronously into a cached 44.1 kHz mono pcm_s16le WAV."""
        eff_norm_nums = self.normalize_numbers if normalize_numbers is None else bool(normalize_numbers)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        canon = self.canonical_voice(voice)
        if output_path is not None:
            dst = Path(output_path)
        else:
            key = hashlib.sha1(
                f"{self.fingerprint(canon)}|recap={int(for_recap)}|skipm={int(skip_mastering)}|num={int(eff_norm_nums)}|{text}".encode("utf-8")
            ).hexdigest()[:16]
            dst = self.work_dir / f"nara_{key}.wav"
        if dst.is_file() and dst.stat().st_size > 1000:
            return dst
        return self._assemble_and_write(
            text=text,
            voice=canon,
            out_path=dst,
            for_recap=for_recap,
            skip_mastering=skip_mastering,
            normalize_numbers=eff_norm_nums,
        )

    def synthesize_recap_segment(
        self,
        text: str,
        voice: str = NARA_DEFAULT_VOICE,
        *,
        dst: Path | None = None,
        skip_mastering: bool = True,
    ) -> Path:
        """Synthesize one Recap segment (handles >165 char merged windows cleanly)."""
        return self.generate_channel99_voice(
            text,
            voice,
            output_path=dst,
            skip_mastering=skip_mastering,
            for_recap=True,
        )
