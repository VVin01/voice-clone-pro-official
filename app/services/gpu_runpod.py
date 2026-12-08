"""GPU tier: VoxCPM2 on RunPod Serverless for PAID voice-clone jobs (Rounds 3 + 4).

Design source: ``gpu_tier_design_report.md`` (consult 2026-11-29, owner decisions
D1–D13 + the GPU-concurrency amendment). This module owns everything RunPod:

* ``RunPodClient`` — async ``/run`` + ``/status`` polling (never ``/runsync``),
  ``/cancel``, ``/health`` and the ``myself { clientBalance currentSpendPerHr }`` GraphQL query.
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
RESERVE_GPU_STATE_STORE_KEY = "aj_gpu:reserve_state"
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
STUCK_WORKER_ALERT_S = 600.0
STUCK_WORKER_REALERT_S = 3600.0
PHANTOM_WORKER_LOG_INTERVAL_S = 3600.0
BALANCE_DROP_EVIDENCE_USD = 0.005
DEFAULT_RECONCILE_K = 1.15
RECONCILE_K_MIN = 0.8
RECONCILE_K_MAX = 3.0
RECONCILE_MIN_SAMPLE_USD = 0.02

# Cost projection (report Q6 formula; conservative constants until the
# daily reconcile calibrates k — D13: measured, never hardware names).
MEASURED_CHARS_PER_SECOND = 17.6
PROJECTION_RTF = 0.9
PROJECTION_IO_S_PER_SLICE = 1.0
PROJECTION_IDLE_TAIL_S = 10.0
PROJECTION_COLD_START_S = 45.0
PROJECTION_SLICE_CHARS = 850

STATE_CACHE_TTL_S = 5.0
HYBRID_SOLVENT_GATE_S = 45.0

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

    def __init__(
        self,
        kind: str,
        message: str = "",
        *,
        gpu_seconds_used: float = 0.0,
        cold_start_s: float = 0.0,
        execution_s: float = 0.0,
        delay_s: float = 0.0,
        worker_id: str = "",
    ) -> None:
        self.kind = str(kind or "internal")
        self.gpu_seconds_used = max(0.0, float(gpu_seconds_used or 0.0))
        self.cold_start_s = max(0.0, float(cold_start_s or 0.0))
        self.execution_s = max(0.0, float(execution_s or 0.0))
        self.delay_s = max(0.0, float(delay_s or 0.0))
        self.worker_id = str(worker_id or "")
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


def _bool_setting(name: str, default: bool) -> bool:
    val = _setting(name, default)
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    raw = str(val).strip().lower()
    if raw in ("true", "1", "yes"):
        return True
    if raw in ("false", "0", "no", ""):
        return False
    return bool(default)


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


def hybrid_enabled() -> bool:
    return _bool_setting("gpu_hybrid_enabled", False)


def hybrid_max_chars() -> int:
    return max(0, _int_setting("gpu_hybrid_max_chars", 1050))


def hybrid_escalate_s() -> float:
    return max(0.0, _float_setting("gpu_hybrid_escalate_s", 75.0))


def hybrid_min_solvent() -> int:
    return max(0, _int_setting("gpu_hybrid_min_solvent", 40))


def hybrid_min_total_s() -> float:
    return max(0.0, _float_setting("gpu_hybrid_min_total_s", 6000.0))


def hybrid_min_session_ready_tokens() -> int:
    return max(0, _int_setting("gpu_hybrid_min_session_ready_tokens", 25))


def hybrid_contention_yield_enabled() -> bool:
    return _bool_setting("gpu_hybrid_contention_yield_enabled", False)


# Phase B2/C1 constants (2026-12-08 GPU reroute valve)
MAX_ROUTE_HOPS = 2
GPU_STAY_MAX_RETRIES = 2
GPU_STAY_LATER_CAP_S = 180.0
GPU_STAY_VALVE_CAP_S = 900.0
GPU_ROUTE_STATE_MAX_BYTES = 490
REESCALATE_COOLDOWN_STREAK_S = 180.0
REESCALATE_COOLDOWN_QUOTA_S = 30.0
REESCALATE_PARK_MIN_AGE_S = 300.0
NON_REESCALATABLE_REASONS = frozenset(
    {
        "reference_too_large",
        "slice_call_cap",
        "mode_off",
        "not_paid",
        "not_configured",
        "killswitch_mode_off",
        "killswitch_not_paid",
        "killswitch_not_configured",
        "killswitch_canary_mismatch",
    }
)


def can_reescalate_to_gpu(
    gr_state: Mapping[str, Any] | None,
    *,
    user_id: int,
    is_paid: bool,
    is_admin: bool = False,
    trigger: str = "quota_exhausted",
    now: float | None = None,
    check_live_health: bool = False,
) -> tuple[bool, str]:
    """Phase C1 (F3): Bounded HF->GPU re-escalation guard for Paid Clone jobs.

    Enforces:
      - Paid Clone only (`is_paid=True`) and `gpu_route_for_user` allowed (mode/breaker/balance)
      - `hops < MAX_ROUTE_HOPS` (2: gpu -> hf -> gpu; no ping-pong)
      - Prior `reroute_reason` not structural/killswitch (`reference_too_large`, `slice_call_cap`,
        `mode_off`, `not_paid`, `not_configured`, `killswitch_*`)
      - Hop cooldown: >= 30 s for `quota_exhausted`, >= 180 s for streak/park triggers
      - Optional live `/health` check confirming RunPod is not `throttled_empty`.
    """
    if not is_paid:
        return False, "not_paid"
    ts = time.time() if now is None else float(now)
    st = gr_state if isinstance(gr_state, Mapping) else {}
    hops = max(0, int(st.get("hops") or 0))
    if hops >= MAX_ROUTE_HOPS:
        return False, "max_route_hops"
    prior_reason = str(st.get("reroute_reason") or "").strip().lower()
    if prior_reason and (
        prior_reason in NON_REESCALATABLE_REASONS
        or prior_reason.startswith("killswitch_")
    ):
        return False, f"non_reescalatable_{prior_reason}"
    dec = gpu_route_for_user(
        int(user_id),
        is_paid=True,
        is_admin=bool(is_admin),
        now=ts,
    )
    if not dec.allowed:
        return False, f"gpu_blocked_{dec.reason}"
    last_hop_ts = 0.0
    try:
        last_hop_ts = float(st.get("last_hop_ts") or 0.0)
    except (TypeError, ValueError):
        last_hop_ts = 0.0
    min_cd = (
        REESCALATE_COOLDOWN_QUOTA_S
        if str(trigger).strip().lower() == "quota_exhausted"
        else REESCALATE_COOLDOWN_STREAK_S
    )
    if last_hop_ts > 0.0 and (ts - last_hop_ts) < min_cd:
        return False, "hop_cooldown"
    if check_live_health:
        acct = resolve_account()
        if acct is None:
            return False, "not_configured"
        try:
            cli = make_client(acct)
            hp = cli.health() if cli is not None else None
            if hp is not None and health_throttled_empty(hp):
                return False, "gpu_throttled_empty"
        except Exception:
            pass
    return True, "ok"


def recap_gpu_escalation_enabled() -> bool:
    return _bool_setting("recap_gpu_escalation_enabled", False)


def recap_gpu_escalate_after_s() -> float:
    return max(0.0, _float_setting("recap_gpu_escalate_after_s", 75.0))


RECAP_GPU_FULL_MODES = ("off", "admin", "paid")
RECAP_GPU_SESSION_MODES = ("off", "admin", "canary", "paid")
DEFAULT_RECAP_GPU_BATCH_SIZE = 10
RECAP_GPU_BATCH_MIN_SIZE = 1
RECAP_GPU_BATCH_MAX_SIZE = 25
DEFAULT_RECAP_TTS_GPU_WORKERS = 2
RECAP_TTS_GPU_WORKERS_MAX = 4
RECAP_GPU_BATCH_CHAR_BUDGET = 1800
RECAP_GPU_BATCH_SPEECH_BUDGET_S = 45.0
RECAP_STREAMING_MODES = ("off", "admin", "canary", "paid")


def recap_gpu_daily_cap_s() -> int:
    return max(0, _int_setting("recap_gpu_daily_cap_s", 7200))


def recap_gpu_full_mode() -> str:
    raw = str(_setting("recap_gpu_full_mode", "off") or "off").strip().lower()
    return raw if raw in RECAP_GPU_FULL_MODES else "off"


def recap_gpu_session_mode() -> str:
    raw = str(_setting("recap_gpu_session_mode", "off") or "off").strip().lower()
    return raw if raw in RECAP_GPU_SESSION_MODES else "off"


def recap_gpu_batch_size() -> int:
    val = _int_setting("recap_gpu_batch_size", DEFAULT_RECAP_GPU_BATCH_SIZE)
    return max(RECAP_GPU_BATCH_MIN_SIZE, min(RECAP_GPU_BATCH_MAX_SIZE, val))


def recap_tts_gpu_workers() -> int:
    val = _int_setting("recap_tts_gpu_workers", DEFAULT_RECAP_TTS_GPU_WORKERS)
    return max(1, min(RECAP_TTS_GPU_WORKERS_MAX, val))


def recap_ffmpeg_pool_cap() -> int:
    val = _int_setting("recap_ffmpeg_pool_cap", 3)
    return max(1, min(4, val))


def recap_phase2_audit_workers() -> int:
    val = _int_setting("recap_phase2_audit_workers", 4)
    return max(1, min(6, val))


def recap_streaming_narration_mode() -> str:
    raw = str(_setting("recap_streaming_narration_mode", "off") or "off").strip().lower()
    return raw if raw in RECAP_STREAMING_MODES else "off"


def recap_streaming_narration_covers_user(
    *,
    is_paid: bool,
    is_admin: bool = False,
    user_id: int | None = None,
) -> bool:
    """True when ``recap_streaming_narration_mode`` enables streaming narration for this caller."""
    mode = recap_streaming_narration_mode()
    if mode == "off" or not is_paid:
        return False
    eff_admin = bool(is_admin)
    if not eff_admin and user_id is not None:
        try:
            eff_admin = bool(settings.is_admin(int(user_id)))
        except Exception:
            eff_admin = False
    if mode == "admin":
        return eff_admin
    if mode == "canary" and not eff_admin:
        try:
            uid = int(user_id) if user_id is not None else None
        except (TypeError, ValueError):
            uid = None
        return uid is not None and uid in canary_user_ids()
    return True


def recap_session_batch_covers_user(
    *,
    is_paid: bool,
    is_admin: bool = False,
    user_id: int | None = None,
) -> bool:
    """True when ``recap_gpu_session_mode`` enables ``synth_batch`` for this caller.

    Free jobs (``is_paid=False``) are unconditionally excluded.
    """
    mode = recap_gpu_session_mode()
    if mode == "off" or not is_paid:
        return False
    eff_admin = bool(is_admin)
    if not eff_admin and user_id is not None:
        try:
            eff_admin = bool(settings.is_admin(int(user_id)))
        except Exception:
            eff_admin = False
    if mode == "admin":
        return eff_admin
    if mode == "canary" and not eff_admin:
        try:
            uid = int(user_id) if user_id is not None else None
        except (TypeError, ValueError):
            uid = None
        return uid is not None and uid in canary_user_ids()
    return True


def recap_full_gpu_mode_covers_user(
    *,
    is_paid: bool,
    is_admin: bool = False,
    user_id: int | None = None,
) -> bool:
    """True when ``recap_gpu_full_mode`` covers this paid recap job.

    Free jobs (``is_paid=False``) are unconditionally excluded.
    """
    mode = recap_gpu_full_mode()
    if mode == "off" or not is_paid:
        return False
    eff_admin = bool(is_admin)
    if not eff_admin and user_id is not None:
        try:
            eff_admin = bool(settings.is_admin(int(user_id)))
        except Exception:
            eff_admin = False
    if mode == "admin":
        return eff_admin
    return mode == "paid"


# ── Paid recap daily GPU budget + concurrency gate (2026-12-03) ──────

RECAP_GPU_STATE_STORE_KEY = "aj_gpu:recap_state"
_RECAP_STATE_LOCK = threading.Lock()
_MEM_RECAP_STATE: dict[str, Any] = {}
_RECAP_STATE_CACHE: tuple[float, dict[str, Any]] | None = None

_RECAP_GPU_SLOT_COND = threading.Condition()
_RECAP_GPU_ACTIVE_SLOTS = 0


def _recap_yangon_day(ts: float | None = None) -> str:
    now = time.time() if ts is None else float(ts)
    return time.strftime("%Y-%m-%d", time.gmtime(now + 6.5 * 3600))


def _default_recap_gpu_state(day: str | None = None) -> dict[str, Any]:
    return {
        "day": day or _recap_yangon_day(),
        "gpu_s": 0.0,
        "segments": 0,
        "full_mode_jobs": 0,
        "full_mode_job_ids": [],
        "full_mode_segments": 0,
        "full_mode_gpu_s": 0.0,
        "job_meta": {},
        "last_updated_ts": 0.0,
    }


def _normalize_recap_gpu_state(
    raw: Mapping[str, Any] | None, *, now: float | None = None
) -> dict[str, Any]:
    cur_day = _recap_yangon_day(now)
    base = _default_recap_gpu_state(cur_day)
    if not isinstance(raw, Mapping):
        return base
    if str(raw.get("day") or "") != cur_day:
        return base
    try:
        base["gpu_s"] = round(max(0.0, float(raw.get("gpu_s") or 0.0)), 3)
    except (TypeError, ValueError):
        base["gpu_s"] = 0.0
    try:
        base["segments"] = max(0, int(raw.get("segments") or 0))
    except (TypeError, ValueError):
        base["segments"] = 0
    raw_ids = raw.get("full_mode_job_ids")
    seen_ids: list[str] = []
    if isinstance(raw_ids, list):
        for item in raw_ids:
            s_id = str(item or "").strip()
            if s_id and s_id not in seen_ids:
                seen_ids.append(s_id)
    base["full_mode_job_ids"] = seen_ids[-500:]
    try:
        base["full_mode_jobs"] = max(
            len(base["full_mode_job_ids"]),
            int(raw.get("full_mode_jobs") or 0),
        )
    except (TypeError, ValueError):
        base["full_mode_jobs"] = len(base["full_mode_job_ids"])
    try:
        base["full_mode_segments"] = max(0, int(raw.get("full_mode_segments") or 0))
    except (TypeError, ValueError):
        base["full_mode_segments"] = 0
    try:
        base["full_mode_gpu_s"] = round(max(0.0, float(raw.get("full_mode_gpu_s") or 0.0)), 3)
    except (TypeError, ValueError):
        base["full_mode_gpu_s"] = 0.0
    raw_meta = raw.get("job_meta")
    norm_meta: dict[str, dict[str, Any]] = {}
    if isinstance(raw_meta, Mapping):
        for mk, mv in list(raw_meta.items())[-200:]:
            mk_s = str(mk or "").strip()
            if not mk_s or not isinstance(mv, Mapping):
                continue
            mode_s = str(mv.get("mode") or "scalar").strip().lower()
            if mode_s not in ("batch", "scalar"):
                mode_s = "scalar"
            entry_meta: dict[str, Any] = {
                "mode": mode_s,
                "batch_calls": max(0, int(mv.get("batch_calls") or 0)),
                "batch_size": max(0, int(mv.get("batch_size") or 0)),
                "workers_used": max(0, int(mv.get("workers_used") or 0)),
            }
            if mv.get("gpu_seconds_used") is not None:
                try:
                    entry_meta["gpu_seconds_used"] = round(max(0.0, float(mv.get("gpu_seconds_used") or 0.0)), 3)
                except (TypeError, ValueError):
                    pass
            if mv.get("cost_est_usd") is not None:
                try:
                    entry_meta["cost_est_usd"] = round(max(0.0, float(mv.get("cost_est_usd") or 0.0)), 6)
                except (TypeError, ValueError):
                    pass
            norm_meta[mk_s] = entry_meta
    base["job_meta"] = norm_meta
    try:
        base["last_updated_ts"] = max(0.0, float(raw.get("last_updated_ts") or 0.0))
    except (TypeError, ValueError):
        base["last_updated_ts"] = 0.0
    return base


def load_recap_gpu_state(*, force: bool = False, now: float | None = None) -> dict[str, Any]:
    """Read ``aj_gpu:recap_state`` (5 s cache + Yangon-day rollover + in-memory fallback)."""
    global _RECAP_STATE_CACHE
    ts = time.time() if now is None else float(now)
    cur_day = _recap_yangon_day(ts)
    if not force:
        with _RECAP_STATE_LOCK:
            if (
                _RECAP_STATE_CACHE is not None
                and (ts - _RECAP_STATE_CACHE[0]) < STATE_CACHE_TTL_S
                and str(_RECAP_STATE_CACHE[1].get("day") or "") == cur_day
            ):
                return dict(_RECAP_STATE_CACHE[1])
    raw = None
    try:
        raw = botsetting_sync_read(RECAP_GPU_STATE_STORE_KEY)
    except Exception:
        raw = None
    parsed: Any = None
    if raw:
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
    with _RECAP_STATE_LOCK:
        if parsed is None:
            parsed = dict(_MEM_RECAP_STATE) if _MEM_RECAP_STATE else None
        state = _normalize_recap_gpu_state(parsed, now=ts)
        _RECAP_STATE_CACHE = (ts, dict(state))
        return dict(state)


def get_recap_gpu_daily_used_s(*, force: bool = False, now: float | None = None) -> float:
    """Total paid-recap RunPod GPU seconds consumed today (Yangon UTC+06:30 day)."""
    st = load_recap_gpu_state(force=force, now=now)
    return max(0.0, float(st.get("gpu_s") or 0.0))


def recap_gpu_daily_cap_remaining_s(
    *, force: bool = False, now: float | None = None
) -> float:
    """Remaining daily GPU-second budget before ``recap_gpu_daily_cap_s`` trips."""
    cap = float(recap_gpu_daily_cap_s())
    used = get_recap_gpu_daily_used_s(force=force, now=now)
    return max(0.0, cap - used)


def record_recap_gpu_seconds(
    seconds: float,
    *,
    segments: int = 1,
    full_mode: bool = False,
    job_id: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Accumulate metered RunPod GPU seconds for today's paid-recap daily cap."""
    global _MEM_RECAP_STATE, _RECAP_STATE_CACHE
    ts = time.time() if now is None else float(now)
    add_s = max(0.0, float(seconds or 0.0))
    add_segs = max(0, int(segments or 0))
    jid_clean = str(job_id or "").strip()
    with _RECAP_STATE_LOCK:
        raw = None
        try:
            raw = botsetting_sync_read(RECAP_GPU_STATE_STORE_KEY)
        except Exception:
            raw = None
        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
        if parsed is None:
            parsed = dict(_MEM_RECAP_STATE) if _MEM_RECAP_STATE else None
        st = _normalize_recap_gpu_state(parsed, now=ts)
        st["gpu_s"] = round(float(st.get("gpu_s") or 0.0) + add_s, 3)
        st["segments"] = int(st.get("segments") or 0) + add_segs
        if full_mode:
            st["full_mode_gpu_s"] = round(float(st.get("full_mode_gpu_s") or 0.0) + add_s, 3)
            st["full_mode_segments"] = int(st.get("full_mode_segments") or 0) + add_segs
            ids_list = list(st.get("full_mode_job_ids") or [])
            if jid_clean and jid_clean not in ids_list:
                ids_list.append(jid_clean)
                st["full_mode_job_ids"] = ids_list[-500:]
                st["full_mode_jobs"] = int(st.get("full_mode_jobs") or 0) + 1
        st["last_updated_ts"] = round(ts, 3)
        payload = json.dumps(st, separators=(",", ":"))
        _MEM_RECAP_STATE = dict(st)
        _RECAP_STATE_CACHE = (ts, dict(st))
    try:
        botsetting_sync_write(RECAP_GPU_STATE_STORE_KEY, payload)
    except Exception:
        pass
    return dict(st)


