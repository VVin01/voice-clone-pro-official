"""Free Clone GPU Batch Overflow — state, settings, projections & guards (2026-12-02).

Design source: ``free_clone_gpu_batch_overflow_design.md`` + Owner Addendum 1
(Admin Control Surface) + Owner Addendum 2 (Dispatch Model v2).

All settings default safe/OFF (`free_gpu_overflow_enabled = False`).
State is persisted in ``bot_settings`` under ``aj_gpu:free_state`` (outside
``CONFIG_SETTING_KEYS``, identical to ``aj_gpu:state`` and ``aj_hf:pool_state``)
with an in-process cache and in-memory fallback for SQLite/unit tests.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

from app.config import settings
from app.services.key_rotation import botsetting_sync_read, botsetting_sync_write

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────

FREE_GPU_STATE_STORE_KEY = "aj_gpu:free_state"
FREE_BATCH_LANE = "free_batch"
FREE_GPU_PROVIDER = "runpod_free"
FREE_GPU_COST_BASIS = "runpod_free_reconciled"

# Dispatch & paid-priority constants (Addendum 2 / Q4)
PAID_QUIET_WINDOW_S = 30.0
USER_TEXT_DEDUP_WINDOW_S = 86400.0
SYBIL_TEXT_ACCOUNT_THRESHOLD = 2
STATE_CACHE_TTL_S = 5.0

# Verified empirical projection constants (design Q3)
FREE_PROJECTION_CHARS_PER_S = 17.6
FREE_PROJECTION_RTF = 0.278
FREE_PROJECTION_SLICE_CHARS = 850
FREE_PROJECTION_IO_S_PER_SLICE = 1.0
FREE_PROJECTION_COLD_START_S = 40.0
FREE_BALANCE_SAFETY_MULT = 1.5

# Trigger tags
TRIGGER_RESUME_CAP = "free_park_resume_cap"
TRIGGER_EXPIRED = "free_park_expired"
TRIGGER_RUNTIME_QUOTA = "runtime_quota"

# Overflow sub-object states inside Job.voice_choice_state["gpu_overflow"]
OVERFLOW_STATE_QUEUED = "queued"
OVERFLOW_STATE_DISPATCHING = "dispatching"


# ── Settings helpers (DB is the truth via dynamic_settings) ─────────

def _setting(name: str, default: Any) -> Any:
    try:
        val = getattr(settings, name, default)
    except Exception:
        return default
    return default if val is None else val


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


def _int_setting(name: str, default: int) -> int:
    try:
        return int(_setting(name, default))
    except (TypeError, ValueError):
        return int(default)


def _float_setting(name: str, default: float) -> float:
    try:
        v = float(_setting(name, default))
        return v if math.isfinite(v) else float(default)
    except (TypeError, ValueError):
        return float(default)


def free_gpu_overflow_enabled() -> bool:
    return _bool_setting("free_gpu_overflow_enabled", False)


def free_gpu_daily_budget_usd() -> float:
    return max(0.0, _float_setting("free_gpu_daily_budget_usd", 0.50))


def free_gpu_max_batches_per_day() -> int:
    return max(0, _int_setting("free_gpu_max_batches_per_day", 6))


def free_gpu_batch_size() -> int:
    return max(1, _int_setting("free_gpu_batch_size", 10))


def free_gpu_backstop_wait_s() -> int:
    return max(0, _int_setting("free_gpu_backstop_wait_s", 7200))


def free_gpu_backstop_min_jobs() -> int:
    return max(1, _int_setting("free_gpu_backstop_min_jobs", 5))


def free_gpu_min_balance_usd() -> float:
    return max(0.0, _float_setting("free_gpu_min_balance_usd", 3.00))


def free_gpu_max_jobs_per_user_per_day() -> int:
    return max(0, _int_setting("free_gpu_max_jobs_per_user_per_day", 1))


def free_gpu_promote_after_resumes() -> int:
    return max(1, _int_setting("free_gpu_promote_after_resumes", 6))


def free_gpu_queue_paused() -> bool:
    return _bool_setting("free_gpu_queue_paused", False)


def free_gpu_flush_requested_at() -> float:
    return max(0.0, _float_setting("free_gpu_flush_requested_at", 0.0))


# ── Yangon day helper ────────────────────────────────────────────────

def yangon_day(ts: float | None = None) -> str:
    now = time.time() if ts is None else float(ts)
    return time.strftime("%Y-%m-%d", time.gmtime(now + 6.5 * 3600))


# ── voice_choice_state["gpu_overflow"] helpers ───────────────────────

def get_gpu_overflow_meta(state: Mapping[str, Any] | None) -> Optional[dict[str, Any]]:
    """Return the ``gpu_overflow`` sub-dict if present and valid, else None."""
    if not isinstance(state, Mapping):
        return None
    ov = state.get("gpu_overflow")
    if not isinstance(ov, Mapping):
        return None
    if not ov.get("state"):
        return None
    return dict(ov)


def is_free_gpu_queued(state: Mapping[str, Any] | None) -> bool:
    """True when ``voice_choice_state`` marks this job queued for Free GPU batch overflow."""
    ov = get_gpu_overflow_meta(state)
    return bool(ov is not None and ov.get("state") == OVERFLOW_STATE_QUEUED)


def is_free_gpu_overflow_state(state: Mapping[str, Any] | None) -> bool:
    """True when ``voice_choice_state`` has any active ``gpu_overflow`` sub-object."""
    return get_gpu_overflow_meta(state) is not None


def build_gpu_overflow_meta(
    trigger: str,
    *,
    now: float | None = None,
    gpu_attempts: int = 0,
    batch_id: Optional[str] = None,
    queued_at: float | None = None,
    promotion_day: str | None = None,
) -> dict[str, Any]:
    """Construct the JSON sub-object persisted in ``Job.voice_choice_state['gpu_overflow']``."""
    ts = time.time() if now is None else float(now)
    q_at = ts if queued_at is None else float(queued_at)
    return {
        "state": OVERFLOW_STATE_QUEUED,
        "queued_at": round(q_at, 3),
        "trigger": str(trigger or TRIGGER_RESUME_CAP),
        "gpu_attempts": max(0, int(gpu_attempts or 0)),
        "batch_id": str(batch_id)[:48] if batch_id else None,
        "promotion_day": str(promotion_day or yangon_day(q_at)),
    }


# ── aj_gpu:free_state store ─────────────────────────────────────────

_FREE_STATE_LOCK = threading.Lock()
_MEM_FREE_STATE: dict[str, Any] = {}
_FREE_STATE_CACHE: tuple[float, dict[str, Any]] | None = None


def _default_free_state(day: str | None = None) -> dict[str, Any]:
    return {
        "day": day or yangon_day(),
        "spend_usd": 0.0,
        "gpu_s": 0.0,
        "cold_s": 0.0,
        "batches_dispatched": 0,
        "jobs_rescued": 0,
        "jobs_failed": 0,
        "per_user_job_ids": {},   # {str(uid): [job_id, ...]} for current Yangon day
        "user_text_ts": {},       # {"<uid>:<sha16>": float_epoch} rolling 24h
        "text_accounts": {},      # {"<sha16>": [uid_str, ...]} for current Yangon day
        "last_paid_gpu_done_ts": 0.0,
        "last_block_reason": "",
        "last_block_ts": 0.0,
        "cap_alerted_day": "",
        "breaker": {"open_until": 0.0, "reason": "", "opened_at": 0.0},
    }


def _normalize_free_state(raw: Mapping[str, Any] | None, *, now: float | None = None) -> dict[str, Any]:
    ts = time.time() if now is None else float(now)
    cur_day = yangon_day(ts)
    base = _default_free_state(cur_day)
    if not isinstance(raw, Mapping):
        return base

    # Carry cross-day rolling fields regardless of day rollover.
    try:
        base["last_paid_gpu_done_ts"] = max(0.0, float(raw.get("last_paid_gpu_done_ts") or 0.0))
    except (TypeError, ValueError):
        base["last_paid_gpu_done_ts"] = 0.0
    base["last_block_reason"] = str(raw.get("last_block_reason") or "")[:64]
    try:
        base["last_block_ts"] = max(0.0, float(raw.get("last_block_ts") or 0.0))
    except (TypeError, ValueError):
        base["last_block_ts"] = 0.0
    base["cap_alerted_day"] = str(raw.get("cap_alerted_day") or "")[:16]

    raw_br = raw.get("breaker")
    if isinstance(raw_br, Mapping):
        br = base["breaker"]
        try:
            br["open_until"] = max(0.0, float(raw_br.get("open_until") or 0.0))
        except (TypeError, ValueError):
            br["open_until"] = 0.0
        br["reason"] = str(raw_br.get("reason") or "")[:64]
        try:
            br["opened_at"] = max(0.0, float(raw_br.get("opened_at") or 0.0))
        except (TypeError, ValueError):
            br["opened_at"] = 0.0

    raw_ut = raw.get("user_text_ts")
    if isinstance(raw_ut, Mapping):
        pruned: dict[str, float] = {}
        for k, v in raw_ut.items():
            try:
                v_f = float(v)
                if v_f > 0.0 and (ts - v_f) < USER_TEXT_DEDUP_WINDOW_S:
                    pruned[str(k)] = round(v_f, 3)
            except (TypeError, ValueError):
                continue
        base["user_text_ts"] = pruned

    stored_day = str(raw.get("day") or "")
    if stored_day == cur_day:
        for fk in ("spend_usd", "gpu_s", "cold_s"):
            try:
                base[fk] = round(max(0.0, float(raw.get(fk) or 0.0)), 6 if fk == "spend_usd" else 3)
            except (TypeError, ValueError):
                base[fk] = 0.0
        for ik in ("batches_dispatched", "jobs_rescued", "jobs_failed"):
            try:
                base[ik] = max(0, int(raw.get(ik) or 0))
            except (TypeError, ValueError):
                base[ik] = 0
        raw_puj = raw.get("per_user_job_ids")
        if isinstance(raw_puj, Mapping):
            clean_puj: dict[str, list[str]] = {}
            for uid_k, jids in raw_puj.items():
                if isinstance(jids, list):
                    dedup_j = list(dict.fromkeys(str(x) for x in jids if x))
                    if dedup_j:
                        clean_puj[str(uid_k)] = dedup_j
            base["per_user_job_ids"] = clean_puj
        raw_ta = raw.get("text_accounts")
        if isinstance(raw_ta, Mapping):
            clean_ta: dict[str, list[str]] = {}
            for sha_k, uids in raw_ta.items():
                if isinstance(uids, list):
                    dedup_u = list(dict.fromkeys(str(x) for x in uids if x))
                    if dedup_u:
                        clean_ta[str(sha_k)] = dedup_u
            base["text_accounts"] = clean_ta
    return base


def load_free_state(*, force: bool = False, now: float | None = None) -> dict[str, Any]:
    """Read ``aj_gpu:free_state`` (5 s in-process cache; in-memory fallback)."""
    global _FREE_STATE_CACHE
    ts = time.time() if now is None else float(now)
    if (
        not force
        and now is None
        and _FREE_STATE_CACHE is not None
        and (ts - _FREE_STATE_CACHE[0]) < STATE_CACHE_TTL_S
    ):
        cached = json.loads(json.dumps(_FREE_STATE_CACHE[1]))
        if cached.get("day") == yangon_day(ts):
            return cached
    raw = None
    try:
        raw = botsetting_sync_read(FREE_GPU_STATE_STORE_KEY)
    except Exception:
        raw = None
    parsed: Any = None
    if raw:
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
    with _FREE_STATE_LOCK:
        if parsed is None:
            parsed = dict(_MEM_FREE_STATE) if _MEM_FREE_STATE else None
        st = _normalize_free_state(parsed, now=ts)
        _FREE_STATE_CACHE = (ts, json.loads(json.dumps(st)))
    return st


def save_free_state(state: Mapping[str, Any], *, now: float | None = None) -> bool:
    global _FREE_STATE_CACHE, _MEM_FREE_STATE
    ts = time.time() if now is None else float(now)
    clean = _normalize_free_state(state, now=ts)
    try:
        payload = json.dumps(clean, separators=(",", ":"))
    except Exception:
        return False
    with _FREE_STATE_LOCK:
        _MEM_FREE_STATE = json.loads(payload)
        _FREE_STATE_CACHE = (ts, json.loads(payload))
    try:
        return bool(botsetting_sync_write(FREE_GPU_STATE_STORE_KEY, payload))
    except Exception:
        return False


def update_free_state(
    mutator: Callable[[dict[str, Any]], None],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    ts = time.time() if now is None else float(now)
    st = load_free_state(force=True, now=ts)
    mutator(st)
    save_free_state(st, now=ts)
    return st


def reset_free_gpu_state_for_tests() -> None:
    global _FREE_STATE_CACHE, _MEM_FREE_STATE
    with _FREE_STATE_LOCK:
        _MEM_FREE_STATE = {}
        _FREE_STATE_CACHE = None


# ── State mutations ──────────────────────────────────────────────────

def normalize_text_hash(text: str | None) -> str:
    """Stable 16-hex SHA-256 fingerprint of whitespace-normalized text."""
    norm = " ".join(str(text or "").strip().split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def record_free_spend(
    cost_usd: float,
    *,
    gpu_s: float = 0.0,
    cold_s: float = 0.0,
    now: float | None = None,
) -> None:
    amt = max(0.0, float(cost_usd or 0.0))
    gs = max(0.0, float(gpu_s or 0.0))
    cs = max(0.0, float(cold_s or 0.0))
    if amt <= 0.0 and gs <= 0.0 and cs <= 0.0:
        return

    def _mut(st: dict[str, Any]) -> None:
        st["spend_usd"] = round(float(st.get("spend_usd") or 0.0) + amt, 6)
        st["gpu_s"] = round(float(st.get("gpu_s") or 0.0) + gs, 3)
        st["cold_s"] = round(float(st.get("cold_s") or 0.0) + cs, 3)

    try:
        update_free_state(_mut, now=now)
    except Exception:
        logger.debug("free_gpu: record_free_spend failed", exc_info=True)


def record_paid_gpu_finished_ts(now: float | None = None) -> None:
    ts = time.time() if now is None else float(now)

    def _mut(st: dict[str, Any]) -> None:
        st["last_paid_gpu_done_ts"] = max(float(st.get("last_paid_gpu_done_ts") or 0.0), ts)

    try:
        update_free_state(_mut, now=ts)
    except Exception:
        logger.debug("free_gpu: record_paid_gpu_finished_ts failed", exc_info=True)


def record_free_block_reason(reason: str, *, now: float | None = None) -> None:
    ts = time.time() if now is None else float(now)
    clean_r = str(reason or "").strip()[:64]

    def _mut(st: dict[str, Any]) -> None:
        st["last_block_reason"] = clean_r
        st["last_block_ts"] = round(ts, 3) if clean_r else 0.0

    try:
        update_free_state(_mut, now=ts)
    except Exception:
        logger.debug("free_gpu: record_free_block_reason failed", exc_info=True)


def free_breaker_open(
    free_state: Mapping[str, Any] | None = None,
    *,
    now: float | None = None,
) -> bool:
    """Return True when the free-lane circuit breaker in ``aj_gpu:free_state`` is open."""
    ts = time.time() if now is None else float(now)
    st = _normalize_free_state(free_state, now=ts) if free_state is not None else load_free_state(now=ts)
    try:
        return float((st.get("breaker") or {}).get("open_until") or 0.0) > ts
    except (TypeError, ValueError):
        return False


def trip_free_breaker(
    reason: str,
    *,
    cooldown_s: float | None = None,
    now: float | None = None,
) -> None:
    """Trip the free-lane circuit breaker in ``aj_gpu:free_state`` (isolated from paid ``aj_gpu:state``)."""
    from app.services import gpu_runpod as _gpu_mod

    ts = time.time() if now is None else float(now)
    dur = _gpu_mod.breaker_cooldown_s() if cooldown_s is None else max(1.0, float(cooldown_s))

    def _mut(st: dict[str, Any]) -> None:
        br = st.setdefault("breaker", {"open_until": 0.0, "reason": "", "opened_at": 0.0})
        was_open = float(br.get("open_until") or 0.0) > ts
        br["open_until"] = max(float(br.get("open_until") or 0.0), ts + dur)
        br["reason"] = str(reason or "")[:64]
        if not was_open:
            br["opened_at"] = ts
            logger.warning("free_gpu_breaker transition=open reason=%s cooldown_s=%.0f", reason, dur)

    try:
        update_free_state(_mut, now=ts)
    except Exception:
        logger.debug("free_gpu: trip_free_breaker failed", exc_info=True)


def clear_free_breaker(*, only_if_reason: str | None = None) -> None:
    """Clear the free-lane circuit breaker in ``aj_gpu:free_state`` (optionally matching reason)."""
    def _mut(st: dict[str, Any]) -> None:
        br = st.setdefault("breaker", {"open_until": 0.0, "reason": "", "opened_at": 0.0})
        cur_reason = str(br.get("reason") or "")
        if only_if_reason is not None and cur_reason != str(only_if_reason):
            return
        if float(br.get("open_until") or 0.0) > time.time():
            logger.info("free_gpu_breaker transition=closed reason=%s", only_if_reason or "manual_clear")
        br["open_until"] = 0.0
        br["reason"] = ""

    try:
        update_free_state(_mut)
    except Exception:
        logger.debug("free_gpu: clear_free_breaker failed", exc_info=True)


def record_free_gpu_promotion(
    user_id: int,
    text: str | None,
    *,
    job_id: str | None = None,
    now: float | None = None,
) -> None:
    """Idempotently record a promoted/rescued free job for per-user & dedup caps."""
    ts = time.time() if now is None else float(now)
    uid_s = str(int(user_id))
    jid_s = str(job_id or f"promo_{int(ts * 1000)}")
    sha = normalize_text_hash(text)

    def _mut(st: dict[str, Any]) -> None:
        puj = st.setdefault("per_user_job_ids", {})
        jlist = list(puj.get(uid_s) or [])
        if jid_s not in jlist:
            jlist.append(jid_s)
        puj[uid_s] = jlist

        ut = st.setdefault("user_text_ts", {})
        ut[f"{uid_s}:{sha}"] = round(ts, 3)

        ta = st.setdefault("text_accounts", {})
        ulist = list(ta.get(sha) or [])
        if uid_s not in ulist:
            ulist.append(uid_s)
        ta[sha] = ulist

    try:
        update_free_state(_mut, now=ts)
    except Exception:
        logger.debug("free_gpu: record_free_gpu_promotion failed", exc_info=True)


def record_free_gpu_rescue(
    user_id: int,
    text: str | None,
    *,
    job_id: str | None = None,
    now: float | None = None,
) -> None:
    """Record a completed GPU rescue (idempotent with promotion + increments jobs_rescued)."""
    ts = time.time() if now is None else float(now)
    uid_s = str(int(user_id))
    jid_s = str(job_id or f"rescue_{int(ts * 1000)}")
    sha = normalize_text_hash(text)

    def _mut(st: dict[str, Any]) -> None:
        st["jobs_rescued"] = int(st.get("jobs_rescued") or 0) + 1
        puj = st.setdefault("per_user_job_ids", {})
        jlist = list(puj.get(uid_s) or [])
        if jid_s not in jlist:
            jlist.append(jid_s)
        puj[uid_s] = jlist

        ut = st.setdefault("user_text_ts", {})
        ut[f"{uid_s}:{sha}"] = round(ts, 3)

        ta = st.setdefault("text_accounts", {})
        ulist = list(ta.get(sha) or [])
        if uid_s not in ulist:
            ulist.append(uid_s)
        ta[sha] = ulist

    try:
        update_free_state(_mut, now=ts)
    except Exception:
        logger.debug("free_gpu: record_free_gpu_rescue failed", exc_info=True)


def release_free_gpu_promotion_on_cancel(
    user_id: int,
    job_id: str,
    *,
    text: str | None = None,
    now: float | None = None,
) -> None:
    """Release a user's daily slot when a never-dispatched queued job is cancelled."""
    ts = time.time() if now is None else float(now)
    uid_s = str(int(user_id))
    jid_s = str(job_id)

    def _mut(st: dict[str, Any]) -> None:
        puj = st.get("per_user_job_ids")
        if isinstance(puj, dict) and uid_s in puj:
            rem = [x for x in puj[uid_s] if x != jid_s]
            if rem:
                puj[uid_s] = rem
            else:
                puj.pop(uid_s, None)
        if text is not None:
            sha = normalize_text_hash(text)
            ut = st.get("user_text_ts")
            if isinstance(ut, dict):
                ut.pop(f"{uid_s}:{sha}", None)
            ta = st.get("text_accounts")
            if isinstance(ta, dict) and sha in ta:
                rem_u = [u for u in ta[sha] if u != uid_s]
                if rem_u:
                    ta[sha] = rem_u
                else:
                    ta.pop(sha, None)

    try:
        update_free_state(_mut, now=ts)
    except Exception:
        logger.debug("free_gpu: release_free_gpu_promotion_on_cancel failed", exc_info=True)


