"""Park-and-ask shared machinery for Paid VoxCPM jobs (HF Pool Phase 1, Part 3).

When a PAID job (recap or standalone voice clone) hits VoxCPM ZeroGPU quota or
congestion exhaustion, it PARKS (`WAITING_CHOICE`) with its reservation held:
- `jobs.voice_choice_state` JSON stores `{completed_units, total_units,
  needed_gpu_s, pinned_space, worker_host, ...}` — zero DB schema migration.
- Choices:
  * `wait` (`dp:wait:<job_id>`) — default if untouched; auto-resumes when the
    shared `aj_hf:pool_state` ledger has `effective_usable_gpu_s >= needed_gpu_s * 1.25`.
  * `edge_all` (`dp:edgeall:<job_id>`, Recap only) — re-renders 100% uniformly in
    Gemini / Studio voice and refunds the held Voice Clone minutes.
  * `cancel` (`dp:cancel:<job_id>`) — flips `WAITING_CHOICE -> CANCELLED` and
    releases/refunds 100% immediately, freeing the user's concurrency slot.
  * Legacy `edge_mix` is retired (Part 2 #2): any persisted `edge_mix` degrades
    to the `Wait` default and `dp:edgemix` is rejected.
- Safety valve: 24 hours (`PARK_SAFETY_VALVE_SECONDS = 24 * 3600`). Unrecovered
  jobs at 24 h auto-expire to `FAILED` + 100% auto-refund + expiry DM.
"""

from __future__ import annotations

import asyncio
from datetime import timezone
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import time
from typing import Any, Optional

from sqlalchemy import select, update

from app.config import settings
from app.models.enums import JobStatus
from app.models.schema import Job
from app.services import hf_pool_ledger as _hf_ledger
from app.services.i18n import t

logger = logging.getLogger(__name__)

WAITING = JobStatus.WAITING_CHOICE.value

CHOICE_WAIT = "wait"
CHOICE_EDGE_ALL = "edge_all"
CHOICE_LOCAL_VOICE = "local_voice"
CHOICE_CANCEL = "cancel"
EDGE_CHOICES = (CHOICE_EDGE_ALL,)
ALL_CHOICES = (CHOICE_WAIT, CHOICE_EDGE_ALL, CHOICE_LOCAL_VOICE, CHOICE_CANCEL)

KIND_RECAP = "recap"
KIND_CLONE = "clone"

# Part 3 (#5): 24 h safety valve (matching ZeroGPU's 24 h rolling window).
PARK_SAFETY_VALVE_SECONDS = 24 * 3600
FREE_PARK_SAFETY_VALVE_SECONDS = 7200  # 2 h safety valve for Free congestion parks (total park age)
MAX_FREE_RESUMES_PER_SWEEP = 2
FREE_PARK_MIN_DWELL_SECONDS = 120.0
RESUMER_INTERVAL_SECONDS = 600
WORKER_AFFINITY_SECONDS = 15 * 60  # 15 minutes checkpoint host preference

# §2.1 — Per-job resume cap + escalating backoff ladder.
# Attempts 1–6; backoff capped at 60 min on attempt 6+.
FREE_PARK_RESUME_CAP = 6
FREE_PARK_BACKOFF_LADDER = [120, 300, 600, 1200, 2400, 3600]  # seconds: 2,5,10,20,40,60 min

# §2.5 — Distinct terminal-outcome tags for parked free jobs.
FREE_PARK_RESUME_CAP_REASON = "free_park_resume_cap"   # 7th would-be resume → expire
FREE_PARK_EXPIRED_REASON = "free_park_expired"           # 2 h total park age → expire

TIER_FREE = "free"
TIER_PAID = "paid"
PARK_REASON_CONGESTION = "congestion"
PARK_REASON_COMPLETION_PENDING = "completion_pending"
PARK_REASON_PLANNER_QUOTA = "planner_quota"


def current_worker_host() -> str:
    """Stable identifier for the worker host holding local checkpoints."""
    return (
        os.getenv("VPS_PUBLIC_HOST", "").strip()
        or os.getenv("RENDER_INSTANCE_ID", "").strip()
        or socket.gethostname()
        or "primary"
    )


# ── Choice state (jobs.voice_choice_state JSON) ─────────────────────

def parse_choice_state(raw: Any) -> Optional[dict]:
    """Parse the persisted choice-state JSON; None when absent/bad.
    Degrades any retired `edge_mix` choice to None (Wait default — Part 2 #2)."""
    if not raw:
        return None
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except Exception:
        return None
    if not isinstance(data, dict) or "kind" not in data:
        return None
    if data.get("choice") == "edge_mix":
        data = dict(data)
        data["choice"] = CHOICE_WAIT
    return data


def dump_choice_state(state: dict) -> str:
    return json.dumps(state, ensure_ascii=False)


def new_choice_state(
    kind: str,
    *,
    completed_units: int = 0,
    total_units: int = 1,
    needed_gpu_s: float = 0.0,
    pinned_space: Optional[str] = None,
    worker_host: Optional[str] = None,
    tier: Optional[str] = None,
    park_reason: Optional[str] = None,
    next_door_s: Optional[float] = None,
    local_voice_eligible: bool = False,
    source_path: Optional[str] = None,
) -> dict:
    """Create a park record carrying progress, GPU budget, pinned space, and host.
    Optional Free-only fields (`tier`, `park_reason`, `next_door_s`) are omitted when unset
    so Paid park JSON stays byte-identical.

    §2.2: `first_parked_at` is set here on initial park. Callers that re-park an existing
    state dict (worker.py re-park path) must NOT call this function — they mutate the
    existing dict directly so `first_parked_at` is preserved.
    """
    now_ts = time.time()
    st: dict[str, Any] = {
        "v": 2,
        "kind": kind,
        "choice": None,
        "parked_at": now_ts,
        "prompt_chat_id": None,
        "prompt_message_id": None,
        "completed_units": max(0, int(completed_units or 0)),
        "total_units": max(1, int(total_units or 1)),
        "needed_gpu_s": round(max(0.0, float(needed_gpu_s or 0.0)), 2),
        "pinned_space": str(pinned_space) if pinned_space else None,
        "worker_host": str(worker_host) if worker_host else current_worker_host(),
    }
    if tier:
        st["tier"] = str(tier)
        if tier == TIER_FREE:
            # §2.2: stamp first_parked_at ONCE on the first park of a free job.
            # Re-parks mutate the existing dict directly so this field never resets.
            st["first_parked_at"] = now_ts
            st["resume_count"] = 0
    if park_reason:
        st["park_reason"] = str(park_reason)
    if next_door_s is not None and float(next_door_s) > 0:
        st["next_door_s"] = round(float(next_door_s), 2)
    if local_voice_eligible and kind == KIND_RECAP and tier == TIER_FREE and int(completed_units or 0) == 0:
        st["local_voice_eligible"] = True
    if source_path:
        st["source_path"] = str(source_path)
    return st


def is_planner_quota_park(state: Optional[dict]) -> bool:
    """True when `state` is a recap planner Gemini-quota park (`park_reason == 'planner_quota'`)."""
    return bool(
        isinstance(state, dict)
        and state.get("park_reason") == PARK_REASON_PLANNER_QUOTA
    )


def is_free_choice_state(state: Optional[dict]) -> bool:
    """True when `state` belongs to a Free-tier congestion park (`tier == 'free'`)."""
    return bool(isinstance(state, dict) and state.get("tier") == TIER_FREE)


def is_completion_pending_state(state: Optional[dict]) -> bool:
    """True when a job's output audio is already synthesized and staged on disk,
    awaiting resilient DB/delivery completion without re-synthesis."""
    return bool(
        isinstance(state, dict)
        and (
            state.get("completion_pending") is True
            or state.get("park_reason") == PARK_REASON_COMPLETION_PENDING
        )
    )


def is_local_voice_eligible(state: Optional[dict]) -> bool:
    """§4.6: True ONLY for a parked Free persona recap with 0 completed segments
    marked `local_voice_eligible=True` (never own-voice, never >= 1 segment)."""
    return bool(
        isinstance(state, dict)
        and state.get("kind") == KIND_RECAP
        and is_free_choice_state(state)
        and int(state.get("completed_units") or 0) == 0
        and bool(state.get("local_voice_eligible"))
    )


# ── Free-park helpers (§2.1 resume cap/backoff, §2.2 first_parked_at) ──

def free_park_resume_count(state: Optional[dict]) -> int:
    """Return the number of times this free job has been resumed from WAITING_CHOICE.
    Returns 0 for missing/non-free states (safe on legacy rows that pre-date §2.1)."""
    if not state:
        return 0
    return max(0, int(state.get("resume_count") or 0))


def free_park_first_parked_at(state: Optional[dict]) -> float:
    """§2.2: Return `first_parked_at` epoch for the valve.
    Falls back to `parked_at` for legacy rows that pre-date §2.2 so the
    very next sweep evaluates them against their (effectively earliest) known park time."""
    if not state:
        return 0.0
    fpa = float(state.get("first_parked_at") or 0.0)
    if fpa > 0:
        return fpa
    # Legacy fallback: treat original parked_at as first_parked_at.
    return float(state.get("parked_at") or 0.0)