def record_recap_full_mode_job(
    job_id: str | None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Record a distinct recap job routed to full-GPU mode for the current Yangon day."""
    return record_recap_gpu_seconds(0.0, segments=0, full_mode=True, job_id=job_id, now=now)


def record_recap_job_telemetry_meta(
    job_id: str | None,
    *,
    mode: str = "scalar",
    batch_calls: int = 0,
    batch_size: int = 0,
    workers_used: int = 1,
    gpu_seconds_used: float | None = None,
    cost_est_usd: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Persist per-job GPU batch/scalar metadata in ``aj_gpu:recap_state`` for Admin /gpu telemetry."""
    global _MEM_RECAP_STATE, _RECAP_STATE_CACHE
    jid_clean = str(job_id or "").strip()
    if not jid_clean:
        return load_recap_gpu_state(now=now)
    ts = time.time() if now is None else float(now)
    mode_norm = "batch" if str(mode or "").strip().lower() == "batch" else "scalar"
    with _RECAP_STATE_LOCK:
        raw = None
        try:
            raw = botsetting_sync_read(RECAP_GPU_STATE_STORE_KEY)
        except Exception:
            raw = None
        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
        if parsed is None:
            parsed = dict(_MEM_RECAP_STATE) if _MEM_RECAP_STATE else None
        st = _normalize_recap_gpu_state(parsed, now=ts)
        jmap = dict(st.get("job_meta") or {})
        jmap.pop(jid_clean, None)
        entry: dict[str, Any] = {
            "mode": mode_norm,
            "batch_calls": max(0, int(batch_calls or 0)),
            "batch_size": max(0, int(batch_size or 0)),
            "workers_used": max(1, int(workers_used or 1)),
        }
        if gpu_seconds_used is not None:
            entry["gpu_seconds_used"] = round(max(0.0, float(gpu_seconds_used)), 3)
        if cost_est_usd is not None:
            entry["cost_est_usd"] = round(max(0.0, float(cost_est_usd)), 6)
        jmap[jid_clean] = entry
        while len(jmap) > 200:
            oldest = next(iter(jmap))
            jmap.pop(oldest, None)
        st["job_meta"] = jmap
        st["last_updated_ts"] = round(ts, 3)
        payload = json.dumps(st, separators=(",", ":"))
        _MEM_RECAP_STATE = dict(st)
        _RECAP_STATE_CACHE = (ts, dict(st))
    try:
        botsetting_sync_write(RECAP_GPU_STATE_STORE_KEY, payload)
    except Exception:
        pass
    return dict(st)


def warm_gpu_workers_async(
    *,
    count: int | None = None,
    is_paid: bool = True,
    is_admin: bool = False,
    user_id: int | None = None,
    reference_wav: Path | str | None = None,
    warm_hold_ms: int | None = None,
    work_dir: Path | str | None = None,
) -> None:
    """Best-effort non-blocking ``op='warm'`` wake during Whisper/planning.

    Only runs when both full-GPU mode and session batching cover the caller.
    When ``reference_wav`` is supplied, encodes the voice reference and holds
    briefly (``warm_hold_ms`` ~400 ms) across concurrent warm requests so
    distinct RunPod workers compile CUDA kernels AND populate ``_PROMPT_CACHE_LRU``
    for the job's real voice. Never blocks, never raises, and never trips the
    GPU circuit breaker.
    """
    if not is_paid:
        return
    if not recap_full_gpu_mode_covers_user(is_paid=is_paid, is_admin=is_admin, user_id=user_id):
        return
    if not recap_session_batch_covers_user(is_paid=is_paid, is_admin=is_admin, user_id=user_id):
        return
    if not gpu_configured() or breaker_open():
        return
    n_workers = max(1, min(4, int(count if count is not None else recap_tts_gpu_workers())))

    def _fire() -> None:
        client = None
        try:
            client = make_client()
            if client is None:
                return
            inp_payload: dict[str, Any] = {"op": "warm"}
            if reference_wav is not None:
                try:
                    ref_p = Path(reference_wav)
                    if ref_p.is_file():
                        wdir = Path(work_dir) if work_dir is not None else ref_p.parent
                        inp_payload["reference"] = encode_reference_payload(ref_p, wdir)
                        eff_hold = 400 if warm_hold_ms is None else max(0, min(2000, int(warm_hold_ms)))
                        inp_payload["warm_hold_ms"] = eff_hold
                except Exception:
                    pass
            elif warm_hold_ms is not None:
                try:
                    inp_payload["warm_hold_ms"] = max(0, min(2000, int(warm_hold_ms)))
                except (TypeError, ValueError):
                    pass
            body = {
                "input": inp_payload,
                "policy": {"ttl": 120_000, "executionTimeout": 30_000},
            }
            if n_workers > 1 and ("reference" in inp_payload or "warm_hold_ms" in inp_payload):
                from concurrent.futures import ThreadPoolExecutor

                def _post_one() -> None:
                    try:
                        client.http.post(f"{client._base}/run", json=body, headers=client._headers(), timeout=5.0)
                    except Exception:
                        pass

                with ThreadPoolExecutor(max_workers=n_workers, thread_name_prefix="gpu-warm-post") as pool:
                    futs = [pool.submit(_post_one) for _ in range(n_workers)]
                    for fut in futs:
                        try:
                            fut.result(timeout=6.0)
                        except Exception:
                            pass
            else:
                for _ in range(n_workers):
                    try:
                        client.http.post(f"{client._base}/run", json=body, headers=client._headers(), timeout=5.0)
                    except Exception:
                        break
        except Exception:
            pass
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    try:
        t = threading.Thread(target=_fire, name="gpu-warm-probe", daemon=True)
        t.start()
    except Exception:
        pass


def current_active_recap_gpu_slots() -> int:
    with _RECAP_GPU_SLOT_COND:
        return int(_RECAP_GPU_ACTIVE_SLOTS)


class _RecapGpuSlotContext:
    """Bounded concurrency slot reusing ``gpu_max_concurrent_jobs`` across recap threads."""

    def __init__(self, timeout_s: float = 30.0) -> None:
        self.timeout_s = max(0.0, float(timeout_s))
        self._acquired = False

    def __enter__(self) -> "_RecapGpuSlotContext":
        global _RECAP_GPU_ACTIVE_SLOTS
        deadline = time.monotonic() + self.timeout_s
        with _RECAP_GPU_SLOT_COND:
            while True:
                cap = max_concurrent_gpu_jobs()
                if cap <= 0:
                    raise GpuUnavailableError("gpu_concurrency_cap_zero")
                if _RECAP_GPU_ACTIVE_SLOTS < cap:
                    _RECAP_GPU_ACTIVE_SLOTS += 1
                    self._acquired = True
                    return self
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise GpuUnavailableError("gpu_concurrency_slots_busy")
                _RECAP_GPU_SLOT_COND.wait(timeout=remaining)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        global _RECAP_GPU_ACTIVE_SLOTS
        if not self._acquired:
            return
        with _RECAP_GPU_SLOT_COND:
            _RECAP_GPU_ACTIVE_SLOTS = max(0, _RECAP_GPU_ACTIVE_SLOTS - 1)
            _RECAP_GPU_SLOT_COND.notify_all()
        self._acquired = False


def recap_gpu_slot(timeout_s: float | None = None) -> _RecapGpuSlotContext:
    """Acquire an in-flight RunPod concurrency slot bounded by ``max_concurrent_gpu_jobs()``."""
    wait = slice_timeout_s() if timeout_s is None else float(timeout_s)
    return _RecapGpuSlotContext(timeout_s=wait)


def _parse_iso_epoch(val: Any) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) and f > 0 else None
    raw = str(val).strip()
    if not raw:
        return None
    try:
        from datetime import datetime, timezone

        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _has_active_space_cooldown(cooldowns: Any, ts: float) -> bool:
    if not isinstance(cooldowns, Mapping):
        return False
    for val in cooldowns.values():
        cd_ts = _parse_iso_epoch(val)
        if cd_ts is not None and cd_ts > ts:
            return True
    return False