def record_free_batch_dispatched(*, now: float | None = None) -> None:
    ts = time.time() if now is None else float(now)

    def _mut(st: dict[str, Any]) -> None:
        st["batches_dispatched"] = int(st.get("batches_dispatched") or 0) + 1
        st["last_block_reason"] = ""
        st["last_block_ts"] = 0.0

    try:
        update_free_state(_mut, now=ts)
    except Exception:
        logger.debug("free_gpu: record_free_batch_dispatched failed", exc_info=True)


def record_free_job_failed(*, now: float | None = None) -> None:
    ts = time.time() if now is None else float(now)

    def _mut(st: dict[str, Any]) -> None:
        st["jobs_failed"] = int(st.get("jobs_failed") or 0) + 1

    try:
        update_free_state(_mut, now=ts)
    except Exception:
        logger.debug("free_gpu: record_free_job_failed failed", exc_info=True)


# ── Pure projection & guard functions (unit-tested in isolation) ────

@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str


def project_free_job_exec_s(
    chars: int,
    *,
    completed_units: int = 0,
    total_units: int = 0,
) -> float:
    """Estimate warm GPU execution seconds for remaining slices of one free clone job."""
    n_chars = max(0, int(chars or 0))
    if n_chars <= 0:
        return FREE_PROJECTION_IO_S_PER_SLICE
    audio_s = n_chars / FREE_PROJECTION_CHARS_PER_S
    est_slices = max(1, int(math.ceil(n_chars / float(FREE_PROJECTION_SLICE_CHARS))))
    tot_u = max(est_slices, int(total_units or 0)) if int(total_units or 0) > 0 else est_slices
    done_u = min(tot_u, max(0, int(completed_units or 0)))
    rem_frac = max(1, tot_u - done_u) / float(tot_u) if done_u > 0 else 1.0
    rem_slices = max(1, tot_u - done_u) if done_u > 0 else est_slices
    exec_s = (FREE_PROJECTION_RTF * audio_s * rem_frac) + (rem_slices * FREE_PROJECTION_IO_S_PER_SLICE)
    return round(max(FREE_PROJECTION_IO_S_PER_SLICE, exec_s), 3)