def _job_created_at_epoch(job: Job) -> float:
    """Return ``job.created_at`` as Unix epoch seconds (naive treated as UTC), or ``0.0``."""
    created_at = getattr(job, "created_at", None)
    if created_at is None:
        return 0.0
    if isinstance(created_at, (int, float)):
        ts = float(created_at)
        return ts if ts > 0.0 else 0.0
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    ts = float(created_at.timestamp())
    return ts if ts > 0.0 else 0.0


def _paid_valve_anchor(job: Job, state: Optional[dict]) -> float:
    """Return Paid park-start epoch (`parked_at` -> `first_parked_at` -> `job.created_at`)."""
    if isinstance(state, dict):
        pa = float(state.get("parked_at") or 0.0)
        if pa > 0.0:
            return pa
        fpa = float(state.get("first_parked_at") or 0.0)
        if fpa > 0.0:
            return fpa
    return _job_created_at_epoch(job)


def _free_valve_anchor(job: Job, state: Optional[dict]) -> float:
    """Return Free park-start epoch (`first_parked_at` -> `parked_at` -> `job.created_at`)."""
    fpa = free_park_first_parked_at(state)
    if fpa > 0.0:
        return fpa
    return _job_created_at_epoch(job)


async def _unparseable_state_tier_and_meta(
    session, job: Job, raw_state: Any
) -> tuple[bool, dict[str, Any]]:
    """Resolve ``(is_free, safe_state)`` when ``parse_choice_state(raw_state)`` returns ``None``."""
    from app.models.enums import AccountCategory, JobType
    from app.models.schema import User

    raw_dict: dict[str, Any] = {}
    if isinstance(raw_state, dict):
        raw_dict = raw_state
    elif isinstance(raw_state, str) and raw_state.strip():
        try:
            loaded = json.loads(raw_state)
            if isinstance(loaded, dict):
                raw_dict = loaded
        except Exception:
            raw_dict = {}

    kind_lbl = KIND_RECAP if getattr(job, "job_type", None) == JobType.RECAP.value else KIND_CLONE
    tier_hint = str(raw_dict.get("tier") or "").strip().lower()
    if tier_hint == TIER_FREE:
        is_free = True
    elif tier_hint == TIER_PAID:
        is_free = False
    elif settings.is_admin(job.user_id):
        is_free = False
    else:
        user = await session.get(User, job.user_id)
        if user is not None:
            cat = str(getattr(user, "account_category", "") or "").strip().upper()
            is_free = cat not in (AccountCategory.PURCHASED.value, "VIP")
        else:
            is_free = False

    created_ts = _job_created_at_epoch(job)
    safe_state: dict[str, Any] = {
        "kind": kind_lbl,
        "parked_at": created_ts,
    }
    if is_free:
        safe_state["tier"] = TIER_FREE
        if created_ts > 0.0:
            safe_state["first_parked_at"] = created_ts
    if raw_dict.get("prompt_chat_id") is not None:
        safe_state["prompt_chat_id"] = raw_dict.get("prompt_chat_id")
    if raw_dict.get("prompt_message_id") is not None:
        safe_state["prompt_message_id"] = raw_dict.get("prompt_message_id")
    return is_free, safe_state


def free_park_backoff_eligible(state: Optional[dict], now: float) -> bool:
    """§2.1: True when the job's backoff after its last resume/re-park has elapsed.
    A job on attempt N (1-indexed, already-incremented in state) must wait
    FREE_PARK_BACKOFF_LADDER[N-1] seconds since `parked_at` (the most recent re-park stamp).
    Backoff is capped at the last ladder entry for attempts beyond the ladder length.
    Returns True when no backoff applies (e.g. resume_count == 0, or parked_at missing)."""
    if not state:
        return True
    resume_count = int(state.get("resume_count") or 0)
    if resume_count <= 0:
        return True  # Never been resumed yet; min-dwell is enforced separately.
    # After resume N, re-parked job must wait ladder[N-1] seconds (capped at last entry).
    idx = min(resume_count - 1, len(FREE_PARK_BACKOFF_LADDER) - 1)
    required_backoff_s = FREE_PARK_BACKOFF_LADDER[idx]
    parked_at = float(state.get("parked_at") or 0.0)
    if parked_at <= 0:
        return True  # No park stamp; don't block indefinitely.
    return (now - parked_at) >= required_backoff_s


def choice_mode(state: Optional[dict]) -> Optional[str]:
    """Resume mode dictated by `state`: `"edge_all"` when explicitly chosen on a
    Recap job, else `None` (Wait / Clone path — including degraded `edge_mix`)."""
    if not state:
        return None
    choice = state.get("choice")
    if choice == CHOICE_EDGE_ALL and state.get("kind") == KIND_RECAP:
        return CHOICE_EDGE_ALL
    if choice == CHOICE_LOCAL_VOICE and state.get("kind") == KIND_RECAP:
        return CHOICE_LOCAL_VOICE
    return None


def is_host_affinity_blocked(raw_state: Any, candidate_host: Optional[str] = None) -> bool:
    """Part 3 (#3): True when another worker host holds a fresh (<15 min) checkpoint."""
    state = parse_choice_state(raw_state)
    if not state:
        return False
    owner_host = str(state.get("worker_host") or "").strip()
    if not owner_host:
        return False
    here = str(candidate_host or current_worker_host()).strip()
    if not here or owner_host == here:
        return False
    ref_ts = float(state.get("resumed_at") or state.get("parked_at") or 0.0)
    if ref_ts <= 0:
        return False
    if is_planner_quota_park(state):
        ttl_window = (
            FREE_PARK_SAFETY_VALVE_SECONDS
            if is_free_choice_state(state)
            else PARK_SAFETY_VALVE_SECONDS
        )
        return (time.time() - ref_ts) < ttl_window
    return (time.time() - ref_ts) < WORKER_AFFINITY_SECONDS


# ── Prompt copy / keyboard ──────────────────────────────────────────

def quota_reset_estimate_label(needed_gpu_s: float = 0.0) -> str:
    """Part 3 (#6): ETA computed from `aj_hf:pool_state`'s refill slope (`resets_at`)."""
    return _hf_ledger.estimate_refill_eta_label(needed_gpu_s=float(needed_gpu_s or 0.0))