def _hybrid_counts_from_pool_state(state: Mapping[str, Any], ts: float) -> tuple[int, float, bool]:
    """Compute `(solvent_tokens, available_s, has_recent_space_timeout)` from an HF ledger state."""
    if _has_active_space_cooldown(state.get("space_cooldowns"), ts):
        return 0, 0.0, True
    try:
        explicit_recent = int(state.get("recent_space_timeouts") or state.get("space_timeouts_10m") or 0)
    except (TypeError, ValueError):
        explicit_recent = 0
    if explicit_recent > 0:
        return 0, 0.0, True

    tokens_map = state.get("tokens")
    if not isinstance(tokens_map, Mapping) or not tokens_map:
        return 0, 0.0, False

    solvent = 0
    effective_usable = 0.0
    for row in tokens_map.values():
        if not isinstance(row, Mapping):
            continue
        if str(row.get("status") or "ok").strip().lower() == "auth_dead":
            continue
        try:
            rem = max(0.0, float(row.get("remaining_s") or 0.0))
        except (TypeError, ValueError):
            rem = 0.0
        cd_ts = _parse_iso_epoch(row.get("cooldown_until"))
        is_cooling = cd_ts is not None and cd_ts > ts
        if not (is_cooling and rem <= 0.0) and rem >= 25.0:
            effective_usable += rem
        if is_cooling or rem < HYBRID_SOLVENT_GATE_S:
            continue
        rg_raw = row.get("refused_gate_s")
        ru_ts = _parse_iso_epoch(row.get("refused_until"))
        if rg_raw is not None and ru_ts is not None and ru_ts > ts:
            try:
                if HYBRID_SOLVENT_GATE_S >= float(rg_raw):
                    continue
            except (TypeError, ValueError):
                pass
        solvent += 1

    try:
        in_flight = max(0.0, float(state.get("in_flight_gpu_s") or 0.0))
    except (TypeError, ValueError):
        in_flight = 0.0
    return solvent, max(0.0, effective_usable - in_flight), False