def _resolve_free_account_name(
    account_name: str | None = None,
    *,
    configured: bool | None = None,
    has_reserve_state: bool = False,
) -> str:
    """Resolve whether the free lane is backed by ``reserve`` or falls back to ``primary``."""
    from app.services import gpu_runpod as _gpu_mod

    if account_name is not None:
        return str(account_name).strip().lower() or "primary"
    if configured is True:
        return "reserve" if (has_reserve_state or _gpu_mod.reserve_env_configured()) else "primary"
    if configured is False:
        return "primary"
    acct = _gpu_mod.resolve_reserve_account()
    return acct.name if acct is not None else "primary"


def project_free_batch_cost_usd(
    job_specs: Sequence[Mapping[str, Any]],
    *,
    cold_start_s: float = FREE_PROJECTION_COLD_START_S,
    cost_per_s: float | None = None,
    k: float | None = None,
    account_name: str | None = None,
) -> float:
    """Project reconciled USD cost for a batch of free jobs sharing ONE cold start."""
    if not job_specs:
        return 0.0
    from app.services import gpu_runpod as _gpu_mod

    rate = _gpu_mod.cost_per_s_usd() if cost_per_s is None else max(0.0, float(cost_per_s))
    if k is None:
        acct_name = _resolve_free_account_name(account_name)
        wallet_st = _gpu_mod.load_reserve_state() if acct_name == "reserve" else _gpu_mod.load_state()
        mult_k = _gpu_mod.reconcile_k(wallet_st)
    else:
        mult_k = max(0.1, float(k))
    exec_total = 0.0
    for spec in job_specs:
        exec_total += project_free_job_exec_s(
            int(spec.get("chars") or 0),
            completed_units=int(spec.get("completed_units") or 0),
            total_units=int(spec.get("total_units") or 0),
        )
    total_s = max(0.0, float(cold_start_s or 0.0)) + exec_total
    return round(rate * total_s * mult_k, 6)


