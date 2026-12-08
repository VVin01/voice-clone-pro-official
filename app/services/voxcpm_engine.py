"""
voxcpm_engine.py - Zero-shot Multilingual Neural TTS & Voice Cloning via VoxCPM 2.
Connects seamlessly to OpenBMB's VoxCPM-Demo on Hugging Face Spaces for human-like,
tokenizer-free multilingual speech synthesis supporting Burmese, English, and 30 languages.

Features:
  - Multi-Token Pool & Round-Robin Rotation (HF_TOKEN, HF_TOKENS)
  - Multi-Space Pool & Failover (VOXCPM_SPACES, VOXCPM_SPACE_URL)
  - Live Queue ETA monitoring & dynamic timeout handling (30s)
  - Curated Voice Persona guidance (Voice Design via natural language control prompt)
  - Broadcast-grade audio mastering via FFmpeg (44.1kHz PCM 16-bit mono WAV)
  - Resilient Microsoft Edge Neural TTS fallback for zero-downtime reliability
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import shutil
import base64
import hashlib
import logging
import threading
from pathlib import Path
from typing import Optional, Any, Callable, List, Mapping, Tuple

from app.services.speed import DEFAULT_SPEED, resolve_speed_tempo

try:
    from app.services.key_rotation import key_id as _key_id
except Exception:  # pragma: no cover - standalone module load fallback

    def _key_id(key: str) -> str:
        return hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:12]


logger = logging.getLogger(__name__)

DEFAULT_VOXCPM_SPACES = [
    # Third-party VoxCPM2 spaces (yeyee2609/voxcpm2, soemintheinsmt6/myanmar-voxcpm2)
    # were removed on 2026-11-24 because their fixed 120 s declared GPU duration
    # creates a ~180 s admission gate that strands quota dust and produces avoidable
    # refusals; production spaces are supplied via the VOXCPM_SPACES env var.
    # CPU demo kept only as the explicit merged-list tail placeholder (excluded from
    # automated failover).
    "openbmb/VoxCPM-Demo",
]

# Prosody Phase 1 (1A-2 #3): v1 spaces must never enter a VoxCPM2 failover chain.
_V1_SPACE_NAMES = frozenset({"yeyee2609/voxcpm"})
# HF Pool Phase 1 (Part 4 #4): CPU Basic demo is excluded from automated failover.
_CPU_DEMO_SPACE_NAMES = frozenset({"openbmb/voxcpm-demo"})


def is_voxcpm_v1_space(space_name: str) -> bool:
    """True when ``space_name`` identifies a legacy VoxCPM v1 Space (e.g. yeyee2609/voxcpm)."""
    norm = str(space_name or "").strip().lower().rstrip("/")
    if not norm:
        return False
    if norm in _V1_SPACE_NAMES:
        return True
    # Catch full Hugging Face URLs pointing at yeyee2609/voxcpm (without matching voxcpm2)
    return bool(re.search(r"(?:^|/|-)yeyee2609[-/]voxcpm$", norm))


def is_cpu_demo_space(space_name: str) -> bool:
    """True when ``space_name`` identifies the CPU-basic official demo Space."""
    norm = str(space_name or "").strip().lower().rstrip("/")
    if not norm:
        return False
    if norm in _CPU_DEMO_SPACE_NAMES:
        return True
    return bool(re.search(r"(?:^|/|-)openbmb[-/]voxcpm-demo$", norm))


# Per-space capability map: third-party prompt-only spaces (soemintheinsmt6) were
# retired from rotation on 2026-11-24; marker tuple kept empty so no dangling
# special-case remains while preserving the public predicate contract.
_CLONE_INCAPABLE_SPACE_MARKERS: tuple[str, ...] = ()


def space_supports_clone(space_name: str) -> bool:
    """True if the space can take a reference-audio clone request."""
    name = str(space_name or "").lower()
    return not any(marker in name for marker in _CLONE_INCAPABLE_SPACE_MARKERS)


def is_voxcpm_reference_only_mode_enabled() -> bool:
    """True when dynamic setting ``voxcpm_reference_only_mode`` forces reference-only conditioning globally (B2c)."""
    try:
        from app.config import settings as _settings

        val = getattr(_settings, "voxcpm_reference_only_mode", False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)
    except Exception:
        return False


EXPIRING_RESET_HORIZON_SECONDS = 14400.0  # 4 hours rolling-window expiry horizon


def is_hf_expiring_quota_first_enabled() -> bool:
    """True when dynamic setting ``hf_expiring_quota_first_enabled`` promotes Pro-surplus
    (>300 s) and imminent-reset (<=4 h) solvent tokens to the head of the walk."""
    try:
        from app.config import settings as _settings

        val = getattr(_settings, "hf_expiring_quota_first_enabled", False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)
    except Exception:
        return False


def is_voxcpm_deterministic_seed_enabled() -> bool:
    """True when dynamic setting ``voxcpm_deterministic_seed_enabled`` forwards job seed to Spaces."""
    try:
        from app.config import settings as _settings

        val = getattr(_settings, "voxcpm_deterministic_seed_enabled", False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)
    except Exception:
        return False


def deterministic_job_seed(job_id: str | None) -> int:
    """Derive a stable non-negative 31-bit integer seed from ``job_id``."""
    raw = str(job_id or "default").encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:4], "big") & 0x7FFFFFFF


# Batch AT (AT-2): per-space attempt cap inside ONE unpinned synthesis call.
MAX_ATTEMPTS_PER_SPACE = 4
# HF Pool Phase 1 (Part 2 #3): bounded retry ladder for pinned VoxCPM2 spaces.
MAX_PINNED_SPACE_TOKENS = 6
MAX_REPIN_SPACE_TOKENS = 3
MAX_PINNED_QUOTA_REFUSALS = 3
# Part C2 & C3 (2026-11-26): per-attempt wall-clock cap (~45 s) and tier failover budgets
# (Paid raised to 240 s; Free stays at 120 s).
PAIR_ATTEMPT_TIMEOUT_CAP_SECONDS = 45.0
SEGMENT_BUDGET_FREE_SECONDS = 120.0
SEGMENT_BUDGET_PAID_SECONDS = 240.0
# Part P2.3: 20 s Tier-0 Best-Fit bucket width so round-robin spreads concurrent workers.
TOKEN_BALANCE_BUCKET_SECONDS = 20.0
# 2026-11-27 Part 4: Free-tier per-walk quota-refusal sub-budget (2 Best-Fit + 4 Max-Fit richest).
FREE_WALK_MAX_QUOTA_REFUSALS = 6
FREE_WALK_MAX_REFUSAL_WALL_S = 20.0

# Batch AT (AT-3): per-space Gradio endpoint mapping. Every space
# defaults to the openbmb-style "/generate" endpoint.
# yunaisbusy/voxcpm2-fast is a duplicate of the yeyee-family app: its
# app.py (read via the HF API 2026-11-05) exposes
# generate_preset(voice_name, target_text),
# generate_clone(ref_audio_path, ref_text, target_text) and
# generate_style(style, target_text) — there is NO api_name="generate",
# so every pre-AT call to it failed instantly with "Cannot find a
# function with `api_name`: /generate" (production recap job
# rc_1793880623_7150ea: 3 of every line's 6 pair attempts burned
# there). The engine's existing yeyee-family call shape —
# submit(ref_audio_path=…, ref_text=…, target_text=…) — matches
# generate_clone's signature exactly, so the fast space is routed
# through that same family with these endpoint names. The engine
# never calls a preset endpoint (preset voices resolve to a style
# prompt or a reference clip), so "preset" is recorded here for
# completeness only.
_CLONE_STYLE_ENDPOINTS = {
    "clone": "/generate_clone",
    "style": "/generate_style",
    "preset": "/generate_preset",
}
_DEFAULT_SPACE_ENDPOINTS = {
    "clone": "/generate",
    "style": "/generate",
    "preset": "/generate",
}
SPACE_API_ENDPOINTS = {
    "yunaisbusy/voxcpm2-fast": dict(_CLONE_STYLE_ENDPOINTS),
}


# Batch BU: VoxCPM Spaces reject a clone reference longer than 50 s
# ("Reference audio is too long. Please upload audio no longer than
# 50 seconds."). Pre-BU the intake never adapted the reference, so a
# user who uploaded a longer sample failed on EVERY admitting space
# and the job silently fell back to the Edge persona voice (production
# voice job ed0ff7fe, 2026-11-06: the user paid for 15 s of a voice
# that was not their clone). The engine now probes the reference once
# per synthesis and, when it exceeds the cap, clones from its first
# REFERENCE_TRIM_SECONDS instead — see _adapt_reference_for_clone.
REFERENCE_MAX_SECONDS = 50.0
REFERENCE_TRIM_SECONDS = 45.0


def _probe_reference_duration_seconds(path: Path) -> Optional[float]:
    """Float duration of a local audio file via ffprobe, or None.

    Soft-fail by design: any probe problem (no ffprobe, unreadable
    file, unparseable output) returns None and the caller proceeds
    with the original reference — the trim check must never become a
    new way for a working job to fail. The invocation mirrors
    app/services/audio.py (Batch AJ / L21 protocol whitelist: local
    files only). The codebase's other probes do not fit this call
    site: audio.get_wav_duration_seconds raises on failure (billing
    integrity, AJ/L4) and returns whole seconds, and
    downloader.probe_local_media would drag yt_dlp into this
    module's import graph.
    """
    try:
        import subprocess

        ffprobe_bin = shutil.which("ffprobe") or r"C:\ffmpeg\bin\ffprobe.exe"
        res = subprocess.run(
            [
                ffprobe_bin, "-protocol_whitelist", "file,pipe",
                "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            ],
            capture_output=True, text=True, timeout=15,
        )
        if res.returncode == 0 and res.stdout.strip():
            value = float(res.stdout.strip())
            return value if value > 0 else None
    except Exception:
        pass
    return None


def _trim_reference_audio(src: Path, dst: Path, seconds: float) -> bool:
    """Write the first ``seconds`` of ``src`` to ``dst`` as WAV.

    Returns True only when a non-empty output file exists. Any ffmpeg
    failure returns False and the caller falls back to the original
    reference (today's behaviour).
    """
    try:
        import subprocess

        ffmpeg_bin = shutil.which("ffmpeg") or r"C:\ffmpeg\bin\ffmpeg.exe"
        res = subprocess.run(
            [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-protocol_whitelist", "file,pipe",
                "-i", str(src), "-t", f"{seconds:.1f}",
                "-vn", "-c:a", "pcm_s16le", str(dst),
            ],
            capture_output=True, text=True, timeout=120,
        )
        return res.returncode == 0 and dst.is_file() and dst.stat().st_size > 0
    except Exception:
        return False


def space_api_endpoints(space_name: str) -> dict:
    """Gradio endpoint names for one space (Batch AT, AT-3).

    Defaults to "/generate" for every kind; the yeyee family and the
    spaces in SPACE_API_ENDPOINTS use the clone/style endpoint names
    their app.py actually exposes.
    """
    name = str(space_name or "")
    if name in SPACE_API_ENDPOINTS:
        return dict(SPACE_API_ENDPOINTS[name])
    if "yeyee2609" in name.lower():
        return dict(_CLONE_STYLE_ENDPOINTS)
    return dict(_DEFAULT_SPACE_ENDPOINTS)


def space_endpoint_family(space_name: str) -> str:
    """Return canonical endpoint/denoise family for Space-switch prosody telemetry (Phase 3 Part 8)."""
    endpoints = space_api_endpoints(space_name)
    if endpoints.get("clone") == "/generate_clone":
        return "generate_clone"
    if "chenchenaoyang" in str(space_name or "").lower():
        return "chenchenaoyang_generate"
    return "generate"


def _format_pair_error(exc: BaseException) -> str:
    """Batch AT (AT-4): pair-failure log detail — exception TYPE plus
    its message, truncated to 300 chars. Pre-AT the pair line carried
    only the exception's string form, which for the production
    failures was the bare class name with no message attached, making
    the failovers undiagnosable from logs alone (10 bare "ValueError"
    attempts in voice job a670e490)."""
    return f"{type(exc).__name__}: {exc}"[:300]


# yeyee2609 style prompts (fix 2026-10-29): previously every male
# persona resolved to the single "Knowledge Zone" preset and every
# female persona to the single "Channel 99" preset, so all voices came
# out identical whenever the preset path was used. Each persona now has
# its OWN style prompt, derived from that persona's existing
# control_instruction in app/services/curated_voices.py. These are
# prompts only — no new recorded voices are invented.
PRESET_MAP_YEYEE = {
    "komin": "A warm, deep, authoritative Burmese male movie recap storyteller, velvety cadence, emotionally resonant",
    "kothura": "A professional, formal, crisp Burmese male documentary narrator and news anchor, articulate diction",
    "koaung": "An enthusiastic, upbeat, vibrant young Burmese male creator for TikTok and Shorts, conversational rhythm",
    "kozayar": "A deep, bass-rich, resonant Burmese male blockbuster movie trailer narrator with cinematic gravitas",
    "kophone": "An articulate, engaging Burmese male tech and education explainer, clean friendly informative pacing",
    "komyat": "A warm, clear, natural Burmese male human storyteller, conversational narration, natural breathing",
    "mahnin": "A gentle, sweet, emotionally tender Burmese female audiobook narrator, soft melodious tone",
    "manadi": "A dramatic, suspenseful, emotionally intense Burmese female movie recap narrator, dynamic vocal contrast",
    "mamay": "A bright, articulate, friendly Burmese female commercial and guide voice, polite and trustworthy",
    "mayoon": "An ultra-soft, serene, tranquil Burmese female voice for meditation, ASMR and bedtime stories",
    "machaw": "A friendly, clear, natural Burmese female human creator and guide, warm articulate delivery",
    "mathiri": "An elegant, chic, sophisticated Burmese female luxury lifestyle influencer, silky smooth texture",
}
DEFAULT_VOXCPM_SPACE = (
    os.getenv("VOXCPM_SPACE_URL", "").strip()
    or os.getenv("VOXCPM_API_URL", "").strip()
)
DEFAULT_BURMESE_CONTROL = (
    "A clear, natural, emotionally expressive Burmese speaker with warm tone, "
    "smooth studio acoustic, velvety cadence, and pristine pronunciation without harsh sibilance or background noise. "
    "Speak in Myanmar language with authentic accent."
)
DEFAULT_CLONE_FIDELITY_CONTROL = (
    "Match the reference speaker's exact vocal timbre, pitch register, and breathing cadence "
    "with clear, natural Burmese pronunciation and steady studio clarity."
)


# Audit fix E (2026-11-03): markers of an HF/Gradio error that blames
# the TOKEN itself (revoked, invalid, or lacking access) rather than
# the space or the account's quota. Quota-class failures already cool a
# token down for 30 minutes; auth failures previously never did, so a
# dead token stayed in the healthy rotation and burned one failover
# attempt on every synthesis forever.
_HF_TOKEN_AUTH_MARKERS = (
    "unauthorized",
    "invalid token",
    "invalid_token",
    "token_invalid",
    "invalid credentials",
    "authentication failed",
    "not authorized",
    "forbidden",
)


def _is_hf_token_auth_failure(error_text: str) -> bool:
    """True when an error says the HF token itself was rejected (401/403)."""
    text = str(error_text or "").lower()
    if any(marker in text for marker in _HF_TOKEN_AUTH_MARKERS):
        return True
    return bool(re.search(r"\b(?:401|403)\b", text))


class VoxCPMQuotaExhaustedError(RuntimeError):
    """Every reachable (space, token) pair failed quota-class, or the
    job's quota memory has already ruled every pair out.

    Batch AL: callers (the recap per-segment retry) must NOT retry-walk
    on this error — a second walk inside the same job can only re-hit
    the same exhausted accounts. Plain RuntimeError failures (space
    down, bad response) keep the historical retry behaviour.
    """


class VoxCPMSpacePopulationCongestionError(RuntimeError):
    """Paid-tier Space-population-wide non-quota burst error (2026-12-03 §1.3).

    Raised ONLY when ``tier == 'paid'`` and ``>= 2`` DISTINCT Spaces in a
    single walk fail with the same normalized non-quota transport/app error
    class (excluding single-Space failures and reproducible input-validation
    errors). Free-tier walks NEVER raise this error.
    """


class _FailoverBudgetExhaustedError(TimeoutError):
    """Raised when `synth_deadline` (`total_budget`) cuts off an attempt before the
    per-attempt timeout cap expires, so congestion handling stays identical while
    innocent Spaces with <45s remaining budget are not penalized with a 10m cooldown."""


class VoxCPMAbortedError(RuntimeError):
    """Raised when the caller's ``abort_event`` fires (deadline, cancel, or terminal DB status).

    Deliberately a ``RuntimeError`` (never ``TimeoutError``) with controlled wording
    containing zero congestion/quota classifier markers.
    """

    def __init__(self, reason: str = "abort_event") -> None:
        self.reason = str(reason or "abort_event")
        super().__init__(f"voxcpm_aborted[{self.reason}]")


TRANSIENT_RETRY_BACKOFF_SECONDS = 5.0


def _is_pair_space_timeout(exc: BaseException) -> bool:
    """True when `exc` indicates the target Space itself timed out or had no GPU slot (Part C1/C4)."""
    if isinstance(exc, _FailoverBudgetExhaustedError):
        return False
    if isinstance(exc, TimeoutError):
        return True
    low = str(exc or "").lower()
    if "total failover budget" in low:
        return False
    return (
        "timed out" in low
        or "timeout" in low
        or "no gpu was available" in low
        or "zerogpu queue timeout" in low
    )


_TRANSPORT_ERROR_MARKERS = (
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "connection reset",
    "connection aborted",
    "connection refused",
    "connection closed",
    "failed to connect",
    "remoteprotocolerror",
    "network is unreachable",
    "name or service not known",
    "temporary failure in name resolution",
    "broken pipe",
    "unexpected end of stream",
    "ssl:",
    "tlsv1",
)


def _is_pair_transport_error(exc: BaseException, *, stage: Optional[str] = None) -> bool:
    """True when `exc` is a network/HTTP/SSE transport failure (Exit 5) rather than a Space task exception (Exit 7)."""
    if exc.__class__.__name__ == "AppError":
        return False
    if stage == "connect":
        return True
    if isinstance(exc, ConnectionError):
        return True
    mod_name = str(getattr(exc.__class__, "__module__", "") or "").lower()
    if mod_name.startswith(("httpx", "httpcore", "websockets", "urllib.error")):
        return True
    low = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in low for marker in _TRANSPORT_ERROR_MARKERS)


_INPUT_VALIDATION_ERROR_MARKERS = (
    "invalid input",
    "validation error",
    "pydantic",
    "bad request",
    "http 400",
    "status 400",
    "400 bad request",
    "400 client error",
    "http 422",
    "422 unprocessable",
    "unprocessable entity",
    "missing required",
    "invalid reference",
    "corrupt reference",
    "missing reference",
    "audio too short",
    "audio too long",
    "text too long",
    "text is empty",
    "empty text",
    "invalid format",
    "corrupt audio",
    "corrupted audio",
    "duration exceeds",
    "invalid argument",
    "unsupported audio",
    "unsupported format",
    "reproducible validation",
)

_INNER_EXCEPTION_NAME_RE = re.compile(
    r"\b([a-z][a-z0-9_]*error|[a-z][a-z0-9_]*exception)\b"
)


def _is_input_validation_error(
    exc: BaseException, *, err_lower: Optional[str] = None
) -> bool:
    """True when ``exc`` reflects request-specific input validation rather than Space outage."""
    if isinstance(exc, (FileNotFoundError, IsADirectoryError)):
        return True
    low = (
        err_lower
        if err_lower is not None
        else f"{type(exc).__name__}: {exc}".lower()
    )
    if any(marker in low for marker in _INPUT_VALIDATION_ERROR_MARKERS):
        return True
    if (
        isinstance(exc, ValueError)
        and exc.__class__.__name__ != "AppError"
        and "apperror" not in low
        and "upstream gradio" not in low
    ):
        return True
    return False


def _classify_non_quota_burst_error(
    exc: BaseException,
    *,
    err_lower: Optional[str] = None,
    stage: Optional[str] = None,
) -> Optional[str]:
    """Return a normalized error-class key for paid-tier Space-wide burst detection,
    or None when the failure looks like request-specific input validation."""
    low = (
        err_lower
        if err_lower is not None
        else f"{type(exc).__name__}: {exc}".lower()
    )
    if _is_input_validation_error(exc, err_lower=low):
        return None
    if _is_pair_space_timeout(exc):
        return "transport:timeout"
    if _is_pair_transport_error(exc, stage=stage):
        if any(
            m in low
            for m in (
                "http 500",
                "http 502",
                "http 503",
                "http 504",
                "502 bad gateway",
                "503 service unavailable",
                "504 gateway timeout",
                "bad gateway",
                "service unavailable",
                "gateway timeout",
            )
        ):
            return "transport:http_5xx"
        if any(m in low for m in ("ssl:", "tlsv1")):
            return "transport:tls"
        if "name resolution" in low or "name or service not known" in low:
            return "transport:dns"
        return "transport:connection"
    is_app_err = (
        exc.__class__.__name__ == "AppError"
        or "apperror" in low
        or "upstream gradio" in low
    )
    if is_app_err:
        for m in _INNER_EXCEPTION_NAME_RE.finditer(low):
            tok = m.group(1)
            if tok != "apperror":
                return f"app:{tok}"
        if "cuda oom" in low or "out of memory" in low:
            return "app:cuda_oom"
        return "app:apperror"
    return f"exc:{type(exc).__name__.lower()}"


def is_voxcpm_capacity_or_congestion_error(exc: BaseException | None) -> bool:
    """True when `exc` represents ZeroGPU quota exhaustion or queue/budget timeout
    congestion (Part 2 #4: Paid -> park; Free -> fail-fast with `worker_error_quota_exhausted`),
    as opposed to deterministic 5xx / bad-input errors (both tiers -> FAILED + 100% refund)."""
    if exc is None:
        return False
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(
            cur,
            (
                VoxCPMQuotaExhaustedError,
                VoxCPMSpacePopulationCongestionError,
                TimeoutError,
            ),
        ):
            return True
        low = str(cur).lower()
        if _quota_failure_kind(low) is not None:
            return True
        if (
            "queue timed out" in low
            or "zerogpu queue timeout" in low
            or "no gpu was available" in low
            or "total failover budget" in low
            or "quota exhausted" in low
        ):
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


def _ledger_proves_solvent_capacity(
    engine: Any = None,
    *,
    gate_s: Optional[float] = None,
) -> bool:
    """True iff the shared pool ledger is seeded (`metrics.seeded == True`) AND proves
    at least one solvent, non-cooling, uncapped token at `max(45.0, gate_s)` (and within
    `engine.hf_tokens` when those tokens are tracked in the seeded ledger).

    Unseeded ledgers (`tokens` empty) count as "no solvent proof" (`False`) so quota-only
    refusals fail fast unless the ledger positively demonstrates healthy pool capacity.
    """
    try:
        from app.services import hf_pool_ledger as _hf_ledger

        now = time.time()
        st = _hf_ledger.load_pool_state(now_ts=now)
        tokens_map = st.get("tokens") if isinstance(st, Mapping) else None
        if not tokens_map:
            return False
        eff_gate = max(45.0, float(gate_s or 45.0))
        if not _hf_ledger.has_solvent_token_at_gate(eff_gate, state=st, now_ts=now):
            return False
        if engine is not None:
            eng_tokens = [t for t in (getattr(engine, "hf_tokens", None) or []) if t]
            if eng_tokens and any(
                _hf_ledger.lookup_token_entry(st, tok)[1] is not None for tok in eng_tokens
            ):
                return bool(has_solvent_voxcpm_tokens(engine, gate_s=eff_gate))
        return True
    except Exception:
        return False


def is_voxcpm_free_congestion_error(
    exc: BaseException | None,
    engine: Any = None,
    *,
    req_gate_s: Optional[float] = None,
) -> bool:
    """True when a Free-tier synthesis failure is transient Space/queue/account-quota
    congestion eligible for `WAITING_CHOICE` parking:
    1. Pure timeout / queue-full / failover-budget cut (no quota markers): True.
    2. Space/account ZeroGPU quota refusal (`VoxCPMQuotaExhaustedError`, 402,
       `exceeded your free ZeroGPU quota`, `ZeroGPU runs limit`, or mixed quota+timeout):
       True iff the seeded pool ledger proves solvent capacity at `max(45.0, req_gate_s)`.
    """
    if exc is None:
        return False

    has_timeout_marker = bool(getattr(engine, "space_timeouts", None))
    saw_quota_marker = int(getattr(engine, "quota_refusals", 0) or 0) > 0
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, VoxCPMQuotaExhaustedError):
            saw_quota_marker = True
        elif isinstance(cur, TimeoutError):
            has_timeout_marker = True
        low = str(cur).lower()
        if _quota_failure_kind(low) is not None or "quota exhausted" in low:
            saw_quota_marker = True
        if (
            "timed out" in low
            or "timeout" in low
            or "no gpu was available" in low
            or "zerogpu queue timeout" in low
            or "total failover budget" in low
        ):
            has_timeout_marker = True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)

    if not has_timeout_marker and not saw_quota_marker:
        return False

    if saw_quota_marker:
        eff_gate = max(45.0, float(req_gate_s or 45.0))
        return _ledger_proves_solvent_capacity(engine, gate_s=eff_gate)

    return True


def has_solvent_voxcpm_tokens(engine: Any, *, gate_s: Optional[float] = None) -> bool:
    """True when at least one non-dead token remains solvent for a transient retry (Part 2 #3c)."""
    try:
        from app.services import hf_pool_ledger as _hf_ledger

        st = _hf_ledger.load_pool_state()
        now = time.time()
        tokens = list(getattr(engine, "hf_tokens", None) or get_available_hf_tokens())
        if not tokens:
            return not bool(st.get("tokens"))
        mem = getattr(engine, "job_memory", None)
        pin = getattr(engine, "pinned_space", None)
        gate = float(gate_s) if (gate_s is not None and gate_s > 0) else VoxCPMEngine._known_space_gate(pin, ledger_state=st)
        ceil_gate = float(gate) if (gate is not None and gate > 0) else float(_hf_ledger.DEFAULT_SPACE_GATE_S)
        for tok in tokens:
            if not tok:
                continue
            if _hf_ledger.is_token_auth_dead(tok, state=st, now_ts=now):
                continue
            if _hf_ledger.is_token_refusal_capped(tok, ceil_gate, state=st, now_ts=now):
                continue
            if mem is not None and (mem.token_dead(tok) or mem.token_refusal_capped(tok, ceil_gate)):
                continue
            bal = VoxCPMEngine._known_token_balance(tok, ledger_state=st)
            if bal is not None and (bal <= 0 or (gate is not None and gate > 0 and bal < gate)):
                continue
            return True
        return False
    except Exception:
        return True


_QUOTA_ERROR_MARKERS = ("zerogpu", "quota", "runs limit", "402", "payment required", "maximum allowed")
_GATE_REQUEST_RE = re.compile(r"\d+\s*s requested")


def _quota_failure_kind(error_text: str) -> Optional[str]:
    """Classify an error as a quota failure: "gate" for the per-space
    admission rejection (the space asked for more GPU-seconds than the
    token's account has left — space-specific, the account may still
    serve on a space requesting less), "dead" for account-level quota
    exhaustion, or None when the error is not quota-class."""
    text = str(error_text or "").lower()
    if "no gpu was available" in text or "zerogpu queue timeout" in text:
        return None
    if not any(marker in text for marker in _QUOTA_ERROR_MARKERS):
        return None
    if _GATE_REQUEST_RE.search(text):
        return "gate"
    return "dead"


_ADMISSION_REQUESTED_RE = re.compile(r"(\d+(?:\.\d+)?)\s*s requested")
_ADMISSION_LEFT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*s (?:left|remaining)")


def _parse_admission_refusal(error_text: str) -> Optional[tuple[float, float]]:
    """Batch DI: (seconds requested, seconds left) from an HF ZeroGPU
    admission refusal — production text is "You have exceeded your
    free ZeroGPU quota (94s requested vs. 65s left)". Returns None
    when the error carries no figures. The refusal text is the only
    runtime source of exact balances: Hugging Face exposes a
    read-only quota endpoint (the key-health checker polls it via
    huggingface_hub's get_zero_gpu_quota), but the engine cannot
    probe 30 accounts inside a segment's failover budget, so it
    learns from the refusals it already receives."""
    text = str(error_text or "")
    req = _ADMISSION_REQUESTED_RE.search(text)
    if req is None:
        return None
    left = _ADMISSION_LEFT_RE.search(text, req.end())
    if left is None:
        return None
    return float(req.group(1)), float(left.group(1))


def _job_token_key(token: Optional[str]) -> str:
    """Stable, non-reversible key for one caller identity in job memory."""
    if not token:
        return "anonymous"
    return _key_id(str(token))


class JobQuotaMemory:
    """Job-scoped quota memory (Batch AL), shared by every worker
    engine serving ONE job (e.g. the recap TTS pool).

    The pre-AL engine learned quota state only globally: a token whose
    account fell under a space's 180 s admission gate was deliberately
    NOT cooled down (the rejection is space-specific), so EVERY later
    segment re-walked that (space, token) pair and burned failover
    budget re-discovering the same refusal. This memory fixes the
    re-walk for the lifetime of one job:

    - ``record_gate(space, token)`` — the pair was refused at the
      space's admission gate; skip that PAIR for the rest of the job
      (the token may still work on other spaces).
    - ``record_dead_token(token)`` — the token's account quota is gone;
      skip the token on EVERY space for the rest of the job.

    Keys are token digests (never raw tokens). Thread-safe.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gate_pairs: set[tuple[str, str]] = set()
        self._dead_tokens: set[str] = set()
        self._quota_dead_spaces: set[str] = set()
        self._refused_gates: dict[str, float] = {}
        self._space_timeouts: dict[str, int] = {}
        self._quota_refusals: int = 0
        self._refusal_wall_s: float = 0.0
        self._ceiling_skips: int = 0
        self._max_fit_jumps: int = 0
        self._sub_gate_skips: int = 0
        self._adm_gates_s: list[float] = []
        self._observed_doors_s: list[float] = []
        self._refused_token_keys: set[str] = set()
        self._refusals_by_space: dict[str, int] = {}
        self._refusal_drift_deltas_s: list[float] = []
        self._truth_skip_debits: int = 0

    def gate_blocked(self, space_name: str, token: Optional[str]) -> bool:
        with self._lock:
            return (str(space_name), _job_token_key(token)) in self._gate_pairs

    def token_dead(self, token: Optional[str]) -> bool:
        with self._lock:
            return _job_token_key(token) in self._dead_tokens

    def token_refusal_capped(self, token: Optional[str], req_gate_s: Optional[float]) -> bool:
        if not token or req_gate_s is None:
            return False
        with self._lock:
            rg = self._refused_gates.get(_job_token_key(token))
            return rg is not None and float(req_gate_s) >= float(rg)

    def record_gate(self, space_name: str, token: Optional[str]) -> None:
        with self._lock:
            self._gate_pairs.add((str(space_name), _job_token_key(token)))

    def record_dead_token(self, token: Optional[str]) -> None:
        with self._lock:
            self._dead_tokens.add(_job_token_key(token))

    def space_quota_dead(self, space_name: Optional[str]) -> bool:
        if not space_name:
            return False
        with self._lock:
            return str(space_name).strip() in self._quota_dead_spaces

    def record_quota_dead_space(self, space_name: Optional[str]) -> None:
        sp = str(space_name or "").strip()
        if sp:
            with self._lock:
                self._quota_dead_spaces.add(sp)

    def record_refused_gate(
        self, token: Optional[str], gate_s: float, *, left_s: Optional[float] = None
    ) -> None:
        if not token or gate_s is None or float(gate_s) <= 0:
            return
        key = _job_token_key(token)
        g = round(float(gate_s), 2)
        with self._lock:
            prev = self._refused_gates.get(key)
            if prev is not None and left_s is not None and float(left_s) >= prev:
                self._refused_gates[key] = g
            else:
                self._refused_gates[key] = round(min(prev, g), 2) if prev is not None else g

    def record_refusal_drift_delta(self, delta_s: float) -> None:
        if delta_s is None:
            return
        with self._lock:
            self._refusal_drift_deltas_s.append(round(float(delta_s), 2))

    def record_truth_skip_debit(self, count: int = 1) -> None:
        with self._lock:
            self._truth_skip_debits += max(0, int(count))

    def record_quota_refusal(
        self,
        wall_s: float,
        *,
        token: Optional[str] = None,
        space_name: Optional[str] = None,
        has_token_arg: bool = False,
    ) -> None:
        with self._lock:
            self._quota_refusals += 1
            self._refusal_wall_s += max(0.0, float(wall_s or 0.0))
            if has_token_arg or token is not None:
                self._refused_token_keys.add(_job_token_key(token))
            if space_name:
                sp = str(space_name).strip()
                if sp:
                    self._refusals_by_space[sp] = int(self._refusals_by_space.get(sp, 0)) + 1

    def record_ceiling_skip(self, count: int = 1) -> None:
        with self._lock:
            self._ceiling_skips += max(0, int(count))

    def record_sub_gate_skip(self, count: int = 1) -> None:
        with self._lock:
            self._sub_gate_skips += max(0, int(count))

    def record_adm_gate(self, gate_s: float) -> None:
        if gate_s is None or float(gate_s) <= 0:
            return
        with self._lock:
            self._adm_gates_s.append(round(float(gate_s), 2))

    def record_observed_door(self, door_s: float) -> None:
        if door_s is None or float(door_s) <= 0:
            return
        with self._lock:
            self._observed_doors_s.append(round(float(door_s), 2))

    def record_max_fit_jump(self) -> None:
        with self._lock:
            self._max_fit_jumps += 1

    def telemetry_counters(self) -> dict[str, Any]:
        with self._lock:
            return {
                "quota_refusals": int(self._quota_refusals),
                "refusal_wall_s": round(self._refusal_wall_s, 2),
                "ceiling_skips": int(self._ceiling_skips),
                "max_fit_jumps": int(self._max_fit_jumps),
                "sub_gate_skips": int(self._sub_gate_skips),
                "adm_gates_s": list(self._adm_gates_s),
                "observed_doors_s": list(self._observed_doors_s),
                "refused_tokens": len(self._refused_token_keys),
                "refusals_by_space": dict(self._refusals_by_space),
                "refusal_drift_deltas_s": list(self._refusal_drift_deltas_s),
                "truth_skip_debits": int(self._truth_skip_debits),
            }

    def record_space_timeout(self, space_name: str) -> int:
        sp = str(space_name or "").strip()
        if not sp:
            return 0
        with self._lock:
            nxt = int(self._space_timeouts.get(sp, 0)) + 1
            self._space_timeouts[sp] = nxt
            return nxt

    def space_timeouts(self) -> dict[str, int]:
        with self._lock:
            return dict(self._space_timeouts)

    def snapshot(self) -> dict:
        with self._lock:
            out: dict[str, Any] = {
                "gate_pairs": sorted(f"{sp}::{tok}" for sp, tok in self._gate_pairs),
                "dead_tokens": sorted(self._dead_tokens),
            }
            if self._refused_gates:
                out["refused_gates"] = dict(self._refused_gates)
            if self._space_timeouts:
                out["space_timeouts"] = dict(self._space_timeouts)
            if (
                self._quota_refusals
                or self._ceiling_skips
                or self._max_fit_jumps
                or self._sub_gate_skips
                or self._refusal_drift_deltas_s
                or self._truth_skip_debits
            ):
                out["quota_refusals"] = self._quota_refusals
                out["refusal_wall_s"] = round(self._refusal_wall_s, 2)
                out["ceiling_skips"] = self._ceiling_skips
                out["max_fit_jumps"] = self._max_fit_jumps
                out["sub_gate_skips"] = self._sub_gate_skips
                out["adm_gates_s"] = list(self._adm_gates_s)
                out["observed_doors_s"] = list(self._observed_doors_s)
                out["refused_tokens"] = len(self._refused_token_keys)
                out["refusals_by_space"] = dict(self._refusals_by_space)
                out["refusal_drift_deltas_s"] = list(self._refusal_drift_deltas_s)
                out["truth_skip_debits"] = int(self._truth_skip_debits)
            return out


class JobSpacePin:
    """Job-scoped Space pin shared across worker slots (Part 2 #3 & Part 4 #2).

    Pins the first VoxCPM2 Space that succeeds for the job, and allows at most
    ONE controlled re-pin to an alternate v2 Space if every solvent token on the
    pinned Space fails.
    """

    def __init__(self, initial_space: Optional[str] = None) -> None:
        self._lock = threading.Lock()
        self._pinned_space: Optional[str] = initial_space
        self._repin_used: bool = False
        self._space_family_switched: bool = False

    @property
    def pinned_space(self) -> Optional[str]:
        with self._lock:
            return self._pinned_space

    @pinned_space.setter
    def pinned_space(self, value: Optional[str]) -> None:
        with self._lock:
            self._pinned_space = str(value) if value else None

    @property
    def repin_used(self) -> bool:
        with self._lock:
            return self._repin_used

    @repin_used.setter
    def repin_used(self, value: bool) -> None:
        with self._lock:
            self._repin_used = bool(value)

    @property
    def space_family_switched(self) -> bool:
        with self._lock:
            return self._space_family_switched

    @space_family_switched.setter
    def space_family_switched(self, value: bool) -> None:
        with self._lock:
            self._space_family_switched = bool(value)

    def pin_if_unset(self, space_name: str) -> bool:
        with self._lock:
            if self._pinned_space is None and space_name:
                self._pinned_space = str(space_name)
                return True
            return False

    def reset(self) -> None:
        with self._lock:
            self._pinned_space = None
            self._repin_used = False
            self._space_family_switched = False


def _cancel_gradio_job(job: Any) -> bool:
    """Best-effort cancel of a timed-out Gradio job so it cannot later enter the GPU
    and silently burn the caller token while the worker retries elsewhere (Part 4 #1)."""
    cancel_fn = getattr(job, "cancel", None)
    if callable(cancel_fn):
        try:
            cancel_fn()
            return True
        except Exception as exc:
            logger.debug("VoxCPM Gradio job.cancel() error ignored: %s", exc)
    return False


def mask_hf_token(tok: Optional[str]) -> str:
    """Non-reversible HF token identifier for logging.

    Audit fix G: this used to return first-7/last-4 fragments of the
    token itself; it now returns the shared key_rotation digest so no
    part of a real token ever reaches the logs.
    """
    if not tok:
        return "anonymous"
    t = tok.strip()
    if not t:
        return "anonymous"
    return f"hf#{_key_id(t)}"


def _resolve_result_path(result: Any) -> Optional[str]:
    """Safely extract local file path from gradio_client result."""
    if result is None:
        return None
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        return result.get("path") or result.get("url")
    if isinstance(result, (list, tuple)) and len(result) > 0:
        first = result[0]
        if isinstance(first, str):
            return first
        if isinstance(first, dict):
            return first.get("path") or first.get("url")
    path_attr = getattr(result, "path", None)
    if path_attr:
        return str(path_attr)
    return None


def _resolve_result_and_gpu_seconds(raw_result: Any) -> tuple[Optional[str], Optional[float]]:
    """Extract `(result_path, gpu_s)` from `g_job.result()` without breaking on bare `str` or 1-tuple skew."""
    path = _resolve_result_path(raw_result)
    gpu_s: Optional[float] = None
    if (
        isinstance(raw_result, (list, tuple))
        and len(raw_result) >= 2
        and not isinstance(raw_result[1], bool)
        and isinstance(raw_result[1], (int, float))
        and math.isfinite(raw_result[1])
        and raw_result[1] >= 0
    ):
        gpu_s = float(raw_result[1])
    return path, gpu_s


def get_available_hf_tokens() -> List[str]:
    """Discover configured Hugging Face tokens for the single shared caller pool.

    Round 15 Part F: all configured tokens across HF_TOKEN, HUGGINGFACE_TOKEN,
    HF_TOKENS, and HF_RESERVE_TOKENS are merged and deduplicated into ONE pool
    for every tier (free, purchased, admin). There is no paid-only reserve.
    """
    tokens: List[str] = []
    # 1. Environment variables (includes former HF_RESERVE_TOKENS merged into the general pool)
    for env_var in ("HF_TOKEN", "HUGGINGFACE_TOKEN", "HF_TOKENS", "HF_RESERVE_TOKENS"):
        val = os.getenv(env_var, "").strip()
        if val:
            for part in re.split(r"[,;\s\n]+", val):
                tok = part.strip().strip("'\"")
                if tok and tok.startswith("hf_") and tok not in tokens:
                    tokens.append(tok)

    # 2. Config settings (.env via pydantic)
    try:
        from app.config import settings
        for val in (getattr(settings, "hf_token", None), getattr(settings, "hf_tokens", None)):
            if val:
                for part in re.split(r"[,;\s\n]+", str(val)):
                    tok = part.strip().strip("'\"")
                    if tok and tok.startswith("hf_") and tok not in tokens:
                        tokens.append(tok)
    except Exception:
        pass

    return tokens


def master_voxcpm_audio(
    input_wav: Path | str,
    output_wav: Path | str,
    *,
    speed: float | str | None = DEFAULT_SPEED,
    preset_voice: Optional[str] = None,
    ffmpeg_bin: Optional[str] = None,
) -> Path:
    """Studio Broadcast Audio Mastering via FFmpeg (44.1 kHz mono PCM 16-bit WAV).

    Applies ``atempo`` from ``speed`` plus the broadcast mastering chain once
    (per-chunk in non-chunked mode, or once post-stitch in multi-chunk clone mode).
    """
    src_path = Path(input_wav)
    out_path = Path(output_wav).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tempo_val = resolve_speed_tempo(speed)

    converted_cleanly = False
    ff = ffmpeg_bin or shutil.which("ffmpeg") or r"C:\ffmpeg\bin\ffmpeg.exe"
    if ff and src_path.is_file() and src_path.stat().st_size > 1000:
        import subprocess

        # Safe temporary target when mastering in-place (src_path == out_path)
        same_file = src_path.resolve() == out_path
        target_out = out_path.with_name(f"{out_path.stem}.master_tmp.wav") if same_file else out_path

        atempo_prefix = f"atempo={tempo_val:.3f}," if abs(tempo_val - 1.0) > 0.01 else ""
        af_master_primary = (
            f"{atempo_prefix}"
            "highpass=f=75,"
            "afftdn=nr=10:nf=-50:tn=1,"
            "deesser=i=0.5:m=0.5:f=0.5:s=o,"
            "equalizer=f=7200:width_type=q:w=2:g=-3.5,"
            "lowpass=f=9500,"
            "loudnorm=I=-15:TP=-1.0:LRA=7"
        )
        af_master_fallback = (
            f"{atempo_prefix}"
            "highpass=f=75,"
            "deesser=i=0.5:m=0.5:f=0.5:s=o,"
            "equalizer=f=7200:width_type=q:w=2:g=-3.5,"
            "lowpass=f=9500,"
            "acompressor=threshold=-18dB:ratio=2.2:attack=20:release=120:makeup=1.2,"
            "alimiter=limit=0.92"
        )
        af_candidates = [af_master_primary, af_master_fallback]
        if preset_voice:
            try:
                from app.services.curated_voices import persona_mastering_filter

                _persona_chain = persona_mastering_filter(preset_voice)
            except Exception:
                _persona_chain = None
            if _persona_chain:
                af_candidates.insert(
                    0,
                    f"aresample=44100,{atempo_prefix}{_persona_chain}",
                )
        try:
            for af_candidate in af_candidates:
                try:
                    cmd = [
                        ff, "-y", "-hide_banner", "-loglevel", "error",
                        "-protocol_whitelist", "file,pipe",
                        "-i", str(src_path),
                        "-af", af_candidate,
                        "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le",
                        str(target_out),
                    ]
                    subprocess.run(cmd, check=True, capture_output=True, timeout=180)
                    if target_out.is_file() and target_out.stat().st_size > 1000:
                        if same_file:
                            shutil.move(str(target_out), str(out_path))
                        converted_cleanly = True
                        break
                except Exception as e_ffmpeg:
                    logger.debug("FFmpeg mastering attempt failed: %s", e_ffmpeg)
        finally:
            if same_file:
                target_out.unlink(missing_ok=True)

    if not converted_cleanly and src_path.resolve() != out_path:
        shutil.copy2(src_path, out_path)
    return out_path


def _apply_fast_atempo_only(
    src_wav: Path,
    dst_wav: Path,
    *,
    speed: float | str | None = DEFAULT_SPEED,
    ffmpeg_bin: Optional[str] = None,
) -> Path:
    """Apply fast speed scaling only (no afftdn/loudnorm) for batch skip_mastering=True segments."""
    src_path = Path(src_wav)
    out_path = Path(dst_wav).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tempo_val = resolve_speed_tempo(speed)
    if abs(tempo_val - 1.0) <= 0.01:
        if src_path.resolve() != out_path:
            shutil.copy2(src_path, out_path)
        return out_path
    ff = ffmpeg_bin or shutil.which("ffmpeg")
    if not ff:
        if src_path.resolve() != out_path:
            shutil.copy2(src_path, out_path)
        return out_path
    import subprocess

    same_file = src_path.resolve() == out_path
    target_out = out_path.with_name(f"{out_path.stem}.tempo_tmp.wav") if same_file else out_path
    try:
        cmd = [
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "file,pipe",
            "-i", str(src_path),
            "-af", f"atempo={tempo_val:.3f}",
            "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le",
            str(target_out),
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
        if target_out.is_file() and target_out.stat().st_size > 1000:
            if same_file:
                shutil.move(str(target_out), str(out_path))
            return out_path
    except Exception as e_tempo:
        logger.debug("FFmpeg batch atempo fallback copy: %s", e_tempo)
    finally:
        if same_file:
            target_out.unlink(missing_ok=True)
    if src_path.resolve() != out_path:
        shutil.copy2(src_path, out_path)
    return out_path


def get_configured_spaces() -> List[str]:
    """Get list of candidate Hugging Face spaces for load balancing and redundancy."""
    spaces: List[str] = []
    custom_spaces = os.getenv("VOXCPM_SPACES", "").strip()
    if custom_spaces:
        for part in re.split(r"[,;\s\n]+", custom_spaces):
            sp = part.strip().strip("'\"")
            if sp and not is_voxcpm_v1_space(sp) and sp not in spaces:
                spaces.append(sp)

    single_url = os.getenv("VOXCPM_SPACE_URL", "").strip() or os.getenv("VOXCPM_API_URL", "").strip()
    if single_url and not is_voxcpm_v1_space(single_url) and single_url not in spaces:
        spaces.insert(0, single_url)

    for sp in DEFAULT_VOXCPM_SPACES:
        if sp not in spaces and not is_voxcpm_v1_space(sp):
            spaces.append(sp)

    return spaces


class VoxCPMEngine:
    """
    High-level client for VoxCPM 2 speech synthesis and voice cloning.
    Connects to Hugging Face Spaces with Multi-Token Pool & Rotation, Multi-Space redundancy,
    real-time Queue ETA tracking, and studio broadcast audio mastering.
    """
    _clients: dict[str, Any] = {}
    _last_init_times: dict[str, float] = {}
    _token_cooldowns: dict[str, float] = {}
    _token_rr_counter: int = 0
    # Batch AT (AT-5): per-bind-slot rotation counters. A bound pool
    # worker (recap TTS slot N) used to restart at token N on EVERY
    # call, so the first few pool accounts absorbed nearly all
    # synthesis starts (production Window A: only 3 distinct tokens
    # across the window's attempts). The counter for a slot advances
    # on every call made with that bind index — shared across engine
    # instances and jobs, guarded by _lock — so consecutive calls
    # from the same slot start at different tokens.
    _token_bind_rr_counters: dict[int, int] = {}
    _lock = threading.Lock()
    # Batch DI: last-known ZeroGPU balances (seconds of quota left)
    # per token, plus the admission price last seen per space and
    # overall. Process-level, like the cooldowns: every engine in the
    # process shares what any walk learned. Balances are learned from
    # admission-refusal texts (exact figures) and from successful
    # calls (a success proves the balance covered that space's
    # price); see _parse_admission_refusal. Keyed by raw token, same
    # as _token_cooldowns; never persisted or logged.
    _token_balances: dict[str, float] = {}
    _space_admission_prices: dict[str, float] = {}
    _last_admission_price: Optional[float] = None

    @classmethod
    def _record_admission_refusal(
        cls,
        space_name: str,
        token: Optional[str],
        requested: float,
        left: float,
        *,
        update_space_gate: bool = True,
        session_mode: bool = False,
        session_chars: Optional[int] = None,
        error_text: Optional[str] = None,
        drift_out: Optional[List[float]] = None,
    ) -> Optional[dict]:
        """Learn from a refusal — exact balance (`left`), legacy space gate (`requested`),
        and qualified session space floor, persisting through `aj_hf:pool_state` (Part 5 & Part 6)."""
        clean_left = round(max(0.0, float(left)), 2)
        with cls._lock:
            if update_space_gate:
                cls._space_admission_prices[str(space_name)] = float(requested)
                cls._last_admission_price = float(requested)
            if token:
                cls._token_balances[str(token)] = clean_left
        try:
            from app.services import hf_pool_ledger as _hf_ledger

            return _hf_ledger.record_admission_refusal(
                space_name,
                token,
                requested,
                left,
                update_space_gate=update_space_gate,
                session_mode=session_mode,
                session_chars=session_chars,
                error_text=error_text,
                drift_out=drift_out,
            )
        except Exception:
            return None

    @classmethod
    def _record_success_balance(
        cls,
        space_name: str,
        token: Optional[str],
        *,
        debit_s: Optional[float] = None,
        attempt_started_ts: Optional[float] = None,
    ) -> bool:
        """Debit the space's gate (or explicit `debit_s`) from the token's balance in memory and `aj_hf:pool_state`.
        Returns True iff the debit was skipped by the Part 7 truth-timestamp causality guard."""
        if not token:
            return False
        if is_cpu_demo_space(space_name) or (debit_s is not None and float(debit_s) == 0.0):
            return False
        price = (
            float(debit_s)
            if (debit_s is not None and debit_s > 0)
            else cls._space_admission_prices.get(str(space_name))
        )
        skipped_box: List[bool] = []
        updated_st: Optional[dict] = None
        try:
            from app.services import hf_pool_ledger as _hf_ledger

            updated_st = _hf_ledger.record_success_debit(
                space_name,
                token,
                debit_s=price,
                attempt_started_ts=attempt_started_ts,
                skipped_out=skipped_box,
            )
        except Exception:
            updated_st = None

        key = str(token)
        if skipped_box:
            if isinstance(updated_st, dict):
                try:
                    from app.services import hf_pool_ledger as _hf_ledger

                    rem = _hf_ledger.get_token_remaining_s(token, state=updated_st)
                    if rem is not None:
                        with cls._lock:
                            cls._token_balances[key] = float(rem)
                except Exception:
                    pass
            return True

        with cls._lock:
            if price is not None:
                known = cls._token_balances.get(key)
                if known is None:
                    cls._token_balances[key] = float(price)
                else:
                    cls._token_balances[key] = max(0.0, known - float(price))
        return False

    @classmethod
    def _record_failure_balance(
        cls,
        space_name: str,
        token: Optional[str],
        debit_s: float,
        *,
        attempt_started_ts: Optional[float] = None,
    ) -> bool:
        """Method 2: debit an estimated failure GPU spend from `token` in memory and `aj_hf:pool_state`.
        Returns True iff skipped by the Part 7 truth-timestamp causality guard."""
        if not token or debit_s is None or float(debit_s) <= 0.0 or is_cpu_demo_space(space_name):
            return False
        skipped_box: List[bool] = []
        updated_st: Optional[dict] = None
        try:
            from app.services import hf_pool_ledger as _hf_ledger

            updated_st = _hf_ledger.record_failure_debit(
                space_name,
                token,
                float(debit_s),
                attempt_started_ts=attempt_started_ts,
                skipped_out=skipped_box,
            )
        except Exception:
            updated_st = None

        key = str(token)
        if skipped_box:
            if isinstance(updated_st, dict):
                try:
                    from app.services import hf_pool_ledger as _hf_ledger

                    rem = _hf_ledger.get_token_remaining_s(token, state=updated_st)
                    if rem is not None:
                        with cls._lock:
                            cls._token_balances[key] = float(rem)
                except Exception:
                    pass
            return True

        with cls._lock:
            synced = False
            if isinstance(updated_st, dict):
                try:
                    from app.services import hf_pool_ledger as _hf_ledger

                    rem = _hf_ledger.get_token_remaining_s(token, state=updated_st)
                    if rem is not None:
                        cls._token_balances[key] = float(rem)
                        synced = True
                except Exception:
                    synced = False
            if not synced:
                known = cls._token_balances.get(key)
                if known is not None:
                    cls._token_balances[key] = max(0.0, known - float(debit_s))
        return False

    @classmethod
    def _known_token_balance(
        cls, token: Optional[str], *, ledger_state: Optional[dict] = None
    ) -> Optional[float]:
        if not token:
            return None
        if ledger_state:
            try:
                from app.services import hf_pool_ledger as _hf_ledger

                rem = _hf_ledger.get_token_remaining_s(token, state=ledger_state)
                if rem is not None:
                    return float(rem)
            except Exception:
                pass
        bal = cls._token_balances.get(str(token))
        return float(bal) if bal is not None else None

    @classmethod
    def _known_space_gate(
        cls, space_name: Optional[str] = None, *, ledger_state: Optional[dict] = None
    ) -> Optional[float]:
        if space_name:
            if ledger_state and isinstance(ledger_state.get("space_gates"), dict):
                gates = ledger_state["space_gates"]
                if str(space_name) in gates:
                    try:
                        g = float(gates[str(space_name)])
                        if g > 0:
                            return g
                    except (TypeError, ValueError):
                        pass
            if str(space_name) in cls._space_admission_prices:
                return float(cls._space_admission_prices[str(space_name)])
            return None
        if ledger_state and isinstance(ledger_state.get("space_gates"), dict):
            gates = ledger_state["space_gates"]
            if gates:
                vals = [float(v) for v in gates.values() if isinstance(v, (int, float)) and float(v) > 0]
                if vals:
                    return min(vals)
        return cls._last_admission_price

    @classmethod
    def _balance_sort_key(
        cls,
        token: Optional[str],
        *,
        gate: Optional[float] = None,
        ledger_state: Optional[dict] = None,
    ) -> tuple[int, float]:
        """Part 6 (#1) Best-Fit token walk order: (tier, +balance).
        Tier 0 = known solvent (`balance >= gate`, SMALLEST sufficient balance first
        so tail balances drain completely while full 300 s tokens stay intact for long units),
        Tier 1 = balance unknown, Tier 2 = known sub-gate (`balance < gate`; filtered out
        before walking so sub-gate tokens are never attempted)."""
        if not token:
            return (1, 0.0)
        bal = cls._known_token_balance(token, ledger_state=ledger_state)
        if bal is None:
            return (1, 0.0)
        eff_gate = gate if gate is not None else cls._known_space_gate(None, ledger_state=ledger_state)
        if bal <= 0 or (eff_gate is not None and bal < eff_gate):
            return (2, -bal)
        bucket_w = int(TOKEN_BALANCE_BUCKET_SECONDS)
        bucket_floor = float((int(bal) // bucket_w) * bucket_w)
        return (0, bucket_floor)

    # Round 15 Part F (owner direction 2026-11-23): SINGLE-POOL RULE.
    # The paid-only HF token reserve (Batch DP / DR) is permanently retired.
    # Every configured token — all tokens in HF_TOKENS plus any token still
    # listed in HF_RESERVE_TOKENS — is merged into ONE general caller pool
    # (get_available_hf_tokens) available equally to all tiers (free,
    # purchased, admin). Do NOT reintroduce tier-based token gating here.
    # Batch AJ (M12): cooldown persistence backstop. The in-memory
    # dict above stays keyed by raw token (existing behaviour/tests),
    # but the PERSISTED form — BotSetting key "aj_hf:cooldowns" via
    # key_rotation's sync store — is keyed by token DIGEST only, so no
    # raw token ever reaches the database. A fresh process maps the
    # digests back onto its currently configured tokens on first use.
    _cooldowns_restored: bool = False
    _cooldown_persist_timer: Any = None
    _HF_COOLDOWN_STORE_KEY = "aj_hf:cooldowns"

    @classmethod
    def export_cooldown_state(cls) -> dict:
        """Digest-keyed snapshot of live token cooldowns (JSON-safe)."""
        now = time.time()
        return {
            "v": 1,
            "cooldowns": {
                _key_id(tok): float(until)
                for tok, until in cls._token_cooldowns.items()
                if tok and until > now
            },
        }

    @classmethod
    def import_cooldown_state(cls, state: Any, tokens: Any = None) -> int:
        """Restore a digest-keyed snapshot onto `tokens`. Returns count."""
        if not isinstance(state, dict):
            return 0
        raw = state.get("cooldowns") or {}
        if not isinstance(raw, dict):
            return 0
        pool = list(tokens) if tokens is not None else get_available_hf_tokens()
        by_digest = {_key_id(tok): tok for tok in pool if tok}
        now = time.time()
        restored = 0
        for digest, until in raw.items():
            tok = by_digest.get(str(digest))
            try:
                expiry = float(until)
            except (TypeError, ValueError):
                continue
            if tok is not None and expiry > now:
                cls._token_cooldowns[tok] = expiry
                restored += 1
        return restored

    @classmethod
    def persist_cooldowns_now(cls) -> bool:
        """Write the cooldown snapshot to the BotSetting store."""
        try:
            from app.services.key_rotation import botsetting_sync_write

            return botsetting_sync_write(
                cls._HF_COOLDOWN_STORE_KEY, json.dumps(cls.export_cooldown_state())
            )
        except Exception:
            return False

    @classmethod
    def load_cooldowns_from_store(cls, tokens: Any = None) -> bool:
        """Read + apply the persisted snapshot. True when one existed."""
        try:
            from app.services.key_rotation import botsetting_sync_read

            raw = botsetting_sync_read(cls._HF_COOLDOWN_STORE_KEY)
            if not raw:
                return False
            cls.import_cooldown_state(json.loads(raw), tokens=tokens)
            return True
        except Exception:
            return False

    @classmethod
    def _ensure_cooldowns_restored(cls, tokens: Any = None) -> dict:
        """Reload shared `aj_hf:pool_state` on its 30 s TTL (replacing the old
        one-shot boot restore that caused cross-process blindness — Part 5 #1)."""
        if not cls._cooldowns_restored:
            cls._cooldowns_restored = True
            cls.load_cooldowns_from_store(tokens=tokens)
        try:
            from app.services import hf_pool_ledger as _hf_ledger

            return _hf_ledger.load_pool_state()
        except Exception:
            return {}

    @classmethod
    def _schedule_cooldown_persist(cls) -> None:
        try:
            timer = cls._cooldown_persist_timer
            if timer is not None:
                timer.cancel()
            timer = threading.Timer(2.0, cls.persist_cooldowns_now)
            timer.daemon = True
            cls._cooldown_persist_timer = timer
            timer.start()
        except Exception:
            pass

    def __init__(
        self,
        space_name: Optional[str] = None,
        work_dir: Optional[Path | str] = None,
        log_fn: Optional[Callable[[str], None]] = None,
        job_memory: Optional[JobQuotaMemory] = None,
        token_bind_index: Optional[int] = None,
        pin_space: Optional[bool] = None,
        space_pin: Optional[JobSpacePin] = None,
        spaces: Optional[List[str]] = None,
        hf_tokens: Optional[List[str]] = None,
        preferred_token: Optional[str] = None,
        seed: Optional[int] = None,
    ):
        raw_spaces = list(spaces) if spaces is not None else get_configured_spaces()
        self.spaces = [
            sp
            for sp in raw_spaces
            if sp and not is_voxcpm_v1_space(sp) and not is_cpu_demo_space(sp)
        ]
        if (
            space_name
            and not is_voxcpm_v1_space(space_name)
            and not is_cpu_demo_space(space_name)
            and space_name not in self.spaces
        ):
            self.spaces.insert(0, space_name)
        self.primary_space = self.spaces[0] if self.spaces else ""
        self.hf_tokens = list(hf_tokens) if hf_tokens is not None else get_available_hf_tokens()
        self.work_dir = Path(work_dir) if work_dir else Path(os.environ.get("TEMP", ".")) / "voxcpm_cache"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.log_fn = log_fn
        # Batch AL: quota learning scoped to one job, shared across the
        # job's worker engines; a standalone engine gets a private one.
        self.job_memory = job_memory if job_memory is not None else JobQuotaMemory()
        # Batch AL: parallel-pool workers bind to a starting token so
        # concurrent syntheses do not all queue on the same account.
        self.token_bind_index = token_bind_index
        # Prosody Phase 1 + HF Pool Phase 1: per-job space pinning, optionally shared
        # across worker slots via `space_pin` (Part 4 #2).
        self.space_pin: JobSpacePin = space_pin if space_pin is not None else JobSpacePin()
        self.pin_space_enabled: bool = (
            True if space_pin is not None else ((token_bind_index is None) if pin_space is None else bool(pin_space))
        )
        # GPU tier (RunPod Serverless) per-job telemetry & runaway cap.
        self.gpu_slice_calls_made: int = 0
        self.gpu_slice_call_cap: Optional[int] = None
        self.gpu_slices_completed: int = 0
        self.gpu_execution_s_total: float = 0.0
        self.gpu_delay_s_total: float = 0.0
        self.gpu_queue_wait_s_total: float = 0.0
        self.gpu_pure_queue_wait_s_total: float = 0.0
        self.gpu_reported_s_total: float = 0.0
        self.gpu_cold_start_s_total: float = 0.0
        self.gpu_first_slice_delay_s: Optional[float] = None
        self.gpu_seen_cold_workers: set[str] = set()
        self.gpu_cold_grants_used: int = 0
        self.gpu_last_queue_limit_s: float = 0.0
        self.gpu_last_rem_valve_s: float = 0.0
        self.gpu_last_claim_wait_s: float = 0.0
        self.gpu_last_failing_wait_s: float = 0.0
        self.gpu_last_health_init: int = 0
        # Home-key preference + deterministic Space seed (dark by default)
        self.preferred_token: Optional[str] = str(preferred_token).strip() if preferred_token else None
        self.preferred_token_refused: bool = False
        self.seed: Optional[int] = int(seed) if seed is not None else None

    @property
    def pinned_space(self) -> Optional[str]:
        return self.space_pin.pinned_space

    @pinned_space.setter
    def pinned_space(self, value: Optional[str]) -> None:
        self.space_pin.pinned_space = value

    @property
    def space_family_switched(self) -> bool:
        return self.space_pin.space_family_switched

    @space_family_switched.setter
    def space_family_switched(self, value: bool) -> None:
        self.space_pin.space_family_switched = value

    def reset_pinned_space(self) -> None:
        """Clear per-job pinned Space state between jobs."""
        self.space_pin.reset()

    @property
    def space_timeouts(self) -> dict[str, int]:
        """Part C4: per-job Space timeout counts accumulated across this engine's walks."""
        mem = self.job_memory
        return mem.space_timeouts() if mem is not None else {}

    @property
    def quota_refusals(self) -> int:
        """Part Q4.1: per-job ZeroGPU quota refusal count."""
        mem = self.job_memory
        return int(mem.telemetry_counters()["quota_refusals"]) if mem is not None else 0

    @property
    def refusal_wall_s(self) -> float:
        """Part Q4.1: per-job wall-clock seconds burned on refused pairs."""
        mem = self.job_memory
        return float(mem.telemetry_counters()["refusal_wall_s"]) if mem is not None else 0.0

    @property
    def ceiling_skips(self) -> int:
        """Part Q4.1: per-job count of refusal-ceiling token skips."""
        mem = self.job_memory
        return int(mem.telemetry_counters()["ceiling_skips"]) if mem is not None else 0

    @property
    def max_fit_jumps(self) -> int:
        """Part Q4.1: per-job count of walks jumping from Best-Fit tail to Max-Fit head."""
        mem = self.job_memory
        return int(mem.telemetry_counters()["max_fit_jumps"]) if mem is not None else 0

    @property
    def sub_gate_skips(self) -> int:
        """2026-11-27 Part 6: per-job count of pairs skipped by `known_balance < known_door_s`."""
        mem = self.job_memory
        return int(mem.telemetry_counters()["sub_gate_skips"]) if mem is not None else 0

    @property
    def adm_gates_s(self) -> list[float]:
        """2026-11-27 Part 6: admission gate(s) computed per walk in this job."""
        mem = self.job_memory
        return list(mem.telemetry_counters()["adm_gates_s"]) if mem is not None else []

    @property
    def observed_doors_s(self) -> list[float]:
        """2026-11-27 Part 6: HF door `requested_s` values parsed from refusals in this job."""
        mem = self.job_memory
        return list(mem.telemetry_counters()["observed_doors_s"]) if mem is not None else []

    @property
    def refused_tokens(self) -> int:
        """2026-11-27 Part 6: count of distinct token digests refused in this job."""
        mem = self.job_memory
        return int(mem.telemetry_counters()["refused_tokens"]) if mem is not None else 0

    @property
    def refusals_by_space(self) -> dict[str, int]:
        """2026-11-27 Part 6: per-Space quota refusal counts in this job."""
        mem = self.job_memory
        return dict(mem.telemetry_counters()["refusals_by_space"]) if mem is not None else {}

    @property
    def refusal_drift_deltas_s(self) -> list[float]:
        """Round 1 Part 6: signed `existing_rem - clean_left` deltas observed on numeric refusals."""
        mem = self.job_memory
        return list(mem.telemetry_counters()["refusal_drift_deltas_s"]) if mem is not None else []

    @property
    def truth_skip_debits(self) -> int:
        """Round 1 Part 7: count of post-attempt debits skipped due to mid-flight truth overwrite."""
        mem = self.job_memory
        return int(mem.telemetry_counters()["truth_skip_debits"]) if mem is not None else 0

    def _log(self, msg: str) -> None:
        logger.info(msg)
        if self.log_fn:
            try:
                self.log_fn(msg)
            except Exception:
                pass

    def _pair_blocked_by_job(
        self, space_name: str, token: Optional[str], req_gate_s: Optional[float] = None
    ) -> bool:
        """True when this job's quota memory has ruled the pair out:
        the token is quota-dead (every space), this exact (space, token) pair was refused
        at the admission gate, or `req_gate_s` meets/exceeds the token's refused ceiling."""
        mem = self.job_memory
        if mem is None:
            return False
        return (
            mem.token_dead(token)
            or mem.gate_blocked(space_name, token)
            or (req_gate_s is not None and mem.token_refusal_capped(token, req_gate_s))
        )

    def _adapt_reference_for_clone(self, ref_path: Path) -> Path:
        """Batch BU: return the reference path this call should use.

        Probes the reference once; when it exceeds the VoxCPM Space
        cap (REFERENCE_MAX_SECONDS) the clone runs from a trimmed
        copy holding its first REFERENCE_TRIM_SECONDS, written into
        the engine work dir — the job-scoped temp dir the caller
        already owns, so the copy dies with the job's existing temp
        lifecycle. The outcome is published on
        ``last_reference_trimmed`` (+ the two duration fields) for
        the caller's honesty surfaces, mirroring last_fallback_used.

        Never raises and never blocks a working job: an unprobeable
        reference, a failed trim, or any unexpected error returns the
        ORIGINAL path and leaves the flags unset — byte-identical to
        pre-BU behaviour. References at/under the cap (including every
        curated persona sample) are returned untouched.
        """
        try:
            duration = _probe_reference_duration_seconds(ref_path)
            if duration is None or duration <= REFERENCE_MAX_SECONDS:
                return ref_path
            stat = ref_path.stat()
            digest = hashlib.sha256(
                f"{ref_path.resolve()}|{stat.st_size}|{int(stat.st_mtime)}".encode("utf-8")
            ).hexdigest()[:16]
            trimmed = self.work_dir / f"ref_trim_{digest}.wav"
            if not (trimmed.is_file() and trimmed.stat().st_size > 0):
                if not _trim_reference_audio(ref_path, trimmed, REFERENCE_TRIM_SECONDS):
                    logger.warning(
                        "VoxCPM reference trim failed for %s (%.1fs) — using the original reference",
                        ref_path.name, duration,
                    )
                    return ref_path
            self.last_reference_trimmed = True
            self.last_reference_original_seconds = round(duration, 1)
            self.last_reference_trimmed_seconds = REFERENCE_TRIM_SECONDS
            self._log(
                f"✂️ VoxCPM 2 Reference Audio trimmed: {duration:.1f}s exceeds the "
                f"{REFERENCE_MAX_SECONDS:.0f}s Space limit — cloning from its first "
                f"{REFERENCE_TRIM_SECONDS:.0f}s ({trimmed.name})"
            )
            return trimmed
        except Exception as exc:
            logger.warning(
                "VoxCPM reference trim check failed (%s) — using the original reference", exc
            )
            return ref_path

    @classmethod
    def get_client(cls, space_name: str, hf_token: Optional[str] = None) -> Any:
        """Get or initialize cached Gradio client for a specific space and HF token."""
        now = time.time()
        cache_key = f"{space_name}::{hf_token or 'anon'}"

        last_time = cls._last_init_times.get(cache_key, 0.0)
        client = cls._clients.get(cache_key)

        if client is None or (now - last_time > 1800):
            try:
                from gradio_client import Client
                tok_info = f" with HF_TOKEN ({mask_hf_token(hf_token)})" if hf_token else " (anonymous)"
                logger.info("Connecting to VoxCPM 2 Space: %s%s...", space_name, tok_info)
                client = Client(space_name, token=hf_token)
                cls._clients[cache_key] = client
                cls._last_init_times[cache_key] = now
            except Exception as e:
                logger.error("Failed to connect to VoxCPM 2 Space %s: %s", space_name, e)
                cls._clients.pop(cache_key, None)
                raise
        return client

    def _prepare_gpu_synthesis_inputs(
        self,
        *,
        control_instruction: str,
        reference_wav: Optional[Path | str],
        prompt_text: str,
        preset_voice: Optional[str],
        tier: str,
        eff_ref_only: bool,
        gpu_route_ctx: Any = None,
        gpu_slice_ordinal: Any = None,
    ) -> dict[str, Any]:
        """Validate GPU tier/caps/valve budget and resolve reference + conditioning once."""
        from app.services import gpu_runpod as _gpu_mod

        if str(tier or "free").strip().lower() != "paid":
            raise ValueError("VoxCPM GPU route is forbidden for non-paid tiers.")

        chk = _gpu_mod.midjob_route_allowed(gpu_route_ctx)
        if not chk.allowed:
            raise _gpu_mod.GpuUnavailableError(
                f"killswitch_{chk.reason}", "route disabled before slice"
            )

        with self._lock:
            calls_made = int(self.gpu_slice_calls_made)
            slices_done = int(self.gpu_slices_completed)
            pure_q_wait_total = float(self.gpu_pure_queue_wait_s_total)
            cold_grants_used = int(self.gpu_cold_grants_used)

        if self.gpu_slice_call_cap is not None and calls_made >= self.gpu_slice_call_cap:
            raise _gpu_mod.GpuUnavailableError(
                "slice_call_cap", "per-job GPU slice call cap reached"
            )

        adapted_ref: Optional[Path] = None
        ref_payload: Optional[dict[str, Any]] = None
        if reference_wav:
            ref_path = Path(reference_wav)
            if ref_path.is_file():
                adapted_ref = self._adapt_reference_for_clone(ref_path)
                ref_payload = _gpu_mod.encode_reference_payload(adapted_ref, self.work_dir)
                self._log(
                    f"🎵 [GPU] VoxCPM 2 Reference Audio loaded: {adapted_ref.name} "
                    f"({adapted_ref.stat().st_size} bytes, fmt={ref_payload['fmt']})"
                )
            else:
                logger.warning(
                    "VoxCPM reference_wav not found: %s — proceeding with Voice Design",
                    reference_wav,
                )

        if ref_payload is not None and not preset_voice:
            eff_prompt_text = ""
            use_pt = False
        else:
            eff_prompt_text = (prompt_text or "") if not eff_ref_only else ""
            use_pt = bool(eff_prompt_text.strip())

        effective_control = control_instruction or DEFAULT_BURMESE_CONTROL
        if ref_payload and use_pt:
            effective_control = ""
        elif ref_payload and not use_pt and (
            not control_instruction or control_instruction == DEFAULT_BURMESE_CONTROL
        ):
            effective_control = DEFAULT_CLONE_FIDELITY_CONTROL

        exec_timeout_s = _gpu_mod.slice_timeout_s()
        slice_ord = int(gpu_slice_ordinal or (slices_done + 1))
        # Phase C2 (Q7): check slices_done == 0 (not slice_ord <= 1) so a job
        # re-escalating onto GPU mid-stream still receives cold allowance on its first GPU slice.
        is_first_slice = (slices_done == 0)
        cold_allow = _gpu_mod.cold_allowance_s()
        later_override = (
            gpu_route_ctx.get("later_slice_cap_override_s")
            if isinstance(gpu_route_ctx, Mapping)
            else None
        )
        valve_override = (
            gpu_route_ctx.get("valve_wait_override_s")
            if isinstance(gpu_route_ctx, Mapping)
            else None
        )
        later_cap = (
            max(1.0, float(later_override))
            if later_override is not None and float(later_override) > 0.0
            else _gpu_mod.later_slice_queue_wait_s()
        )
        valve_cap = (
            max(1.0, float(valve_override))
            if valve_override is not None and float(valve_override) > 0.0
            else _gpu_mod.valve_wait_s()
        )
        base_q_limit = cold_allow if is_first_slice else later_cap
        claim_wait_s = max(
            0.0,
            float((gpu_route_ctx or {}).get("claim_wait_s") or 0.0)
            if isinstance(gpu_route_ctx, Mapping)
            else 0.0,
        )
        # Phase A3 (F2): only pure_queue_wait_s (+ claim_wait_s) counts toward
        # gpu_valve_wait_s; cold_start_s is tracked separately and never burns valve budget.
        rem_valve_s = valve_cap - (claim_wait_s + pure_q_wait_total)
        with self._lock:
            self.gpu_last_claim_wait_s = round(claim_wait_s, 1)
            self.gpu_last_rem_valve_s = round(max(0.0, rem_valve_s), 1)
        if rem_valve_s <= 0.0:
            raise _gpu_mod.GpuUnavailableError(
                "valve_exhausted", "valve wait budget exhausted"
            )
        # Wire MIN_QUEUE_LIMIT_S (15 s) clamp floor so a warm pickup is never refused by arithmetic.
        min_floor = min(base_q_limit, float(_gpu_mod.MIN_QUEUE_LIMIT_S))
        queue_limit_s = min(base_q_limit, max(min_floor, rem_valve_s))
        # Mid-job cold grant (max 2 cold workers per job): when /health reports
        # workers.initializing > 0 on a later slice, allow up to min(cold_allowance_s, rem_valve_s + cold_allowance_s).
        cold_allowance_cap_s: Optional[float] = None
        if (not is_first_slice) and cold_grants_used < 2:
            cand_cold_cap = min(cold_allow, rem_valve_s + cold_allow)
            if cand_cold_cap > queue_limit_s:
                cold_allowance_cap_s = cand_cold_cap
        with self._lock:
            self.gpu_last_queue_limit_s = round(queue_limit_s, 1)

        return {
            "adapted_ref": adapted_ref,
            "ref_payload": ref_payload,
            "eff_prompt_text": eff_prompt_text,
            "use_pt": use_pt,
            "effective_control": effective_control,
            "exec_timeout_s": exec_timeout_s,
            "slice_ord": slice_ord,
            "queue_limit_s": queue_limit_s,
            "cold_allowance_cap_s": cold_allowance_cap_s,
        }

    def _record_gpu_slice_metrics(
        self,
        res: Any,
    ) -> tuple[float, float, float, str]:
        from app.services import gpu_runpod as _gpu_mod

        reported_gpu_s = max(0.0, float(res.output.get("gpu_seconds_used") or 0.0))
        raw_cold_s = max(0.0, float(res.output.get("cold_start_s") or 0.0))
        worker_id = str(res.output.get("worker_id") or "")
        attributed_cold_s = 0.0
        midjob_cold_granted = bool(getattr(res, "midjob_cold_granted", False))
        health_init = int(getattr(res, "last_health_init", 0) or 0)
        res_q_limit = float(getattr(res, "queue_limit_s", 0.0) or 0.0)
        with self._lock:
            if raw_cold_s > 0.0:
                wk_key = worker_id or "__anon_first__"
                if wk_key not in self.gpu_seen_cold_workers:
                    self.gpu_seen_cold_workers.add(wk_key)
                    attributed_cold_s = raw_cold_s

            pure_q_wait_s = round(max(0.0, float(res.queue_wait_s or 0.0) - attributed_cold_s), 3)
            self.gpu_execution_s_total = round(self.gpu_execution_s_total + res.execution_s, 3)
            self.gpu_delay_s_total = round(self.gpu_delay_s_total + res.delay_s, 3)
            self.gpu_queue_wait_s_total = round(self.gpu_queue_wait_s_total + res.queue_wait_s, 3)
            self.gpu_pure_queue_wait_s_total = round(self.gpu_pure_queue_wait_s_total + pure_q_wait_s, 3)
            self.gpu_reported_s_total = round(self.gpu_reported_s_total + reported_gpu_s, 3)
            self.gpu_cold_start_s_total = round(self.gpu_cold_start_s_total + attributed_cold_s, 3)
            if attributed_cold_s > 0.0 or midjob_cold_granted:
                self.gpu_cold_grants_used += 1
            self.gpu_last_health_init = health_init
            if res_q_limit > 0.0:
                self.gpu_last_queue_limit_s = round(res_q_limit, 1)
            if self.gpu_first_slice_delay_s is None:
                self.gpu_first_slice_delay_s = res.delay_s
            self.gpu_slices_completed += 1

        slice_cost_usd = _gpu_mod.job_cost_estimate_usd(res.execution_s, attributed_cold_s)
        _gpu_mod.record_spend(slice_cost_usd)
        return reported_gpu_s, raw_cold_s, attributed_cold_s, worker_id

    def _record_gpu_error_metrics(self, gje: Any) -> float:
        """Debit reported GPU seconds on non-capacity handler errors (e.g. output_too_large)."""
        from types import SimpleNamespace

        err_gpu_s = max(0.0, float(getattr(gje, "gpu_seconds_used", 0.0) or 0.0))
        err_exec_s = max(0.0, float(getattr(gje, "execution_s", 0.0) or 0.0))
        err_cold_s = max(0.0, float(getattr(gje, "cold_start_s", 0.0) or 0.0))
        err_delay_s = max(0.0, float(getattr(gje, "delay_s", 0.0) or 0.0))
        err_wid = str(getattr(gje, "worker_id", "") or "")
        if err_exec_s <= 0.0 and err_gpu_s > 0.0:
            err_exec_s = err_gpu_s
        if err_gpu_s <= 0.0 and err_exec_s <= 0.0 and err_cold_s <= 0.0:
            return 0.0
        fake_res = SimpleNamespace(
            output={
                "gpu_seconds_used": err_gpu_s,
                "cold_start_s": err_cold_s,
                "worker_id": err_wid,
            },
            execution_s=err_exec_s,
            delay_s=err_delay_s,
            queue_wait_s=0.0,
        )
        rep_s, _, attr_cold_s, _ = self._record_gpu_slice_metrics(fake_res)
        return round(max(err_exec_s, rep_s) + attr_cold_s, 3)

    def _synthesize_gpu(
        self,
        *,
        clean_text: str,
        out_path: Path,
        control_instruction: str,
        reference_wav: Optional[Path | str],
        prompt_text: str,
        cfg_value: float,
        preset_voice: Optional[str],
        speed: float | str | None,
        progress_cb: Optional[Callable[[str], None]],
        tier: str,
        skip_mastering: bool,
        eff_ref_only: bool,
        is_persona_ref: bool,
        cached_file: Optional[Path],
        **kwargs: Any,
    ) -> Path:
        """Sibling RunPod Serverless transport for PAID standalone clone slices.

        Never touches `hf_pool_ledger`, `gradio_client`, or the HF 45s/60s caps.
        """
        from app.services import gpu_runpod as _gpu_mod

        prep = self._prepare_gpu_synthesis_inputs(
            control_instruction=control_instruction,
            reference_wav=reference_wav,
            prompt_text=prompt_text,
            preset_voice=preset_voice,
            tier=tier,
            eff_ref_only=eff_ref_only,
            gpu_route_ctx=kwargs.get("gpu_route_ctx"),
            gpu_slice_ordinal=kwargs.get("gpu_slice_ordinal"),
        )
        adapted_ref = prep["adapted_ref"]
        ref_payload = prep["ref_payload"]
        payload: dict[str, Any] = {
            "op": "synth",
            "text": clean_text,
            "control_instruction": prep["effective_control"],
            "cfg_value": float(cfg_value or 2.0),
            "do_normalize": True,
            "use_prompt_text": prep["use_pt"],
            "prompt_text": prep["eff_prompt_text"],
            "reference": ref_payload,
        }
        if kwargs.get("seed") is not None:
            payload["seed"] = int(kwargs["seed"])
        elif self.seed is not None and is_voxcpm_deterministic_seed_enabled():
            try:
                _s_gpu_int = int(self.seed)
                if _s_gpu_int >= 0:
                    payload["seed"] = _s_gpu_int
            except (TypeError, ValueError):
                pass

        client = _gpu_mod.make_client()
        if client is None:
            raise _gpu_mod.GpuUnavailableError(
                "not_configured", "RunPod account not configured"
            )

        if progress_cb:
            try:
                progress_cb("🎙️ အသံ ဖန်တီးနေပါသည်…")
            except Exception:
                pass

        with self._lock:
            self.gpu_slice_calls_made += 1
            call_idx = self.gpu_slice_calls_made
        raw_cancel = kwargs.get("gpu_cancel_check")
        abort_evt = kwargs.get("abort_event")
        if abort_evt is not None and abort_evt.is_set():
            raise VoxCPMAbortedError("abort_event")
        cancel_fn: Optional[Callable[[], bool]] = (
            (lambda: bool(raw_cancel())) if callable(raw_cancel) else None
        )
        try:
            res = client.run_slice(
                payload,
                queue_limit_s=prep["queue_limit_s"],
                execution_timeout_s=prep["exec_timeout_s"],
                cancel_check=cancel_fn,
                cold_allowance_cap_s=prep.get("cold_allowance_cap_s"),
                abort_event=abort_evt,
            )
        except _gpu_mod.GpuUnavailableError as gue:
            waited_f = float(getattr(gue, "waited_s", 0.0) or 0.0)
            q_lim_f = float(getattr(gue, "queue_limit_s", 0.0) or 0.0)
            h_init_f = int(getattr(gue, "last_health_init", 0) or 0)
            with self._lock:
                self.gpu_last_failing_wait_s = round(max(0.0, waited_f), 3)
                if q_lim_f > 0.0:
                    self.gpu_last_queue_limit_s = round(q_lim_f, 1)
                self.gpu_last_health_init = h_init_f
                if gue.kind == "queue_wait" and waited_f > 0.0:
                    self.gpu_pure_queue_wait_s_total = round(
                        self.gpu_pure_queue_wait_s_total + waited_f, 3
                    )
            if abort_evt is not None and abort_evt.is_set():
                raise VoxCPMAbortedError("abort_event") from None
            raise
        except _gpu_mod.GpuJobError as gje:
            if getattr(gje, "kind", "") == "output_too_large":
                self._record_gpu_error_metrics(gje)
            raise
        except _gpu_mod.GpuEmptyResultError:
            raise RuntimeError("VoxCPM 2 returned empty result from GPU endpoint") from None
        finally:
            client.close()

        raw_slice_path = self.work_dir / f"gpu_raw_{call_idx}_{os.getpid()}_{threading.get_ident()}.wav"
        try:
            audio_b64 = str(res.output.get("audio_b64") or "")
            expected_sha = str(res.output.get("pcm16_sha256") or "").strip() or None
            sr_hint = int(res.output.get("sample_rate") or 48000)
            try:
                sr_decoded, samples, pcm_digest = _gpu_mod.decode_audio_to_wav(
                    audio_b64,
                    raw_slice_path,
                    sample_rate=sr_hint,
                    expected_pcm16_sha256=expected_sha,
                )
            except _gpu_mod.GpuEmptyResultError:
                raise RuntimeError("VoxCPM 2 returned empty result from GPU endpoint") from None

            if not raw_slice_path.is_file() or raw_slice_path.stat().st_size <= 1000:
                raise RuntimeError("VoxCPM 2 returned empty result from GPU endpoint")

            if skip_mastering:
                # Phase C2 (Q7): standalone clone slices apply speed ONCE during post-stitch
                # master_voxcpm_audio (matching HF path); only recap full-GPU scalar mode
                # expects per-segment fast atempo here.
                if bool((kwargs.get("gpu_route_ctx") or {}).get("recap_full_mode")):
                    _apply_fast_atempo_only(raw_slice_path, out_path, speed=speed)
                else:
                    shutil.copy2(raw_slice_path, out_path)
            else:
                master_voxcpm_audio(
                    raw_slice_path,
                    out_path,
                    speed=speed,
                    preset_voice=preset_voice,
                )
                if cached_file and (not adapted_ref or is_persona_ref):
                    try:
                        shutil.copy2(out_path, cached_file)
                    except Exception:
                        pass
        finally:
            raw_slice_path.unlink(missing_ok=True)

        reported_gpu_s, raw_cold_s, attributed_cold_s, worker_id = self._record_gpu_slice_metrics(res)
        text_sha = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()[:16]
        ref_sha = ref_payload["sha256"][:16] if ref_payload else "none"
        ref_fmt = ref_payload["fmt"] if ref_payload else "none"
        dur_s = round(samples / float(sr_decoded), 3) if sr_decoded > 0 else 0.0
        logger.info(
            "gpu_slice_event call=%d slice=%d chars=%d text_sha=%s ref_sha=%s ref_fmt=%s "
            "pcm16_sha=%s samples=%d sr=%d duration_s=%.3f gpu_seconds_used=%.2f "
            "execution_s=%.3f delay_s=%.3f queue_wait_s=%.3f cold_start_s=%.2f "
            "worker_id=%s runpod_job_id=%s",
            call_idx,
            prep["slice_ord"],
            len(clean_text),
            text_sha,
            ref_sha,
            ref_fmt,
            pcm_digest[:16],
            samples,
            sr_decoded,
            dur_s,
            reported_gpu_s,
            res.execution_s,
            res.delay_s,
            res.queue_wait_s,
            raw_cold_s,
            worker_id or "unknown",
            res.job_id,
        )
        return out_path

    def synthesize_batch_gpu(
        self,
        *,
        items: list[Mapping[str, Any]],
        control_instruction: str = DEFAULT_BURMESE_CONTROL,
        reference_wav: Optional[Path | str] = None,
        prompt_text: str = "",
        cfg_value: float = 2.0,
        preset_voice: Optional[str] = None,
        speed: float | str | None = DEFAULT_SPEED,
        tier: str = "paid",
        skip_mastering: bool = True,
        reference_only: Optional[bool] = None,
        base_seed: Optional[int] = None,
        ffmpeg_bin: Optional[str] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Synthesize a batch of recap segments in one ``op='synth_batch'`` RunPod call."""
        from app.services import gpu_runpod as _gpu_mod

        if not items:
            raise ValueError("synthesize_batch_gpu requires non-empty items")
        eff_ref_only = (
            is_voxcpm_reference_only_mode_enabled()
            if reference_only is None
            else bool(reference_only)
        )
        if preset_voice:
            from app.services.curated_voices import get_curated_voice, get_persona_reference
            p_info = get_curated_voice(preset_voice)
            if p_info:
                control_instruction = p_info.get("control_instruction") or control_instruction
                cfg_value = p_info.get("cfg_value") or cfg_value
                if not reference_wav:
                    p_ref_path, p_ref_text = get_persona_reference(preset_voice)
                    if p_ref_path:
                        reference_wav = p_ref_path
                        if not eff_ref_only:
                            prompt_text = prompt_text or p_ref_text
        if eff_ref_only and reference_wav:
            prompt_text = ""

        prep = self._prepare_gpu_synthesis_inputs(
            control_instruction=control_instruction,
            reference_wav=reference_wav,
            prompt_text=prompt_text,
            preset_voice=preset_voice,
            tier=tier,
            eff_ref_only=eff_ref_only,
            gpu_route_ctx=kwargs.get("gpu_route_ctx"),
            gpu_slice_ordinal=kwargs.get("gpu_slice_ordinal"),
        )
        batch_items_payload: list[dict[str, Any]] = []
        out_wav_by_id: dict[str, Path] = {}
        for item in items:
            it_id = str(item["id"])
            seg_idx = int(item.get("segment_index") or 0)
            text = str(item["text"] or "").strip()
            out_wav_by_id[it_id] = Path(item["output_wav"]).resolve()
            it_payload: dict[str, Any] = {
                "id": it_id,
                "segment_index": seg_idx,
                "text": text,
            }
            if item.get("seed") is not None:
                it_payload["seed"] = int(item["seed"])
            batch_items_payload.append(it_payload)

        payload: dict[str, Any] = {
            "op": "synth_batch",
            "items": batch_items_payload,
            "control_instruction": prep["effective_control"],
            "cfg_value": float(cfg_value or 2.0),
            "do_normalize": True,
            "use_prompt_text": prep["use_pt"],
            "prompt_text": prep["eff_prompt_text"],
            "reference": prep["ref_payload"],
        }
        if base_seed is not None:
            payload["seed"] = int(base_seed)

        client = _gpu_mod.make_client()
        if client is None:
            raise _gpu_mod.GpuUnavailableError(
                "not_configured", "RunPod account not configured"
            )

        with self._lock:
            self.gpu_slice_calls_made += 1
            call_idx = self.gpu_slice_calls_made
        raw_cancel = kwargs.get("gpu_cancel_check")
        cancel_fn: Optional[Callable[[], bool]] = (
            (lambda: bool(raw_cancel())) if callable(raw_cancel) else None
        )
        try:
            res = client.run_slice(
                payload,
                queue_limit_s=prep["queue_limit_s"],
                execution_timeout_s=prep["exec_timeout_s"],
                cancel_check=cancel_fn,
            )
        except _gpu_mod.GpuJobError as gje:
            if getattr(gje, "kind", "") == "output_too_large":
                self._record_gpu_error_metrics(gje)
            raise
        except _gpu_mod.GpuEmptyResultError:
            raise RuntimeError("VoxCPM 2 returned empty batch result from GPU endpoint") from None
        finally:
            client.close()

        raw_results = res.output.get("results")
        if not isinstance(raw_results, list) or len(raw_results) != len(batch_items_payload):
            raise _gpu_mod.GpuJobError(
                "malformed_response",
                f"synth_batch expected {len(batch_items_payload)} items, got {type(raw_results).__name__}",
            )

        res_by_id: dict[str, Mapping[str, Any]] = {}
        for pos, row in enumerate(raw_results):
            if not isinstance(row, Mapping):
                raise _gpu_mod.GpuJobError("malformed_response", "batch result item not an object")
            rid = str(row.get("id") if row.get("id") is not None else batch_items_payload[pos]["id"])
            res_by_id[rid] = row

        decoded_paths: dict[str, Path] = {}
        durations_by_id: dict[str, float] = {}
        sr_default = int(res.output.get("sample_rate") or 48000)
        for pos, it_pay in enumerate(batch_items_payload):
            rid = it_pay["id"]
            row = res_by_id.get(rid)
            if row is None or row.get("ok") is False:
                raise _gpu_mod.GpuJobError("internal", f"synth_batch missing/failed item {rid}")
            audio_b64 = str(row.get("audio_b64") or "")
            expected_sha = str(row.get("pcm16_sha256") or "").strip() or None
            sr_hint = int(row.get("sample_rate") or sr_default)
            dst_wav = out_wav_by_id[rid]
            dst_wav.parent.mkdir(parents=True, exist_ok=True)
            tmp_raw = self.work_dir / f"gpu_batch_{call_idx}_{pos}_{os.getpid()}_{threading.get_ident()}.wav"
            try:
                sr_decoded, samples, _pcm_sha = _gpu_mod.decode_audio_to_wav(
                    audio_b64,
                    tmp_raw,
                    sample_rate=sr_hint,
                    expected_pcm16_sha256=expected_sha,
                )
                if not tmp_raw.is_file() or tmp_raw.stat().st_size <= 1000:
                    raise _gpu_mod.GpuEmptyResultError(f"empty item {rid}")
                if skip_mastering:
                    _apply_fast_atempo_only(tmp_raw, dst_wav, speed=speed, ffmpeg_bin=ffmpeg_bin)
                else:
                    master_voxcpm_audio(
                        tmp_raw,
                        dst_wav,
                        speed=speed,
                        preset_voice=preset_voice,
                        ffmpeg_bin=ffmpeg_bin,
                    )
                decoded_paths[rid] = dst_wav
                durations_by_id[rid] = round(samples / float(sr_decoded), 3) if sr_decoded > 0 else float(row.get("duration_s") or 0.0)
            finally:
                tmp_raw.unlink(missing_ok=True)

        reported_gpu_s, raw_cold_s, attributed_cold_s, worker_id = self._record_gpu_slice_metrics(res)
        ref_sha = prep["ref_payload"]["sha256"][:16] if prep["ref_payload"] else "none"
        logger.info(
            "gpu_batch_event call=%d count=%d ref_sha=%s gpu_seconds_used=%.2f "
            "execution_s=%.3f delay_s=%.3f queue_wait_s=%.3f cold_start_s=%.2f "
            "worker_id=%s runpod_job_id=%s",
            call_idx,
            len(batch_items_payload),
            ref_sha,
            reported_gpu_s,
            res.execution_s,
            res.delay_s,
            res.queue_wait_s,
            raw_cold_s,
            worker_id or "unknown",
            res.job_id,
        )
        return {
            "paths": decoded_paths,
            "durations": durations_by_id,
            "execution_s": round(float(res.execution_s or 0.0), 3),
            "cold_start_s": round(float(attributed_cold_s or 0.0), 3),
            "reported_gpu_s": round(float(reported_gpu_s or 0.0), 3),
            "worker_id": worker_id,
            "runpod_job_id": res.job_id,
        }

    def synthesize(
        self,
        text: str,
        output_wav: Path | str,
        control_instruction: str = DEFAULT_BURMESE_CONTROL,
        reference_wav: Optional[Path | str] = None,
        prompt_text: str = "",
        cfg_value: float = 2.0,
        preset_voice: Optional[str] = None,
        speed: float | str | None = DEFAULT_SPEED,
        progress_cb: Optional[Callable[[str], None]] = None,
        retries: int = 2,
        allow_fallback: bool = True,
        fallback_cb: Optional[Callable[[str], None]] = None,
        tier: str = "free",
        skip_mastering: bool = False,
        session_mode: bool = False,
        pin_space_override: Optional[bool] = None,
        reference_only: Optional[bool] = None,
        route: Optional[str] = None,
        **kwargs: Any,
    ) -> Path:
        """
        Synthesize speech using VoxCPM 2 with Multi-Token Rotation & Multi-Space redundancy.
        Supports zero-shot voice cloning, voice design, live queue ETA tracking,
        and broadcast audio mastering.

        allow_fallback=False raises instead of silently returning Edge-TTS persona audio, so a
        caller that needs ONE uniform voice for a whole video (Recap) can decide what to do.
        """
        out_path = Path(output_wav).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)

        # Transparency state (fix 2026-10-29): callers read these after
        # synthesize() returns to learn whether Edge fallback was used.
        self.last_fallback_used = False
        self.last_fallback_reason: Optional[str] = None
        # Batch BU: same pattern for the reference auto-trim — read by
        # the caller after synthesize() returns (see
        # _adapt_reference_for_clone).
        self.last_reference_trimmed = False
        self.last_reference_original_seconds: Optional[float] = None
        self.last_reference_trimmed_seconds: Optional[float] = None

        clean_text = str(text or "").strip()
        if not clean_text:
            raise ValueError("VoxCPM input text is empty.")

        # Resolve brisk narration tempo multiplier from speed & persona
        tempo_val = resolve_speed_tempo(speed)

        eff_ref_only = (
            is_voxcpm_reference_only_mode_enabled()
            if reference_only is None
            else bool(reference_only)
        )

        # Persona-based control instruction & reference sample tuning
        is_persona_ref = False
        if preset_voice:
            from app.services.curated_voices import get_curated_voice, get_persona_reference
            p_info = get_curated_voice(preset_voice)
            if p_info:
                control_instruction = p_info.get("control_instruction") or control_instruction
                cfg_value = p_info.get("cfg_value") or cfg_value
                if not reference_wav:
                    p_ref_path, p_ref_text = get_persona_reference(preset_voice)
                    if p_ref_path:
                        reference_wav = p_ref_path
                        if not eff_ref_only:
                            prompt_text = prompt_text or p_ref_text
                        is_persona_ref = True
                self._log(f"🎭 Applied Curated Persona [{preset_voice}] for VoxCPM 2 (tempo={tempo_val:.2f}x)")

        if eff_ref_only and reference_wav:
            prompt_text = ""

        # Check local cache for identical text + voice configuration (mastered outputs only)
        cache_key = None
        cached_file = None
        if not skip_mastering and (not reference_wav or is_persona_ref):
            cache_key = hashlib.sha256(
                f"{clean_text}_{control_instruction}_{prompt_text}_{cfg_value:.2f}_{preset_voice}_{tempo_val:.3f}".encode("utf-8")
            ).hexdigest()[:16]
            cached_file = self.work_dir / f"voxcpm_{cache_key}.wav"
            if cached_file.is_file() and cached_file.stat().st_size > 4000:
                shutil.copy2(cached_file, out_path)
                self._log(f"♻️ VoxCPM 2 Cache Hit: {out_path.name}")
                return out_path

        # GPU tier (RunPod Serverless) sibling transport — entered ONLY when the
        # standalone voice-clone worker explicitly passes `route="gpu"`. Returns
        # before any HF ledger / gradio_client import or state read.
        if str(route or "").strip().lower() == "gpu":
            return self._synthesize_gpu(
                clean_text=clean_text,
                out_path=out_path,
                control_instruction=control_instruction,
                reference_wav=reference_wav,
                prompt_text=prompt_text,
                cfg_value=cfg_value,
                preset_voice=preset_voice,
                speed=speed,
                progress_cb=progress_cb,
                tier=tier,
                skip_mastering=skip_mastering,
                eff_ref_only=eff_ref_only,
                is_persona_ref=is_persona_ref,
                cached_file=cached_file,
                **kwargs,
            )

        # Phase 1 Part 5: reload shared `aj_hf:pool_state` on its 30 s TTL across processes.
        ledger_state = self._ensure_cooldowns_restored(self.hf_tokens)
        if not isinstance(ledger_state, dict):
            ledger_state = {}
        ledger_seeded = bool(ledger_state.get("tokens"))

        from app.services import hf_pool_ledger as _hf_ledger
        from gradio_client import handle_file

        # Prepare reference audio for zero-shot cloning if provided
        ref_file = None
        if reference_wav:
            ref_path = Path(reference_wav)
            if ref_path.is_file():
                ref_path = self._adapt_reference_for_clone(ref_path)
                ref_file = handle_file(str(ref_path.resolve()))
                self._log(f"🎵 VoxCPM 2 Reference Audio loaded: {ref_path.name} ({ref_path.stat().st_size} bytes)")
            else:
                logger.warning("VoxCPM reference_wav not found: %s — proceeding with Voice Design", reference_wav)

        # Build candidate (space, token) pairs with health + Best-Fit sorting
        now = time.time()
        auth_tokens = [
            tok
            for tok in self.hf_tokens
            if tok and not _hf_ledger.is_token_auth_dead(tok, state=ledger_state, now_ts=now)
        ]
        if not self.hf_tokens:
            raw_tokens: List[Optional[str]] = [None]
        elif ledger_seeded:
            # When the ledger is seeded, walk authenticated tokens only (never blind anonymous).
            raw_tokens = list(auth_tokens)
        else:
            raw_tokens = list(auth_tokens)
            if None not in raw_tokens:
                raw_tokens.append(None)

        def _is_cooling(t: Optional[str]) -> bool:
            if t is None:
                return False
            if self._token_cooldowns.get(t, 0) > now:
                return True
            return _hf_ledger.is_token_cooling(t, state=ledger_state, now_ts=now)

        def _token_sort_key(t: Optional[str]) -> int:
            if t is None:
                return 1
            return 2 if _is_cooling(t) else 0

        tokens_pool = sorted(raw_tokens, key=_token_sort_key)
        # Prosody Phase 1 + HF Pool Phase 1 Part 4 (#4): exclude v1 spaces AND CPU demo.
        candidate_spaces = [
            sp
            for sp in self.spaces
            if not is_voxcpm_v1_space(sp) and not is_cpu_demo_space(sp)
        ]
        if ref_file is not None:
            capable = [sp for sp in candidate_spaces if space_supports_clone(sp)]
            skipped = [sp for sp in candidate_spaces if sp not in capable]
            for sp in skipped:
                self._log(f"ℹ️ Space '{sp}' has no reference-clone endpoint; skipping it for this clone request")
            candidate_spaces = capable

        # Rotate healthy tokens across requests (round-robin tie-breaker across worker slots).
        healthy_auth = [t for t in tokens_pool if t is not None and not _is_cooling(t)]
        ordered_toks: List[Optional[str]] = list(tokens_pool)
        if len(healthy_auth) > 1:
            if self.token_bind_index is not None:
                bind = int(self.token_bind_index)
                with self._lock:
                    advance = self._token_bind_rr_counters.get(bind, 0)
                    self._token_bind_rr_counters[bind] = advance + 1
                shift = (bind + advance) % len(healthy_auth)
            else:
                with self._lock:
                    shift = VoxCPMEngine._token_rr_counter % len(healthy_auth)
                    VoxCPMEngine._token_rr_counter += 1
            rotated_auth = healthy_auth[shift:] + healthy_auth[:shift]
            other_toks = [t for t in tokens_pool if t not in healthy_auth]
            ordered_toks = rotated_auth + other_toks

        # Part P2: keep x1.0 `session_call_gate_s` for post-success debits, and use the
        # x1.5 `session_admission_gate_s` (capped at 180 s) ONLY for session solvency checks.
        session_debit_s: Optional[float] = (
            _hf_ledger.session_call_gate_s(len(clean_text)) if session_mode else None
        )
        session_adm_gate_s: Optional[float] = (
            _hf_ledger.session_admission_gate_s(len(clean_text)) if session_mode else None
        )
        eff_pin_enabled = (
            self.pin_space_enabled if pin_space_override is None else bool(pin_space_override)
        )
        walk_ceiling_skipped: set[str] = set()

        def _known_door_for_space(sp: str) -> Optional[float]:
            if session_mode:
                return float(
                    _hf_ledger.effective_session_admission_gate_s(
                        len(clean_text), sp, state=ledger_state
                    )
                )
            known_g = VoxCPMEngine._known_space_gate(sp, ledger_state=ledger_state)
            return float(known_g) if (known_g is not None and known_g > 0) else None

        def _effective_req_gate(sp: str) -> float:
            known_d = _known_door_for_space(sp)
            return (
                float(known_d)
                if known_d is not None
                else float(_hf_ledger.DEFAULT_SPACE_GATE_S)
            )

        if self.job_memory is not None:
            if candidate_spaces:
                walk_adm_gate = max(_effective_req_gate(sp) for sp in candidate_spaces)
            elif session_mode and session_adm_gate_s is not None:
                walk_adm_gate = float(session_adm_gate_s)
            else:
                walk_adm_gate = float(_hf_ledger.DEFAULT_SPACE_GATE_S)
            self.job_memory.record_adm_gate(walk_adm_gate)

        def _solvent_tokens_for_space(sp: str, *, record_telemetry: bool = True) -> tuple[List[Optional[str]], int]:
            """Return Best-Fit ordered solvent tokens for `sp` plus count of sub-gate/ceiling tokens skipped."""
            known_door_s = _known_door_for_space(sp)
            ceil_door_s = (
                float(known_door_s)
                if known_door_s is not None
                else float(_hf_ledger.DEFAULT_SPACE_GATE_S)
            )
            kept: List[tuple[int, Optional[str]]] = []
            sub_gate_skipped = 0
            for pos, tok in enumerate(ordered_toks):
                if tok is not None:
                    if _hf_ledger.is_token_refusal_capped(
                        tok, ceil_door_s, state=ledger_state, now_ts=now
                    ) or (
                        self.job_memory is not None
                        and self.job_memory.token_refusal_capped(tok, ceil_door_s)
                    ):
                        if record_telemetry and tok not in walk_ceiling_skipped:
                            walk_ceiling_skipped.add(tok)
                            if self.job_memory is not None:
                                self.job_memory.record_ceiling_skip(1)
                        sub_gate_skipped += 1
                        continue
                    bal = VoxCPMEngine._known_token_balance(tok, ledger_state=ledger_state)
                    if bal is not None:
                        if known_door_s is not None and bal < known_door_s:
                            if record_telemetry and self.job_memory is not None:
                                self.job_memory.record_sub_gate_skip(1)
                            sub_gate_skipped += 1
                            continue
                        if bal <= 0:
                            sub_gate_skipped += 1
                            continue
                kept.append((pos, tok))
            kept.sort(
                key=lambda item: (
                    _token_sort_key(item[1]),
                    *VoxCPMEngine._balance_sort_key(item[1], gate=known_door_s, ledger_state=ledger_state),
                    item[0],
                )
            )
            return [tok for _pos, tok in kept], sub_gate_skipped

        pos_index = {tok: idx for idx, tok in enumerate(ordered_toks)}

        eff_preferred_token = (
            str(kwargs.get("preferred_token")).strip()
            if kwargs.get("preferred_token")
            else self.preferred_token
        )
        raw_seed_arg = kwargs.get("seed") if kwargs.get("seed") is not None else self.seed
        eff_space_seed: Optional[int] = None
        if is_voxcpm_deterministic_seed_enabled() and raw_seed_arg is not None:
            try:
                _s_int = int(raw_seed_arg)
                if _s_int >= 0:
                    eff_space_seed = _s_int
            except (TypeError, ValueError):
                eff_space_seed = None

        def _best_then_max_order(toks: List[Optional[str]]) -> List[Optional[str]]:
            """Part P3.2 + 2026-11-27 Part 3: Best-Fit for the first 2 rounds, then Max-Fit
            (descending `remaining_s` head tokens) on ALL walks (pinned and unpinned).
            When `hf_expiring_quota_first_enabled` is True, solvent non-cooling tokens with
            `remaining_s > 300.0` (Pro surplus) or `0 < resets_at - now <= 14400 s` lead Round 0.
            When `eff_preferred_token` (home key) is solvent and non-cooling in `toks`, it leads."""
            def _promote_home(ordered_list: List[Optional[str]]) -> List[Optional[str]]:
                if (
                    eff_preferred_token
                    and eff_preferred_token in ordered_list
                    and not _is_cooling(eff_preferred_token)
                ):
                    return [eff_preferred_token] + [t for t in ordered_list if t != eff_preferred_token]
                return ordered_list

            def _legacy_order(items: List[Optional[str]]) -> List[Optional[str]]:
                if len(items) <= 2:
                    return _promote_home(list(items))
                head_two = list(items[:2])
                tail = list(items[2:])

                def _max_fit_key(t: Optional[str]) -> tuple[int, int, float, int]:
                    tsk = _token_sort_key(t)
                    bal = VoxCPMEngine._known_token_balance(t, ledger_state=ledger_state) if t is not None else None
                    has_bal = 0 if bal is not None else 1
                    neg_bal = -(float(bal) if bal is not None else 0.0)
                    return (tsk, has_bal, neg_bal, pos_index.get(t, 0))

                tail.sort(key=_max_fit_key)
                return _promote_home(head_two + tail)

            if not is_hf_expiring_quota_first_enabled():
                return _legacy_order(toks)

            expiring_head: List[tuple[tuple[float, float, int], str]] = []
            expiring_set: set[str] = set()
            for t in toks:
                if t is None or _is_cooling(t):
                    continue
                bal = VoxCPMEngine._known_token_balance(t, ledger_state=ledger_state)
                _d, row = _hf_ledger.lookup_token_entry(ledger_state, t)
                rst_ts = _hf_ledger._parse_ts((row or {}).get("resets_at")) if row else None
                imminent_reset = (
                    rst_ts is not None
                    and 0.0 < (float(rst_ts) - now) <= EXPIRING_RESET_HORIZON_SECONDS
                )
                pro_surplus = (
                    bal is not None and float(bal) > float(_hf_ledger.DEFAULT_TOKEN_BASE_S)
                )
                if pro_surplus or imminent_reset:
                    eff_rst = float(rst_ts) if (rst_ts is not None and float(rst_ts) > now) else float("inf")
                    neg_bal = -(float(bal) if bal is not None else 0.0)
                    expiring_head.append(((eff_rst, neg_bal, pos_index.get(t, 0)), t))
                    expiring_set.add(t)

            if not expiring_head:
                return _legacy_order(toks)

            expiring_head.sort(key=lambda item: item[0])
            rest = [t for t in toks if t not in expiring_set]
            return _promote_home([t for _k, t in expiring_head] + _legacy_order(rest))

        def _is_space_cooling_now(sp: str) -> bool:
            return _hf_ledger.is_space_cooling(sp, state=ledger_state)

        def _is_space_quota_dead_in_job(sp: str) -> bool:
            return bool(self.job_memory is not None and self.job_memory.space_quota_dead(sp))

        is_pinned_walk = False
        repin_candidate: Optional[str] = None
        pairs: List[Tuple[str, Optional[str]]] = []
        pair_rounds: List[int] = []
        pair_only_if_pin_quota_dead: List[bool] = []
        last_resort_pairs: List[Tuple[str, Optional[str]]] = []
        sub_gate_filtered_total = 0

        cur_pin = self.pinned_space
        if eff_pin_enabled and cur_pin and cur_pin in candidate_spaces:
            is_pinned_walk = True
            pin_best_toks, skipped_pin = _solvent_tokens_for_space(cur_pin)
            sub_gate_filtered_total += skipped_pin
            pin_ordered = _best_then_max_order(pin_best_toks)
            pin_is_cooling = _is_space_cooling_now(cur_pin)

            alt_space: Optional[str] = None
            alt_ordered: List[Optional[str]] = []
            if (not self.space_pin.repin_used) or pin_is_cooling:
                healthy_alt = next(
                    (
                        sp
                        for sp in candidate_spaces
                        if sp != cur_pin and not _is_space_cooling_now(sp) and not _is_space_quota_dead_in_job(sp)
                    ),
                    None,
                ) or next(
                    (sp for sp in candidate_spaces if sp != cur_pin and not _is_space_cooling_now(sp)),
                    None,
                )
                alt_space = healthy_alt or next((sp for sp in candidate_spaces if sp != cur_pin), None)
                if alt_space is not None:
                    alt_best_toks, skipped_alt = _solvent_tokens_for_space(alt_space)
                    sub_gate_filtered_total += skipped_alt
                    alt_ordered = _best_then_max_order(alt_best_toks)
                    repin_candidate = alt_space

            protected_pin_head: set[Optional[str]] = set()
            if not pin_is_cooling:
                # Part P3.1 & P3.3: build `repin_candidate` tokens EXCLUDING tokens queued on `cur_pin`
                # (disjoint sets whenever >=2 solvent tokens exist) while keeping `[best0, best1, max0, ...]`
                # intact on `cur_pin` so quota refusals continue to healthy tokens on the SAME pinned Space.
                alt_queue: List[Optional[str]] = []
                if alt_space is not None and not _is_space_cooling_now(alt_space):
                    if len(alt_ordered) > 3:
                        # Preserve `pin_ordered[:3]` (Best-Fit #1, Best-Fit #2, Max-Fit #1) on `cur_pin`
                        # and allocate up to `MAX_REPIN_SPACE_TOKENS` disjoint head tokens to `alt_space`.
                        protected = set(pin_ordered[:3])
                        disjoint_pool = [t for t in alt_ordered if t not in protected]
                        alt_queue = disjoint_pool[:MAX_REPIN_SPACE_TOKENS]
                    elif len(alt_ordered) >= 2:
                        alt_queue = [alt_ordered[-1]]
                    elif len(alt_ordered) == 1:
                        alt_queue = list(alt_ordered)

                alt_set = set(alt_queue) if len(pin_ordered) >= 2 else set()
                pin_queue = [t for t in pin_ordered if t not in alt_set]
                protected_pin_head = set(pin_queue[:MAX_PINNED_QUOTA_REFUSALS])
                for r_idx, tok in enumerate(pin_queue):
                    pairs.append((cur_pin, tok))
                    pair_rounds.append(r_idx)
                    pair_only_if_pin_quota_dead.append(False)
                if alt_space is not None:
                    if not _is_space_cooling_now(alt_space):
                        for r_idx, tok in enumerate(alt_queue):
                            pairs.append((alt_space, tok))
                            pair_rounds.append(r_idx)
                            pair_only_if_pin_quota_dead.append(False)
                    else:
                        lr_tok = next(
                            (t for t in alt_ordered if t not in set(pin_queue)),
                            alt_ordered[0] if alt_ordered else None,
                        )
                        if lr_tok is not None or (None in alt_ordered):
                            last_resort_pairs.append((alt_space, lr_tok))
            else:
                pin_lr = pin_ordered[:1]
                protected_pin_head = set(pin_lr)
                for tok in pin_lr:
                    last_resort_pairs.append((cur_pin, tok))
                if alt_space is not None:
                    if not _is_space_cooling_now(alt_space):
                        disjoint_alt = [t for t in alt_ordered if t not in set(pin_lr)]
                        chosen_alt = disjoint_alt if disjoint_alt else alt_ordered
                        for r_idx, tok in enumerate(chosen_alt[:MAX_PINNED_SPACE_TOKENS]):
                            pairs.append((alt_space, tok))
                            pair_rounds.append(r_idx)
                            pair_only_if_pin_quota_dead.append(False)
                    else:
                        lr_tok = next(
                            (t for t in alt_ordered if t not in set(pin_lr)),
                            alt_ordered[0] if alt_ordered else None,
                        )
                        if lr_tok is not None or (None in alt_ordered):
                            last_resort_pairs.append((alt_space, lr_tok))

            # Pool-Healthy-No-Fail (§3.2): allow disjoint mid-session re-pin across all remaining
            # healthy Spaces whenever `cur_pin` proves quota-dead (even if `repin_used` is True).
            quota_repin_spaces = sorted(
                [sp for sp in candidate_spaces if sp != cur_pin and not _is_space_cooling_now(sp)],
                key=lambda s_name: 1 if _is_space_quota_dead_in_job(s_name) else 0,
            )
            if quota_repin_spaces:
                already_queued = set(pairs)
                per_q_space_toks: dict[str, List[Optional[str]]] = {}
                max_q_len = 0
                for sp_idx, q_sp in enumerate(quota_repin_spaces):
                    q_best, _ = _solvent_tokens_for_space(q_sp, record_telemetry=False)
                    q_ord = _best_then_max_order(q_best)
                    q_disjoint = (
                        [t for t in q_ord if t not in protected_pin_head]
                        if len(ordered_toks) >= 2
                        else []
                    )
                    chosen_q = q_disjoint if q_disjoint else list(q_ord)
                    if len(chosen_q) > 1 and sp_idx > 0:
                        off = sp_idx % len(chosen_q)
                        chosen_q = chosen_q[off:] + chosen_q[:off]
                    per_q_space_toks[q_sp] = chosen_q
                    if len(chosen_q) > max_q_len:
                        max_q_len = len(chosen_q)
                for r_idx in range(max_q_len):
                    for q_sp in quota_repin_spaces:
                        q_toks = per_q_space_toks[q_sp]
                        if r_idx < len(q_toks):
                            cand_pair = (q_sp, q_toks[r_idx])
                            if cand_pair not in already_queued:
                                already_queued.add(cand_pair)
                                pairs.append(cand_pair)
                                pair_rounds.append(r_idx)
                                pair_only_if_pin_quota_dead.append(True)
        else:
            healthy_spaces = sorted(
                [sp for sp in candidate_spaces if not _is_space_cooling_now(sp)],
                key=lambda s_name: 1 if _is_space_quota_dead_in_job(s_name) else 0,
            )
            cooling_spaces = [sp for sp in candidate_spaces if _is_space_cooling_now(sp)]

            per_space_toks: dict[str, List[Optional[str]]] = {}
            max_len = 0
            for sp in healthy_spaces:
                sp_best_toks, skipped_sp = _solvent_tokens_for_space(sp)
                sub_gate_filtered_total += skipped_sp
                sp_toks = _best_then_max_order(sp_best_toks)
                per_space_toks[sp] = sp_toks
                if len(sp_toks) > max_len:
                    max_len = len(sp_toks)
            for round_idx in range(max_len):
                for sp in healthy_spaces:
                    sp_toks = per_space_toks[sp]
                    if round_idx < len(sp_toks):
                        pairs.append((sp, sp_toks[round_idx]))
                        pair_rounds.append(round_idx)
                        pair_only_if_pin_quota_dead.append(False)

            for sp in cooling_spaces:
                sp_best_toks, skipped_sp = _solvent_tokens_for_space(sp)
                sub_gate_filtered_total += skipped_sp
                sp_toks = _best_then_max_order(sp_best_toks)
                if sp_toks:
                    last_resort_pairs.append((sp, sp_toks[0]))

        normal_pairs_count = sum(1 for qd in pair_only_if_pin_quota_dead if not qd)
        total_pairs = normal_pairs_count + len(last_resort_pairs) + sub_gate_filtered_total
        filtered_triples = [
            ((sp, tok), r_idx, qd)
            for (sp, tok), r_idx, qd in zip(pairs, pair_rounds, pair_only_if_pin_quota_dead)
            if not self._pair_blocked_by_job(sp, tok, _effective_req_gate(sp))
        ]
        pairs = [pt for pt, _r, _qd in filtered_triples]
        pair_rounds = [r for _pt, r, _qd in filtered_triples]
        pair_only_if_pin_quota_dead = [qd for _pt, _r, qd in filtered_triples]
        last_resort_pairs = [
            (sp, tok) for sp, tok in last_resort_pairs
            if not self._pair_blocked_by_job(sp, tok, _effective_req_gate(sp))
        ]
        if not pairs and last_resort_pairs:
            self._log(
                "⚠️ VoxCPM 2: all solvent Spaces are in timeout cooldown; "
                "attempting last-resort cooled Space pair(s)..."
            )
            pairs = list(last_resort_pairs)
            pair_rounds = [0 for _ in pairs]
            pair_only_if_pin_quota_dead = [False for _ in pairs]
        all_pairs_blocked = (
            (total_pairs > 0 and not pairs)
            or (
                not pairs
                and bool(self.hf_tokens)
                and not auth_tokens
            )
        )
        if all_pairs_blocked:
            self._log(
                "🚫 VoxCPM 2: every (space, token) pair is ruled out by quota/ledger memory "
                "— failing fast instead of blind walking."
            )

        last_err: Exception | None = None
        max_attempts = len(pairs)
        attempts_made = 0
        quota_failures = 0
        deadline_cut = False

        _budget_env = os.getenv("VOXCPM_TOTAL_TIMEOUT", "").strip()
        _tier_norm = str(tier or "free").strip().lower()
        _default_budget = (
            SEGMENT_BUDGET_PAID_SECONDS if _tier_norm == "paid" else SEGMENT_BUDGET_FREE_SECONDS
        )
        total_budget = float(
            kwargs.get("total_timeout") or (_budget_env if _budget_env else _default_budget)
        )
        synth_deadline = time.time() + total_budget

        _env_timeout = os.getenv("VOXCPM_TIMEOUT", "").strip()
        if _env_timeout:
            base_timeout_sec = float(_env_timeout)
        else:
            try:
                from app.config import settings as _settings
                base_timeout_sec = float(getattr(_settings, "voxcpm_timeout", 60) or 60)
            except Exception:
                base_timeout_sec = 60.0
        if kwargs.get("timeout"):
            base_timeout_sec = float(kwargs["timeout"])
        # Part C2: a single pair attempt may consume at most ~45 s of the failover budget.
        attempt_cap_sec = max(0.05, min(base_timeout_sec, float(PAIR_ATTEMPT_TIMEOUT_CAP_SECONDS)))

        space_attempts: dict[str, int] = {}
        walk_space_quota_refusals: dict[str, int] = {}
        logged_quota_repin_spaces: set[str] = set()
        pin_unblocked_count = (
            sum(
                1
                for (sp_p, _t_p), qd_p in zip(pairs, pair_only_if_pin_quota_dead)
                if sp_p == cur_pin and not qd_p
            )
            if (is_pinned_walk and cur_pin)
            else 0
        )
        pin_quota_cap = min(MAX_PINNED_QUOTA_REFUSALS, max(1, pin_unblocked_count))
        cur_pin_quota_dead = bool(
            is_pinned_walk
            and cur_pin
            and (
                _is_space_quota_dead_in_job(cur_pin)
                or (pin_unblocked_count == 0 and not _is_space_cooling_now(cur_pin))
            )
        )
        cur_pin_attempts = 0
        pinned_quota_refusals = 0
        pinned_non_quota_failures = 0
        walk_quota_refusals = 0
        walk_refusal_wall_s = 0.0
        unpinned_max_fit_jumped = False
        free_refusal_sub_budget_cut = False
        non_quota_error_spaces: dict[str, set[str]] = {}
        abort_evt = kwargs.get("abort_event")
        for attempt, (space_name, active_token) in enumerate(pairs, 1):
            if abort_evt is not None and abort_evt.is_set():
                raise VoxCPMAbortedError("abort_event")
            only_if_pin_qd = (
                pair_only_if_pin_quota_dead[attempt - 1]
                if (attempt - 1) < len(pair_only_if_pin_quota_dead)
                else False
            )
            if only_if_pin_qd and not cur_pin_quota_dead:
                continue
            if is_pinned_walk and space_name == cur_pin and cur_pin_quota_dead:
                continue
            pair_round_idx = pair_rounds[attempt - 1] if (attempt - 1) < len(pair_rounds) else 0
            if time.time() > synth_deadline:
                deadline_cut = True
                self._log(f"⏱️ VoxCPM total failover budget ({total_budget:.0f}s) exhausted; stopping further space attempts")
                break
            known_door_s = _known_door_for_space(space_name)
            req_gate_s = (
                float(known_door_s)
                if known_door_s is not None
                else float(_hf_ledger.DEFAULT_SPACE_GATE_S)
            )
            # Part 2b Rules 1 & 2 + Part 6 unshadowed mid-walk ceiling_skips counter:
            if active_token is not None and (
                _hf_ledger.is_token_refusal_capped(
                    active_token, req_gate_s, state=ledger_state
                )
                or (
                    self.job_memory is not None
                    and self.job_memory.token_refusal_capped(active_token, req_gate_s)
                )
            ):
                if active_token not in walk_ceiling_skipped:
                    walk_ceiling_skipped.add(active_token)
                    if self.job_memory is not None:
                        self.job_memory.record_ceiling_skip(1)
                continue
            if self.job_memory is not None and (
                self.job_memory.token_dead(active_token)
                or self.job_memory.gate_blocked(space_name, active_token)
            ):
                continue
            # Part 2b Rule 3: mid-walk balance re-check when `known_door_s` is known
            if active_token is not None and known_door_s is not None:
                live_bal = VoxCPMEngine._known_token_balance(active_token, ledger_state=ledger_state)
                if live_bal is not None and live_bal < known_door_s:
                    if self.job_memory is not None:
                        self.job_memory.record_sub_gate_skip(1)
                    continue
            # Part C1: if `space_name` cooled down earlier in this walk (or concurrently),
            # skip it immediately whenever any non-cooling unblocked pair remains ahead.
            if _hf_ledger.is_space_cooling(space_name, state=ledger_state):
                has_non_cooling_ahead = any(
                    (not _hf_ledger.is_space_cooling(rem_sp, state=ledger_state))
                    and (not self._pair_blocked_by_job(rem_sp, rem_tok, _effective_req_gate(rem_sp)))
                    for rem_sp, rem_tok in pairs[attempt:]
                )
                if has_non_cooling_ahead:
                    self._log(
                        f"⏭️ Space '{space_name}' is in 10m timeout cooldown; skipping to healthy Space..."
                    )
                    continue
            if not is_pinned_walk:
                if space_attempts.get(space_name, 0) >= MAX_ATTEMPTS_PER_SPACE:
                    continue
                if walk_space_quota_refusals.get(space_name, 0) >= MAX_PINNED_QUOTA_REFUSALS:
                    has_fresh_space_ahead = any(
                        rem_sp != space_name
                        and walk_space_quota_refusals.get(rem_sp, 0) < MAX_PINNED_QUOTA_REFUSALS
                        and (not _hf_ledger.is_space_cooling(rem_sp, state=ledger_state))
                        and (not self._pair_blocked_by_job(rem_sp, rem_tok, _effective_req_gate(rem_sp)))
                        for rem_sp, rem_tok in pairs[attempt:]
                    )
                    if has_fresh_space_ahead:
                        continue
                if not unpinned_max_fit_jumped and pair_round_idx >= 2 and walk_quota_refusals >= 2:
                    unpinned_max_fit_jumped = True
                    if self.job_memory is not None:
                        self.job_memory.record_max_fit_jump()
                    self._log(
                        f"🚀 VoxCPM 2 Max-Fit jump on Space '{space_name}' "
                        f"after {walk_quota_refusals} Best-Fit quota refusals"
                    )
            else:
                if space_name == cur_pin:
                    # Part P3.1: strict cap applies to non-quota Space errors; quota refusals cap at `pin_quota_cap`.
                    if pinned_non_quota_failures >= MAX_PINNED_SPACE_TOKENS:
                        continue
                    cur_pin_attempts += 1
                    if cur_pin_attempts == 3 and pinned_quota_refusals >= 2:
                        if self.job_memory is not None:
                            self.job_memory.record_max_fit_jump()
                        self._log(
                            f"🚀 VoxCPM 2 Max-Fit jump on pinned Space '{cur_pin}' "
                            f"after {pinned_quota_refusals} Best-Fit quota refusals"
                        )
                elif cur_pin_quota_dead:
                    if space_attempts.get(space_name, 0) >= MAX_ATTEMPTS_PER_SPACE:
                        continue
                    if walk_space_quota_refusals.get(space_name, 0) >= MAX_PINNED_QUOTA_REFUSALS:
                        continue
                    if walk_space_quota_refusals.get(space_name, 0) >= 1:
                        has_untried_alt_ahead = any(
                            rem_sp != cur_pin
                            and rem_sp != space_name
                            and space_attempts.get(rem_sp, 0) == 0
                            and (not _hf_ledger.is_space_cooling(rem_sp, state=ledger_state))
                            and (not self._pair_blocked_by_job(rem_sp, rem_tok, _effective_req_gate(rem_sp)))
                            for rem_sp, rem_tok in pairs[attempt:]
                        )
                        if has_untried_alt_ahead:
                            continue
                    if space_name not in logged_quota_repin_spaces:
                        logged_quota_repin_spaces.add(space_name)
                        self.space_pin.repin_used = True
                        self._log(
                            f"🔀 VoxCPM 2 quota-dead mid-session disjoint re-pin attempt: "
                            f"'{cur_pin}' -> '{space_name}'"
                        )
                elif repin_candidate is not None and space_name == repin_candidate and not self.space_pin.repin_used:
                    self.space_pin.repin_used = True
                    self._log(f"🔀 VoxCPM 2 controlled one-time re-pin attempt: '{cur_pin}' -> '{repin_candidate}'")

            space_attempts[space_name] = space_attempts.get(space_name, 0) + 1
            attempts_made += 1
            tok_masked = mask_hf_token(active_token)
            try:
                self._log(
                    f"🌐 [VoxCPM 2] Attempt {attempt}/{max_attempts} on Space '{space_name}' "
                    f"| Token: {tok_masked} | Pool: {len(tokens_pool)} tokens | chars={len(clean_text)}"
                )
                if progress_cb:
                    try:
                        progress_cb("🎙️ အသံ ဖန်တီးနေပါသည်…")
                    except Exception:
                        pass

                effective_control = control_instruction or DEFAULT_BURMESE_CONTROL
                if ref_file and prompt_text:
                    effective_control = ""
                elif ref_file and not prompt_text and (
                    not control_instruction or control_instruction == DEFAULT_BURMESE_CONTROL
                ):
                    effective_control = DEFAULT_CLONE_FIDELITY_CONTROL
                endpoints = space_api_endpoints(space_name)

                if endpoints["clone"] == "/generate_clone" and not session_mode and ref_file and not prompt_text:
                    self._log(f"ℹ️ Space '{space_name}' cloning needs the reference transcript; skipping to next space...")
                    continue

                attempt_start = time.time()
                attempt_holder: dict[str, Any] = {
                    "job": None,
                    "result_path": None,
                    "gpu_s": None,
                    "exc": None,
                    "t_proc_start": None,
                    "started_ts": None,
                    "stage": "connect",
                    "malformed_empty": False,
                }
                attempt_done_evt = threading.Event()

                def _observe_proc_status(job_obj: Any) -> Optional[Any]:
                    st_obj = job_obj.status()
                    if st_obj is not None and attempt_holder["t_proc_start"] is None:
                        raw_code = getattr(st_obj, "code", None)
                        if raw_code is not None:
                            code_val = str(getattr(raw_code, "value", raw_code)).strip().upper()
                            if code_val in ("PROCESSING", "ITERATING", "PROGRESS"):
                                attempt_holder["t_proc_start"] = time.time()
                    return st_obj

                def _execute_pair_attempt() -> None:
                    try:
                        client = self.get_client(space_name, hf_token=active_token)
                        attempt_holder["started_ts"] = time.time()
                        if active_token:
                            try:
                                _hf_ledger.record_token_synthesis_attempt(
                                    active_token,
                                    now_ts=attempt_holder["started_ts"],
                                )
                            except Exception:
                                pass
                        if session_mode:
                            _sess_submit_kw: dict[str, Any] = dict(
                                text_input=clean_text,
                                control_instruction=effective_control,
                                reference_wav_path_input=ref_file,
                                use_prompt_text=bool(prompt_text),
                                prompt_text_input=prompt_text or "",
                                cfg_value_input=float(cfg_value or 2.0),
                                do_normalize=True,
                                denoise=True,
                                api_name="/generate_session",
                            )
                            if eff_space_seed is not None:
                                _sess_submit_kw["seed"] = eff_space_seed
                            g_job = client.submit(**_sess_submit_kw)
                        elif endpoints["clone"] == "/generate_clone":
                            if ref_file:
                                g_job = client.submit(
                                    ref_audio_path=ref_file,
                                    ref_text=prompt_text,
                                    target_text=clean_text,
                                    api_name=endpoints["clone"],
                                )
                            else:
                                chosen_style = PRESET_MAP_YEYEE.get(preset_voice) if preset_voice else None
                                g_job = client.submit(
                                    style=chosen_style or effective_control,
                                    target_text=clean_text,
                                    api_name=endpoints["style"],
                                )
                        elif "chenchenaoyang" in space_name:
                            g_job = client.submit(
                                text=clean_text,
                                control_instruction=effective_control,
                                ref_wav=ref_file,
                                use_prompt_text=bool(prompt_text),
                                prompt_text_value=prompt_text or "",
                                cfg_value=float(cfg_value or 2.0),
                                do_normalize=True,
                                denoise=True,
                                dit_steps=10.0,
                                api_name="/generate",
                            )
                        else:
                            _gen_submit_kw: dict[str, Any] = dict(
                                text_input=clean_text,
                                control_instruction=effective_control,
                                reference_wav_path_input=ref_file,
                                use_prompt_text=bool(prompt_text),
                                prompt_text_input=prompt_text or "",
                                cfg_value_input=float(cfg_value or 2.0),
                                do_normalize=True,
                                denoise=True,
                                api_name=endpoints["clone"],
                            )
                            if eff_space_seed is not None and endpoints["clone"] == "/generate":
                                _gen_submit_kw["seed"] = eff_space_seed
                            g_job = client.submit(**_gen_submit_kw)

                        attempt_holder["job"] = g_job
                        attempt_holder["stage"] = "poll"
                        while not g_job.done():
                            if abort_evt is not None and abort_evt.is_set():
                                _cancel_gradio_job(g_job)
                                raise VoxCPMAbortedError("abort_event")
                            # Part 4 (#1) + Part C2: cancel orphaned Gradio GPU runs BEFORE raising TimeoutError.
                            if time.time() - attempt_start > attempt_cap_sec:
                                _cancel_gradio_job(g_job)
                                raise TimeoutError(
                                    f"VoxCPM 2 Space '{space_name}' queue timed out after {attempt_cap_sec:g}s"
                                )
                            if time.time() > synth_deadline:
                                _cancel_gradio_job(g_job)
                                raise _FailoverBudgetExhaustedError(
                                    f"VoxCPM 2 total failover budget ({total_budget:.0f}s) exhausted on space '{space_name}'"
                                )

                            try:
                                st = _observe_proc_status(g_job)
                                eta_val = getattr(st, "eta", None)
                                pos_val = getattr(st, "queue_position", None) or getattr(st, "position", None)
                                if eta_val is not None and float(eta_val) > 0:
                                    eta_sec = int(round(float(eta_val)))
                                    if pos_val is not None:
                                        msg = f"⏳ စောင့်ဆိုင်းစာရင်းတွင် နံပါတ် {pos_val} — ခန့်မှန်းကြာချိန် ~{eta_sec}s"
                                    else:
                                        msg = f"⏳ စောင့်ဆိုင်းစာရင်းတွင် စောင့်ဆိုင်းနေပါသည် — ခန့်မှန်းကြာချိန် ~{eta_sec}s"
                                    self._log(msg)
                                    if progress_cb:
                                        try:
                                            progress_cb(msg)
                                        except Exception:
                                            pass
                            except Exception:
                                pass
                            remaining_attempt = attempt_cap_sec - (time.time() - attempt_start)
                            time.sleep(max(0.05, min(2.0, remaining_attempt)))

                        if attempt_holder["t_proc_start"] is None:
                            try:
                                _observe_proc_status(g_job)
                            except Exception:
                                pass
                        attempt_holder["stage"] = "result"
                        raw_result = g_job.result()
                        r_path, r_gpu_s = _resolve_result_and_gpu_seconds(raw_result)
                        attempt_holder["result_path"] = r_path
                        attempt_holder["gpu_s"] = r_gpu_s
                    except BaseException as inner_exc:
                        attempt_holder["exc"] = inner_exc
                    finally:
                        attempt_done_evt.set()

                worker_th = threading.Thread(
                    target=_execute_pair_attempt,
                    name=f"voxcpm-attempt-{attempt}",
                    daemon=True,
                )
                worker_th.start()
                # Give inner poll loop a tiny 0.25s grace so poll-timeout cancels `g_job`
                # synchronously before waking; if `get_client`/`submit`/`result` itself hangs,
                # `wait` still abandons the hung call promptly at ~attempt_cap_sec (Part C2).
                if abort_evt is not None:
                    wait_deadline = time.monotonic() + attempt_cap_sec + 0.25
                    finished = False
                    while True:
                        if abort_evt.is_set():
                            if attempt_holder.get("job") is not None:
                                _cancel_gradio_job(attempt_holder["job"])
                            raise VoxCPMAbortedError("abort_event")
                        rem_w = wait_deadline - time.monotonic()
                        if rem_w <= 0.0:
                            break
                        if attempt_done_evt.wait(timeout=min(1.0, rem_w)):
                            finished = True
                            break
                    if not finished:
                        if attempt_holder.get("job") is not None:
                            _cancel_gradio_job(attempt_holder["job"])
                        if abort_evt.is_set():
                            raise VoxCPMAbortedError("abort_event")
                        raise TimeoutError(
                            f"VoxCPM 2 Space '{space_name}' attempt timed out after {attempt_cap_sec:g}s"
                        )
                elif not attempt_done_evt.wait(timeout=attempt_cap_sec + 0.25):
                    if attempt_holder.get("job") is not None:
                        _cancel_gradio_job(attempt_holder["job"])
                    raise TimeoutError(
                        f"VoxCPM 2 Space '{space_name}' attempt timed out after {attempt_cap_sec:g}s"
                    )
                if attempt_holder["exc"] is not None:
                    raise attempt_holder["exc"]

                result_path_str = attempt_holder["result_path"]
                reported_gpu_s = attempt_holder["gpu_s"]
                eff_started_ts = float(attempt_holder.get("started_ts") or attempt_start)

                if result_path_str and os.path.isfile(result_path_str) and os.path.getsize(result_path_str) > 1000:
                    if eff_pin_enabled:
                        if self.space_pin.pin_if_unset(space_name):
                            self._log(f"📌 VoxCPM 2 Space pinned for job: '{space_name}'")
                        elif (repin_candidate is not None and space_name == repin_candidate) or (
                            cur_pin_quota_dead and space_name != cur_pin
                        ):
                            prev_fam = space_endpoint_family(cur_pin or "")
                            new_fam = space_endpoint_family(space_name)
                            self.pinned_space = space_name
                            if cur_pin and prev_fam != new_fam:
                                self.space_family_switched = True
                                self._log(
                                    f"📌 VoxCPM 2 Space re-pinned for job: '{space_name}' "
                                    f"(space_family_switched=True: {prev_fam} -> {new_fam})"
                                )
                            else:
                                self._log(f"📌 VoxCPM 2 Space re-pinned for job: '{space_name}'")

                    if skip_mastering:
                        shutil.copy2(result_path_str, out_path)
                    else:
                        master_voxcpm_audio(
                            result_path_str,
                            out_path,
                            speed=speed,
                            preset_voice=preset_voice,
                        )
                        if cached_file and (not ref_file or is_persona_ref):
                            try:
                                shutil.copy2(out_path, cached_file)
                            except Exception:
                                pass

                    if is_cpu_demo_space(space_name):
                        eff_debit_arg: Optional[float] = 0.0
                    elif reported_gpu_s is not None:
                        eff_debit_arg = _hf_ledger.compute_method1_debit_s(
                            reported_gpu_s,
                            session_mode=session_mode,
                            chars=len(clean_text),
                        )
                    elif session_mode:
                        eff_debit_arg = session_debit_s
                    else:
                        eff_debit_arg = None

                    was_skipped = VoxCPMEngine._record_success_balance(
                        space_name,
                        active_token,
                        debit_s=eff_debit_arg,
                        attempt_started_ts=eff_started_ts,
                    )
                    if was_skipped is True and self.job_memory is not None:
                        self.job_memory.record_truth_skip_debit(1)
                    self._log(f"✅ VoxCPM 2 Success [{tok_masked}]: {out_path.name} ({out_path.stat().st_size} bytes)")
                    return out_path
                else:
                    attempt_holder["malformed_empty"] = True
                    raise RuntimeError(f"VoxCPM 2 returned empty result from space '{space_name}'")

            except VoxCPMAbortedError:
                raise
            except Exception as e_pair:
                last_err = e_pair
                now_err = time.time()
                attempt_wall_s = max(0.0, now_err - attempt_start)
                t_proc = attempt_holder.get("t_proc_start")
                gpu_elapsed_s = max(0.0, now_err - float(t_proc)) if t_proc is not None else 0.0
                eff_started_ts = float(attempt_holder.get("started_ts") or attempt_start)
                declared_s = (
                    _hf_ledger.session_declared_s(len(clean_text))
                    if session_mode
                    else _hf_ledger.legacy_declared_s(len(clean_text))
                )
                declared_door_s = (
                    _hf_ledger.session_admission_gate_s(len(clean_text))
                    if session_mode
                    else _hf_ledger.legacy_declared_door_s(len(clean_text))
                )
                err_lower = str(e_pair).lower()
                quota_kind = _quota_failure_kind(err_lower)
                if quota_kind is not None:
                    if eff_preferred_token and active_token == eff_preferred_token:
                        self.preferred_token_refused = True
                    quota_failures += 1
                    walk_quota_refusals += 1
                    walk_refusal_wall_s += attempt_wall_s
                    sp_q_cnt = walk_space_quota_refusals.get(space_name, 0) + 1
                    walk_space_quota_refusals[space_name] = sp_q_cnt
                    if is_pinned_walk and space_name == cur_pin:
                        pinned_quota_refusals += 1
                    if self.job_memory is not None:
                        self.job_memory.record_quota_refusal(
                            attempt_wall_s,
                            token=active_token,
                            space_name=space_name,
                            has_token_arg=True,
                        )

                    _adm = _parse_admission_refusal(str(e_pair))
                    if _adm is not None and float(_adm[1]) >= float(_adm[0]):
                        _adm_req, _adm_left = float(_adm[0]), float(_adm[1])
                        if self.job_memory is not None:
                            self.job_memory.record_observed_door(_adm_req)
                            self.job_memory.record_gate(space_name, active_token)
                            self.job_memory.record_quota_dead_space(space_name)
                        walk_space_quota_refusals[space_name] = max(
                            sp_q_cnt, MAX_PINNED_QUOTA_REFUSALS
                        )
                        if is_pinned_walk and space_name == cur_pin and not cur_pin_quota_dead:
                            cur_pin_quota_dead = True
                            self._log(
                                f"🚫 Pinned Space '{cur_pin}' owner/account ZeroGPU quota exhausted "
                                f"({_adm_req:g}s requested vs. {_adm_left:g}s left); rotating to healthy Space..."
                            )
                        else:
                            self._log(
                                f"⚠️ Space '{space_name}' owner/account ZeroGPU quota refused "
                                f"({_adm_req:g}s requested vs. {_adm_left:g}s left); rotating Space..."
                            )
                    else:
                        if _adm is not None:
                            if self.job_memory is not None:
                                self.job_memory.record_observed_door(float(_adm[0]))
                            drift_box: List[float] = []
                            adm_st = VoxCPMEngine._record_admission_refusal(
                                space_name,
                                active_token,
                                _adm[0],
                                _adm[1],
                                update_space_gate=(not session_mode),
                                session_mode=session_mode,
                                session_chars=len(clean_text) if session_mode else None,
                                error_text=str(e_pair),
                                drift_out=drift_box,
                            )
                            if drift_box and self.job_memory is not None:
                                self.job_memory.record_refusal_drift_delta(drift_box[0])
                            if isinstance(adm_st, dict):
                                ledger_state = adm_st
                            refused_gate = float(_adm[0])
                        else:
                            refused_gate = float(req_gate_s)

                        # Part P1.2 & P1.3: record scoped `refused_gate_s` ceiling without hard-zeroing `remaining_s`.
                        if active_token:
                            try:
                                updated_st = _hf_ledger.record_refusal_ceiling(
                                    active_token,
                                    refused_gate,
                                    mark_generic_taint=(_adm is None),
                                )
                                ledger_state = (
                                    updated_st if isinstance(updated_st, dict) else _hf_ledger.load_pool_state()
                                )
                            except Exception:
                                pass

                        if self.job_memory is not None:
                            if quota_kind == "gate":
                                self.job_memory.record_gate(space_name, active_token)
                            self.job_memory.record_refused_gate(
                                active_token,
                                refused_gate,
                                left_s=float(_adm[1]) if _adm is not None else None,
                            )

                        if quota_kind == "gate":
                            self._log(
                                f"⚠️ Token {tok_masked} refused at '{space_name}' admission gate "
                                f"(ceiling<{refused_gate:g}s for 1h); rotating..."
                            )
                        else:
                            if refused_gate <= 65.0 and "maximum allowed" not in err_lower:
                                if self.job_memory is not None:
                                    self.job_memory.record_dead_token(active_token)
                                if active_token:
                                    self._token_cooldowns[active_token] = time.time() + 1800
                                    self._schedule_cooldown_persist()
                            self._log(
                                f"⚠️ Token {tok_masked} hit ZeroGPU quota/runs limit on '{space_name}' "
                                f"(ceiling<{refused_gate:g}s for 1h); rotating..."
                            )

                        if is_pinned_walk and space_name == cur_pin and not cur_pin_quota_dead:
                            if pinned_quota_refusals >= pin_quota_cap:
                                cur_pin_quota_dead = True
                                if self.job_memory is not None:
                                    self.job_memory.record_quota_dead_space(cur_pin)
                                self._log(
                                    f"🚫 Pinned Space '{cur_pin}' hit {pinned_quota_refusals} quota refusals; "
                                    f"allowing disjoint mid-session re-pin..."
                                )
                        elif sp_q_cnt >= MAX_PINNED_QUOTA_REFUSALS and self.job_memory is not None:
                            self.job_memory.record_quota_dead_space(space_name)

                    if _tier_norm != "paid" and (
                        walk_quota_refusals >= FREE_WALK_MAX_QUOTA_REFUSALS
                        or walk_refusal_wall_s >= FREE_WALK_MAX_REFUSAL_WALL_S
                    ):
                        free_refusal_sub_budget_cut = True
                        self._log(
                            f"⚠️ VoxCPM 2 Pair ({space_name}, {tok_masked}) failed: {_format_pair_error(e_pair)}"
                        )
                        self._log(
                            f"⏱️ VoxCPM free walk quota refusal sub-budget reached "
                            f"(refusals={walk_quota_refusals}/{FREE_WALK_MAX_QUOTA_REFUSALS}, "
                            f"refusal_wall_s={walk_refusal_wall_s:.2f}s/{FREE_WALK_MAX_REFUSAL_WALL_S:.1f}s); "
                            f"failing fast"
                        )
                        break
                elif active_token and _is_hf_token_auth_failure(err_lower):
                    if is_pinned_walk and space_name == cur_pin:
                        pinned_non_quota_failures += 1
                    # Part 5 (#3): confirm once via whoami-v2; if still failing (401/403),
                    # mark `auth_dead` for 24 h and exclude from all walks.
                    quarantined = False
                    try:
                        quarantined = _hf_ledger.handle_auth_failure(active_token)
                        ledger_state = _hf_ledger.load_pool_state()
                    except Exception:
                        quarantined = False
                    if quarantined:
                        if self.job_memory is not None:
                            self.job_memory.record_dead_token(active_token)
                        self._token_cooldowns[active_token] = time.time() + 86400
                        self._schedule_cooldown_persist()
                        self._log(f"🚫 Token {tok_masked} confirmed auth_dead via whoami-v2; quarantined for 24h...")
                    else:
                        self._token_cooldowns[active_token] = time.time() + 1800
                        self._schedule_cooldown_persist()
                        self._log(f"⚠️ Token {tok_masked} rejected on '{space_name}'; cooling down for 30m...")
                elif _is_pair_space_timeout(e_pair) or isinstance(e_pair, _FailoverBudgetExhaustedError):
                    if active_token and t_proc is not None and gpu_elapsed_s >= 5.0:
                        fail_debit = round(min(declared_s, gpu_elapsed_s), 2)
                        skipped_f = VoxCPMEngine._record_failure_balance(
                            space_name,
                            active_token,
                            fail_debit,
                            attempt_started_ts=eff_started_ts,
                        )
                        if skipped_f is True and self.job_memory is not None:
                            self.job_memory.record_truth_skip_debit(1)
                        ledger_state = _hf_ledger.load_pool_state()
                    if _is_pair_space_timeout(e_pair):
                        # Part C1 & C4: Space-level 10-minute circuit breaker + running timeout telemetry
                        # (tokens are never cooled down for a hanging Space).
                        job_to_cnt = self.job_memory.record_space_timeout(space_name) if self.job_memory is not None else 1
                        ledger_to_cnt = job_to_cnt
                        try:
                            updated_st = _hf_ledger.record_space_timeout(space_name)
                            if isinstance(updated_st, dict):
                                ledger_state = updated_st
                                ledger_to_cnt = int((updated_st.get("space_timeouts") or {}).get(space_name) or job_to_cnt)
                            else:
                                ledger_state = _hf_ledger.load_pool_state()
                        except Exception:
                            pass
                        self._log(
                            f"🛑 Space '{space_name}' timed out (job_timeouts={job_to_cnt}, "
                            f"ledger_timeouts={ledger_to_cnt}); Space cooled down for 10m (token {tok_masked} kept active)"
                        )
                elif attempt_holder.get("malformed_empty"):
                    if is_pinned_walk and space_name == cur_pin:
                        pinned_non_quota_failures += 1
                    rep_gpu = attempt_holder.get("gpu_s")
                    if rep_gpu is not None:
                        fail_debit = _hf_ledger.compute_method1_debit_s(
                            float(rep_gpu),
                            session_mode=session_mode,
                            chars=len(clean_text),
                        )
                    elif t_proc is not None:
                        fail_debit = round(min(declared_s, max(2.0, gpu_elapsed_s)), 2)
                    else:
                        fail_debit = 0.0
                    if active_token and fail_debit > 0.0:
                        skipped_f = VoxCPMEngine._record_failure_balance(
                            space_name,
                            active_token,
                            fail_debit,
                            attempt_started_ts=eff_started_ts,
                        )
                        if skipped_f is True and self.job_memory is not None:
                            self.job_memory.record_truth_skip_debit(1)
                        ledger_state = _hf_ledger.load_pool_state()
                elif _is_pair_transport_error(e_pair, stage=attempt_holder.get("stage")):
                    if is_pinned_walk and space_name == cur_pin:
                        pinned_non_quota_failures += 1
                    if active_token and t_proc is not None and gpu_elapsed_s >= 5.0:
                        fail_debit = round(min(declared_s, gpu_elapsed_s), 2)
                        skipped_f = VoxCPMEngine._record_failure_balance(
                            space_name,
                            active_token,
                            fail_debit,
                            attempt_started_ts=eff_started_ts,
                        )
                        if skipped_f is True and self.job_memory is not None:
                            self.job_memory.record_truth_skip_debit(1)
                        ledger_state = _hf_ledger.load_pool_state()
                else:
                    if is_pinned_walk and space_name == cur_pin:
                        pinned_non_quota_failures += 1
                    if active_token and not (attempt_wall_s < 3.0 and gpu_elapsed_s < 3.0) and t_proc is not None:
                        fail_debit = round(min(declared_door_s, max(3.0, gpu_elapsed_s)), 2)
                        skipped_f = VoxCPMEngine._record_failure_balance(
                            space_name,
                            active_token,
                            fail_debit,
                            attempt_started_ts=eff_started_ts,
                        )
                        if skipped_f is True and self.job_memory is not None:
                            self.job_memory.record_truth_skip_debit(1)
                        ledger_state = _hf_ledger.load_pool_state()
                if (
                    _tier_norm == "paid"
                    and quota_kind is None
                    and not (active_token and _is_hf_token_auth_failure(err_lower))
                    and not isinstance(e_pair, _FailoverBudgetExhaustedError)
                ):
                    burst_cls = _classify_non_quota_burst_error(
                        e_pair,
                        err_lower=err_lower,
                        stage=attempt_holder.get("stage"),
                    )
                    if burst_cls:
                        non_quota_error_spaces.setdefault(burst_cls, set()).add(space_name)
                self._log(f"⚠️ VoxCPM 2 Pair ({space_name}, {tok_masked}) failed: {_format_pair_error(e_pair)}")
                time.sleep(0.5)

        if is_pinned_walk and cur_pin_quota_dead and cur_pin and self.pinned_space == cur_pin:
            self.pinned_space = None
            self.space_pin.repin_used = False

        # Fallback to the Edge-TTS studio persona engine — ONLY when allow_fallback=True
        # (never allowed on VoxCPM clone jobs — Part 2).
        if not allow_fallback:
            _pure_quota = all_pairs_blocked or (
                attempts_made > 0 and quota_failures >= attempts_made
            )
            _dr_clause = (
                _tier_norm == "paid"
                and deadline_cut
                and attempts_made >= 1
                and quota_failures >= 1
            )
            if _pure_quota or _dr_clause or free_refusal_sub_budget_cut:
                if _dr_clause and not _pure_quota:
                    self._log("🅿️ VoxCPM paid walk cut by the failover budget with quota refusals seen — treating as quota exhaustion (park-eligible)")
                raise VoxCPMQuotaExhaustedError(
                    f"VoxCPM 2 quota exhausted on every space/token available to this job: {last_err}"
                ) from last_err
            if _tier_norm == "paid" and non_quota_error_spaces:
                burst_hit = next(
                    (
                        (cls_key, sorted(sp_set))
                        for cls_key, sp_set in non_quota_error_spaces.items()
                        if len(sp_set) >= 2
                    ),
                    None,
                )
                if burst_hit is not None:
                    cls_key, sp_list = burst_hit
                    self._log(
                        f"⛈️ VoxCPM paid walk Space-wide non-quota burst congestion "
                        f"(class={cls_key}, spaces={sp_list}); classifying as congestion"
                    )
                    raise VoxCPMSpacePopulationCongestionError(
                        f"VoxCPM 2 Space-wide non-quota burst congestion ({cls_key}) across {len(sp_list)} Spaces ({', '.join(sp_list)}): {last_err}"
                    ) from last_err
            raise RuntimeError(
                f"VoxCPM 2 speech synthesis failed after retrying all tokens and spaces: {last_err}"
            ) from last_err
        self.last_fallback_reason = str(last_err)
        logger.warning(
            "EDGE_FALLBACK_USED: all suitable VoxCPM spaces failed (%s); using Edge TTS persona fallback — voice will differ from the VoxCPM preview",
            last_err,
        )
        self._log(f"⚠️ EDGE_FALLBACK_USED: VoxCPM 2 spaces unavailable ({last_err}). Invoking Edge TTS persona fallback...")
        if progress_cb:
            try:
                progress_cb("🔄 VoxCPM Queue အချိန်ကုန်နေသဖြင့် အရန် Studio Neural Audio ဖြင့် ဖန်တီးပေးနေပါသည်...")
            except Exception:
                pass

        try:
            from app.services.curated_voices import synthesize_curated_persona, get_curated_voice
            pid = preset_voice or "komin"
            if not get_curated_voice(pid):
                is_fem = any(w in str(control_instruction).lower() for w in ["female", "woman", "girl", "hnin", "nadi", "may", "နှင်း", "နဒီ", "မေမေ"])
                pid = "mahnin" if is_fem else "komin"

            synthesize_curated_persona(clean_text, pid, out_path, speed=speed, log_fn=self.log_fn)
            if out_path.is_file() and out_path.stat().st_size > 1000:
                self.last_fallback_used = True
                if fallback_cb:
                    try:
                        fallback_cb(str(last_err))
                    except Exception:
                        pass
                self._log(f"✅ Fallback Studio Audio successfully delivered: {out_path.name} ({out_path.stat().st_size} bytes)")
                return out_path
        except Exception as e_fb:
            logger.warning("Neural fallback error: %s", e_fb)

        raise RuntimeError(
            f"VoxCPM 2 speech synthesis failed after retrying all tokens and spaces: {last_err}"
        )


__all__ = ["VoxCPMEngine", "DEFAULT_VOXCPM_SPACE", "DEFAULT_BURMESE_CONTROL", "DEFAULT_CLONE_FIDELITY_CONTROL", "get_available_hf_tokens", "space_supports_clone", "is_voxcpm_v1_space", "is_cpu_demo_space", "master_voxcpm_audio", "space_api_endpoints", "space_endpoint_family", "SPACE_API_ENDPOINTS", "MAX_ATTEMPTS_PER_SPACE", "MAX_PINNED_SPACE_TOKENS", "MAX_REPIN_SPACE_TOKENS", "MAX_PINNED_QUOTA_REFUSALS", "PAIR_ATTEMPT_TIMEOUT_CAP_SECONDS", "SEGMENT_BUDGET_FREE_SECONDS", "SEGMENT_BUDGET_PAID_SECONDS", "TOKEN_BALANCE_BUCKET_SECONDS", "FREE_WALK_MAX_QUOTA_REFUSALS", "FREE_WALK_MAX_REFUSAL_WALL_S", "EXPIRING_RESET_HORIZON_SECONDS", "TRANSIENT_RETRY_BACKOFF_SECONDS", "is_hf_expiring_quota_first_enabled", "is_voxcpm_capacity_or_congestion_error", "is_voxcpm_free_congestion_error", "has_solvent_voxcpm_tokens", "PRESET_MAP_YEYEE", "DEFAULT_VOXCPM_SPACES", "JobQuotaMemory", "JobSpacePin", "VoxCPMQuotaExhaustedError", "_resolve_result_path", "_resolve_result_and_gpu_seconds"]