def hybrid_pool_healthy(metrics: Any, *, now: float | None = None) -> bool:
    """True when the HF pool meets hybrid floors (`min_solvent` >=45s tokens,
    `min_total_s` remaining seconds, and zero Space timeouts in the last 10m)."""
    if metrics is None:
        return False
    ts = time.time() if now is None else float(now)
    min_solvent = hybrid_min_solvent()
    min_total_s = hybrid_min_total_s()

    if isinstance(metrics, Mapping) and "tokens" in metrics:
        solvent, total_s, has_recent_to = _hybrid_counts_from_pool_state(metrics, ts)
        if has_recent_to:
            return False
        return solvent >= min_solvent and total_s >= min_total_s

    def _field(*names: str) -> Any:
        for name in names:
            val = metrics.get(name) if isinstance(metrics, Mapping) else getattr(metrics, name, None)
            if val is not None:
                return val
        return None

    if _field("seeded") is False:
        return False
    if bool(_field("has_recent_space_timeout")):
        return False
    if _has_active_space_cooldown(_field("space_cooldowns"), ts):
        return False

    recent_to = _field("recent_space_timeouts", "space_timeouts_10m", "active_space_cooldowns")
    if recent_to is None and isinstance(metrics, Mapping):
        recent_to = metrics.get("space_timeouts")
    if recent_to is not None:
        if isinstance(recent_to, Mapping):
            if any(int(v or 0) > 0 for v in recent_to.values()):
                return False
        else:
            try:
                if int(recent_to) > 0:
                    return False
            except (TypeError, ValueError):
                if bool(recent_to):
                    return False

    solvent_val = _field("solvent_tokens", "solvent_count", "solvent", "solvent_slots")
    total_val = _field("available_gpu_s", "total_remaining_s", "effective_usable_gpu_s", "total_s")
    if solvent_val is None or total_val is None:
        return False
    try:
        return int(solvent_val) >= min_solvent and float(total_val) >= min_total_s
    except (TypeError, ValueError):
        return False


def hybrid_companion_gate_allows(
    pool_state: Mapping[str, Any] | None,
    pool_metrics: Any,
    *,
    active_voxcpm: int = 0,
    free_parked_count: int = 0,
    now: float | None = None,
) -> tuple[bool, str]:
    """Phase B5 companion gate checked alongside ``hybrid_pool_healthy`` in ``queue.py``.

    Never alters ``hybrid_pool_healthy`` (which is pinned by tests at 45s / 6000s).
    Requires:
      1. Pool depth ``usable_fraction > 0.40`` (BAND_NORMAL) when reported.
      2. Session-ready tokens (``remaining_s >= 145 s``) >= ``gpu_hybrid_min_session_ready_tokens`` (25).
      3. When ``gpu_hybrid_contention_yield_enabled`` is True: yield to GPU-first if
         ``active_voxcpm >= 1`` or any Free job is parked on HF congestion.
    """
    ts = time.time() if now is None else float(now)
    if pool_metrics is not None:
        uf = (
            pool_metrics.get("usable_fraction")
            if isinstance(pool_metrics, Mapping)
            else getattr(pool_metrics, "usable_fraction", None)
        )
        if uf is not None:
            try:
                if float(uf) <= 0.40:
                    return False, "below_band_normal"
            except (TypeError, ValueError):
                pass

    if isinstance(pool_state, Mapping) and pool_state.get("tokens"):
        from app.services import hf_pool_ledger as _hfl

        sr_tokens = _hfl.count_session_ready_tokens(pool_state, now_ts=ts)
        if sr_tokens < hybrid_min_session_ready_tokens():
            return False, "insufficient_session_ready_tokens"

    if hybrid_contention_yield_enabled():
        if int(active_voxcpm or 0) >= 1:
            return False, "contention_active_voxcpm"
        if int(free_parked_count or 0) > 0:
            return False, "contention_free_parked"

    return True, "ok"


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


_FREE_RESERVE_FALLBACK_LOGGED = False
_FREE_RESERVE_LOG_LOCK = threading.Lock()


def _reserve_env_pair() -> tuple[str, str]:
    key = (os.environ.get("RUNPOD_API_KEY_RESERVE") or "").strip()
    ep = (os.environ.get("RUNPOD_ENDPOINT_ID_RESERVE") or "").strip()
    return key, ep


def reserve_env_configured() -> bool:
    """True when both ``RUNPOD_API_KEY_RESERVE`` and ``RUNPOD_ENDPOINT_ID_RESERVE`` are set."""
    key, ep = _reserve_env_pair()
    return bool(key and ep)


def resolve_reserve_account() -> Optional[RunPodAccount]:
    """Resolve the reserve RunPod account for Free GPU Batch Overflow.

    Uses the ``_RESERVE`` env pair when both values are present; otherwise falls
    back through ``resolve_account()`` (D10-style) and logs once per process.
    """
    global _FREE_RESERVE_FALLBACK_LOGGED
    key, ep = _reserve_env_pair()
    if key and ep:
        return RunPodAccount("reserve", key, ep)
    with _FREE_RESERVE_LOG_LOCK:
        if not _FREE_RESERVE_FALLBACK_LOGGED:
            _FREE_RESERVE_FALLBACK_LOGGED = True
            logger.warning(
                "gpu_account: free reserve RunPod key/endpoint is not provisioned; "
                "using resolve_account()"
            )
    return resolve_account()


def free_gpu_configured() -> bool:
    return resolve_reserve_account() is not None


# ── aj_gpu:state ────────────────────────────────────────────────────

_STATE_LOCK = threading.Lock()
_MEM_STATE: dict[str, Any] = {}
_STATE_CACHE: tuple[float, dict[str, Any]] | None = None