def trim_batch_to_budget(
    job_specs: Sequence[Mapping[str, Any]],
    *,
    today_spend_usd: float,
    daily_budget_usd: float,
    balance_est_usd: float | None,
    min_balance_usd: float,
    cold_start_s: float = FREE_PROJECTION_COLD_START_S,
    cost_per_s: float | None = None,
    k: float | None = None,
    account_name: str | None = None,
) -> tuple[list[dict[str, Any]], float, str]:
    """Return ``(fitted_specs, projected_usd, block_reason)`` by trimming from the tail.

    Checks RunPod balance floor FIRST (block reason ``"floor"``), then daily budget
    (block reason ``"budget"``). An oversize batch is trimmed to the largest non-empty
    prefix that fits both guards; if even 1 job does not fit, returns ``([], 0.0, reason)``.
    """
    specs = [dict(s) for s in job_specs]
    if not specs:
        return [], 0.0, "empty"

    spent = max(0.0, float(today_spend_usd or 0.0))
    budget = max(0.0, float(daily_budget_usd or 0.0))
    floor = max(0.0, float(min_balance_usd or 0.0))

    if balance_est_usd is None or float(balance_est_usd) < floor:
        return [], 0.0, "floor"
    bal = float(balance_est_usd)

    if budget <= 0.0 or spent >= budget - 1e-9:
        return [], 0.0, "budget"

    last_reason = "budget"
    for n in range(len(specs), 0, -1):
        prefix = specs[:n]
        proj = project_free_batch_cost_usd(
            prefix, cold_start_s=cold_start_s, cost_per_s=cost_per_s, k=k, account_name=account_name
        )
        fits_floor = (bal - FREE_BALANCE_SAFETY_MULT * proj) >= floor - 1e-9
        fits_budget = (spent + proj) <= budget + 1e-9
        if fits_floor and fits_budget:
            return prefix, proj, ""
        last_reason = "floor" if not fits_floor else "budget"
    return [], 0.0, last_reason