def build_choice_keyboard(
    job_id: str,
    kind: str,
    lang: str,
    *,
    state: Optional[dict] = None,
):
    """Inline buttons for the park prompt (Part 3 #7):
    - Wait & Auto-Resume (`dp:wait:<job_id>`)
    - Recap only: Redo Whole Video in Gemini / Studio (`dp:edgeall:<job_id>`)
    - Cancel & Instant Full Refund (`dp:cancel:<job_id>`, Free copy when `tier=='free'`)
    (`dp:edgemix` is permanently retired — Part 2 #2.)
    """
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    from app.services import free_gpu_overflow as _free_gpu

    cancel_key = (
        "dp_btn_cancel_free"
        if (is_free_choice_state(state) and kind != KIND_RECAP)
        else "dp_btn_cancel"
    )
    if _free_gpu.is_free_gpu_queued(state) and kind != KIND_RECAP:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(
                    text=t(cancel_key, lang),
                    callback_data=f"dp:cancel:{job_id}",
                )]
            ]
        )
    rows = [
        [InlineKeyboardButton(
            text=t("dp_btn_wait", lang),
            callback_data=f"dp:wait:{job_id}",
        )],
    ]
    if kind == KIND_RECAP and not is_planner_quota_park(state):
        if is_local_voice_eligible(state):
            rows.append([InlineKeyboardButton(
                text=t("dp_btn_local_voice", lang),
                callback_data=f"dp:localvoice:{job_id}",
            )])
        rows.append([InlineKeyboardButton(
            text=t("dp_btn_edge_all", lang),
            callback_data=f"dp:edgeall:{job_id}",
        )])
    rows.append([InlineKeyboardButton(
        text=t(cancel_key, lang),
        callback_data=f"dp:cancel:{job_id}",
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def choice_prompt_text(
    kind: str,
    lang: str,
    *,
    done: int = 0,
    total: int = 1,
    needed_gpu_s: float = 0.0,
    eta: Optional[str] = None,
    state: Optional[dict] = None,
) -> str:
    from app.services import free_gpu_overflow as _free_gpu

    if isinstance(state, dict):
        done = int(state.get("completed_units", done) or 0)
        total = max(1, int(state.get("total_units", total) or 1))
        needed_gpu_s = float(state.get("needed_gpu_s", needed_gpu_s) or 0.0)
    if is_planner_quota_park(state):
        return t(
            "dp_prompt_recap_planner_quota",
            lang,
            done=max(0, int(done)),
            total=max(1, int(total)),
        )
    if _free_gpu.is_free_gpu_queued(state) and kind != KIND_RECAP:
        return t("dp_park_prompt_clone_free_overflow", lang)
    if is_free_choice_state(state):
        eta_str = eta or _hf_ledger.congestion_resume_eta_label()
        key_free = (
            "dp_park_prompt_recap_free"
            if kind == KIND_RECAP
            else "dp_park_prompt_clone_free"
        )
        return t(
            key_free,
            lang,
            done=max(0, int(done)),
            total=max(1, int(total)),
            eta=eta_str,
        )
    if kind == KIND_RECAP and isinstance(state, dict):
        if state.get("park_reason") == "gpu_congestion":
            eta_str = eta or _hf_ledger.congestion_resume_eta_label(state={})
            return t(
                "dp_park_prompt_recap_busy",
                lang,
                done=max(0, int(done)),
                total=max(1, int(total)),
                eta=eta_str,
            )
        try:
            from app.services.voxcpm_engine import _ledger_proves_solvent_capacity

            if _ledger_proves_solvent_capacity():
                eta_str = eta or _hf_ledger.congestion_resume_eta_label()
                return t(
                    "dp_park_prompt_recap_busy",
                    lang,
                    done=max(0, int(done)),
                    total=max(1, int(total)),
                    eta=eta_str,
                )
        except Exception:
            pass
    eta_str = eta or quota_reset_estimate_label(needed_gpu_s=needed_gpu_s)
    key = "dp_park_prompt_recap" if kind == KIND_RECAP else "dp_park_prompt_clone"
    return t(key, lang, done=max(0, int(done)), total=max(1, int(total)), eta=eta_str)


async def send_choice_prompt(
    bot,
    *,
    chat_id: int,
    job_id: str,
    kind: str,
    lang: str,
    state: Optional[dict] = None,
) -> Optional[int]:
    """Send the park prompt; returns the sent message id (or None)."""
    if bot is None or not chat_id:
        return None
    try:
        msg = await bot.send_message(
            chat_id=chat_id,
            text=choice_prompt_text(kind, lang, state=state),
            reply_markup=build_choice_keyboard(job_id, kind, lang, state=state),
        )
        return getattr(msg, "message_id", None)
    except Exception:
        logger.warning("DP: could not send park prompt for job %s", job_id, exc_info=True)
        return None


async def deliver_choice_prompt(
    bot,
    *,
    chat_id: int,
    message_id: Optional[int],
    job_id: str,
    kind: str,
    lang: str,
    state: Optional[dict] = None,
) -> Optional[int]:
    """Edit the job's existing status message when present, else send a new message."""
    if bot is None or not chat_id:
        return None
    if message_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=choice_prompt_text(kind, lang, state=state),
                reply_markup=build_choice_keyboard(job_id, kind, lang, state=state),
            )
            return message_id
        except Exception:
            pass
    return await send_choice_prompt(
        bot, chat_id=chat_id, job_id=job_id, kind=kind, lang=lang, state=state
    )


async def refresh_choice_prompt(
    bot,
    *,
    chat_id: Optional[int],
    message_id: Optional[int],
    job_id: str,
    kind: str,
    lang: str,
    state: Optional[dict] = None,
) -> None:
    """Re-park: update the EXISTING prompt in place (fresh ETA, same live buttons)."""
    if bot is None or not chat_id or not message_id:
        return
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=choice_prompt_text(kind, lang, state=state),
            reply_markup=build_choice_keyboard(job_id, kind, lang, state=state),
        )
    except Exception:
        pass


async def clear_choice_buttons(bot, *, chat_id: Optional[int], message_id: Optional[int]) -> None:
    if bot is None or not chat_id or not message_id:
        return
    try:
        await bot.edit_message_reply_markup(
            chat_id=chat_id, message_id=message_id, reply_markup=None
        )
    except Exception:
        pass


async def clear_prompt_for_job(bot, job: Job) -> None:
    state = parse_choice_state(getattr(job, "voice_choice_state", None))
    if not state:
        return
    await clear_choice_buttons(
        bot,
        chat_id=state.get("prompt_chat_id") or job.chat_id or job.user_id,
        message_id=state.get("prompt_message_id"),
    )


def cleanup_clone_park_artifacts(job_id: str, source_audio_path: Optional[str] = None) -> None:
    """Remove persisted standalone clone chunks and reference copies under `dp_refs`."""
    try:
        dp_dir = settings.storage_root / "dp_refs" / str(job_id)
        if dp_dir.is_dir():
            shutil.rmtree(dp_dir, ignore_errors=True)
        for cand in (settings.storage_root / "dp_refs").glob(f"{job_id}.*"):
            if cand.is_file():
                cand.unlink(missing_ok=True)
        if source_audio_path and "dp_refs" in str(source_audio_path):
            p = Path(source_audio_path)
            if p.is_file():
                p.unlink(missing_ok=True)
    except Exception:
        pass


# ── Capacity probe (Part 3 #4) ──────────────────────────────────────

def voxcpm_capacity_available(needed_gpu_s: float = 0.0) -> bool:
    """Part 3 (#4): reads the shared `aj_hf:pool_state` ledger across processes and
    returns True only when `effective_usable_gpu_s - in_flight_gpu_s >= needed_gpu_s * 1.25`."""
    try:
        return _hf_ledger.has_resumer_capacity(float(needed_gpu_s or 0.0), force_reload=True)
    except Exception:
        logger.warning("DP: capacity probe failed; staying parked", exc_info=True)
        return False


def _probe_capacity_compat(needed_gpu_s: float) -> bool:
    """Invoke `voxcpm_capacity_available(needed_gpu_s)` while tolerating 0-arg test stubs."""
    try:
        return bool(voxcpm_capacity_available(needed_gpu_s))
    except TypeError:
        return bool(voxcpm_capacity_available())


def planner_quota_capacity_available() -> bool:
    """True when the Gemini planner key pool has at least one ready `(model, key)`."""
    try:
        from app.services import key_rotation as _kr
        from app.services.recap_engine import recap_planner as _rp

        allowed_models = _rp._active_floor_models()
        return bool(_kr.health_for("gemini").has_ready_capacity(allowed_models))
    except Exception:
        logger.warning("DP: planner_quota capacity probe failed; staying parked", exc_info=True)
        return False


# ── Choice application (bot callbacks & Mini App) ───────────────────

async def _rollback_preserving_scalars(session) -> None:
    """Roll back ``session`` while preserving committed scalar columns on attached ORM rows.

    SQLAlchemy's ``rollback()`` unconditionally expires all identity-map instances
    (even with ``expire_on_commit=False``); preserving committed column values via
    ``set_committed_value`` prevents subsequent sync attribute reads from triggering
    an un-greenlet-wrapped lazy reload (``MissingGreenlet``).
    """
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.orm.attributes import set_committed_value
    from sqlalchemy.orm.base import NO_VALUE

    sync_sess = getattr(session, "sync_session", None)
    snapshots: list[tuple[Any, dict[str, Any]]] = []
    if sync_sess is not None:
        try:
            for obj in list(sync_sess.identity_map.values()):
                st = sa_inspect(obj)
                if not getattr(st, "has_identity", False):
                    continue
                cols: dict[str, Any] = {}
                for attr in st.mapper.column_attrs:
                    key = attr.key
                    if key in st.committed_state:
                        val = st.committed_state[key]
                        if val is not NO_VALUE:
                            cols[key] = val
                    elif key in st.dict:
                        cols[key] = st.dict[key]
                if cols:
                    snapshots.append((obj, cols))
        except Exception:
            snapshots = []
    try:
        await session.rollback()
    finally:
        for obj, cols in snapshots:
            try:
                for key, val in cols.items():
                    set_committed_value(obj, key, val)
            except Exception:
                pass


async def _end_readonly_txn_preserving_scalars(session) -> None:
    """Release an open read-only transaction before blocking/slow work.

    Pool Hygiene (2026-12-07): ``sweep_parked_jobs`` and ``_sweep_one`` must
    never hold a DB transaction open across ``asyncio.to_thread(...)`` calls
    such as ``_hf_ledger.load_pool_state`` or capacity probes. Preserves
    committed scalar columns on identity-map ORM instances (e.g., ``rows``
    loaded at the start of ``sweep_parked_jobs``).
    """
    if getattr(session, "new", None) or getattr(session, "dirty", None) or getattr(session, "deleted", None):
        return
    in_tx_fn = getattr(session, "in_transaction", None)
    if callable(in_tx_fn) and not in_tx_fn():
        return
    sync_sess = getattr(session, "sync_session", None)
    if sync_sess is not None:
        tx = sync_sess.get_transaction()
        if tx is not None and (
            getattr(tx, "_new", None)
            or getattr(tx, "_dirty", None)
            or getattr(tx, "_deleted", None)
        ):
            return
    try:
        await _rollback_preserving_scalars(session)
    except Exception:
        pass


async def _cancel_and_refund_parked_job(session, job: Job, state: dict) -> bool:
    """Flip `WAITING_CHOICE -> CANCELLED` and refund/release 100% immediately."""
    from app.models.schema import User, utc_now

    now_ts = time.time()
    parked_at = float(state.get("parked_at") or 0.0)
    wait_s = max(0.0, now_ts - parked_at) if parked_at > 0 else 0.0
    tier_lbl = TIER_FREE if is_free_choice_state(state) else TIER_PAID
    kind_lbl = str(state.get("kind") or KIND_CLONE)

    state["choice"] = CHOICE_CANCEL
    state["choice_at"] = now_ts
    res = await session.execute(
        update(Job)
        .where(Job.id == job.id, Job.status == WAITING)
        .values(
            status=JobStatus.CANCELLED.value,
            error_message="Cancelled",
            finished_at=utc_now(),
            voice_choice_state=dump_choice_state(state),
        )
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        await _rollback_preserving_scalars(session)
        return False

    _hf_ledger.release_in_flight_gpu(str(job.id))

    if state.get("kind") == KIND_RECAP:
        await session.commit()
        from app.webapp import api as _api

        user = await session.get(User, job.user_id)
        plan = _api._recap_redispatch_plan(job, user, restore_credit_state=True)
        entry = _api.RECAP_JOBS_REGISTRY.get(job.id) or plan["entry"]
        entry["status"] = "FAILED"
        entry["error_message"] = "Cancelled"
        _api.RECAP_JOBS_REGISTRY[job.id] = entry
        if not settings.is_admin(job.user_id):
            if (
                (entry.get("credit_deducted") and not entry.get("credit_refunded"))
                or (
                    entry.get("billing_mode") == _api._RECAP_BILLING_CREDIT_PLUS_VOICE
                    and not entry.get("voice_refunded")
                )
            ):
                await _api._refund_recap_job_charge(job.user_id, entry)
            else:
                from app.services.billing import refund_or_release_job

                await refund_or_release_job(
                    session, job.user_id, str(job.id), reason="USER_CANCELLED"
                )
                await session.commit()
        try:
            _api._strip_failed_recap_job_media(
                settings.storage_root / "recap_output" / job.id
            )
        except Exception:
            pass
        logger.info(
            "dp_park_event action=cancelled tier=%s kind=%s job=%s user=%s wait_s=%.1f",
            tier_lbl,
            kind_lbl,
            job.id,
            job.user_id,
            wait_s,
        )
        return True

    # Standalone Clone: release reservation (or refund legacy seconds) + clean dp_refs.
    if not settings.is_admin(job.user_id):
        from app.services.billing import refund_or_release_job

        rel_res = await refund_or_release_job(
            session, job.user_id, str(job.id), reason="USER_CANCELLED"
        )
        if not rel_res.get("found"):
            from app.services.ledger import refund_job_seconds

            await refund_job_seconds(session, job.user_id, str(job.id))
    await session.commit()
    from app.services import free_gpu_overflow as _free_gpu

    _ov_cancel = _free_gpu.get_gpu_overflow_meta(state)
    if _ov_cancel is not None and int(_ov_cancel.get("gpu_attempts") or 0) == 0:
        _free_gpu.release_free_gpu_promotion_on_cancel(
            int(job.user_id),
            str(job.id),
            text=getattr(job, "input_text", None),
            now=now_ts,
        )
    cleanup_clone_park_artifacts(str(job.id), getattr(job, "source_audio_path", None))
    logger.info(
        "dp_park_event action=cancelled tier=%s kind=%s job=%s user=%s wait_s=%.1f",
        tier_lbl,
        kind_lbl,
        job.id,
        job.user_id,
        wait_s,
    )
    return True


async def apply_user_choice(session, job: Optional[Job], choice: str, actor_id: int) -> str:
    """Record the owner's tap and execute the transition atomically.

    Outcomes: `ok_wait` / `ok_resume` / `ok_cancel` / `not_owner` / `not_parked` /
    `bad_choice` / `not_found`.
    """
    if job is None:
        return "not_found"
    if choice not in ALL_CHOICES:
        return "bad_choice"
    if job.user_id != actor_id and not settings.is_admin(actor_id):
        return "not_owner"
    raw_state = getattr(job, "voice_choice_state", None)
    if job.status != WAITING or raw_state is None:
        return "not_parked"
    state = parse_choice_state(raw_state)
    if state is None:
        return "not_parked"
    if choice == CHOICE_EDGE_ALL and state.get("kind") != KIND_RECAP:
        return "bad_choice"
    if choice == CHOICE_LOCAL_VOICE and not is_local_voice_eligible(state):
        return "bad_choice"

    if choice == CHOICE_CANCEL:
        won = await _cancel_and_refund_parked_job(session, job, state)
        return "ok_cancel" if won else "not_parked"

    state["choice"] = choice
    state["choice_at"] = time.time()
    if choice == CHOICE_WAIT:
        job.voice_choice_state = dump_choice_state(state)
        await session.commit()
        return "ok_wait"

    # Recap `edge_all` choice: resume immediately in uniform Gemini / Studio voice.
    state["resumed_at"] = time.time()
    res = await session.execute(
        update(Job)
        .where(Job.id == job.id, Job.status == WAITING)
        .values(status=JobStatus.QUEUED.value, voice_choice_state=dump_choice_state(state))
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    if res.rowcount != 1:
        return "not_parked"
    return "ok_resume"


# ── Resumer sweep ───────────────────────────────────────────────────

async def promote_free_park_to_gpu_queue(
    session,
    job: Job,
    state: dict,
    bot,
    *,
    trigger: str,
    now: float | None = None,
) -> bool:
    """Promote a parked Free VOICE_CLONE job into the Free GPU overflow queue in place.

    Keeps `Job.status == WAITING_CHOICE`, holds the existing reservation, and preserves
    `storage/dp_refs/` intact (never invokes `_expire_parked_job` or artifact cleanup).
    """
    from app.models.schema import User
    from app.services import free_gpu_overflow as _free_gpu

    ts = time.time() if now is None else float(now)
    new_state = dict(state)
    new_state["tier"] = TIER_FREE
    new_state["gpu_overflow"] = _free_gpu.build_gpu_overflow_meta(trigger, now=ts)

    res = await session.execute(
        update(Job)
        .where(Job.id == job.id, Job.status == WAITING)
        .values(voice_choice_state=dump_choice_state(new_state))
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        await _rollback_preserving_scalars(session)
        return False
    await session.commit()
    job.voice_choice_state = dump_choice_state(new_state)

    _hf_ledger.release_in_flight_gpu(str(job.id))
    _free_gpu.record_free_gpu_promotion(
        int(job.user_id),
        getattr(job, "input_text", None),
        job_id=str(job.id),
        now=ts,
    )

    if bot is not None:
        user = await session.get(User, job.user_id)
        lang = getattr(user, "language_code", None) or "my"
        target_cid = new_state.get("prompt_chat_id") or job.chat_id or job.user_id
        target_mid = new_state.get("prompt_message_id") or getattr(job, "status_message_id", None)
        if target_mid:
            await refresh_choice_prompt(
                bot,
                chat_id=target_cid,
                message_id=target_mid,
                job_id=str(job.id),
                kind=KIND_CLONE,
                lang=lang,
                state=new_state,
            )
        else:
            sent_mid = await deliver_choice_prompt(
                bot,
                chat_id=target_cid,
                message_id=None,
                job_id=str(job.id),
                kind=KIND_CLONE,
                lang=lang,
                state=new_state,
            )
            if sent_mid:
                new_state["prompt_chat_id"] = target_cid
                new_state["prompt_message_id"] = sent_mid
                await session.execute(
                    update(Job)
                    .where(Job.id == job.id, Job.status == WAITING)
                    .values(voice_choice_state=dump_choice_state(new_state))
                    .execution_options(synchronize_session=False)
                )
                await session.commit()
                job.voice_choice_state = dump_choice_state(new_state)

    logger.info(
        "free_gpu_event action=promoted trigger=%s job=%s user=%s done_units=%d total_units=%d",
        trigger,
        job.id,
        job.user_id,
        int(new_state.get("completed_units") or 0),
        max(1, int(new_state.get("total_units") or 1)),
    )
    return True


async def _flip_to_queued(
    session,
    job: Job,
    state: dict,
    *,
    gpu_route_state: str | None = None,
) -> bool:
    if is_free_choice_state(state) and not is_completion_pending_state(state):
        # §2.1: increment the persistent per-job resume counter before queuing (Free only; Paid stays byte-identical).
        state["resume_count"] = int(state.get("resume_count") or 0) + 1
    state["resumed_at"] = time.time()
    vals: dict[str, Any] = {
        "status": JobStatus.QUEUED.value,
        "voice_choice_state": dump_choice_state(state),
    }
    if gpu_route_state is not None:
        vals["gpu_route_state"] = gpu_route_state
    res = await session.execute(
        update(Job)
        .where(Job.id == job.id, Job.status == WAITING)
        .values(**vals)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    if res.rowcount == 1 and gpu_route_state is not None:
        job.gpu_route_state = gpu_route_state
    return res.rowcount == 1


async def _expire_parked_job(session, job: Job, state: dict, bot, *, reason_tag: Optional[str] = None) -> None:
    """Safety valve (24 h Paid / 2 h Free): fail an unrecovered parked job and issue 100% auto-refund.

    §2.5: `reason_tag` overrides the log tag for distinct terminal-outcome accounting:
      `free_park_resume_cap`  — 7th would-be resume triggered expiry
      `free_park_expired`     — 2 h total park age valve (default for free jobs)
    When `reason_tag` is None, the tag defaults to `free_park_expired` for Free jobs
    and an untagged/legacy path for Paid jobs.
    """
    from app.models.schema import User, utc_now

    is_free = is_free_choice_state(state)
    valve_s = FREE_PARK_SAFETY_VALVE_SECONDS if is_free else PARK_SAFETY_VALVE_SECONDS
    tier_lbl = TIER_FREE if is_free else TIER_PAID
    kind_lbl = str(state.get("kind") or KIND_CLONE)
    parked_at = float(state.get("parked_at") or 0.0)
    age_anchor = _free_valve_anchor(job, state) if is_free else _paid_valve_anchor(job, state)
    wait_s = max(0.0, time.time() - age_anchor) if age_anchor > 0 else 0.0
    # §2.5: use caller-supplied tag, or default to free_park_expired for free jobs.
    effective_reason_tag = reason_tag or (FREE_PARK_EXPIRED_REASON if is_free else None)

    _hf_ledger.release_in_flight_gpu(str(job.id))
    user = await session.get(User, job.user_id)
    lang = getattr(user, "language_code", None) or "my"
    reason = (
        t("dp_park_expired_error_free", lang)
        if is_free
        else t("dp_park_expired_error", lang)
    )
    if state.get("kind") == KIND_RECAP:
        from app.webapp import api as _api

        res = await session.execute(
            update(Job)
            .where(Job.id == job.id, Job.status == WAITING)
            .values(status=JobStatus.FAILED.value, error_message=reason, finished_at=utc_now())
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        if res.rowcount != 1:
            return
        plan = _api._recap_redispatch_plan(job, user, restore_credit_state=True)
        entry = plan["entry"]
        entry["status"] = "FAILED"
        entry["error_message"] = reason
        _api.RECAP_JOBS_REGISTRY[job.id] = entry
        if (
            (entry.get("credit_deducted") and not entry.get("credit_refunded"))
            or (
                entry.get("billing_mode") == _api._RECAP_BILLING_CREDIT_PLUS_VOICE
                and not entry.get("voice_refunded")
            )
        ):
            await _api._refund_recap_job_charge(job.user_id, entry)
        elif not settings.is_admin(job.user_id):
            from app.services.billing import refund_or_release_job

            await refund_or_release_job(
                session, job.user_id, str(job.id), reason="PARK_EXPIRED"
            )
            await session.commit()
        try:
            await _api._send_recap_failure_dm(
                job_id=job.id,
                chat_id=job.chat_id or job.user_id,
                title=entry.get("title") or job.input_text or "",
                reason=reason,
                credits_refunded=(
                    int(entry.get("credits_refunded") or 0)
                    if entry.get("credit_refunded")
                    else 0
                ),
                entry=entry,
            )
        except Exception:
            logger.warning("DP: expiry failure DM failed for recap job %s", job.id, exc_info=True)
        try:
            _api._strip_failed_recap_job_media(
                settings.storage_root / "recap_output" / job.id
            )
        except Exception:
            pass
        if effective_reason_tag:
            logger.info(
                "dp_park_event action=expired tier=%s kind=%s job=%s user=%s wait_s=%.1f valve_s=%d reason=%s",
                tier_lbl,
                kind_lbl,
                job.id,
                job.user_id,
                wait_s,
                valve_s,
                effective_reason_tag,
            )
        else:
            logger.info(
                "dp_park_event action=expired tier=%s kind=%s job=%s user=%s wait_s=%.1f valve_s=%d",
                tier_lbl,
                kind_lbl,
                job.id,
                job.user_id,
                wait_s,
                valve_s,
            )
        return

    res = await session.execute(
        update(Job)
        .where(Job.id == job.id, Job.status == WAITING)
        .values(status=JobStatus.FAILED.value, error_message=reason, finished_at=utc_now())
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        await _rollback_preserving_scalars(session)
        return
    if not settings.is_admin(job.user_id):
        from app.services.billing import refund_or_release_job

        rel_res = await refund_or_release_job(
            session, job.user_id, str(job.id), reason="PARK_EXPIRED"
        )
        if not rel_res.get("found"):
            from app.services.ledger import refund_job_seconds

            await refund_job_seconds(session, job.user_id, str(job.id))
    await session.commit()
    cleanup_clone_park_artifacts(str(job.id), getattr(job, "source_audio_path", None))
    if is_free and bot is not None:
        await clear_choice_buttons(
            bot,
            chat_id=state.get("prompt_chat_id") or job.chat_id or job.user_id,
            message_id=state.get("prompt_message_id"),
        )
    if bot is not None and (job.status_message_id or (is_free and state.get("prompt_message_id"))):
        try:
            from app.worker import safe_edit_status

            target_mid = job.status_message_id or state.get("prompt_message_id")
            target_cid = (
                (job.chat_id or job.user_id)
                if job.status_message_id
                else (state.get("prompt_chat_id") or job.chat_id or job.user_id)
            )
            await safe_edit_status(
                bot,
                target_cid,
                target_mid,
                f"{t('status_failed', lang)}\n<i>({reason})</i>",
            )
        except Exception:
            pass
    if effective_reason_tag:
        logger.info(
            "dp_park_event action=expired tier=%s kind=%s job=%s user=%s wait_s=%.1f valve_s=%d reason=%s",
            tier_lbl,
            kind_lbl,
            job.id,
            job.user_id,
            wait_s,
            valve_s,
            effective_reason_tag,
        )
    else:
        logger.info(
            "dp_park_event action=expired tier=%s kind=%s job=%s user=%s wait_s=%.1f valve_s=%d",
            tier_lbl,
            kind_lbl,
            job.id,
            job.user_id,
            wait_s,
            valve_s,
        )


async def _sweep_one(
    session,
    job: Job,
    bot,
    counts: dict,
    *,
    sweep_ctx: Optional[dict] = None,
) -> None:
    """Evaluate one `WAITING_CHOICE` job against its tier rules, ledger capacity, and valve."""
    now = time.time()
    raw_state = getattr(job, "voice_choice_state", None)
    state = parse_choice_state(raw_state)
    if state is None:
        is_free_u, safe_state = await _unparseable_state_tier_and_meta(session, job, raw_state)
        valve_s_u = FREE_PARK_SAFETY_VALVE_SECONDS if is_free_u else PARK_SAFETY_VALVE_SECONDS
        created_ts_u = float(safe_state.get("parked_at") or 0.0)
        if created_ts_u > 0.0 and (now - created_ts_u) > valve_s_u:
            await _expire_parked_job(
                session,
                job,
                safe_state,
                bot,
                reason_tag=(FREE_PARK_EXPIRED_REASON if is_free_u else None),
            )
            counts["expired"] += 1
            if sweep_ctx is not None:
                sweep_ctx["expired_free" if is_free_u else "expired_paid"] += 1
            return
        counts["still_parked"] += 1
        if sweep_ctx is not None:
            sweep_ctx["still_parked_free" if is_free_u else "still_parked_paid"] += 1
        return

    is_free = is_free_choice_state(state)
    tier_lbl = TIER_FREE if is_free else TIER_PAID
    kind_lbl = str(state.get("kind") or KIND_CLONE)
    parked_at = float(state.get("parked_at") or 0.0)
    paid_valve_anchor = _paid_valve_anchor(job, state)
    wait_s = max(0.0, now - parked_at) if parked_at > 0 else 0.0
    needed_gpu_s = float(state.get("needed_gpu_s") or 0.0)

    if is_planner_quota_park(state):
        if is_free:
            first_pa_pq = _free_valve_anchor(job, state)
            resume_cnt_pq = free_park_resume_count(state)
            if first_pa_pq > 0.0 and (now - first_pa_pq) > FREE_PARK_SAFETY_VALVE_SECONDS:
                await _expire_parked_job(
                    session, job, state, bot, reason_tag=FREE_PARK_EXPIRED_REASON
                )
                counts["expired"] += 1
                if sweep_ctx is not None:
                    sweep_ctx["expired_free"] += 1
                return
            if resume_cnt_pq >= FREE_PARK_RESUME_CAP:
                await _expire_parked_job(
                    session, job, state, bot, reason_tag=FREE_PARK_RESUME_CAP_REASON
                )
                counts["expired"] += 1
                if sweep_ctx is not None:
                    sweep_ctx["expired_free"] += 1
                return
            if (sweep_ctx or {}).get("paid_priority_yield"):
                counts["still_parked"] += 1
                if sweep_ctx is not None:
                    sweep_ctx["still_parked_free"] += 1
                return
        elif paid_valve_anchor > 0.0 and (now - paid_valve_anchor) > PARK_SAFETY_VALVE_SECONDS:
            await _expire_parked_job(session, job, state, bot)
            counts["expired"] += 1
            if sweep_ctx is not None:
                sweep_ctx["expired_paid"] += 1
            return

        await _end_readonly_txn_preserving_scalars(session)
        if await asyncio.to_thread(planner_quota_capacity_available):
            if await _flip_to_queued(session, job, state):
                counts["resumed"] += 1
                if sweep_ctx is not None:
                    sweep_ctx["resumed_free" if is_free else "resumed_paid"] += 1
                logger.info(
                    "dp_park_event action=resumed tier=%s kind=%s job=%s user=%s wait_s=%.1f route=planner_quota",
                    tier_lbl,
                    kind_lbl,
                    job.id,
                    job.user_id,
                    wait_s,
                )
            return

        counts["still_parked"] += 1
        if sweep_ctx is not None:
            sweep_ctx["still_parked_free" if is_free else "still_parked_paid"] += 1
        return

    # Clone Completion Resilience (2026-12-07): a job whose output audio is
    # already synthesized and staged on disk needs ZERO HF/GPU capacity and
    # must NEVER expire to FAILED. Re-queue it immediately so the worker
    # claim loop finishes debit -> SUCCESS -> delivery without re-synthesizing.
    if is_completion_pending_state(state):
        if await _flip_to_queued(session, job, state):
            counts["resumed"] += 1
            if sweep_ctx is not None:
                sweep_ctx["resumed_free" if is_free else "resumed_paid"] += 1
            logger.info(
                "completion_pending_resume kind=%s job=%s user=%s tier=%s wait_s=%.1f",
                kind_lbl,
                job.id,
                job.user_id,
                tier_lbl,
                wait_s,
            )
            if kind_lbl == "tts" or getattr(job, "job_type", None) == "TTS":
                try:
                    from app.services.tts_service import execute_tts_job
                    asyncio.create_task(execute_tts_job(str(job.id)))
                except Exception:
                    logger.warning("Failed to dispatch resumed TTS completion %s", job.id, exc_info=True)
        return

    if not is_free:
        choice = state.get("choice")
        if choice == CHOICE_EDGE_ALL and state.get("kind") == KIND_RECAP:
            if await _flip_to_queued(session, job, state):
                counts["resumed"] += 1
                if sweep_ctx is not None:
                    sweep_ctx["resumed_paid"] += 1
                logger.info(
                    "dp_park_event action=resumed tier=%s kind=%s job=%s user=%s wait_s=%.1f needed_gpu_s=%.1f avail_gpu_s=%.1f",
                    tier_lbl,
                    kind_lbl,
                    job.id,
                    job.user_id,
                    wait_s,
                    needed_gpu_s,
                    float((sweep_ctx or {}).get("available_gpu_s") or 0.0),
                )
            return
        if state.get("park_reason") == "gpu_congestion" and state.get("kind") == KIND_RECAP:
            from app.services import gpu_runpod as _gpu_mod

            _done_gpu_u = int(state.get("completed_units") or 0)
            if _gpu_mod.recap_gpu_full_mode() != "off" or _done_gpu_u > 0:
                _gpu_dec = _gpu_mod.recap_full_gpu_route_for_user(
                    job.user_id,
                    is_paid=True,
                    is_admin=settings.is_admin(job.user_id),
                )
                _cap_rem = _gpu_mod.recap_gpu_daily_cap_remaining_s(force=True)
                if _gpu_dec.allowed and _cap_rem > 0.0:
                    if await _flip_to_queued(session, job, state):
                        counts["resumed"] += 1
                        if sweep_ctx is not None:
                            sweep_ctx["resumed_paid"] += 1
                        logger.info(
                            "dp_park_event action=resumed tier=%s kind=%s job=%s user=%s wait_s=%.1f route=gpu_full",
                            tier_lbl,
                            kind_lbl,
                            job.id,
                            job.user_id,
                            wait_s,
                        )
                    return
                if paid_valve_anchor > 0.0 and (now - paid_valve_anchor) > PARK_SAFETY_VALVE_SECONDS:
                    await _expire_parked_job(session, job, state, bot)
                    counts["expired"] += 1
                    if sweep_ctx is not None:
                        sweep_ctx["expired_paid"] += 1
                    return
                counts["still_parked"] += 1
                if sweep_ctx is not None:
                    sweep_ctx["still_parked_paid"] += 1
                return
        if state.get("park_reason") == "gpu_congestion" and state.get("kind") == KIND_CLONE:
            from app.services import gpu_runpod as _gpu_mod
            from app.services.voice_chunking import (
                is_clone_session_slices_enabled as _vc_sess_on,
                plan_session_slices as _vc_plan_sess,
            )

            _done_gpu_c = max(0, int(state.get("completed_units") or 0))
            _tot_gpu_c = max(1, int(state.get("total_units") or 1))
            _gr_prev = _gpu_mod.parse_gpu_route_state(getattr(job, "gpu_route_state", None))
            _gpu_dec_c = _gpu_mod.gpu_route_for_user(
                job.user_id,
                is_paid=True,
                is_admin=settings.is_admin(job.user_id),
                now=now,
            )
            await _end_readonly_txn_preserving_scalars(session)
            _gpu_can_resume = False
            if _gpu_dec_c.allowed:
                def _probe_gpu_health_ok() -> bool:
                    acct = _gpu_mod.resolve_account()
                    if acct is None:
                        return False
                    try:
                        cli = _gpu_mod.make_client(acct)
                        hp = cli.health()
                        if hp is not None and _gpu_mod.health_throttled_empty(hp):
                            return False
                    except Exception:
                        pass
                    return True

                _gpu_can_resume = await asyncio.to_thread(_probe_gpu_health_ok)

            if _gpu_can_resume:
                _gpu_mod.clear_job_rerouted(str(job.id))
                _gr_next = dict(_gr_prev)
                _gr_next["route"] = "gpu"
                _gr_next.pop("reroute_reason", None)
                _gr_next.pop("gpu_stay_retries", None)
                _gr_next["hop_history"] = _gpu_mod.append_hop_history(
                    _gr_next,
                    frm="park",
                    to="gpu",
                    reason="gpu_congestion_resume",
                    ts=now,
                    slices=_done_gpu_c,
                )
                if await _flip_to_queued(
                    session,
                    job,
                    state,
                    gpu_route_state=_gpu_mod.dump_gpu_route_state(_gr_next),
                ):
                    counts["resumed"] += 1
                    if sweep_ctx is not None:
                        sweep_ctx["resumed_paid"] += 1
                    logger.info(
                        "dp_park_event action=resumed tier=%s kind=%s job=%s user=%s wait_s=%.1f route=gpu",
                        tier_lbl,
                        kind_lbl,
                        job.id,
                        job.user_id,
                        wait_s,
                    )
                return

            # GPU still unavailable: check if HF now passes viability + Gate A/B first.
            _txt_c = getattr(job, "input_text", None) or ""
            if _txt_c and _vc_sess_on():
                _all_sl = _vc_plan_sess(_txt_c)
                _rem_sl: Any = (
                    _all_sl[_done_gpu_c:]
                    if 0 < _done_gpu_c < len(_all_sl)
                    else _all_sl
                )
                _tot_sl_n = len(_all_sl)
            else:
                _rem_sl = max(1, _tot_gpu_c - _done_gpu_c)
                _tot_sl_n = _tot_gpu_c
            _viab_c = await asyncio.to_thread(
                _hf_ledger.evaluate_hf_viability_for_clone,
                _rem_sl,
                force_reload=True,
                now_ts=now,
                slices_on_gpu=_done_gpu_c,
                total_slices=_tot_sl_n,
                check_gates=True,
            )
            if _viab_c.ok and _viab_c.seeded:
                _gr_hf = dict(_gr_prev)
                _gr_hf["route"] = "hf"
                _gr_hf["reroute_reason"] = "gpu_congestion_hf_resume"
                _gr_hf["slices_on_gpu"] = _done_gpu_c
                _gr_hf["hops"] = int(_gr_hf.get("hops") or 0) + 1
                _gr_hf["last_hop_ts"] = round(now, 3)
                _gr_hf["hf_viability"] = _viab_c.to_compact_dict()
                _gr_hf["hop_history"] = _gpu_mod.append_hop_history(
                    _gr_hf,
                    frm="park",
                    to="hf",
                    reason="gpu_congestion_hf_resume",
                    ts=now,
                    slices=_done_gpu_c,
                )
                if await _flip_to_queued(
                    session,
                    job,
                    state,
                    gpu_route_state=_gpu_mod.dump_gpu_route_state(_gr_hf),
                ):
                    counts["resumed"] += 1
                    if sweep_ctx is not None:
                        sweep_ctx["resumed_paid"] += 1
                    logger.info(
                        "dp_park_event action=resumed tier=%s kind=%s job=%s user=%s wait_s=%.1f route=hf",
                        tier_lbl,
                        kind_lbl,
                        job.id,
                        job.user_id,
                        wait_s,
                    )
                return

            if paid_valve_anchor > 0.0 and (now - paid_valve_anchor) > PARK_SAFETY_VALVE_SECONDS:
                await _expire_parked_job(session, job, state, bot)
                counts["expired"] += 1
                if sweep_ctx is not None:
                    sweep_ctx["expired_paid"] += 1
                return
            counts["still_parked"] += 1
            if sweep_ctx is not None:
                sweep_ctx["still_parked_paid"] += 1
            return

        await _end_readonly_txn_preserving_scalars(session)
        _paid_pool_st = (sweep_ctx or {}).get("pool_state")
        if _paid_pool_st is None:
            _paid_pool_st = _hf_ledger.load_pool_state(now_ts=now)
        _paid_door_s = float(state.get("next_door_s") or 45.0)
        _paid_tokens_ok = True
        if state.get("kind") == KIND_CLONE and isinstance(_paid_pool_st, dict) and (_paid_pool_st.get("tokens") or {}):
            _paid_tokens_ok = _hf_ledger.has_solvent_token_at_gate(
                _paid_door_s, state=_paid_pool_st, now_ts=now
            )
            if _paid_tokens_ok:
                _paid_rem_u = max(
                    1,
                    int(state.get("total_units") or 1) - int(state.get("completed_units") or 0),
                )
                if _paid_rem_u > 1:
                    _est_debit = max(
                        18.0,
                        round(needed_gpu_s / (_paid_rem_u * _hf_ledger.PRE_JOB_SAFETY_MULTIPLIER), 2)
                        if needed_gpu_s > 0.0
                        else 60.0,
                    )
                    _cap_sum = 0
                    for _t_row in (_paid_pool_st.get("tokens") or {}).values():
                        if not isinstance(_t_row, dict):
                            continue
                        if str(_t_row.get("status") or "ok").strip().lower() == "auth_dead":
                            continue
                        _cd_t = _hf_ledger._parse_ts(_t_row.get("cooldown_until"))
                        if _cd_t is not None and _cd_t > now:
                            continue
                        _rg_t = _hf_ledger.get_token_refused_gate_s(_t_row, now_ts=now)
                        if _rg_t is not None and _paid_door_s >= _rg_t:
                            continue
                        _rem_t = max(0.0, float(_t_row.get("remaining_s") or 0.0))
                        if _rem_t >= _paid_door_s:
                            _cap_sum += 1 + int((_rem_t - _paid_door_s) // _est_debit)
                    if _cap_sum < _paid_rem_u:
                        _paid_tokens_ok = False
        if _paid_tokens_ok and await asyncio.to_thread(_probe_capacity_compat, needed_gpu_s):
            if await _flip_to_queued(session, job, state):
                counts["resumed"] += 1
                if sweep_ctx is not None:
                    sweep_ctx["resumed_paid"] += 1
                    req_commit = (
                        needed_gpu_s if needed_gpu_s > 0 else float(sweep_ctx.get("gate_s") or 60.0)
                    ) * _hf_ledger.RESUMER_SAFETY_MULTIPLIER
                    sweep_ctx["virtual_committed_gpu_s"] = (
                        float(sweep_ctx.get("virtual_committed_gpu_s") or 0.0) + req_commit
                    )
                logger.info(
                    "dp_park_event action=resumed tier=%s kind=%s job=%s user=%s wait_s=%.1f needed_gpu_s=%.1f avail_gpu_s=%.1f",
                    tier_lbl,
                    kind_lbl,
                    job.id,
                    job.user_id,
                    wait_s,
                    needed_gpu_s,
                    float((sweep_ctx or {}).get("available_gpu_s") or 0.0),
                )
            return
        # Phase C1 Trigger 3 (F3): Park-time HF->GPU re-escalation for Paid Clone jobs
        # whose HF pool still fails viability after park_age >= 300 s.
        if state.get("kind") == KIND_CLONE and parked_at > 0.0:
            from app.services import gpu_runpod as _gpu_mod

            if (now - parked_at) >= _gpu_mod.REESCALATE_PARK_MIN_AGE_S:
                _gr_park = _gpu_mod.parse_gpu_route_state(getattr(job, "gpu_route_state", None))
                _re_ok, _re_reason = await asyncio.to_thread(
                    _gpu_mod.can_reescalate_to_gpu,
                    _gr_park,
                    user_id=job.user_id,
                    is_paid=True,
                    is_admin=settings.is_admin(job.user_id),
                    trigger="park_timeout",
                    now=now,
                    check_live_health=True,
                )
                if _re_ok:
                    _gpu_mod.clear_job_rerouted(str(job.id))
                    _mf_path = settings.storage_root / "dp_refs" / str(job.id) / "manifest.json"
                    if _mf_path.is_file():
                        try:
                            _mf_d = json.loads(_mf_path.read_text(encoding="utf-8"))
                            if isinstance(_mf_d, dict):
                                _mf_d.pop("gpu_rerouted", None)
                                _mf_d.pop("gpu_reroute_reason", None)
                                _mf_path.write_text(
                                    json.dumps(_mf_d, ensure_ascii=False), encoding="utf-8"
                                )
                        except Exception:
                            pass
                    _done_u_re = max(0, int(state.get("completed_units") or 0))
                    _gr_re = dict(_gr_park)
                    _gr_re["route"] = "gpu"
                    _gr_re.pop("reroute_reason", None)
                    _gr_re.pop("hybrid", None)
                    _gr_re.pop("hybrid_since", None)
                    _gr_re.pop("hybrid_escalated", None)
                    _gr_re.pop("gpu_stay_retries", None)
                    _gr_re["hops"] = int(_gr_park.get("hops") or 0) + 1
                    _gr_re["last_hop_ts"] = round(now, 3)
                    _gr_re["hop_history"] = _gpu_mod.append_hop_history(
                        _gr_park,
                        frm="hf",
                        to="gpu",
                        reason="park_reescalate_gpu",
                        ts=now,
                        slices=_done_u_re,
                    )
                    if await _flip_to_queued(
                        session,
                        job,
                        state,
                        gpu_route_state=_gpu_mod.dump_gpu_route_state(_gr_re),
                    ):
                        counts["resumed"] += 1
                        if sweep_ctx is not None:
                            sweep_ctx["resumed_paid"] += 1
                        logger.info(
                            "gpu_reroute_eval job=%s user=%s trigger=park_timeout decision=reescalate_gpu "
                            "park_age_s=%.1f hop=%d done_units=%d",
                            job.id,
                            job.user_id,
                            now - parked_at,
                            _gr_re["hops"],
                            _done_u_re,
                        )
                        logger.info(
                            "dp_park_event action=resumed tier=%s kind=%s job=%s user=%s wait_s=%.1f route=reescalate_gpu",
                            tier_lbl,
                            kind_lbl,
                            job.id,
                            job.user_id,
                            wait_s,
                        )
                    return
        if paid_valve_anchor > 0.0 and (now - paid_valve_anchor) > PARK_SAFETY_VALVE_SECONDS:
            await _expire_parked_job(session, job, state, bot)
            counts["expired"] += 1
            if sweep_ctx is not None:
                sweep_ctx["expired_paid"] += 1
            return
        counts["still_parked"] += 1
        if sweep_ctx is not None:
            sweep_ctx["still_parked_paid"] += 1
        return

    if state.get("choice") in (CHOICE_EDGE_ALL, CHOICE_LOCAL_VOICE) and state.get("kind") == KIND_RECAP:
        if await _flip_to_queued(session, job, state):
            counts["resumed"] += 1
            if sweep_ctx is not None:
                sweep_ctx["resumed_free"] = int(sweep_ctx.get("resumed_free") or 0) + 1
            logger.info(
                "dp_park_event action=resumed tier=free kind=recap job=%s user=%s wait_s=%.1f choice=%s",
                job.id,
                job.user_id,
                wait_s,
                state.get("choice"),
            )
        return

    from app.services import free_gpu_overflow as _free_gpu

    fg_enabled = _free_gpu.free_gpu_overflow_enabled()

    # Free GPU batch overflow: jobs already promoted into the GPU backup queue are
    # owned exclusively by `_free_gpu_batch_loop` (skip HF resume and HF expiry)
    # while overflow is enabled. If overflow is later disabled, let normal HF
    # sweep/expiry handle them instead of stranding them in PARKED.
    if fg_enabled and _free_gpu.is_free_gpu_queued(state):
        counts["still_parked"] += 1
        if sweep_ctx is not None:
            sweep_ctx["still_parked_free"] += 1
        return

    # Free congestion park evaluation:
    # §2.2: Use first_parked_at (never reset) for the 2 h total-park-age valve,
    # falling back to job.created_at if both state timestamps are missing/0.
    first_pa = _free_valve_anchor(job, state)
    resume_count = free_park_resume_count(state)
    valve_expired = first_pa > 0 and (now - first_pa) > FREE_PARK_SAFETY_VALVE_SECONDS
    cap_reached = resume_count >= FREE_PARK_RESUME_CAP

    # Trigger A (Free Clone GPU Batch Overflow, 2026-12-02): when enabled, intercept
    # free parks at resume-cap or 2 h valve BEFORE `_expire_parked_job` deletes dp_refs.
    if _free_gpu.free_gpu_overflow_enabled() and kind_lbl == KIND_CLONE:
        promote_cap = min(FREE_PARK_RESUME_CAP, _free_gpu.free_gpu_promote_after_resumes())
        trigger_a: Optional[str] = None
        if valve_expired:
            trigger_a = FREE_PARK_EXPIRED_REASON
        elif resume_count >= promote_cap:
            trigger_a = FREE_PARK_RESUME_CAP_REASON

        if trigger_a is not None:
            dec = _free_gpu.check_promotion_guards(
                int(job.user_id),
                getattr(job, "input_text", None),
                now=now,
            )
            if dec.allowed:
                promoted = await promote_free_park_to_gpu_queue(
                    session, job, state, bot, trigger=trigger_a, now=now
                )
                if promoted:
                    counts["still_parked"] += 1
                    if sweep_ctx is not None:
                        sweep_ctx["still_parked_free"] += 1
                        sweep_ctx["promoted_free_gpu"] = int(sweep_ctx.get("promoted_free_gpu") or 0) + 1
                    return
            else:
                if dec.reason in ("per_user", "dedup_user_24h", "dedup_sybil"):
                    _free_gpu.record_free_block_reason(dec.reason, now=now)
                logger.info(
                    "free_gpu_event action=skipped_guard trigger=%s reason=%s job=%s user=%s",
                    trigger_a,
                    dec.reason,
                    job.id,
                    job.user_id,
                )

    if valve_expired:
        await _expire_parked_job(session, job, state, bot, reason_tag=FREE_PARK_EXPIRED_REASON)
        counts["expired"] += 1
        if sweep_ctx is not None:
            sweep_ctx["expired_free"] += 1
        return

    # §2.1: Resume cap — if we have already hit FREE_PARK_RESUME_CAP resumes,
    # the next would-be resume instead expires with the cap tag.
    if cap_reached:
        logger.info(
            "Free parked job %s reached resume cap (%d/%d); expiring with reason=%s",
            job.id, resume_count, FREE_PARK_RESUME_CAP, FREE_PARK_RESUME_CAP_REASON,
        )
        await _expire_parked_job(session, job, state, bot, reason_tag=FREE_PARK_RESUME_CAP_REASON)
        counts["expired"] += 1
        if sweep_ctx is not None:
            sweep_ctx["expired_free"] += 1
        return

    # §2.4: Paid claim priority — skip free resume attempts while any paid job is QUEUED.
    # Expire/valve paths above still run; only the actual resume attempt is blocked.
    if sweep_ctx is not None:
        paid_yield = bool(sweep_ctx.get("paid_priority_yield"))
    else:
        from app.services.queue import has_queued_paid_job

        paid_yield = await has_queued_paid_job(session)
    if paid_yield:
        counts["still_parked"] += 1
        if sweep_ctx is not None:
            sweep_ctx["still_parked_free"] += 1
        return

    ctx = sweep_ctx or {}
    pool_st = ctx.get("pool_state")
    if pool_st is None:
        await _end_readonly_txn_preserving_scalars(session)
        pool_st = await asyncio.to_thread(_hf_ledger.load_pool_state, force=True, now_ts=now)
    metrics = ctx.get("metrics")
    if metrics is None:
        metrics = _hf_ledger.compute_pool_metrics(state=pool_st, now_ts=now)

    free_resumed_so_far = int(ctx.get("free_resumed") or 0)
    virt_committed = float(ctx.get("virtual_committed_gpu_s") or 0.0)
    eff_req = (needed_gpu_s if needed_gpu_s > 0 else float(metrics.gate_s)) * _hf_ledger.RESUMER_SAFETY_MULTIPLIER

    # §2.1: Backoff — a resumed-then-reparked job is not eligible until its backoff elapses.
    # Also enforce minimum dwell (120 s) for first-park eligibility.
    if resume_count > 0:
        backoff_ok = free_park_backoff_eligible(state, now)
    else:
        backoff_ok = parked_at <= 0 or (now - parked_at) >= FREE_PARK_MIN_DWELL_SECONDS

    cap_ok = free_resumed_so_far < MAX_FREE_RESUMES_PER_SWEEP
    virt_ok = (not metrics.seeded) or ((float(metrics.available_gpu_s) - virt_committed) >= eff_req)
    door_s = float(state.get("next_door_s") or 45.0)
    token_ok = _hf_ledger.has_solvent_token_at_gate(door_s, state=pool_st, now_ts=now)

    # §2.3: Space-health gate — check pinned Space first, then all-cooling guard.
    pinned_sp = str(state.get("pinned_space") or "").strip()
    if pinned_sp:
        # Pinned Space is in cooldown → skip this job this sweep entirely.
        pinned_cooling = _hf_ledger.is_space_cooling(pinned_sp, state=pool_st, now_ts=now)
    else:
        pinned_cooling = False
    # If every Space is cooling, skip free resumes this sweep.
    if "all_spaces_cooling" in ctx:
        all_cooling = bool(ctx["all_spaces_cooling"])
    else:
        all_cooling = not _hf_ledger.has_any_non_cooling_space(state=pool_st, now_ts=now)
    space_ok = not pinned_cooling and not all_cooling

    if cap_ok and backoff_ok and virt_ok and space_ok and token_ok:
        await _end_readonly_txn_preserving_scalars(session)
        if await asyncio.to_thread(_probe_capacity_compat, needed_gpu_s):
            if not fg_enabled:
                state.pop("gpu_overflow", None)
            if await _flip_to_queued(session, job, state):
                counts["resumed"] += 1
                if sweep_ctx is not None:
                    sweep_ctx["resumed_free"] += 1
                    sweep_ctx["free_resumed"] = free_resumed_so_far + 1
                    sweep_ctx["virtual_committed_gpu_s"] = virt_committed + eff_req
                logger.info(
                    "dp_park_event action=resumed tier=free kind=%s job=%s user=%s wait_s=%.1f needed_gpu_s=%.1f avail_gpu_s=%.1f resume_count=%d",
                    kind_lbl,
                    job.id,
                    job.user_id,
                    wait_s,
                    needed_gpu_s,
                    max(0.0, float(metrics.available_gpu_s) - virt_committed),
                    resume_count + 1,
                )
            return

    counts["still_parked"] += 1
    if sweep_ctx is not None:
        sweep_ctx["still_parked_free"] += 1


async def sweep_parked_jobs(bot=None) -> dict:
    """One resumer pass over every `WAITING_CHOICE` job (Paid first, oldest `parked_at` first)."""
    from app.db.session import AsyncSessionLocal
    from app.services.queue import has_queued_paid_job

    counts = {"resumed": 0, "expired": 0, "still_parked": 0}
    async with AsyncSessionLocal() as session:
        rows = list(
            (await session.execute(select(Job).where(Job.status == WAITING))).scalars().all()
        )
        if not rows:
            return counts

        # §2.4: Check once per sweep whether any paid job is waiting for a worker slot.
        # If so, skip ALL free resume attempts this sweep (expire/valve checks still run).
        paid_queued = await has_queued_paid_job(session)
        if paid_queued:
            logger.info("dp_park_sweep: paid job(s) QUEUED — skipping free resumes this sweep")

        def _sort_key(j: Job) -> tuple[int, float, str]:
            st = parse_choice_state(getattr(j, "voice_choice_state", None))
            tier_rank = 1 if is_free_choice_state(st) else 0
            p_at = float((st or {}).get("parked_at") or 0.0)
            if p_at <= 0.0:
                p_at = _job_created_at_epoch(j)
            return (tier_rank, p_at, str(j.id))

        rows.sort(key=_sort_key)

        await _end_readonly_txn_preserving_scalars(session)
        now_snap = time.time()
        pool_st = await asyncio.to_thread(_hf_ledger.load_pool_state, force=True, now_ts=now_snap)
        metrics = _hf_ledger.compute_pool_metrics(state=pool_st, now_ts=now_snap)
        all_spaces_cooling = not _hf_ledger.has_any_non_cooling_space(
            state=pool_st, now_ts=now_snap
        )
        sweep_ctx: dict[str, Any] = {
            "pool_state": pool_st,
            "metrics": metrics,
            "seeded": metrics.seeded,
            "gate_s": metrics.gate_s,
            "available_gpu_s": metrics.available_gpu_s,
            "virtual_committed_gpu_s": 0.0,
            "free_resumed": 0,
            "resumed_paid": 0,
            "resumed_free": 0,
            "expired_paid": 0,
            "expired_free": 0,
            "still_parked_paid": 0,
            "still_parked_free": 0,
            # §2.3 & §2.4: propagated to _sweep_one so free resumes skip on all-cooling or queued paid jobs.
            "all_spaces_cooling": all_spaces_cooling,
            "paid_priority_yield": paid_queued,
        }

        for job in rows:
            row_job_id = getattr(job, "id", "?")
            row_is_free = is_free_choice_state(
                parse_choice_state(getattr(job, "voice_choice_state", None))
            )
            try:
                await _sweep_one(session, job, bot, counts, sweep_ctx=sweep_ctx)
            except Exception:
                try:
                    await _rollback_preserving_scalars(session)
                except Exception:
                    pass
                logger.warning(
                    "DP resumer: sweep failed for parked job %s; leaving it parked",
                    row_job_id, exc_info=True,
                )
                counts["still_parked"] += 1
                if row_is_free:
                    sweep_ctx["still_parked_free"] += 1
                else:
                    sweep_ctx["still_parked_paid"] += 1

        logger.info(
            "dp_park_sweep_summary resumed_paid=%d resumed_free=%d expired_paid=%d expired_free=%d still_parked_paid=%d still_parked_free=%d",
            sweep_ctx["resumed_paid"],
            sweep_ctx["resumed_free"],
            sweep_ctx["expired_paid"],
            sweep_ctx["expired_free"],
            sweep_ctx["still_parked_paid"],
            sweep_ctx["still_parked_free"],
        )
    if counts["resumed"] or counts["expired"]:
        logger.info("DP resumer sweep: %s", counts)
    return counts