def _default_state() -> dict[str, Any]:
    return {
        "breaker": {"open_until": 0.0, "reason": "", "opened_at": 0.0},
        "balance": {
            "usd": None,
            "ts": 0.0,
            "account": "",
            "spend_per_hr_usd": 0.0,
            "prev_usd": None,
        },
        "health": {
            "ts": 0.0,
            "workers": {},
            "jobs": {},
            "throttled_empty_since": None,
            "busy_idle_since": None,
            "busy_idle_alerted": False,
            "prev_no_jobs": False,
        },
        "spend_since_snapshot_usd": 0.0,
        "reconcile": {"k": DEFAULT_RECONCILE_K, "day": "", "est_sum_usd": 0.0,
                      "raw_sum_usd": 0.0, "actual_delta_usd": None, "ts": 0.0,
                      "day_start_balance": None},
        "alerts": {
            "low_balance_alerted": False,
            "stuck_alerted_ts": 0.0,
            "phantom_logged_ts": 0.0,
        },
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


# ── aj_gpu:reserve_state (isolated reserve balance & reconcile) ─────

_RESERVE_STATE_LOCK = threading.Lock()
_MEM_RESERVE_STATE: dict[str, Any] = {}
_RESERVE_STATE_CACHE: tuple[float, dict[str, Any]] | None = None


def _default_reserve_state() -> dict[str, Any]:
    return {
        "balance": {
            "usd": None,
            "ts": 0.0,
            "account": "reserve",
            "spend_per_hr_usd": 0.0,
            "prev_usd": None,
        },
        "health": {
            "ts": 0.0,
            "workers": {},
            "jobs": {},
        },
        "spend_since_snapshot_usd": 0.0,
        "reconcile": {
            "k": DEFAULT_RECONCILE_K,
            "day": "",
            "est_sum_usd": 0.0,
            "raw_sum_usd": 0.0,
            "actual_delta_usd": None,
            "ts": 0.0,
            "day_start_balance": None,
        },
        "last_check_ts": 0.0,
    }


def _merge_reserve_defaults(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    base = _default_reserve_state()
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


def load_reserve_state(*, force: bool = False) -> dict[str, Any]:
    """Read ``aj_gpu:reserve_state`` (5 s in-process cache; in-memory fallback)."""
    global _RESERVE_STATE_CACHE
    now = time.time()
    if (
        not force
        and _RESERVE_STATE_CACHE is not None
        and (now - _RESERVE_STATE_CACHE[0]) < STATE_CACHE_TTL_S
    ):
        return json.loads(json.dumps(_RESERVE_STATE_CACHE[1]))
    raw = None
    try:
        raw = botsetting_sync_read(RESERVE_GPU_STATE_STORE_KEY)
    except Exception:
        raw = None
    parsed: Any = None
    if raw:
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
    with _RESERVE_STATE_LOCK:
        if parsed is None:
            parsed = dict(_MEM_RESERVE_STATE) if _MEM_RESERVE_STATE else None
        state = _merge_reserve_defaults(parsed)
        _RESERVE_STATE_CACHE = (now, json.loads(json.dumps(state)))
    return state


def save_reserve_state(state: Mapping[str, Any]) -> bool:
    global _RESERVE_STATE_CACHE, _MEM_RESERVE_STATE
    clean = _merge_reserve_defaults(state)
    try:
        payload = json.dumps(clean, separators=(",", ":"))
    except Exception:
        return False
    with _RESERVE_STATE_LOCK:
        _MEM_RESERVE_STATE = json.loads(payload)
        _RESERVE_STATE_CACHE = (time.time(), json.loads(payload))
    try:
        return bool(botsetting_sync_write(RESERVE_GPU_STATE_STORE_KEY, payload))
    except Exception:
        return False


def update_reserve_state(mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    state = load_reserve_state(force=True)
    mutator(state)
    save_reserve_state(state)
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


def parse_gpu_route_state(raw: str | None) -> dict[str, Any]:
    """Parse ``Job.gpu_route_state`` JSON into a normalized dict ({} when unset/invalid)."""
    if not raw or not str(raw).strip():
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(parsed, Mapping):
        return {}
    out: dict[str, Any] = {}
    route = str(parsed.get("route") or "").strip().lower()
    if route in ("gpu", "hf"):
        out["route"] = route
    ws = parsed.get("wait_since")
    if ws is not None:
        try:
            ws_f = float(ws)
            if ws_f > 0:
                out["wait_since"] = round(ws_f, 3)
        except (TypeError, ValueError):
            pass
    rr = parsed.get("reroute_reason")
    if rr:
        out["reroute_reason"] = str(rr)[:80]
    if "slices_on_gpu" in parsed and parsed.get("slices_on_gpu") is not None:
        try:
            out["slices_on_gpu"] = max(0, int(parsed.get("slices_on_gpu") or 0))
        except (TypeError, ValueError):
            out["slices_on_gpu"] = 0
    if parsed.get("hybrid") is True:
        out["hybrid"] = True
    hs = parsed.get("hybrid_since")
    if hs is not None:
        try:
            hs_f = float(hs)
            if math.isfinite(hs_f) and hs_f > 0:
                out["hybrid_since"] = round(hs_f, 3)
        except (TypeError, ValueError):
            pass
    if parsed.get("hybrid_escalated") is True:
        out["hybrid_escalated"] = True
    lane = str(parsed.get("lane") or "").strip().lower()
    if lane == "free_batch":
        out["lane"] = lane
    bid = str(parsed.get("batch_id") or "").strip()
    if bid:
        out["batch_id"] = bid[:48]
    # Phase B6 (F5) observability & bounded-hop fields
    if "hops" in parsed and parsed.get("hops") is not None:
        try:
            hops_i = max(0, int(parsed.get("hops") or 0))
            if hops_i > 0:
                out["hops"] = hops_i
        except (TypeError, ValueError):
            pass
    lht = parsed.get("last_hop_ts")
    if lht is not None:
        try:
            lht_f = float(lht)
            if math.isfinite(lht_f) and lht_f > 0:
                out["last_hop_ts"] = round(lht_f, 3)
        except (TypeError, ValueError):
            pass
    if "cum_slices_on_gpu" in parsed and parsed.get("cum_slices_on_gpu") is not None:
        try:
            out["cum_slices_on_gpu"] = max(0, int(parsed.get("cum_slices_on_gpu") or 0))
        except (TypeError, ValueError):
            pass
    if "cum_gpu_calls" in parsed and parsed.get("cum_gpu_calls") is not None:
        try:
            out["cum_gpu_calls"] = max(0, int(parsed.get("cum_gpu_calls") or 0))
        except (TypeError, ValueError):
            pass
    if "cum_gpu_cost_usd" in parsed and parsed.get("cum_gpu_cost_usd") is not None:
        try:
            c_usd = float(parsed.get("cum_gpu_cost_usd") or 0.0)
            if math.isfinite(c_usd) and c_usd >= 0.0:
                out["cum_gpu_cost_usd"] = round(c_usd, 6)
        except (TypeError, ValueError):
            pass
    if "gpu_stay_retries" in parsed and parsed.get("gpu_stay_retries") is not None:
        try:
            sr_i = max(0, int(parsed.get("gpu_stay_retries") or 0))
            if sr_i > 0:
                out["gpu_stay_retries"] = sr_i
        except (TypeError, ValueError):
            pass
    hfv = parsed.get("hf_viability")
    if isinstance(hfv, Mapping):
        clean_hfv: dict[str, Any] = {}
        if "ok" in hfv:
            clean_hfv["ok"] = bool(hfv.get("ok"))
        if hfv.get("r") is not None:
            clean_hfv["r"] = str(hfv.get("r") or "")[:36]
        for k_num, prec in (("d", 1), ("av", 1)):
            if hfv.get(k_num) is not None:
                try:
                    clean_hfv[k_num] = round(float(hfv.get(k_num)), prec)
                except (TypeError, ValueError):
                    pass
        for k_int in ("vt", "vc"):
            if hfv.get(k_int) is not None:
                try:
                    clean_hfv[k_int] = max(0, int(hfv.get(k_int)))
                except (TypeError, ValueError):
                    pass
        if clean_hfv:
            out["hf_viability"] = clean_hfv
    hh = parsed.get("hop_history")
    if isinstance(hh, list):
        clean_hh: list[dict[str, Any]] = []
        for item in hh[-4:]:
            if not isinstance(item, Mapping):
                continue
            ent: dict[str, Any] = {}
            fr_v = str(item.get("fr") or "").strip()[:8]
            to_v = str(item.get("to") or "").strip()[:12]
            r_v = str(item.get("r") or "").strip()[:28]
            if fr_v:
                ent["fr"] = fr_v
            if to_v:
                ent["to"] = to_v
            if r_v:
                ent["r"] = r_v
            if item.get("ts") is not None:
                try:
                    ent["ts"] = int(float(item.get("ts")))
                except (TypeError, ValueError):
                    pass
            if item.get("sl") is not None:
                try:
                    ent["sl"] = max(0, int(item.get("sl")))
                except (TypeError, ValueError):
                    pass
            if ent:
                clean_hh.append(ent)
        if clean_hh:
            out["hop_history"] = clean_hh[-4:]
    return out


def append_hop_history(
    state: Mapping[str, Any],
    *,
    frm: str,
    to: str,
    reason: str,
    ts: float | None = None,
    slices: int = 0,
) -> list[dict[str, Any]]:
    """Return updated `hop_history` (last 4 compact transitions)."""
    hist = list(state.get("hop_history") or []) if isinstance(state, Mapping) else []
    hist.append(
        {
            "fr": str(frm or "")[:8],
            "to": str(to or "")[:12],
            "r": str(reason or "")[:28],
            "ts": int(time.time() if ts is None else float(ts)),
            "sl": max(0, int(slices or 0)),
        }
    )
    return hist[-4:]


def is_free_batch_gpu_route(raw: str | None) -> bool:
    """True when ``Job.gpu_route_state`` belongs to the Free GPU batch overflow lane."""
    st = parse_gpu_route_state(raw)
    return st.get("route") == "gpu" and st.get("lane") == "free_batch"


def dump_gpu_route_state(state: Mapping[str, Any]) -> str:
    clean = parse_gpu_route_state(json.dumps(dict(state), ensure_ascii=False))
    raw = json.dumps(clean, separators=(",", ":"), ensure_ascii=False)
    while len(raw.encode("utf-8")) > GPU_ROUTE_STATE_MAX_BYTES and clean.get("hop_history"):
        hh = list(clean["hop_history"])
        hh.pop(0)
        if hh:
            clean["hop_history"] = hh
        else:
            clean.pop("hop_history", None)
        raw = json.dumps(clean, separators=(",", ":"), ensure_ascii=False)
    if len(raw.encode("utf-8")) > GPU_ROUTE_STATE_MAX_BYTES and isinstance(clean.get("hf_viability"), dict):
        hfv = dict(clean["hf_viability"])
        if "r" in hfv:
            hfv["r"] = str(hfv["r"])[:16]
        clean["hf_viability"] = hfv
        raw = json.dumps(clean, separators=(",", ":"), ensure_ascii=False)
    return raw


def reset_gpu_state_for_tests() -> None:
    global _STATE_CACHE, _MEM_STATE, _RESERVE_FALLBACK_LOGGED, _FREE_RESERVE_FALLBACK_LOGGED
    global _MEM_RESERVE_STATE, _RESERVE_STATE_CACHE
    global _MEM_RECAP_STATE, _RECAP_STATE_CACHE, _RECAP_GPU_ACTIVE_SLOTS
    with _STATE_LOCK:
        _MEM_STATE = {}
        _STATE_CACHE = None
    with _RESERVE_STATE_LOCK:
        _MEM_RESERVE_STATE = {}
        _RESERVE_STATE_CACHE = None
    with _RECAP_STATE_LOCK:
        _MEM_RECAP_STATE = {}
        _RECAP_STATE_CACHE = None
    with _RECAP_GPU_SLOT_COND:
        _RECAP_GPU_ACTIVE_SLOTS = 0
        _RECAP_GPU_SLOT_COND.notify_all()
    with _REROUTE_LOCK:
        _REROUTED_JOBS.clear()
    _RESERVE_FALLBACK_LOGGED = False
    _FREE_RESERVE_FALLBACK_LOGGED = False
    try:
        from app.services import free_gpu_overflow as _free_gpu

        _free_gpu.reset_free_gpu_state_for_tests()
    except Exception:
        pass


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


def _accumulate_spend_in_state(
    st: dict[str, Any],
    *,
    amt: float,
    raw_usd: float | None = None,
) -> None:
    st["spend_since_snapshot_usd"] = round(float(st.get("spend_since_snapshot_usd") or 0.0) + amt, 6)
    rec = st.setdefault("reconcile", {})
    cur_k = reconcile_k(st)
    eff_raw = max(0.0, float(raw_usd)) if raw_usd is not None else (amt / cur_k if cur_k > 0 else amt)
    rec["est_sum_usd"] = round(float(rec.get("est_sum_usd") or 0.0) + amt, 6)
    rec["raw_sum_usd"] = round(float(rec.get("raw_sum_usd") or 0.0) + eff_raw, 6)


def record_spend(
    cost_usd: float,
    *,
    raw_usd: float | None = None,
    provider: str = "runpod",
    gpu_s: float = 0.0,
    cold_s: float = 0.0,
    now: float | None = None,
    account_name: str | None = None,
) -> None:
    """Accumulate a slice/job cost estimate against the matching RunPod account state.

    When ``account_name == "reserve"``, updates ``aj_gpu:reserve_state`` and
    leaves ``aj_gpu:state`` (primary balance & reconcile ``k``) untouched.
    When ``account_name is None`` (or any non-reserve account), updates
    ``aj_gpu:state`` as before. When ``provider="runpod_free"``, free daily
    spend is also ledgered separately in ``aj_gpu:free_state``.
    """
    amt = max(0.0, float(cost_usd or 0.0))
    if amt <= 0:
        return

    def _mut(st: dict[str, Any]) -> None:
        _accumulate_spend_in_state(st, amt=amt, raw_usd=raw_usd)

    acct_norm = str(account_name).strip().lower() if account_name is not None else ""
    try:
        if acct_norm == "reserve":
            update_reserve_state(_mut)
        else:
            update_state(_mut)
    except Exception:
        logger.debug("gpu: record_spend failed", exc_info=True)

    if str(provider or "runpod").strip().lower() == "runpod_free":
        try:
            from app.services import free_gpu_overflow as _free_gpu

            _free_gpu.record_free_spend(amt, gpu_s=gpu_s, cold_s=cold_s, now=now)
        except Exception:
            logger.debug("gpu: record_free_spend hook failed", exc_info=True)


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


def recap_full_gpu_route_for_user(
    user_id: int | None,
    *,
    is_paid: bool,
    is_admin: bool = False,
    state: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> GpuRouteDecision:
    """May this paid recap job run segments on GPU via ``recap_gpu_full_mode``?

    Independent of ``gpu_tier_mode`` and ``recap_gpu_escalation_enabled``.
    Order: recap_gpu_full_mode -> paid tier (Free NEVER) -> admin scoping ->
    PRIMARY account configured -> breaker -> balance floor.
    """
    mode = recap_gpu_full_mode()
    if mode == "off":
        return GpuRouteDecision(False, "mode_off")
    if not is_paid:
        return GpuRouteDecision(False, "not_paid")
    eff_admin = bool(is_admin)
    if not eff_admin and user_id is not None:
        try:
            eff_admin = bool(settings.is_admin(int(user_id)))
        except Exception:
            eff_admin = False
    if mode == "admin" and not eff_admin:
        return GpuRouteDecision(False, "mode_admin_only")
    if not gpu_configured():
        return GpuRouteDecision(False, "not_configured")
    st = state if state is not None else load_state()
    ts = time.time() if now is None else float(now)
    if breaker_open(st, now=ts):
        return GpuRouteDecision(False, "breaker_open")
    est, fresh = balance_estimate(st, now=ts)
    floor = low_balance_usd()
    if est is None:
        if mode == "admin":
            return GpuRouteDecision(True, "ok_balance_unknown_admin_soak")
        return GpuRouteDecision(False, "balance_unknown")
    if est <= floor:
        return GpuRouteDecision(False, "low_balance", est)
    if not fresh and est < floor * STALE_COMFORT_MULTIPLIER:
        return GpuRouteDecision(False, "balance_stale_margin", est)
    return GpuRouteDecision(True, "ok" if fresh else "ok_stale", est)


def midjob_route_allowed(ctx: Mapping[str, Any] | None) -> GpuRouteDecision:
    """Kill-switch re-check before each slice (rollback takes effect mid-job).
    No cost projection here — only mode / membership / breaker / balance floor."""
    if ctx is not None:
        c = dict(ctx)
        if bool(c.get("recap_full_mode")):
            return recap_full_gpu_route_for_user(
                c.get("user_id"),
                is_paid=bool(c.get("is_paid", False)),
                is_admin=bool(c.get("is_admin", False)),
            )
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


class BalanceResult(float):
    """RunPod GraphQL ``myself`` balance in USD (a ``float``) carrying
    ``spend_per_hr_usd`` from the same single GraphQL query."""

    spend_per_hr_usd: float

    def __new__(cls, usd: float, spend_per_hr_usd: float = 0.0) -> "BalanceResult":
        obj = super().__new__(cls, float(usd))
        try:
            sp = float(spend_per_hr_usd or 0.0)
        except (TypeError, ValueError):
            sp = 0.0
        obj.spend_per_hr_usd = sp if (math.isfinite(sp) and sp > 0.0) else 0.0
        return obj

    @property
    def usd(self) -> float:
        return float(self)

    @property
    def current_spend_per_hr(self) -> float:
        return self.spend_per_hr_usd


@dataclass
class SliceResult:
    output: dict[str, Any]
    job_id: str
    delay_s: float
    execution_s: float
    queue_wait_s: float
    status: str
    last_health_init: int = 0
    midjob_cold_granted: bool = False
    queue_limit_s: float = 0.0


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
        breaker_scope: str | None = None,
        trip_breaker_fn: Optional[Callable[..., None]] = None,
    ) -> None:
        self.account = account
        self._own_http = http is None
        if http is None:
            import httpx

            http = httpx.Client(timeout=HTTP_TIMEOUT_S)
        self.http = http
        self._sleep = sleep
        self._mono = monotonic
        self._breaker_scope = breaker_scope
        self._trip_breaker_fn = trip_breaker_fn

    def _trip_breaker(self, reason: str, *, cooldown_s: float | None = None) -> None:
        if self._trip_breaker_fn is not None:
            self._trip_breaker_fn(reason, cooldown_s=cooldown_s)
            return
        if self._breaker_scope == "free":
            from app.services import free_gpu_overflow as _free_gpu

            _free_gpu.trip_free_breaker(reason, cooldown_s=cooldown_s)
            return
        trip_breaker(reason, cooldown_s=cooldown_s)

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
        self._trip_breaker(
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

    def balance(self) -> Optional[BalanceResult]:
        query = {"query": "query { myself { clientBalance currentSpendPerHr } }"}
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
                myself = ((data or {}).get("data") or {}).get("myself")
                if not isinstance(myself, Mapping):
                    return None
                val = myself.get("clientBalance")
                if val is None:
                    return None
                raw_spend = myself.get("currentSpendPerHr")
                spend_hr = 0.0
                if raw_spend is not None:
                    try:
                        parsed_spend = float(raw_spend)
                        if math.isfinite(parsed_spend) and parsed_spend > 0.0:
                            spend_hr = parsed_spend
                    except (TypeError, ValueError):
                        spend_hr = 0.0
                return BalanceResult(float(val), spend_hr)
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
        cold_allowance_cap_s: float | None = None,
        abort_event: Optional[threading.Event] = None,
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
        effective_q_limit = float(queue_limit_s)
        last_health_init = 0
        midjob_cold_granted = False
        while True:
            self._sleep(interval)
            interval = min(POLL_INTERVAL_MAX_S, interval + POLL_INTERVAL_STEP_S)
            now = self._mono()
            if abort_event is not None and abort_event.is_set():
                self.cancel(job_id)
                pending = GpuUnavailableError("cancelled_by_caller", "job aborted")
                break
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
                if waited >= HEALTH_PROBE_AFTER_QUEUE_S and (now - last_health_probe) >= HEALTH_PROBE_INTERVAL_S:
                    last_health_probe = now
                    hp = self.health()
                    if hp is not None:
                        w_map = hp.get("workers") if isinstance(hp, Mapping) else None
                        if isinstance(w_map, Mapping):
                            try:
                                last_health_init = max(0, int(w_map.get("initializing") or 0))
                            except (TypeError, ValueError):
                                last_health_init = 0
                        if (
                            last_health_init > 0
                            and cold_allowance_cap_s is not None
                            and float(cold_allowance_cap_s) > effective_q_limit
                        ):
                            effective_q_limit = float(cold_allowance_cap_s)
                            midjob_cold_granted = True
                        if health_throttled_empty(hp):
                            throttled_since = throttled_since if throttled_since is not None else now
                            if (now - throttled_since) >= THROTTLED_EMPTY_SUSTAIN_S:
                                self.cancel(job_id)
                                self._trip_breaker("throttled_empty")
                                err_th = GpuUnavailableError("throttled", "endpoint throttled with no workers")
                                err_th.waited_s = round(waited, 3)  # type: ignore[attr-defined]
                                err_th.queue_limit_s = round(effective_q_limit, 1)  # type: ignore[attr-defined]
                                err_th.last_health_init = last_health_init  # type: ignore[attr-defined]
                                pending = err_th
                                break
                        else:
                            throttled_since = None
                if waited > effective_q_limit:
                    self.cancel(job_id)
                    err_qw = GpuUnavailableError("queue_wait", f"no worker within {int(effective_q_limit)}s")
                    err_qw.waited_s = round(waited, 3)  # type: ignore[attr-defined]
                    err_qw.queue_limit_s = round(effective_q_limit, 1)  # type: ignore[attr-defined]
                    err_qw.last_health_init = last_health_init  # type: ignore[attr-defined]
                    pending = err_qw
                    break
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
            if (now - t_submit) > (effective_q_limit + eff_exec_s + EXEC_CLIENT_GRACE_S):
                self.cancel(job_id)
                pending = GpuUnavailableError("status_stuck", "no terminal status")
                break
        if pending is not None:
            raise pending from None
        output = data.get("output")
        if isinstance(output, Mapping) and output.get("error"):
            exc = _classify_handler_error(str(output.get("error")), bool(output.get("refresh_worker")))
            if isinstance(exc, GpuJobError):
                try:
                    exc.gpu_seconds_used = max(0.0, float(output.get("gpu_seconds_used") or 0.0))
                except (TypeError, ValueError):
                    exc.gpu_seconds_used = 0.0
                try:
                    exc.cold_start_s = max(0.0, float(output.get("cold_start_s") or 0.0))
                except (TypeError, ValueError):
                    exc.cold_start_s = 0.0
                exc.execution_s = _ms_to_s(data.get("executionTime"))
                exc.delay_s = _ms_to_s(data.get("delayTime"))
                exc.worker_id = str(output.get("worker_id") or "")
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
            last_health_init=last_health_init,
            midjob_cold_granted=midjob_cold_granted,
            queue_limit_s=round(effective_q_limit, 1),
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


def make_client(
    account: Optional[RunPodAccount] = None,
    *,
    breaker_scope: str | None = None,
    trip_breaker_fn: Optional[Callable[..., None]] = None,
) -> Optional[RunPodClient]:
    acct = account or resolve_account()
    if acct is None:
        return None
    if _CLIENT_FACTORY is not None:
        cl = _CLIENT_FACTORY(acct)
        if cl is not None:
            if breaker_scope is not None:
                cl._breaker_scope = breaker_scope
            if trip_breaker_fn is not None:
                cl._trip_breaker_fn = trip_breaker_fn
        return cl
    return RunPodClient(
        acct,
        breaker_scope=breaker_scope,
        trip_breaker_fn=trip_breaker_fn,
    )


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


def _apply_balance_and_reconcile(
    st: dict[str, Any],
    *,
    bal: Optional[BalanceResult],
    spend_per_hr_usd: float,
    account_name: str,
    ts: float,
) -> Optional[float]:
    """Update balance snapshot and reconcile factor ``k`` in a GPU account state dict."""
    rec = st.setdefault("reconcile", {})
    day = _yangon_day(ts)
    prev_bal = st.get("balance") or {}
    prev_usd = prev_bal.get("usd")
    prev_account = str(prev_bal.get("account") or "")
    same_account = (not prev_account) or (prev_account == account_name)
    prev_tick_usd: Optional[float] = (
        float(prev_usd) if (prev_usd is not None and same_account) else None
    )
    if bal is not None:
        est_since = float(st.get("spend_since_snapshot_usd") or 0.0)
        # Reconcile `k` against measured balance delta (`actual_delta_usd / raw_sum_usd`
        # since `day_start_balance`, idempotent across intra-day snapshots + day rollover).
        if prev_usd is not None and float(bal) > float(prev_usd) + 0.01:
            # Account top-up or account switch: re-anchor day baseline cleanly.
            rec["day"] = day
            rec["day_start_balance"] = float(bal)
            rec["est_sum_usd"] = 0.0
            rec["raw_sum_usd"] = 0.0
            rec["actual_delta_usd"] = 0.0
            rec["ts"] = ts
        else:
            if rec.get("day_start_balance") is not None:
                actual = max(0.0, float(rec["day_start_balance"]) - float(bal))
                est_sum = float(rec.get("est_sum_usd") or 0.0)
                raw_sum = float(rec.get("raw_sum_usd") or 0.0)
                if raw_sum <= 0.0 and est_sum > 0.0:
                    raw_sum = est_sum / max(0.01, float(rec.get("k") or DEFAULT_RECONCILE_K))
                rec["actual_delta_usd"] = round(actual, 6)
                if raw_sum >= RECONCILE_MIN_SAMPLE_USD and actual > 0:
                    k_old = float(rec.get("k") or DEFAULT_RECONCILE_K)
                    k_new = min(RECONCILE_K_MAX, max(RECONCILE_K_MIN, actual / raw_sum))
                    rec["k"] = round(k_new, 4)
                    rec["ts"] = ts
                    if abs(k_new - k_old) >= 0.0005:
                        logger.info(
                            "gpu_reconcile account=%s day=%s est_sum_usd=%.4f raw_sum_usd=%.4f actual_delta_usd=%.4f k_old=%.3f k_new=%.3f",
                            account_name, rec.get("day") or day, est_sum, raw_sum, actual, k_old, k_new,
                        )
            if rec.get("day") != day:
                rec["day"] = day
                rec["day_start_balance"] = float(bal)
                rec["est_sum_usd"] = 0.0
                rec["raw_sum_usd"] = 0.0
                rec["ts"] = ts
        del est_since
        st["balance"] = {
            "usd": float(bal),
            "ts": ts,
            "account": account_name,
            "spend_per_hr_usd": spend_per_hr_usd,
            "prev_usd": prev_tick_usd,
        }
        st["spend_since_snapshot_usd"] = 0.0
    else:
        st.setdefault("balance", {})["spend_per_hr_usd"] = 0.0
    return prev_tick_usd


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

    bal_usd: Optional[float] = None
    spend_per_hr_usd: float = 0.0
    if bal is not None:
        bal_usd = float(bal)
        try:
            raw_sp = float(getattr(bal, "spend_per_hr_usd", 0.0) or 0.0)
            if math.isfinite(raw_sp) and raw_sp > 0.0:
                spend_per_hr_usd = raw_sp
        except (TypeError, ValueError):
            spend_per_hr_usd = 0.0

    def _mut(st: dict[str, Any]) -> None:
        st["last_check_ts"] = ts
        prev_no_jobs = bool((st.get("health") or {}).get("prev_no_jobs", False))
        prev_tick_usd = _apply_balance_and_reconcile(
            st,
            bal=bal,
            spend_per_hr_usd=spend_per_hr_usd,
            account_name=cl.account.name,
            ts=ts,
        )
        if bal is not None:
            al = st.setdefault("alerts", {})
            if float(bal) <= alert_balance_usd():
                if not al.get("low_balance_alerted"):
                    al["low_balance_alerted"] = True
                    alerts.append(
                        f"⚠️ RunPod GPU ({cl.account.name}) လက်ကျန်ငွေ ${float(bal):.2f} သာ ကျန်ရှိတော့ပါသည်ရှင့် "
                        f"(သတိပေး သတ်မှတ်ချက် ${alert_balance_usd():.2f})။ ${low_balance_usd():.2f} အောက် ရောက်ပါက "
                        f"ဝယ်ယူထားသူများ၏ အလုပ်များကို HF လမ်းကြောင်းသို့ အလိုအလျောက် လွှဲပေးပါမည်ရှင့်။"
                    )
            else:
                al["low_balance_alerted"] = False
            if float(bal) <= 0.0:
                br = st.setdefault("breaker", {})
                br["open_until"] = max(float(br.get("open_until") or 0.0), ts + breaker_cooldown_s() * 6)
                br["reason"] = "balance_zero"
                br.setdefault("opened_at", ts)
                logger.warning("gpu_breaker transition=open reason=balance_zero")
        else:
            st.setdefault("balance", {})["spend_per_hr_usd"] = 0.0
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

            running_n = _n(w, "running")
            no_jobs = _n(j, "inProgress") == 0 and _n(j, "inQueue") == 0
            bal_dropped = (
                bal_usd is not None
                and prev_tick_usd is not None
                and prev_no_jobs
                and no_jobs
                and round(prev_tick_usd - bal_usd, 9) >= BALANCE_DROP_EVIDENCE_USD
            )
            spend_evidence = (spend_per_hr_usd > 0.0) or bal_dropped
            h["prev_no_jobs"] = no_jobs
            al = st.setdefault("alerts", {})
            if no_jobs and spend_evidence:
                since_b = h.get("busy_idle_since")
                if since_b is None:
                    since_b = ts
                    h["busy_idle_since"] = since_b
                    h["busy_idle_alerted"] = False
                last_stuck_ts = float(al.get("stuck_alerted_ts") or 0.0)
                throttle_ok = last_stuck_ts <= 0.0 or (ts - last_stuck_ts) >= STUCK_WORKER_REALERT_S
                if (
                    not h.get("busy_idle_alerted")
                    and (ts - float(since_b)) >= STUCK_WORKER_ALERT_S
                    and throttle_ok
                ):
                    h["busy_idle_alerted"] = True
                    al["stuck_alerted_ts"] = ts
                    worker_n = max(1, running_n)
                    rate_suffix = (
                        f" (တစ်နာရီ ${spend_per_hr_usd:.2f} နှုန်းဖြင့် ကုန်နေပါသည်)"
                        if spend_per_hr_usd > 0.0
                        else ""
                    )
                    alerts.append(
                        f"⚠️ RunPod GPU ({cl.account.name}) တွင် အလုပ်မရှိဘဲ Worker {worker_n} ခု "
                        f"{int(STUCK_WORKER_ALERT_S // 60)} မိနစ်ကျော် ဆက်တိုက် ပွင့်နေပါသည်ရှင့်{rate_suffix} — "
                        f"Endpoint ကို စစ်ဆေးပေးပါရှင့်။"
                    )
            else:
                h["busy_idle_since"] = None
                h["busy_idle_alerted"] = False
                if running_n > 0 and no_jobs and not spend_evidence:
                    last_phantom_ts = float(al.get("phantom_logged_ts") or 0.0)
                    if last_phantom_ts <= 0.0 or (ts - last_phantom_ts) >= PHANTOM_WORKER_LOG_INTERVAL_S:
                        al["phantom_logged_ts"] = ts
                        logger.info(
                            "gpu_busy_idle_no_spend running=%d spend_per_hr=0 — treating as phantom",
                            running_n,
                        )
        else:
            h = st.setdefault("health", {})
            h["busy_idle_since"] = None
            h["busy_idle_alerted"] = False
            h["prev_no_jobs"] = False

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
        "balance_usd": bal_usd,
        "spend_per_hr_usd": spend_per_hr_usd,
        "balance_est_usd": est,
        "health_ok": hp is not None,
        "breaker_open": breaker_open(st, now=ts),
        "alerts": len(alerts),
        "alert_messages": list(alerts),
    }


async def run_gpu_guard_tick(
    bot: Any = None,
    *,
    client: Optional[RunPodClient] = None,
    now: float | None = None,
    min_interval_s: float | None = None,
) -> dict[str, Any]:
    """Async wrapper for ``guard_tick`` delivering owner DMs via Telegram Bot."""
    import asyncio as _aio

    emitted: list[str] = []
    summary = await _aio.to_thread(
        guard_tick,
        client=client,
        now=now,
        alert_fn=emitted.append,
        min_interval_s=min_interval_s,
    )
    if emitted and settings.admin_ids:
        own_bot = False
        sender = bot
        if sender is None and getattr(settings, "bot_token", ""):
            try:
                from aiogram.client.default import DefaultBotProperties
                from aiogram.enums import ParseMode
                from app.services.telegram_bot_factory import create_telegram_bot

                sender = create_telegram_bot(
                    token=settings.bot_token,
                    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
                )
                own_bot = True
            except Exception:
                sender = None
        if sender is not None:
            try:
                for admin_id in sorted(settings.admin_ids):
                    for msg in emitted:
                        try:
                            await sender.send_message(int(admin_id), msg)
                        except Exception:
                            logger.warning("gpu_alert DM to admin %s failed", admin_id, exc_info=True)
            finally:
                if own_bot:
                    try:
                        await sender.session.close()
                    except Exception:
                        pass
    return summary


def reserve_guard_tick(
    *,
    client: Optional[RunPodClient] = None,
    now: float | None = None,
    min_interval_s: float | None = None,
) -> dict[str, Any]:
    """Refresh ``aj_gpu:reserve_state`` silently when ``_RESERVE`` env vars exist.

    Never mutates ``aj_gpu:state`` and never emits low-balance owner DMs.
    """
    if client is None and not reserve_env_configured():
        return {"skipped": True, "reason": "not_configured"}
    ts = time.time() if now is None else float(now)
    interval = balance_check_interval_s() if min_interval_s is None else float(min_interval_s)
    st0 = load_reserve_state(force=True)
    if (ts - float(st0.get("last_check_ts") or 0.0)) < max(0.0, interval * 0.8):
        return {"skipped": True, "reason": "recent_check"}

    own_client = client is None
    cl = client
    if cl is None:
        acct = resolve_reserve_account()
        if acct is None or acct.name != "reserve":
            return {"skipped": True, "reason": "not_configured"}
        cl = make_client(acct, breaker_scope="free")
    if cl is None:
        return {"skipped": True, "reason": "not_configured"}

    try:
        bal = cl.balance()
        hp = cl.health()
    finally:
        if own_client:
            cl.close()

    bal_usd: Optional[float] = None
    spend_per_hr_usd: float = 0.0
    if bal is not None:
        bal_usd = float(bal)
        try:
            raw_sp = float(getattr(bal, "spend_per_hr_usd", 0.0) or 0.0)
            if math.isfinite(raw_sp) and raw_sp > 0.0:
                spend_per_hr_usd = raw_sp
        except (TypeError, ValueError):
            spend_per_hr_usd = 0.0

    def _mut(st: dict[str, Any]) -> None:
        st["last_check_ts"] = ts
        _apply_balance_and_reconcile(
            st,
            bal=bal,
            spend_per_hr_usd=spend_per_hr_usd,
            account_name="reserve",
            ts=ts,
        )
        if hp is not None:
            h = st.setdefault("health", {})
            h["ts"] = ts
            h["workers"] = dict(hp.get("workers") or {})
            h["jobs"] = dict(hp.get("jobs") or {})

    st = update_reserve_state(_mut)
    if bal_usd is not None:
        try:
            from app.services import free_gpu_overflow as _free_gpu

            if bal_usd <= 0.0:
                _free_gpu.trip_free_breaker(
                    "balance_zero", cooldown_s=breaker_cooldown_s() * 6, now=ts
                )
            else:
                _free_gpu.clear_free_breaker(only_if_reason="balance_zero")
        except Exception:
            logger.debug("reserve_guard_tick: free breaker sync failed", exc_info=True)
    est, _fresh = balance_estimate(st, now=ts)
    return {
        "skipped": False,
        "account": "reserve",
        "balance_usd": bal_usd,
        "spend_per_hr_usd": spend_per_hr_usd,
        "balance_est_usd": est,
        "health_ok": hp is not None,
    }


async def run_reserve_guard_tick(
    *,
    client: Optional[RunPodClient] = None,
    now: float | None = None,
    min_interval_s: float | None = None,
) -> dict[str, Any]:
    """Async wrapper for ``reserve_guard_tick`` (silent snapshot; zero DMs)."""
    import asyncio as _aio

    return await _aio.to_thread(
        reserve_guard_tick,
        client=client,
        now=now,
        min_interval_s=min_interval_s,
    )


__all__ = [
    "GPU_STATE_STORE_KEY",
    "RESERVE_GPU_STATE_STORE_KEY",
    "GPU_MODES",
    "GpuUnavailableError",
    "GpuJobError",
    "GpuEmptyResultError",
    "GpuRouteDecision",
    "BalanceResult",
    "RunPodAccount",
    "RunPodClient",
    "SliceResult",
    "gpu_tier_mode",
    "gpu_tier_enabled",
    "gpu_route_for_user",
    "midjob_route_allowed",
    "resolve_account",
    "resolve_reserve_account",
    "reserve_env_configured",
    "gpu_configured",
    "free_gpu_configured",
    "make_client",
    "load_state",
    "save_state",
    "update_state",
    "load_reserve_state",
    "save_reserve_state",
    "update_reserve_state",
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
    "parse_gpu_route_state",
    "is_free_batch_gpu_route",
    "dump_gpu_route_state",
    "hybrid_enabled",
    "hybrid_max_chars",
    "hybrid_escalate_s",
    "hybrid_min_solvent",
    "hybrid_min_total_s",
    "hybrid_pool_healthy",
    "RECAP_GPU_STATE_STORE_KEY",
    "RECAP_GPU_FULL_MODES",
    "RECAP_GPU_SESSION_MODES",
    "DEFAULT_RECAP_GPU_BATCH_SIZE",
    "RECAP_GPU_BATCH_MIN_SIZE",
    "RECAP_GPU_BATCH_MAX_SIZE",
    "DEFAULT_RECAP_TTS_GPU_WORKERS",
    "RECAP_TTS_GPU_WORKERS_MAX",
    "RECAP_GPU_BATCH_CHAR_BUDGET",
    "RECAP_GPU_BATCH_SPEECH_BUDGET_S",
    "recap_gpu_full_mode",
    "recap_gpu_session_mode",
    "recap_gpu_batch_size",
    "recap_tts_gpu_workers",
    "recap_ffmpeg_pool_cap",
    "recap_phase2_audit_workers",
    "recap_full_gpu_mode_covers_user",
    "recap_session_batch_covers_user",
    "recap_full_gpu_route_for_user",
    "recap_gpu_escalation_enabled",
    "recap_gpu_escalate_after_s",
    "recap_gpu_daily_cap_s",
    "load_recap_gpu_state",
    "get_recap_gpu_daily_used_s",
    "recap_gpu_daily_cap_remaining_s",
    "record_recap_gpu_seconds",
    "record_recap_full_mode_job",
    "record_recap_job_telemetry_meta",
    "warm_gpu_workers_async",
    "recap_gpu_slot",
    "current_active_recap_gpu_slots",
    "guard_tick",
    "run_gpu_guard_tick",
    "reserve_guard_tick",
    "run_reserve_guard_tick",
]