def check_dispatch_trigger(
    queue_len: int,
    oldest_wait_s: float,
    *,
    batch_size: int | None = None,
    backstop_wait_s: int | None = None,
    backstop_min_jobs: int | None = None,
    flush_requested: bool = False,
) -> GuardDecision:
    """Owner Addendum 2 Dispatch Model v2 + §5.2 Manual Flush:

    - Manual flush (`flush_requested=True`): dispatch even 1 queued job.
    - Full batch: `queue_len >= batch_size` (default 10).
    - Backstop: `oldest_wait_s >= backstop_wait_s` (default 7200 s = 2 h) AND
      `queue_len >= backstop_min_jobs` (default 5).
    - Below `backstop_min_jobs`: keep waiting (NO time-based flush, NO TTL expiry).
    """
    q_len = max(0, int(queue_len or 0))
    if q_len <= 0:
        return GuardDecision(False, "empty")
    b_size = free_gpu_batch_size() if batch_size is None else max(1, int(batch_size))
    bs_wait = free_gpu_backstop_wait_s() if backstop_wait_s is None else max(0, int(backstop_wait_s))
    bs_min = free_gpu_backstop_min_jobs() if backstop_min_jobs is None else max(1, int(backstop_min_jobs))

    if flush_requested:
        return GuardDecision(True, "manual_flush")
    if q_len >= b_size:
        return GuardDecision(True, "batch_full")
    if float(oldest_wait_s or 0.0) >= float(bs_wait) and q_len >= bs_min:
        return GuardDecision(True, "backstop")
    return GuardDecision(False, "waiting")


