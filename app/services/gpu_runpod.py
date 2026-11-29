"""GPU tier: VoxCPM2 on RunPod Serverless for PAID voice-clone jobs (Rounds 3 + 4).

Design source: ``gpu_tier_design_report.md`` (consult 2026-11-29, owner decisions
D1–D13 + the GPU-concurrency amendment). This module owns everything RunPod:

* ``RunPodClient`` — async ``/run`` + ``/status`` polling (never ``/runsync``),
  ``/cancel``, ``/health`` and the ``myself { clientBalance }`` GraphQL query.
  Every ``/run`` carries the per-request ``policy`` (ttl 900 000 ms as a privacy
  control, executionTimeout from ``gpu_slice_timeout_s``).
* The error taxonomy the worker relies on (report Q8 trap #2 — load-bearing):
  ``GpuUnavailableError`` (capacity / availability -> re-route to HF) is NOT a
  ``TimeoutError`` and its message never contains any marker that
  ``voxcpm_engine.is_voxcpm_capacity_or_congestion_error`` /
  ``_quota_failure_kind`` would read as ZeroGPU congestion or quota;
  ``GpuJobError`` (non-capacity -> existing failure path); and
  ``GpuEmptyResultError`` (handler ``[empty]`` -> the engine's existing
  empty-result behaviour).
* ``aj_gpu:state`` (BotSetting JSON, same pattern as ``aj_hf:*``): breaker,
  balance snapshot, health snapshot, spend since snapshot, reconcile factor ``k``
  and alert latches. In-memory fallback when the sync store is unavailable
  (SQLite / unit tests), exactly like the HF ledger.
* Eligibility (``gpu_route_for_user``), mid-job kill-switch re-check, cost
  projection / per-job cost estimate, and the balance-guard tick used by
  ``gpu_guard_loop`` in ``app/webapp/server.py``.

Secrets: ``RUNPOD_API_KEY`` / ``RUNPOD_ENDPOINT_ID`` (+ the ``_RESERVE`` pair) are
read from the process environment only. They are never Settings fields, never
registered as dynamic settings, never logged, and never stringified into errors.
With no key configured the GPU tier is simply unavailable (route -> HF).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from app.config import settings
from app.services.key_rotation import botsetting_sync_read, botsetting_sync_write

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────

GPU_STATE_STORE_KEY = "aj_gpu:state"
GPU_MODES = ("off", "admin", "canary", "paid")

RUNPOD_API_BASE = "https://api.runpod.ai/v2"
RUNPOD_GRAPHQL_URL = "https://api.runpod.io/graphql"

# Privacy control (D11): RunPod deletes the job record (incl. the base64
# reference in its input) 15 minutes after submission.
JOB_TTL_MS = 900_000

POLL_INTERVAL_START_S = 1.5
POLL_INTERVAL_MAX_S = 3.0
POLL_INTERVAL_STEP_S = 0.5
POLL_TRANSPORT_MAX_CONSECUTIVE_ERRORS = 5
SUBMIT_TRANSIENT_RETRIES = 2
SUBMIT_RETRY_BACKOFF_S = (1.0, 2.0)
HTTP_TIMEOUT_S = 30.0
# Grace on top of the per-request executionTimeout before the client gives up
# on an IN_PROGRESS job RunPod has not terminated itself.
EXEC_CLIENT_GRACE_S = 30.0
# Q5 signal (a): health "throttled and empty" sustained this long = no capacity.
THROTTLED_EMPTY_SUSTAIN_S = 60.0
HEALTH_PROBE_AFTER_QUEUE_S = 30.0
HEALTH_PROBE_INTERVAL_S = 30.0
# Lower bound for a later slice's IN_QUEUE allowance after valve clamping, so
# a warm pickup (measured 0.8-2.6 s) is never refused by arithmetic.
MIN_QUEUE_LIMIT_S = 15.0

# Reference transport (report Q1): raw bytes up to 6 MB, else lossless FLAC,
# and still > 7 MB -> unavailable (the job re-routes to HF).
REFERENCE_RAW_MAX_BYTES = 6 * 1024 * 1024
REFERENCE_FLAC_MAX_BYTES = 7 * 1024 * 1024

# Balance guard (D4 values live in settings; these are structural).
STATE_FRESH_MAX_AGE_S = 900.0  # older balance snapshot = "unknown"
PROJECTION_MULTIPLIER = 1.5
STALE_COMFORT_MULTIPLIER = 2.0  # stale snapshot needs >= 2x the floor left after projection
STUCK_WORKER_ALERT_S = 180.0
DEFAULT_RECONCILE_K = 1.15
RECONCILE_K_MIN = 0.8
RECONCILE_K_MAX = 3.0
RECONCILE_MIN_SAMPLE_USD = 0.05

# Cost projection (report Q6 formula; conservative constants until the
# daily reconcile calibrates k — D13: measured, never hardware names).
MEASURED_CHARS_PER_SECOND = 17.6
PROJECTION_RTF = 0.9
PROJECTION_IO_S_PER_SLICE = 1.0
PROJECTION_IDLE_TAIL_S = 10.0
PROJECTION_COLD_START_S = 45.0
PROJECTION_SLICE_CHARS = 850

STATE_CACHE_TTL_S = 5.0

# Handler error kinds (report Q1 ERR contract).
_JOB_ERROR_KINDS = frozenset({"bad_input", "output_too_large", "internal"})
_UNAVAILABLE_ERROR_KINDS = frozenset({"oom", "cuda"})
_HANDLER_KIND_RE = re.compile(r"\[([a-z_]+)\]")

# Words the HF congestion / quota classifiers react to. GPU error messages are
# built from controlled vocabulary, and this scrub is a second line of defence.
_CLASSIFIER_MARKERS = (
    "timed out",
    "timeout",
    "no gpu was available",
    "zerogpu",
    "quota",
    "runs limit",
    "402",
    "payment required",
    "maximum allowed",
    "total failover budget",
    "queue timed out",
)


def _scrub(text: str) -> str:
    out = str(text or "")
    low = out.lower()
    for marker in _CLASSIFIER_MARKERS:
        idx = low.find(marker)
        while idx != -1:
            out = out[:idx] + "#" * len(marker) + out[idx + len(marker):]
            low = out.lower()
            idx = low.find(marker)
    return out


# ── Error taxonomy ──────────────────────────────────────────────────

class GpuUnavailableError(RuntimeError):
    """Capacity / availability class: the job re-routes to HF (sticky, D8).

    Deliberately a ``RuntimeError`` and NOT a ``TimeoutError``; always raised
    outside any ``except`` block (``from None``) so no ``__cause__`` /
    ``__context__`` chain can lead the HF congestion classifier to a transport
    timeout. ``kind`` carries the machine reason; ``str()`` never carries
    provider text or classifier marker words.
    """

    def __init__(self, kind: str, message: str = "") -> None:
        self.kind = str(kind or "unavailable")
        msg = _scrub(f"gpu_unavailable[{self.kind}] {message}".strip())
        super().__init__(msg)


class GpuJobError(RuntimeError):
    """Non-capacity class (bad input, output too large, handler internal error,
    malformed response, transport hash mismatch): the existing failure path."""

    def __init__(self, kind: str, message: str = "") -> None:
        self.kind = str(kind or "internal")
        msg = _scrub(f"gpu_job_error[{self.kind}] {message}".strip())
        super().__init__(msg)


class GpuEmptyResultError(RuntimeError):
    """Handler ``[empty]`` — mapped by the engine onto its existing
    empty-result behaviour (not a GpuUnavailableError / GpuJobError)."""


class _PollHttpError(GpuUnavailableError):
    """Internal HTTP status failure during ``poll()`` carrying ``http_code``."""

    def __init__(self, kind: str, message: str = "", *, http_code: int = 0) -> None:
        super().__init__(kind, message)
        self.http_code = int(http_code)


# ── Settings helpers ────────────────────────────────────────────────

def _setting(name: str, default: Any) -> Any:
    try:
        val = getattr(settings, name, default)
    except Exception:
        return default
    return default if val is None else val


def _float_setting(name: str, default: float) -> float:
    try:
        return float(_setting(name, default))
    except (TypeError, ValueError):
        return float(default)


def _int_setting(name: str, default: int) -> int:
    try:
        return int(_setting(name, default))
    except (TypeError, ValueError):
        return int(default)


def gpu_tier_mode() -> str:
    raw = str(_setting("gpu_tier_mode", "off") or "off").strip().lower()
    return raw if raw in GPU_MODES else "off"


def gpu_tier_enabled() -> bool:
    return gpu_tier_mode() != "off"


def canary_user_ids() -> set[int]:
    raw = str(_setting("gpu_canary_user_ids", "") or "")
    out: set[int] = set()
    for part in re.split(r"[\s,;]+", raw):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            continue
    return out


def max_concurrent_gpu_jobs() -> int:
    return max(0, _int_setting("gpu_max_concurrent_jobs", 10))


def valve_wait_s() -> float:
    return max(0.0, _float_setting("gpu_valve_wait_s", 600.0))


def cold_allowance_s() -> float:
    return max(1.0, _float_setting("gpu_cold_allowance_s", 300.0))


def later_slice_queue_wait_s() -> float:
    return max(1.0, _float_setting("gpu_queue_wait_later_slices_s", 90.0))


def slice_timeout_s() -> float:
    return max(5.0, _float_setting("gpu_slice_timeout_s", 150.0))


def breaker_cooldown_s() -> float:
    return max(1.0, _float_setting("gpu_breaker_cooldown_s", 600.0))


def balance_check_interval_s() -> float:
    return max(30.0, _float_setting("gpu_balance_check_interval_s", 300.0))


def alert_balance_usd() -> float:
    return _float_setting("gpu_alert_balance_usd", 1.50)


def low_balance_usd() -> float:
    return _float_setting("gpu_low_balance_usd", 0.75)


def cost_per_s_usd() -> float:
    return max(0.0, _float_setting("gpu_cost_per_s_usd", 0.00037))


def slice_call_cap(planned_slices: int) -> int:
    mult = max(1.0, _float_setting("gpu_max_slice_calls_per_job_mult", 3.0))
    return max(1, int(math.ceil(mult * max(1, int(planned_slices or 1)))))


# ── Accounts (env-only secrets) ─────────────────────────────────────

@dataclass(frozen=True)
class RunPodAccount:
    name: str
    api_key: str = field(repr=False)
    endpoint_id: str

    def __repr__(self) -> str:  # never leak the key
        return f"RunPodAccount(name={self.name!r}, endpoint_id={self.endpoint_id!r})"


_RESERVE_FALLBACK_LOGGED = False
_RESERVE_LOG_LOCK = threading.Lock()


def resolve_account() -> Optional[RunPodAccount]:
    """Active account from ``gpu_active_account``.

    ``reserve`` uses the ``_RESERVE`` env pair; while that pair is absent
    (D10: not provisioned yet) it falls back to primary and logs once.
    Returns None when no usable key/endpoint pair exists (GPU unavailable).
    """
    global _RESERVE_FALLBACK_LOGGED
    want = str(_setting("gpu_active_account", "primary") or "primary").strip().lower()
    if want == "reserve":
        key = (os.environ.get("RUNPOD_API_KEY_RESERVE") or "").strip()
        ep = (os.environ.get("RUNPOD_ENDPOINT_ID_RESERVE") or "").strip()
        if key and ep:
            return RunPodAccount("reserve", key, ep)
        with _RESERVE_LOG_LOCK:
            if not _RESERVE_FALLBACK_LOGGED:
                _RESERVE_FALLBACK_LOGGED = True
                logger.warning(
                    "gpu_account: gpu_active_account=reserve but the reserve RunPod "
                    "key/endpoint is not provisioned; using primary"
                )
    key = (os.environ.get("RUNPOD_API_KEY") or "").strip()
    ep = (os.environ.get("RUNPOD_ENDPOINT_ID") or "").strip()
    if key and ep:
        return RunPodAccount("primary", key, ep)
    return None


def gpu_configured() -> bool:
    return resolve_account() is not None


# ── aj_gpu:state ────────────────────────────────────────────────────

_STATE_LOCK = threading.Lock()
_MEM_STATE: dict[str, Any] = {}
_STATE_CACHE: tuple[float, dict[str, Any]] | None = None


def _default_state() -> dict[str, Any]:
    return {
        "breaker": {"open_until": 0.0, "reason": "", "opened_at": 0.0},
        "balance": {"usd": None, "ts": 0.0, "account": ""},
        "health": {"ts": 0.0, "workers": {}, "jobs": {}, "throttled_empty_since": None,
                   "busy_idle_since": None},
        "spend_since_snapshot_usd": 0.0,
        "reconcile": {"k": DEFAULT_RECONCILE_K, "day": "", "est_sum_usd": 0.0,
                      "actual_delta_usd": None, "ts": 0.0, "day_start_balance": None},
        "alerts": {"low_balance_alerted": False, "stuck_alerted_ts": 0.0},
        "last_check_ts": 0.0,
    }


def _merge_defaults(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    base = _default_state()
    if not isinstance(raw, Mapping):
        return base
    for key, val in raw.items():
        if isinstance(base.get(key), dict) and isinstance(val, Mapping):
            merged = dict(base[key])
            merged.update(dict(val))
            base[key] = merged
        else:
            base[key] = val
    return base


def load_state(*, force: bool = False) -> dict[str, Any]:
    """Read ``aj_gpu:state`` (5 s in-process cache; in-memory fallback)."""
    global _STATE_CACHE
    now = time.time()
    if not force and _STATE_CACHE is not None and (now - _STATE_CACHE[0]) < STATE_CACHE_TTL_S:
        return json.loads(json.dumps(_STATE_CACHE[1]))
    raw = None
    try:
        raw = botsetting_sync_read(GPU_STATE_STORE_KEY)
    except Exception:
        raw = None
    parsed: Any = None
    if raw:
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
    with _STATE_LOCK:
        if parsed is None:
            parsed = dict(_MEM_STATE) if _MEM_STATE else None
        state = _merge_defaults(parsed)
        _STATE_CACHE = (now, json.loads(json.dumps(state)))
    return state


def save_state(state: Mapping[str, Any]) -> bool:
    global _STATE_CACHE, _MEM_STATE
    clean = _merge_defaults(state)
    try:
        payload = json.dumps(clean, separators=(",", ":"))
    except Exception:
        return False
    with _STATE_LOCK:
        _MEM_STATE = json.loads(payload)
        _STATE_CACHE = (time.time(), json.loads(payload))
    try:
        return bool(botsetting_sync_write(GPU_STATE_STORE_KEY, payload))
    except Exception:
        return False


def update_state(mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    state = load_state(force=True)
    mutator(state)
    save_state(state)
    return state


_REROUTE_LOCK = threading.Lock()
_REROUTED_JOBS: dict[str, dict[str, Any]] = {}


def mark_job_rerouted_to_hf(job_id: str, reason: str, *, slices_on_gpu: int = 0) -> None:
    """Record a sticky in-process re-route to HF for ``job_id`` (durable via DB in Round 4)."""
    with _REROUTE_LOCK:
        _REROUTED_JOBS[str(job_id)] = {
            "route": "hf",
            "reroute_reason": str(reason or "unavailable"),
            "slices_on_gpu": max(0, int(slices_on_gpu or 0)),
            "ts": time.time(),
        }


def get_job_rerouted_info(job_id: str) -> Optional[dict[str, Any]]:
    with _REROUTE_LOCK:
        info = _REROUTED_JOBS.get(str(job_id))
        return dict(info) if info is not None else None


def clear_job_rerouted(job_id: str) -> None:
    with _REROUTE_LOCK:
        _REROUTED_JOBS.pop(str(job_id), None)


def reset_gpu_state_for_tests() -> None:
    global _STATE_CACHE, _MEM_STATE, _RESERVE_FALLBACK_LOGGED
    with _STATE_LOCK:
        _MEM_STATE = {}
        _STATE_CACHE = None
    with _REROUTE_LOCK:
        _REROUTED_JOBS.clear()
    _RESERVE_FALLBACK_LOGGED = False


# ── Breaker ─────────────────────────────────────────────────────────

def breaker_open(state: Mapping[str, Any] | None = None, *, now: float | None = None) -> bool:
    st = state if state is not None else load_state()
    ts = time.time() if now is None else float(now)
    try:
        return float((st.get("breaker") or {}).get("open_until") or 0.0) > ts
    except Exception:
        return False


def trip_breaker(reason: str, *, cooldown_s: float | None = None, now: float | None = None) -> None:
    ts = time.time() if now is None else float(now)
    dur = breaker_cooldown_s() if cooldown_s is None else max(1.0, float(cooldown_s))

    def _mut(st: dict[str, Any]) -> None:
        br = st.setdefault("breaker", {})
        was_open = float(br.get("open_until") or 0.0) > ts
        br["open_until"] = max(float(br.get("open_until") or 0.0), ts + dur)
        br["reason"] = str(reason)[:64]
        if not was_open:
            br["opened_at"] = ts
            logger.warning("gpu_breaker transition=open reason=%s cooldown_s=%.0f", reason, dur)

    update_state(_mut)


def clear_breaker() -> None:
    def _mut(st: dict[str, Any]) -> None:
        br = st.setdefault("breaker", {})
        if float(br.get("open_until") or 0.0) > time.time():
            logger.info("gpu_breaker transition=closed reason=manual_clear")
        br["open_until"] = 0.0
        br["reason"] = ""

    update_state(_mut)


# ── Balance estimate / projections ──────────────────────────────────

def reconcile_k(state: Mapping[str, Any] | None = None) -> float:
    st = state if state is not None else load_state()
    try:
        k = float((st.get("reconcile") or {}).get("k") or DEFAULT_RECONCILE_K)
    except Exception:
        k = DEFAULT_RECONCILE_K
    return min(RECONCILE_K_MAX, max(RECONCILE_K_MIN, k))


def balance_estimate(state: Mapping[str, Any] | None = None, *, now: float | None = None) -> tuple[Optional[float], bool]:
    """``(balance_est_usd, fresh)``: last snapshot minus Σ cost_est since it.
    ``balance_est`` is None when no snapshot exists yet."""
    st = state if state is not None else load_state()
    ts = time.time() if now is None else float(now)
    bal = st.get("balance") or {}
    usd = bal.get("usd")
    if usd is None:
        return None, False
    try:
        est = float(usd) - max(0.0, float(st.get("spend_since_snapshot_usd") or 0.0))
    except Exception:
        return None, False
    fresh = (ts - float(bal.get("ts") or 0.0)) <= STATE_FRESH_MAX_AGE_S
    return round(est, 6), fresh


def projected_job_cost_usd(chars: int, *, state: Mapping[str, Any] | None = None) -> float:
    """Report Q6 formula, conservative: R × (RTF×A + n×t_io + idle + cold) × k."""
    n_chars = max(0, int(chars or 0))
    audio_s = n_chars / MEASURED_CHARS_PER_SECOND
    n_slices = max(1, int(math.ceil(n_chars / float(PROJECTION_SLICE_CHARS)))) if n_chars else 1
    gpu_s = (
        PROJECTION_RTF * audio_s
        + n_slices * PROJECTION_IO_S_PER_SLICE
        + PROJECTION_IDLE_TAIL_S
        + PROJECTION_COLD_START_S
    )
    return round(cost_per_s_usd() * gpu_s * reconcile_k(state), 6)


def job_cost_estimate_usd(
    execution_s_total: float,
    cold_start_s: float = 0.0,
    *,
    state: Mapping[str, Any] | None = None,
) -> float:
    """Per-job logged figure: ``R × (Σ executionTime + cold_start_s) × k``.
    Handler ``gpu_seconds_used`` is RTF telemetry only and never enters this."""
    secs = max(0.0, float(execution_s_total or 0.0)) + max(0.0, float(cold_start_s or 0.0))
    return round(cost_per_s_usd() * secs * reconcile_k(state), 6)


def record_spend(cost_usd: float) -> None:
    """Accumulate a slice/job cost estimate against the balance snapshot."""
    amt = max(0.0, float(cost_usd or 0.0))
    if amt <= 0:
        return

    def _mut(st: dict[str, Any]) -> None:
        st["spend_since_snapshot_usd"] = round(float(st.get("spend_since_snapshot_usd") or 0.0) + amt, 6)
        rec = st.setdefault("reconcile", {})
        rec["est_sum_usd"] = round(float(rec.get("est_sum_usd") or 0.0) + amt, 6)

    try:
        update_state(_mut)
    except Exception:
        logger.debug("gpu: record_spend failed", exc_info=True)


# ── Eligibility ─────────────────────────────────────────────────────

@dataclass(frozen=True)
class GpuRouteDecision:
    allowed: bool
    reason: str
    balance_est_usd: Optional[float] = None


def gpu_route_for_user(
    user_id: int | None,
    *,
    is_paid: bool,
    is_admin: bool,
    projected_cost_usd: float | None = None,
    state: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> GpuRouteDecision:
    """May this user's clone job run on the GPU tier right now?

    Order: mode -> tier (Free NEVER) -> mode membership -> account configured ->
    breaker -> balance. ``gpu_tier_mode=off`` returns before any I/O, so the
    flag-off path is byte-identical to pre-GPU behaviour.
    """
    mode = gpu_tier_mode()
    if mode == "off":
        return GpuRouteDecision(False, "mode_off")
    if not (is_paid or is_admin):
        return GpuRouteDecision(False, "not_paid")
    if mode == "admin" and not is_admin:
        return GpuRouteDecision(False, "mode_admin_only")
    if mode == "canary" and not is_admin:
        try:
            uid = int(user_id) if user_id is not None else None
        except (TypeError, ValueError):
            uid = None
        if uid is None or uid not in canary_user_ids():
            return GpuRouteDecision(False, "mode_canary_only")
    if not gpu_configured():
        return GpuRouteDecision(False, "not_configured")
    st = state if state is not None else load_state()
    ts = time.time() if now is None else float(now)
    if breaker_open(st, now=ts):
        return GpuRouteDecision(False, "breaker_open")
    est, fresh = balance_estimate(st, now=ts)
    floor = low_balance_usd()
    if est is None:
        # No snapshot yet (guard loop not run). Soak-only allowance: the admin
        # ladder step may proceed; canary/paid wait for a real balance read.
        if mode == "admin":
            return GpuRouteDecision(True, "ok_balance_unknown_admin_soak")
        return GpuRouteDecision(False, "balance_unknown")
    proj = max(0.0, float(projected_cost_usd or 0.0))
    if est <= floor:
        return GpuRouteDecision(False, "low_balance", est)
    if fresh:
        if est - PROJECTION_MULTIPLIER * proj < floor:
            return GpuRouteDecision(False, "low_balance_projection", est)
        return GpuRouteDecision(True, "ok", est)
    if est - PROJECTION_MULTIPLIER * proj < floor * STALE_COMFORT_MULTIPLIER:
        return GpuRouteDecision(False, "balance_stale_margin", est)
    return GpuRouteDecision(True, "ok_stale", est)


def midjob_route_allowed(ctx: Mapping[str, Any] | None) -> GpuRouteDecision:
    """Kill-switch re-check before each slice (rollback takes effect mid-job).
    No cost projection here — only mode / membership / breaker / balance floor."""
    if ctx is not None:
        c = dict(ctx)
        return gpu_route_for_user(
            c.get("user_id"),
            is_paid=bool(c.get("is_paid", True)),
            is_admin=bool(c.get("is_admin", False)),
            projected_cost_usd=0.0,
        )
    mode = gpu_tier_mode()
    if mode == "off":
        return GpuRouteDecision(False, "mode_off")
    if not gpu_configured():
        return GpuRouteDecision(False, "not_configured")
    st = load_state()
    if breaker_open(st):
        return GpuRouteDecision(False, "breaker_open")
    est, _fresh = balance_estimate(st)
    if est is not None and est <= low_balance_usd():
        return GpuRouteDecision(False, "low_balance", est)
    return GpuRouteDecision(True, "ok", est)


# ── HTTP client ─────────────────────────────────────────────────────

_SUBMIT_REFUSAL_WORDS = {
    401: "unauthorized",
    402: "insufficient_funds",
    403: "forbidden",
    429: "rate_limited",
}


def _status_word(code: int) -> str:
    if code in _SUBMIT_REFUSAL_WORDS:
        return _SUBMIT_REFUSAL_WORDS[code]
    if 500 <= code < 600:
        return "server_error"
    return f"http_{code // 100}xx"


def _ms_to_s(val: Any) -> float:
    try:
        return max(0.0, float(val or 0.0)) / 1000.0
    except (TypeError, ValueError):
        return 0.0


@dataclass
class SliceResult:
    output: dict[str, Any]
    job_id: str
    delay_s: float
    execution_s: float
    queue_wait_s: float
    status: str


class RunPodClient:
    """Thin synchronous RunPod Serverless client (runs inside the engine's
    executor thread). ``http`` is any object with httpx.Client-style
    ``post``/``get``; tests inject ``httpx.Client(transport=MockTransport)``."""

    def __init__(
        self,
        account: RunPodAccount,
        *,
        http: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.account = account
        self._own_http = http is None
        if http is None:
            import httpx

            http = httpx.Client(timeout=HTTP_TIMEOUT_S)
        self.http = http
        self._sleep = sleep
        self._mono = monotonic

    # -- plumbing --
    @property
    def _base(self) -> str:
        return f"{RUNPOD_API_BASE}/{self.account.endpoint_id}"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.account.api_key}", "Content-Type": "application/json"}

    def close(self) -> None:
        if self._own_http:
            try:
                self.http.close()
            except Exception:
                pass

    # -- operations --
    def submit(
        self,
        payload: Mapping[str, Any],
        *,
        execution_timeout_s: float | None = None,
    ) -> str:
        eff_exec_s = slice_timeout_s() if execution_timeout_s is None else float(execution_timeout_s)
        body = {
            "input": dict(payload),
            "policy": {
                "ttl": JOB_TTL_MS,
                "executionTimeout": int(max(5.0, eff_exec_s) * 1000),
            },
        }
        pending: Optional[GpuUnavailableError] = None
        last_code = 0
        last_word = "transport"
        for attempt in range(SUBMIT_TRANSIENT_RETRIES + 1):
            code = 0
            data: Any = None
            transport_failed = False
            try:
                resp = self.http.post(f"{self._base}/run", json=body, headers=self._headers())
                code = int(getattr(resp, "status_code", 0) or 0)
                try:
                    data = resp.json()
                except Exception:
                    data = None
            except Exception:
                transport_failed = True
            if not transport_failed and 200 <= code < 300:
                job_id = str((data or {}).get("id") or "") if isinstance(data, Mapping) else ""
                if job_id:
                    return job_id
                raise GpuJobError("malformed_response", "submit returned no job id")
            last_code = code
            last_word = "transport" if transport_failed else _status_word(code)
            pending = GpuUnavailableError(f"submit_{last_word}", "submit failed after retries")
            if attempt < SUBMIT_TRANSIENT_RETRIES:
                self._sleep(SUBMIT_RETRY_BACKOFF_S[min(attempt, len(SUBMIT_RETRY_BACKOFF_S) - 1)])
        trip_breaker(
            f"submit_{last_word}",
            cooldown_s=(breaker_cooldown_s() * 6) if last_code == 402 else None,
        )
        assert pending is not None
        raise pending from None

    def poll(self, job_id: str) -> dict[str, Any]:
        try:
            resp = self.http.get(f"{self._base}/status/{job_id}", headers=self._headers())
        except Exception:
            raise _PollHttpError("poll_transport", "status request failed", http_code=0) from None
        code = int(getattr(resp, "status_code", 0) or 0)
        if code == 404:
            raise _PollHttpError("job_record_missing", "status record gone", http_code=404)
        if not (200 <= code < 300):
            raise _PollHttpError("poll_transport", "status polling failed", http_code=code)
        try:
            data = resp.json()
        except Exception:
            data = {}
        return data if isinstance(data, dict) else {}

    def cancel(self, job_id: str) -> bool:
        try:
            resp = self.http.post(f"{self._base}/cancel/{job_id}", headers=self._headers())
            return 200 <= int(getattr(resp, "status_code", 0) or 0) < 300
        except Exception:
            return False

    def health(self) -> Optional[dict[str, Any]]:
        try:
            resp = self.http.get(f"{self._base}/health", headers=self._headers())
            if not (200 <= int(getattr(resp, "status_code", 0) or 0) < 300):
                return None
            data = resp.json()
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def balance(self) -> Optional[float]:
        query = {"query": "query { myself { clientBalance } }"}
        attempts = (
            (RUNPOD_GRAPHQL_URL, self._headers()),
            (f"{RUNPOD_GRAPHQL_URL}?api_key={self.account.api_key}", {"Content-Type": "application/json"}),
        )
        for url, headers in attempts:
            try:
                resp = self.http.post(url, json=query, headers=headers)
                code = int(getattr(resp, "status_code", 0) or 0)
                if code in (401, 403):
                    continue
                if not (200 <= code < 300):
                    return None
                data = resp.json()
                val = (((data or {}).get("data") or {}).get("myself") or {}).get("clientBalance")
                return None if val is None else float(val)
            except Exception:
                return None
        return None

    # -- slice runner --
    def run_slice(
        self,
        payload: Mapping[str, Any],
        *,
        queue_limit_s: float,
        execution_timeout_s: float | None = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> SliceResult:
        """Submit one slice and poll to a terminal state.

        Raises GpuUnavailableError (capacity), GpuJobError (non-capacity) or
        GpuEmptyResultError (handler ``[empty]``). Never ``/runsync``.
        """
        eff_exec_s = slice_timeout_s() if execution_timeout_s is None else float(execution_timeout_s)
        job_id = self.submit(payload, execution_timeout_s=eff_exec_s)
        t_submit = self._mono()
        t_progress: Optional[float] = None
        interval = POLL_INTERVAL_START_S
        transport_errors = 0
        last_health_probe = t_submit
        throttled_since: Optional[float] = None
        pending: Optional[BaseException] = None
        status = ""
        data: dict[str, Any] = {}
        while True:
            self._sleep(interval)
            interval = min(POLL_INTERVAL_MAX_S, interval + POLL_INTERVAL_STEP_S)
            now = self._mono()
            if cancel_check is not None:
                try:
                    if cancel_check():
                        self.cancel(job_id)
                        pending = GpuUnavailableError("cancelled_by_caller", "job cancelled")
                        break
                except Exception:
                    pass
            try:
                data = self.poll(job_id)
            except _PollHttpError as pe:
                if pe.http_code == 404:
                    pending = GpuUnavailableError("job_record_missing", "status record gone")
                    break
                transport_errors += 1
                if transport_errors >= POLL_TRANSPORT_MAX_CONSECUTIVE_ERRORS:
                    self.cancel(job_id)
                    pending = GpuUnavailableError("poll_transport", "status polling failed")
                    break
                continue
            except Exception:
                transport_errors += 1
                if transport_errors >= POLL_TRANSPORT_MAX_CONSECUTIVE_ERRORS:
                    self.cancel(job_id)
                    pending = GpuUnavailableError("poll_transport", "status polling failed")
                    break
                continue
            transport_errors = 0
            status = str(data.get("status") or "").upper()
            if status == "IN_QUEUE":
                waited = now - t_submit
                if waited > queue_limit_s:
                    self.cancel(job_id)
                    pending = GpuUnavailableError("queue_wait", f"no worker within {int(queue_limit_s)}s")
                    break
                if waited >= HEALTH_PROBE_AFTER_QUEUE_S and (now - last_health_probe) >= HEALTH_PROBE_INTERVAL_S:
                    last_health_probe = now
                    hp = self.health()
                    if hp is not None and health_throttled_empty(hp):
                        throttled_since = throttled_since if throttled_since is not None else now
                        if (now - throttled_since) >= THROTTLED_EMPTY_SUSTAIN_S:
                            self.cancel(job_id)
                            trip_breaker("throttled_empty")
                            pending = GpuUnavailableError("throttled", "endpoint throttled with no workers")
                            break
                    else:
                        throttled_since = None
                continue
            if status == "IN_PROGRESS":
                if t_progress is None:
                    t_progress = now
                if (now - t_progress) > (eff_exec_s + EXEC_CLIENT_GRACE_S):
                    self.cancel(job_id)
                    pending = GpuUnavailableError("exec_overrun", "execution exceeded limit")
                    break
                continue
            if status == "COMPLETED":
                break
            if status in ("FAILED", "CANCELLED", "TIMED_OUT"):
                pending = _classify_terminal_failure(status, data)
                break
            # Unknown / transitional status: keep polling but bound the total.
            if (now - t_submit) > (queue_limit_s + eff_exec_s + EXEC_CLIENT_GRACE_S):
                self.cancel(job_id)
                pending = GpuUnavailableError("status_stuck", "no terminal status")
                break
        if pending is not None:
            raise pending from None
        output = data.get("output")
        if isinstance(output, Mapping) and output.get("error"):
            exc = _classify_handler_error(str(output.get("error")), bool(output.get("refresh_worker")))
            raise exc from None
        if not isinstance(output, Mapping):
            raise GpuJobError("malformed_response", "completed without output dict")
        queue_wait = (t_progress - t_submit) if t_progress is not None else 0.0
        return SliceResult(
            output=dict(output),
            job_id=job_id,
            delay_s=_ms_to_s(data.get("delayTime")),
            execution_s=_ms_to_s(data.get("executionTime")),
            queue_wait_s=round(max(queue_wait, _ms_to_s(data.get("delayTime"))), 3),
            status=status,
        )


def _classify_handler_error(err_text: str, refresh_worker: bool = False) -> BaseException:
    low = str(err_text or "").lower()
    m = _HANDLER_KIND_RE.search(low)
    kind = m.group(1) if m else ""
    if kind == "empty":
        return GpuEmptyResultError("VoxCPM 2 returned empty result from GPU")
    if refresh_worker or kind in _UNAVAILABLE_ERROR_KINDS:
        return GpuUnavailableError(f"worker_{kind or 'refresh'}", "worker poisoned; replaced by provider")
    if kind in _JOB_ERROR_KINDS:
        return GpuJobError(kind, "handler reported a non-capacity error")
    return GpuJobError("internal", "handler reported an unclassified error")


def _classify_terminal_failure(status: str, data: Mapping[str, Any]) -> BaseException:
    if status == "TIMED_OUT":
        return GpuUnavailableError("exec_overrun", "provider terminated the slice")
    if status == "CANCELLED":
        return GpuUnavailableError("cancelled_by_provider", "job cancelled")
    output = data.get("output")
    refresh = bool(isinstance(output, Mapping) and output.get("refresh_worker"))
    err: Any = data.get("error")
    if not err and isinstance(output, Mapping):
        err = output.get("error")
    if isinstance(err, (dict, list)):
        try:
            err = json.dumps(err)
        except Exception:
            err = str(err)
    text = str(err or "")
    if '"refresh_worker": true' in text.lower() or "refresh_worker=true" in text.lower():
        refresh = True
    if not text and not refresh:
        return GpuUnavailableError("failed_no_detail", "provider reported failure")
    return _classify_handler_error(text, refresh)


def health_throttled_empty(hp: Mapping[str, Any]) -> bool:
    """Q5 signal (a): ``workers`` running+idle+initializing == 0 while
    ``throttled`` > 0 (or ``unhealthy`` > 0). FlashBoot ``ready`` snapshots are
    not active GPU workers and are excluded so datacenter throttling is caught."""
    w = hp.get("workers") if isinstance(hp, Mapping) else None
    if not isinstance(w, Mapping):
        return False

    def _n(key: str) -> int:
        try:
            return int(w.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    live = _n("running") + _n("idle") + _n("initializing")
    return live == 0 and (_n("throttled") > 0 or _n("unhealthy") > 0)


_CLIENT_FACTORY: Optional[Callable[[RunPodAccount], RunPodClient]] = None


def make_client(account: Optional[RunPodAccount] = None) -> Optional[RunPodClient]:
    acct = account or resolve_account()
    if acct is None:
        return None
    if _CLIENT_FACTORY is not None:
        return _CLIENT_FACTORY(acct)
    return RunPodClient(acct)


def set_client_factory_for_tests(factory: Optional[Callable[[RunPodAccount], RunPodClient]]) -> None:
    global _CLIENT_FACTORY
    _CLIENT_FACTORY = factory


# ── Audio transport helpers (ffmpeg; no new runtime dependency) ─────

def _ffmpeg_bin() -> Optional[str]:
    return shutil.which("ffmpeg")


def encode_pcm16_to_flac_bytes(pcm_int16: bytes, sample_rate: int = 48000) -> bytes:
    """Losslessly encode mono little-endian int16 PCM bytes into FLAC bytes."""
    ff = _ffmpeg_bin()
    if not ff:
        raise GpuJobError("internal", "ffmpeg unavailable for FLAC encode")
    proc = subprocess.run(
        [
            ff,
            "-v",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(int(sample_rate)),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-f",
            "flac",
            "pipe:1",
        ],
        input=bytes(pcm_int16),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise GpuJobError("internal", "ffmpeg FLAC encode failed")
    return proc.stdout


def encode_reference_payload(ref_path: Path, work_dir: Path) -> dict[str, Any]:
    """Reference bytes as-is (<= 6 MB), else lossless FLAC; > 7 MB after FLAC
    raises GpuUnavailableError so the job re-routes to HF (report Q1)."""
    p = Path(ref_path)
    raw = p.read_bytes()
    fmt = (p.suffix.lstrip(".") or "wav").lower()
    if len(raw) > REFERENCE_RAW_MAX_BYTES:
        ff = _ffmpeg_bin()
        if not ff:
            raise GpuUnavailableError("reference_too_large", "cannot re-encode reference")
        Path(work_dir).mkdir(parents=True, exist_ok=True)
        out = Path(work_dir) / f"gpu_ref_{hashlib.sha256(raw).hexdigest()[:12]}.flac"
        proc = subprocess.run(
            [ff, "-v", "error", "-y", "-i", str(p), "-c:a", "flac", str(out)],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0 or not out.is_file():
            raise GpuUnavailableError("reference_too_large", "reference re-encode failed")
        raw = out.read_bytes()
        fmt = "flac"
        try:
            out.unlink(missing_ok=True)
        except Exception:
            pass
        if len(raw) > REFERENCE_FLAC_MAX_BYTES:
            raise GpuUnavailableError("reference_too_large", "reference over transport cap")
    return {
        "fmt": fmt,
        "b64": base64.b64encode(raw).decode("ascii"),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def decode_audio_to_wav(
    audio_b64: str,
    out_wav: Path,
    *,
    sample_rate: int | None = None,
    expected_pcm16_sha256: str | None = None,
) -> tuple[int, int, str]:
    """Decode the base64 (FLAC) slice to a mono int16 WAV.

    Returns ``(sample_rate, samples, pcm16_sha256)``. A hash mismatch against
    the handler-reported ``pcm16_sha256`` is a GpuJobError (transport check).
    """
    try:
        blob = base64.b64decode(audio_b64 or "", validate=False)
    except Exception:
        raise GpuJobError("malformed_response", "audio payload is not base64") from None
    if not blob:
        raise GpuEmptyResultError("VoxCPM 2 returned empty result from GPU")
    ff = _ffmpeg_bin()
    if not ff:
        raise GpuJobError("internal", "ffmpeg unavailable for slice decode")
    sr = int(sample_rate or 0)
    if sr <= 0:
        probe = subprocess.run(
            [ff, "-v", "error", "-i", "pipe:0", "-f", "null", "-"],
            input=blob, capture_output=True, check=False,
        )
        sr = 48000
        m = re.search(rb"(\d{4,6}) Hz", probe.stderr or b"")
        if m:
            sr = int(m.group(1))
    proc = subprocess.run(
        [ff, "-v", "error", "-i", "pipe:0", "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(sr), "pipe:1"],
        input=blob,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GpuJobError("malformed_response", "slice audio could not be decoded")
    pcm = proc.stdout or b""
    digest = hashlib.sha256(pcm).hexdigest()
    if expected_pcm16_sha256 and str(expected_pcm16_sha256).strip().lower() != digest:
        raise GpuJobError("transport_hash_mismatch", "decoded PCM differs from worker PCM")
    samples = len(pcm) // 2
    if samples < 100:
        raise GpuEmptyResultError("VoxCPM 2 returned empty result from GPU")
    out_p = Path(out_wav)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_p), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return sr, samples, digest


# ── Guard tick (Round 4; used by gpu_guard_loop) ────────────────────

def _yangon_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts + 6.5 * 3600))


def guard_tick(
    *,
    client: Optional[RunPodClient] = None,
    now: float | None = None,
    alert_fn: Optional[Callable[[str], None]] = None,
    min_interval_s: float | None = None,
) -> dict[str, Any]:
    """One balance-guard pass: balance + health -> ``aj_gpu:state``.

    Duplicate-loop safety: a tick within ``min_interval_s`` of the last stored
    check is a no-op (another process already did it). Returns a small summary.
    """
    ts = time.time() if now is None else float(now)
    interval = balance_check_interval_s() if min_interval_s is None else float(min_interval_s)
    st0 = load_state(force=True)
    if (ts - float(st0.get("last_check_ts") or 0.0)) < max(0.0, interval * 0.8):
        return {"skipped": True, "reason": "recent_check"}
    own_client = client is None
    cl = client or make_client()
    if cl is None:
        return {"skipped": True, "reason": "not_configured"}
    alerts: list[str] = []
    try:
        bal = cl.balance()
        hp = cl.health()
    finally:
        if own_client:
            cl.close()

    def _mut(st: dict[str, Any]) -> None:
        st["last_check_ts"] = ts
        rec = st.setdefault("reconcile", {})
        day = _yangon_day(ts)
        if bal is not None:
            prev = st.get("balance") or {}
            prev_usd = prev.get("usd")
            est_since = float(st.get("spend_since_snapshot_usd") or 0.0)
            # Daily reconcile: actual balance delta vs Σ cost_est.
            if rec.get("day") != day:
                if rec.get("day_start_balance") is not None and prev_usd is not None:
                    actual = max(0.0, float(rec["day_start_balance"]) - float(bal))
                    est_sum = float(rec.get("est_sum_usd") or 0.0)
                    rec["actual_delta_usd"] = round(actual, 6)
                    if est_sum >= RECONCILE_MIN_SAMPLE_USD and actual > 0:
                        k_old = float(rec.get("k") or DEFAULT_RECONCILE_K)
                        k_new = min(RECONCILE_K_MAX, max(RECONCILE_K_MIN, k_old * (actual / est_sum)))
                        rec["k"] = round(k_new, 4)
                        logger.info(
                            "gpu_reconcile day=%s est_sum_usd=%.4f actual_delta_usd=%.4f k_old=%.3f k_new=%.3f",
                            rec.get("day"), est_sum, actual, k_old, k_new,
                        )
                rec["day"] = day
                rec["day_start_balance"] = float(bal)
                rec["est_sum_usd"] = 0.0
                rec["ts"] = ts
            del est_since
            st["balance"] = {"usd": float(bal), "ts": ts, "account": cl.account.name}
            st["spend_since_snapshot_usd"] = 0.0
            al = st.setdefault("alerts", {})
            if float(bal) <= alert_balance_usd():
                if not al.get("low_balance_alerted"):
                    al["low_balance_alerted"] = True
                    alerts.append(
                        f"GPU (RunPod {cl.account.name}) balance ${float(bal):.2f} is at or below "
                        f"${alert_balance_usd():.2f}. Paid jobs auto-route to HF at ${low_balance_usd():.2f}."
                    )
            else:
                al["low_balance_alerted"] = False
            if float(bal) <= 0.0:
                br = st.setdefault("breaker", {})
                br["open_until"] = max(float(br.get("open_until") or 0.0), ts + breaker_cooldown_s() * 6)
                br["reason"] = "balance_zero"
                br.setdefault("opened_at", ts)
                logger.warning("gpu_breaker transition=open reason=balance_zero")
        if hp is not None:
            h = st.setdefault("health", {})
            h["ts"] = ts
            h["workers"] = dict(hp.get("workers") or {})
            h["jobs"] = dict(hp.get("jobs") or {})
            if health_throttled_empty(hp):
                since = h.get("throttled_empty_since") or ts
                h["throttled_empty_since"] = since
                if (ts - float(since)) >= THROTTLED_EMPTY_SUSTAIN_S:
                    br = st.setdefault("breaker", {})
                    if float(br.get("open_until") or 0.0) <= ts:
                        br["opened_at"] = ts
                        logger.warning("gpu_breaker transition=open reason=throttled_empty")
                    br["open_until"] = max(float(br.get("open_until") or 0.0), ts + breaker_cooldown_s())
                    br["reason"] = "throttled_empty"
            else:
                h["throttled_empty_since"] = None
            w = h["workers"]
            j = h["jobs"]

            def _n(m: Mapping[str, Any], k: str) -> int:
                try:
                    return int(m.get(k) or 0)
                except (TypeError, ValueError):
                    return 0

            busy_no_jobs = _n(w, "running") > 0 and _n(j, "inProgress") == 0 and _n(j, "inQueue") == 0
            if busy_no_jobs:
                since_b = h.get("busy_idle_since") or ts
                h["busy_idle_since"] = since_b
                al = st.setdefault("alerts", {})
                if (ts - float(since_b)) >= STUCK_WORKER_ALERT_S and (ts - float(al.get("stuck_alerted_ts") or 0.0)) >= 3600:
                    al["stuck_alerted_ts"] = ts
                    alerts.append(
                        f"GPU (RunPod {cl.account.name}): {_n(w, 'running')} worker(s) running with no job "
                        f"in flight for over {int(STUCK_WORKER_ALERT_S // 60)} min — check the endpoint."
                    )
            else:
                h["busy_idle_since"] = None

    st = update_state(_mut)
    for msg in alerts:
        logger.warning("gpu_alert %s", msg)
        if alert_fn is not None:
            try:
                alert_fn(msg)
            except Exception:
                logger.debug("gpu alert delivery failed", exc_info=True)
    est, fresh = balance_estimate(st, now=ts)
    return {
        "skipped": False,
        "balance_usd": bal,
        "balance_est_usd": est,
        "health_ok": hp is not None,
        "breaker_open": breaker_open(st, now=ts),
        "alerts": len(alerts),
    }


__all__ = [
    "GPU_STATE_STORE_KEY",
    "GPU_MODES",
    "GpuUnavailableError",
    "GpuJobError",
    "GpuEmptyResultError",
    "GpuRouteDecision",
    "RunPodAccount",
    "RunPodClient",
    "SliceResult",
    "gpu_tier_mode",
    "gpu_tier_enabled",
    "gpu_route_for_user",
    "midjob_route_allowed",
    "resolve_account",
    "gpu_configured",
    "make_client",
    "load_state",
    "save_state",
    "update_state",
    "breaker_open",
    "trip_breaker",
    "clear_breaker",
    "balance_estimate",
    "projected_job_cost_usd",
    "job_cost_estimate_usd",
    "record_spend",
    "reconcile_k",
    "slice_call_cap",
    "encode_pcm16_to_flac_bytes",
    "encode_reference_payload",
    "decode_audio_to_wav",
    "health_throttled_empty",
    "guard_tick",
]