def check_promotion_guards(
    user_id: int,
    text: str | None,
    *,
    free_state: Mapping[str, Any] | None = None,
    reserve_state: Mapping[str, Any] | None = None,
    now: float | None = None,
    enabled: bool | None = None,
    max_per_user_day: int | None = None,
) -> GuardDecision:
    """Evaluate promotion eligibility for Trigger A / Trigger B.

    - Flag OFF -> refused (`disabled`) — legacy park expiry / fail-fast runs byte-identically.
    - Depleted reserve -> refused (`reserve_depleted`) — fail/expire normally without parking onto an empty reserve.
    - Queue paused does NOT block promotion (§4 Round 2).
    - Enforces per-user/Yangon-day cap, per-user 24 h text-hash dedup, and
      cross-account same-text anti-Sybil cap (>= 2 accounts/day).
    """
    is_on = free_gpu_overflow_enabled() if enabled is None else bool(enabled)
    if not is_on:
        return GuardDecision(False, "disabled")

    ts = time.time() if now is None else float(now)
    st = _normalize_free_state(free_state, now=ts) if free_state is not None else load_free_state(now=ts)

    from app.services import gpu_runpod as _gpu_mod

    br = st.get("breaker") or {}
    br_reason = str(br.get("reason") or "")
    if free_breaker_open(st, now=ts) and br_reason in ("submit_insufficient_funds", "balance_zero"):
        return GuardDecision(False, "reserve_depleted")
    rst = reserve_state if reserve_state is not None else _gpu_mod.load_reserve_state()
    res_bal, _res_fresh = _gpu_mod.balance_estimate(rst, now=ts)
    if res_bal is not None and res_bal <= 0.0:
        return GuardDecision(False, "reserve_depleted")

    uid_s = str(int(user_id))
    cap_u = free_gpu_max_jobs_per_user_per_day() if max_per_user_day is None else max(0, int(max_per_user_day))

    # 1. Per-user daily cap (Asia/Yangon day)
    user_jobs = list((st.get("per_user_job_ids") or {}).get(uid_s) or [])
    if cap_u <= 0 or len(user_jobs) >= cap_u:
        return GuardDecision(False, "per_user")

    # 2. Per-user 24 h text-hash dedup
    sha = normalize_text_hash(text)
    ut_ts = (st.get("user_text_ts") or {}).get(f"{uid_s}:{sha}")
    if ut_ts is not None and (ts - float(ut_ts)) < USER_TEXT_DEDUP_WINDOW_S:
        return GuardDecision(False, "dedup_user_24h")

    # 3. Cross-account same-text anti-Sybil skip (>= 2 accounts in current Yangon day)
    accts = list((st.get("text_accounts") or {}).get(sha) or [])
    if len(set(accts)) >= SYBIL_TEXT_ACCOUNT_THRESHOLD:
        return GuardDecision(False, "dedup_sybil")

    return GuardDecision(True, "ok")


def check_pre_dispatch_guards(
    *,
    free_state: Mapping[str, Any] | None = None,
    gpu_state: Mapping[str, Any] | None = None,
    reserve_state: Mapping[str, Any] | None = None,
    account_name: str | None = None,
    now: float | None = None,
    queued_paid: bool = False,
    active_paid_gpu: int = 0,
    health: Mapping[str, Any] | None = None,
    configured: bool | None = None,
) -> GuardDecision:
    """Evaluate pre-dispatch operational guards before starting a RunPod batch.

    Order: enabled -> not paused -> configured -> breaker -> balance floor ->
    batches/day cap -> daily budget non-exhausted -> paid priority & 30 s quiet window ->
    endpoint /health clean.
    """
    from app.services import gpu_runpod as _gpu_mod

    if not free_gpu_overflow_enabled():
        return GuardDecision(False, "disabled")
    if free_gpu_queue_paused():
        return GuardDecision(False, "paused")

    is_cfg = _gpu_mod.free_gpu_configured() if configured is None else bool(configured)
    if not is_cfg:
        return GuardDecision(False, "not_configured")

    ts = time.time() if now is None else float(now)
    fst = _normalize_free_state(free_state, now=ts) if free_state is not None else load_free_state(now=ts)
    acct_name = _resolve_free_account_name(
        account_name,
        configured=configured,
        has_reserve_state=(reserve_state is not None),
    )

    if acct_name == "reserve":
        if free_breaker_open(fst, now=ts):
            return GuardDecision(False, "breaker")
        rst = reserve_state if reserve_state is not None else _gpu_mod.load_reserve_state()
        bal_est, fresh = _gpu_mod.balance_estimate(rst, now=ts)
        if bal_est is None or (not fresh) or bal_est <= 0.0 or bal_est < free_gpu_min_balance_usd():
            return GuardDecision(False, "floor")
    else:
        gst = gpu_state if gpu_state is not None else _gpu_mod.load_state()
        if _gpu_mod.breaker_open(gst, now=ts):
            return GuardDecision(False, "breaker")
        bal_est, fresh = _gpu_mod.balance_estimate(gst, now=ts)
        if bal_est is None or (not fresh) or bal_est < free_gpu_min_balance_usd():
            return GuardDecision(False, "floor")

    max_batches = free_gpu_max_batches_per_day()
    if max_batches <= 0 or int(fst.get("batches_dispatched") or 0) >= max_batches:
        return GuardDecision(False, "batch_cap")

    daily_budget = free_gpu_daily_budget_usd()
    if daily_budget <= 0.0 or float(fst.get("spend_usd") or 0.0) >= daily_budget - 1e-9:
        return GuardDecision(False, "budget")

    if queued_paid or int(active_paid_gpu or 0) > 0:
        return GuardDecision(False, "paid_priority")

    last_paid_ts = float(fst.get("last_paid_gpu_done_ts") or 0.0)
    if last_paid_ts > 0.0 and (ts - last_paid_ts) < PAID_QUIET_WINDOW_S:
        return GuardDecision(False, "paid_quiet_window")

    if isinstance(health, Mapping):
        jobs_m = health.get("jobs") if isinstance(health.get("jobs"), Mapping) else {}
        workers_m = health.get("workers") if isinstance(health.get("workers"), Mapping) else {}
        try:
            in_q = int(jobs_m.get("inQueue") or 0)
            in_p = int(jobs_m.get("inProgress") or 0)
            thr = int(workers_m.get("throttled") or 0)
        except (TypeError, ValueError):
            in_q, in_p, thr = 0, 0, 0
        if in_q > 0 or in_p > 0:
            return GuardDecision(False, "paid_priority")
        if thr > 0:
            return GuardDecision(False, "breaker")

    return GuardDecision(True, "ok")


__all__ = [
    "FREE_GPU_STATE_STORE_KEY",
    "FREE_BATCH_LANE",
    "FREE_GPU_PROVIDER",
    "FREE_GPU_COST_BASIS",
    "PAID_QUIET_WINDOW_S",
    "USER_TEXT_DEDUP_WINDOW_S",
    "SYBIL_TEXT_ACCOUNT_THRESHOLD",
    "TRIGGER_RESUME_CAP",
    "TRIGGER_EXPIRED",
    "TRIGGER_RUNTIME_QUOTA",
    "OVERFLOW_STATE_QUEUED",
    "OVERFLOW_STATE_DISPATCHING",
    "GuardDecision",
    "free_gpu_overflow_enabled",
    "free_gpu_daily_budget_usd",
    "free_gpu_max_batches_per_day",
    "free_gpu_batch_size",
    "free_gpu_backstop_wait_s",
    "free_gpu_backstop_min_jobs",
    "free_gpu_min_balance_usd",
    "free_gpu_max_jobs_per_user_per_day",
    "free_gpu_promote_after_resumes",
    "free_gpu_queue_paused",
    "free_gpu_flush_requested_at",
    "yangon_day",
    "get_gpu_overflow_meta",
    "is_free_gpu_queued",
    "is_free_gpu_overflow_state",
    "build_gpu_overflow_meta",
    "load_free_state",
    "save_free_state",
    "update_free_state",
    "reset_free_gpu_state_for_tests",
    "normalize_text_hash",
    "record_free_spend",
    "record_paid_gpu_finished_ts",
    "record_free_block_reason",
    "free_breaker_open",
    "trip_free_breaker",
    "clear_free_breaker",
    "record_free_gpu_promotion",
    "record_free_gpu_rescue",
    "release_free_gpu_promotion_on_cancel",
    "record_free_batch_dispatched",
    "record_free_job_failed",
    "project_free_job_exec_s",
    "project_free_batch_cost_usd",
    "trim_batch_to_budget",
    "check_dispatch_trigger",
    "check_promotion_guards",
    "check_pre_dispatch_guards",
]
