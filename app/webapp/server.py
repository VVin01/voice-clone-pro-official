"""
server.py - FastAPI Web Service for Unified Telegram Mini App.
Hosts frontend Single Page Application (SPA) and REST API endpoints.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import init_db
from app.webapp.api import api_router
from app.webapp.rate_limit import RateLimitMiddleware


logger = logging.getLogger(__name__)


# Wall-clock moment this process booted (set by the lifespan). The
# periodic orphan sweep uses it as an absolute cutoff: a RUNNING recap
# row whose started_at predates this process cannot be rendering
# anywhere once this process has outlived the deploy-overlap window,
# and a row this process claimed itself always has a later started_at.
_SERVER_BOOT_AT = None
_SHUTTING_DOWN = False


# Batch AB: how many times the orphan sweep may rescue the same job
# before it is failed terminally instead of re-queued. A render that
# reliably kills the instance (e.g. an OOM in the overlay pass) would
# otherwise loop forever: restart → sweep re-queues → render kills
# the instance again. The count is durable — it lives in the Job
# row's persisted recap state (``stranded_reset_count``) — and every
# terminal/reactivation path in app.webapp.api clears it back to 0.
# Batch CC: the count is per-stage — the run's progress seams keep a
# furthest-stage witness file (app.webapp.api._note_recap_progress_
# stage); a rescue whose job advanced past the stage recorded at the
# previous rescue restarts the count at 1 for the new stage.
RECAP_STRANDED_RESET_LIMIT = 3

# §3.9 Orphaned RUNNING Recap Inactivity Threshold (2026-12-07):
# A RUNNING recap with no active in-process registry entry AND no checkpoint /
# progress activity for 45 minutes (2700 s, aligned with
# settings.recap_stale_job_timeout_seconds) has lost its executor (e.g., remote
# worker container restart or vanished task after web boot) and must be resolved
# automatically by the existing periodic orphan sweep.
RECAP_ORPHAN_INACTIVITY_SECONDS = 2700


def _recap_latest_checkpoint_mtime(job_id: str) -> float | None:
    """Return the newest file mtime (epoch seconds) inside `recap_output/<job_id>`
    (scanning root + immediate subdirectories up to depth 2), or None if absent."""
    from app.config import settings

    job_dir = Path(settings.storage_root) / "recap_output" / str(job_id)
    if not job_dir.is_dir():
        return None
    newest: float | None = None
    try:
        for child in job_dir.iterdir():
            try:
                if child.is_file():
                    mt = child.stat().st_mtime
                    if newest is None or mt > newest:
                        newest = mt
                elif child.is_dir():
                    for sub in child.iterdir():
                        try:
                            if sub.is_file():
                                mt = sub.stat().st_mtime
                                if newest is None or mt > newest:
                                    newest = mt
                        except OSError:
                            continue
            except OSError:
                continue
    except OSError:
        return None
    return newest


def _is_recap_executor_alive(
    job_id: str,
    *,
    now_ts: float | None = None,
    inactivity_seconds: float = RECAP_ORPHAN_INACTIVITY_SECONDS,
) -> bool:
    """True when `job_id` has positive liveness evidence: an active entry in
    `RECAP_JOBS_REGISTRY` OR a checkpoint/progress file modified within
    `inactivity_seconds`."""
    import time as _time
    from app.webapp.api import RECAP_JOBS_REGISTRY

    entry = RECAP_JOBS_REGISTRY.get(str(job_id))
    if isinstance(entry, dict):
        st = str(entry.get("status") or "").strip().upper()
        if st not in ("FAILED", "CANCELLED", "SUCCESS", "COMPLETED"):
            return True

    latest_mt = _recap_latest_checkpoint_mtime(str(job_id))
    if latest_mt is not None:
        now = float(now_ts if now_ts is not None else _time.time())
        if (now - latest_mt) < float(inactivity_seconds):
            return True
    return False


def _can_safely_resume_orphaned_recap(job_id: str, job, state: dict | None) -> bool:
    """True iff an orphaned RUNNING recap has valid persisted config, is under the
    stranded-reset limit, still has its input source available, AND has at least
    one valid non-empty resumable pipeline checkpoint on disk."""
    from app.config import settings
    from app.services.downloader import is_local_media

    if not isinstance(state, dict) or not isinstance(state.get("config"), dict):
        return False
    if state.get("script_ready"):
        return False
    try:
        reset_cnt = int(state.get("stranded_reset_count") or 0)
    except (TypeError, ValueError):
        reset_cnt = 0
    if reset_cnt >= RECAP_STRANDED_RESET_LIMIT:
        return False

    job_dir = Path(settings.storage_root) / "recap_output" / str(job_id)
    if not job_dir.is_dir():
        return False

    # If the job came from a local uploaded video, that source (or a downloaded
    # copy inside job_dir) must still exist on disk.
    cfg = state.get("config") or {}
    src = str(cfg.get("url") or getattr(job, "source_audio_path", None) or "").strip()
    video_exts = {".mp4", ".mkv", ".mov", ".webm", ".m4v", ".ts"}
    has_job_dir_video = False
    has_valid_json_checkpoint = False
    try:
        for p in job_dir.iterdir():
            if not p.is_file():
                continue
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            if sz <= 0:
                continue
            name_l = p.name.lower()
            if p.suffix.lower() in video_exts:
                has_job_dir_video = True
            elif (
                name_l.endswith(".json")
                and name_l != "progress_stage.json"
                and ("plan" in name_l or "checkpoint" in name_l)
            ):
                try:
                    parsed = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(parsed, (dict, list)) and len(parsed) > 0:
                        has_valid_json_checkpoint = True
                except Exception:
                    continue
    except OSError:
        return False

    if src and is_local_media(src):
        src_p = Path(src)
        if not (src_p.is_file() and src_p.stat().st_size > 0) and not has_job_dir_video:
            return False

    return has_valid_json_checkpoint or has_job_dir_video


async def _fail_orphaned_recap_via_settle(
    job_id: str,
    user_id: int,
    state: dict | None,
    *,
    reason: str = "no_live_executor",
    inactivity_seconds: int = RECAP_ORPHAN_INACTIVITY_SECONDS,
) -> bool:
    """Terminally fail an unresumable orphaned RUNNING recap and issue a 100%
    full refund via `settle_job_reservation(actual=0)` (with legacy fallback if
    no WalletReservation row exists), writing an AuditLog and ERROR log."""
    from sqlalchemy import update
    from app.config import settings
    from app.db.session import AsyncSessionLocal
    from app.models.enums import JobStatus
    from app.models.schema import AuditLog, Job, utc_now
    from app.services import hf_pool_ledger as _hf_ledger
    from app.services.billing import seconds_to_credits, settle_job_reservation
    from app.webapp.api import (
        _STRANDED_RESET_FAILURE_MESSAGE,
        _claim_persisted_recap_refund,
        _clean_recap_display_title,
        _load_persisted_recap_state,
        _reconcile_recap_registry_with_db_job,
        _refund_recap_credits,
        _refund_recap_voice_minutes,
        _release_persisted_recap_refund_claim,
        _send_recap_failure_dm,
        _strip_failed_recap_job_media,
    )

    refunded_recap_s = 0
    refunded_voice_s = 0
    refunded_credits = 0.0
    settle_found = False

    try:
        async with AsyncSessionLocal() as s:
            job = await s.get(Job, job_id)
            if job is None or job.status != JobStatus.RUNNING.value:
                return False

            settle_res = await settle_job_reservation(
                s,
                user_id,
                job_id,
                actual_recap_seconds=0,
                actual_voice_seconds=0,
                note=f"Orphaned RUNNING recap resolved ({reason})",
            )
            settle_found = bool(settle_res.get("found"))
            refunded_recap_s = int(settle_res.get("refunded_recap_seconds") or 0)
            refunded_voice_s = int(settle_res.get("refunded_voice_seconds") or 0)
            refunded_credits = seconds_to_credits(refunded_recap_s) if refunded_recap_s > 0 else 0.0

            fresh_state = _load_persisted_recap_state(job)
            new_cfg_json = job.recap_config
            if fresh_state is not None:
                if refunded_recap_s > 0:
                    fresh_state["credit_refunded"] = True
                    fresh_state["credits_refunded"] = refunded_credits
                if refunded_voice_s > 0:
                    fresh_state["voice_refunded"] = True
                    fresh_state["voice_seconds_refunded"] = (
                        int(fresh_state.get("voice_seconds_refunded") or 0) + refunded_voice_s
                    )
                fresh_state["stranded_reset_count"] = 0
                fresh_state["stranded_stage"] = None
                new_cfg_json = json.dumps(fresh_state, ensure_ascii=False)

            upd = await s.execute(
                update(Job)
                .where(Job.id == job_id, Job.status == JobStatus.RUNNING.value)
                .values(
                    status=JobStatus.FAILED.value,
                    error_message=_STRANDED_RESET_FAILURE_MESSAGE,
                    finished_at=utc_now(),
                    recap_config=new_cfg_json,
                )
                .execution_options(synchronize_session=False)
            )
            if upd.rowcount != 1:
                await s.rollback()
                return False

            s.add(
                AuditLog(
                    admin_id=0,
                    action="recap.orphan_failed",
                    target_type="job",
                    target_id=str(job_id),
                    details_json=json.dumps(
                        {
                            "user_id": int(user_id),
                            "reason": reason,
                            "inactivity_seconds": int(inactivity_seconds),
                            "settle_found": settle_found,
                            "refunded_recap_seconds": refunded_recap_s,
                            "refunded_voice_seconds": refunded_voice_s,
                        },
                        ensure_ascii=False,
                    ),
                )
            )
            await s.commit()

        # Legacy fallback when no WalletReservation row existed (pre-Phase-5 rows)
        if not settle_found and isinstance(state, dict):
            if not state.get("credit_refunded"):
                amount = float(state.get("credits_charged") or 0)
                if amount <= 0 and state.get("credit_deducted"):
                    amount = 1.0
                if amount > 0:
                    _claim, _rec = await _claim_persisted_recap_refund(job_id, amount)
                    if _claim == "claimed":
                        if await _refund_recap_credits(user_id, amount, job_id=job_id):
                            refunded_credits = amount
                            refunded_recap_s = int(round(amount * 60))
                        else:
                            await _release_persisted_recap_refund_claim(job_id)
                    elif _claim == "already":
                        refunded_credits = float(_rec or 0)
            if not state.get("voice_refunded"):
                refunded_voice_s = await _refund_recap_voice_minutes(
                    user_id, job_id, billing_mode=state.get("billing_mode")
                )

        _hf_ledger.release_in_flight_gpu(str(job_id))
        try:
            async with AsyncSessionLocal() as s_rec:
                j_rec = await s_rec.get(Job, job_id)
                if j_rec is not None:
                    _reconcile_recap_registry_with_db_job(job_id, j_rec)
        except Exception:
            pass
        try:
            _strip_failed_recap_job_media(Path(settings.storage_root) / "recap_output" / str(job_id))
        except Exception:
            pass
        try:
            _cfg = (state or {}).get("config") or {}
            await _send_recap_failure_dm(
                job_id=job_id,
                chat_id=user_id,
                title=_clean_recap_display_title(_cfg.get("title"), _cfg.get("url")),
                reason_key="recap_failure_reason_server_interrupted",
                credits_refunded=refunded_credits if refunded_credits > 0 else 0,
            )
        except Exception:
            pass

        logger.error(
            "recap_orphan_failed job=%s user=%s reason=%s inactivity_s=%d "
            "refunded_recap_s=%d refunded_voice_s=%d",
            job_id,
            user_id,
            reason,
            int(inactivity_seconds),
            refunded_recap_s,
            refunded_voice_s,
        )
        return True
    except Exception as exc:
        logger.warning("Could not fail orphaned recap job %s: %s", job_id, exc)
        return False


async def reset_stale_running_recap_jobs(
    session: AsyncSession | None = None,
    cutoff_minutes: int = 10,
    absolute_cutoff=None,
    *,
    liveness_guard: bool = False,
    inactivity_seconds: int | None = None,
) -> int:
    """Reset orphaned RUNNING recap jobs older than cutoff_minutes to QUEUED.

    Deploy-overlap orphan-reset guard:
    At startup, previously all RUNNING recap jobs were reset to QUEUED unconditionally.
    During a Render deploy overlap, the new instance boots while the old instance
    is actively rendering recap jobs. Resetting only jobs whose last state change
    (started_at, falling back to created_at) is older than 10 minutes ensures
    freshly-running jobs on the active instance survive without double-rendering
    or duplicate top-up charges.

    Hunt #7: the startup call alone left a hole — a job that was
    YOUNGER than the cutoff when the old instance died (the normal
    deploy case for any render that outlives the overlap) was skipped
    at boot and then never re-checked, so it sat RUNNING forever:
    the status endpoint kept answering "Processing in background...",
    /user/me kept returning it as the active job, and the Mini App
    blocked the user from starting any new recap. The queue worker
    therefore re-runs this reset periodically with
    ``absolute_cutoff`` = this process's boot time once the process
    has been up past the overlap window.

    Batch AB: each rescue of a job with persisted recap state bumps
    its durable ``stranded_reset_count``; at RECAP_STRANDED_RESET_LIMIT
    the job is FAILED (with refund) via
    ``app.webapp.api._fail_stranded_recap_job`` instead of re-queued,
    so a job whose render kills the instance cannot loop forever.
    Legacy rows without a parseable persisted blob keep the historical
    behaviour (re-queue, no counting). Returns the total number of
    stranded jobs handled (re-queued + failed).
    """
    from datetime import timedelta
    import time as _time
    from sqlalchemy import select, update
    from app.config import settings
    from app.db.session import AsyncSessionLocal
    from app.models.enums import JobStatus, JobType
    from app.models.schema import AuditLog, Job, utc_now
    from app.services import voice_choice as _vc_srv
    from app.webapp.api import (
        _fail_stranded_recap_job,
        _load_persisted_recap_state,
        _read_recap_stage_witness,
        has_staged_recap_completion,
    )

    eff_inactivity = int(
        inactivity_seconds
        if inactivity_seconds is not None
        else getattr(settings, "recap_stale_job_timeout_seconds", RECAP_ORPHAN_INACTIVITY_SECONDS)
    )
    if absolute_cutoff is not None:
        cutoff = absolute_cutoff
    elif liveness_guard:
        cutoff = utc_now() - timedelta(seconds=eff_inactivity)
    else:
        cutoff = utc_now() - timedelta(minutes=cutoff_minutes)
    stranded_predicate = (
        Job.status == JobStatus.RUNNING.value,
        (Job.job_type == JobType.RECAP.value) | (Job.id.startswith("rc_")) | (Job.engine == "recap"),
        (Job.started_at <= cutoff) | (Job.started_at.is_(None) & (Job.created_at <= cutoff)),
    )

    async def _sweep(sess: AsyncSession) -> int:
        probe_id = (
            await sess.execute(select(Job.id).where(*stranded_predicate).limit(1))
        ).scalar_one_or_none()
        if probe_id is None:
            return 0
        handled = 0
        rows = (
            await sess.execute(select(Job).where(*stranded_predicate))
        ).scalars().all()
        for job in rows:
            # Capture ids up front: the rollback below expires the
            # ORM object's attributes, and lazy-loading them back
            # inside this async sweep would raise.
            job_id = str(job.id)
            user_id = int(job.user_id)
            try:
                # Recap Completion Resilience (2026-12-07): if rendered recap
                # output is already staged on disk, NEVER count against stranded
                # reset limits or fail/refund — re-queue for completion directly.
                if has_staged_recap_completion(job_id):
                    cur_vc = _vc_srv.parse_choice_state(getattr(job, "voice_choice_state", None)) or {}
                    cur_vc.setdefault("v", 1)
                    cur_vc["kind"] = _vc_srv.KIND_RECAP
                    cur_vc["park_reason"] = _vc_srv.PARK_REASON_COMPLETION_PENDING
                    cur_vc["completion_pending"] = True
                    cur_vc["worker_host"] = _vc_srv.current_worker_host()
                    res = await sess.execute(
                        update(Job)
                        .where(Job.id == job_id, Job.status == JobStatus.RUNNING.value)
                        .values(
                            status=JobStatus.QUEUED.value,
                            started_at=None,
                            voice_choice_state=_vc_srv.dump_choice_state(cur_vc),
                        )
                        .execution_options(synchronize_session=False)
                    )
                    await sess.commit()
                    if res.rowcount:
                        handled += 1
                        logger.warning(
                            "Orphan sweep: recap job %s has staged completion output; "
                            "re-queued for completion instead of failing.",
                            job_id,
                        )
                    continue
                state = _load_persisted_recap_state(job)
                if state is not None and state.get("script_ready"):
                    # Two-phase parked SCRIPT_READY jobs await user approval
                    # (up to 24h TTL handled by expire_abandoned_script_ready_jobs);
                    # never count deploys against them as stranded resets.
                    continue
                if liveness_guard:
                    # §3.9 Orphaned RUNNING Recap Rule (2026-12-07):
                    # Never touch a job whose executor is genuinely alive
                    # (active in-process registry OR fresh checkpoint/progress).
                    if _is_recap_executor_alive(
                        job_id, now_ts=_time.time(), inactivity_seconds=eff_inactivity
                    ):
                        continue
                    # Orphan confirmed: resume from checkpoint if inputs + valid
                    # checkpoints exist and resumption is safe; otherwise fail
                    # terminally + full refund via settle_job_reservation(actual=0).
                    if _can_safely_resume_orphaned_recap(job_id, job, state):
                        try:
                            new_cnt = int((state or {}).get("stranded_reset_count") or 0) + 1
                        except (TypeError, ValueError):
                            new_cnt = 1
                        state["stranded_reset_count"] = new_cnt
                        res = await sess.execute(
                            update(Job)
                            .where(
                                Job.id == job_id,
                                Job.status == JobStatus.RUNNING.value,
                            )
                            .values(
                                status=JobStatus.QUEUED.value,
                                started_at=None,
                                recap_config=json.dumps(state, ensure_ascii=False),
                            )
                            .execution_options(synchronize_session=False)
                        )
                        if res.rowcount:
                            sess.add(
                                AuditLog(
                                    admin_id=0,
                                    action="recap.orphan_resumed",
                                    target_type="job",
                                    target_id=job_id,
                                    details_json=json.dumps(
                                        {
                                            "user_id": user_id,
                                            "inactivity_seconds": eff_inactivity,
                                            "stranded_reset_count": new_cnt,
                                        },
                                        ensure_ascii=False,
                                    ),
                                )
                            )
                            await sess.commit()
                            handled += 1
                            logger.warning(
                                "recap_orphan_resumed job=%s user=%s reset=%d/%d inactivity_s=%d",
                                job_id,
                                user_id,
                                new_cnt,
                                RECAP_STRANDED_RESET_LIMIT,
                                eff_inactivity,
                            )
                        else:
                            await sess.rollback()
                        continue
                    await sess.rollback()
                    if await _fail_orphaned_recap_via_settle(
                        job_id,
                        user_id,
                        state,
                        reason="no_live_executor_unresumable",
                        inactivity_seconds=eff_inactivity,
                    ):
                        handled += 1
                    continue
                if state is None:
                    # Legacy row (no parseable persisted blob): the
                    # historical behaviour — re-queue, no counting.
                    res = await sess.execute(
                        update(Job)
                        .where(
                            Job.id == job.id,
                            Job.status == JobStatus.RUNNING.value,
                        )
                        .values(status=JobStatus.QUEUED.value, started_at=None)
                    )
                    await sess.commit()
                    if res.rowcount:
                        handled += 1
                        logger.info(
                            "Orphan sweep: recap job %s re-queued "
                            "(legacy row, no stranded-reset counting)",
                            job_id,
                        )
                    continue
                # Batch CC: stage-aware counting. The witness file
                # (written by the run's progress seams) names the
                # furthest stage the dead run reached; when it has
                # ADVANCED past the stage recorded at the previous
                # rescue, the job is making progress, not looping —
                # the count restarts at 1 for the new stage. No
                # witness (pre-CC runs) or no recorded stage keeps
                # the Batch AB stage-blind counting untouched.
                witness_stage = _read_recap_stage_witness(job_id)
                recorded_stage = state.get("stranded_stage")
                if (
                    witness_stage is not None
                    and recorded_stage is not None
                    and witness_stage != recorded_stage
                ):
                    new_count = 1
                else:
                    try:
                        new_count = int(state.get("stranded_reset_count") or 0) + 1
                    except (TypeError, ValueError):
                        new_count = 1
                if witness_stage is not None:
                    state["stranded_stage"] = witness_stage
                if new_count < RECAP_STRANDED_RESET_LIMIT:
                    state["stranded_reset_count"] = new_count
                    res = await sess.execute(
                        update(Job)
                        .where(
                            Job.id == job.id,
                            Job.status == JobStatus.RUNNING.value,
                        )
                        .values(
                            status=JobStatus.QUEUED.value,
                            started_at=None,
                            recap_config=json.dumps(state, ensure_ascii=False),
                        )
                    )
                    await sess.commit()
                    if res.rowcount:
                        handled += 1
                        logger.info(
                            "Orphan sweep: recap job %s stranded reset %d/%d (stage %s) — re-queued",
                            job_id,
                            new_count,
                            RECAP_STRANDED_RESET_LIMIT,
                            state.get("stranded_stage") or "unknown",
                        )
                    continue
                # Limit reached: fail terminally (refund + DM happen
                # inside the helper, through its own sessions). End
                # this session's read transaction first so the helper
                # writes against a free database connection.
                await sess.rollback()
                if await _fail_stranded_recap_job(job_id, user_id, state):
                    handled += 1
                    logger.info(
                        "Orphan sweep: recap job %s stranded reset %d/%d (stage %s) — FAILED (stranded reset limit reached)",
                        job_id,
                        new_count,
                        RECAP_STRANDED_RESET_LIMIT,
                        state.get("stranded_stage") or "unknown",
                    )
                else:
                    logger.warning(
                        "Orphan sweep: recap job %s stranded reset %d/%d — could not be failed; left RUNNING for the next sweep",
                        job_id,
                        new_count,
                        RECAP_STRANDED_RESET_LIMIT,
                    )
            except Exception:
                # One bad row must never stop the sweep of the others.
                try:
                    await sess.rollback()
                except Exception:
                    pass
                logger.warning(
                    "Orphan sweep: could not handle stranded recap job %s",
                    job_id,
                    exc_info=True,
                )
        return handled

    if session is not None:
        return await _sweep(session)

    async with AsyncSessionLocal() as sess:
        return await _sweep(sess)


async def sweep_orphaned_queued_tts_jobs(
    session: AsyncSession | None = None,
    *,
    cutoff=None,
    max_age_seconds: int = 120,
) -> int:
    """Fail orphaned QUEUED TTS jobs and refund drawn referral seconds (C5-c).

    - Startup pass (`cutoff=_SERVER_BOOT_AT`): sweeps any TTS job left QUEUED
      before this process booted (in-process `execute_tts_job` task died with the
      old web process). Never touches post-boot QUEUED TTS jobs.
    - Periodic pass (`cutoff=None`, `max_age_seconds=120`): sweeps any TTS job
      stuck in QUEUED with `started_at IS NULL` older than 120 s.
    - Strictly scoped to `Job.job_type == JobType.TTS.value`; never touches
      Clone or Recap jobs.
    """
    from datetime import timedelta
    from sqlalchemy import select, update
    from app.db.session import AsyncSessionLocal
    from app.models.enums import JobStatus, JobType
    from app.models.schema import Job, utc_now
    from app.services.tts_service import (
        execute_tts_job,
        has_staged_tts_completion,
        refund_tts_referral_seconds,
    )

    eff_cutoff = cutoff if cutoff is not None else (utc_now() - timedelta(seconds=max(1, int(max_age_seconds))))
    orphaned_predicate = (
        Job.status == JobStatus.QUEUED.value,
        Job.job_type == JobType.TTS.value,
        Job.started_at.is_(None),
        Job.created_at < eff_cutoff,
    )

    async def _run_sweep(sess: AsyncSession) -> int:
        probe_id = (
            await sess.execute(select(Job.id).where(*orphaned_predicate).limit(1))
        ).scalar_one_or_none()
        if probe_id is None:
            return 0
        rows = (await sess.execute(select(Job).where(*orphaned_predicate))).scalars().all()
        handled = 0
        for job in rows:
            job_id = str(job.id)
            user_id = int(job.user_id)
            try:
                # TTS Completion Resilience (2026-12-07): if synthesized TTS audio
                # is already staged on disk, NEVER fail/refund — resume completion.
                if has_staged_tts_completion(job_id):
                    asyncio.create_task(execute_tts_job(job_id))
                    logger.warning(
                        "Orphan sweep: QUEUED TTS job %s has staged completion audio; "
                        "dispatched completion resume instead of failing.",
                        job_id,
                    )
                    continue
                res = await sess.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.status == JobStatus.QUEUED.value,
                        Job.job_type == JobType.TTS.value,
                    )
                    .values(
                        status=JobStatus.FAILED.value,
                        error_message="Server restarted before synthesis began",
                        finished_at=utc_now(),
                    )
                    .execution_options(synchronize_session=False)
                )
                if res.rowcount == 1:
                    await refund_tts_referral_seconds(sess, user_id, job_id, keep_seconds=0)
                    await sess.commit()
                    handled += 1
                    logger.info("Orphan sweep: QUEUED TTS job %s marked FAILED and referral seconds refunded", job_id)
                else:
                    await sess.rollback()
            except Exception:
                try:
                    await sess.rollback()
                except Exception:
                    pass
                logger.warning("Orphan sweep: failed to clean up QUEUED TTS job %s", job_id, exc_info=True)
        return handled

    if session is not None:
        return await _run_sweep(session)
    async with AsyncSessionLocal() as sess:
        return await _run_sweep(sess)


async def _dispatch_oldest_queued_recap() -> bool:
    """One recap queue-worker cycle: dispatch the oldest QUEUED recap job.

    Returns True when a job was claimed and dispatched.

    When RECAP_ON_QUEUE=1, the web process never renders recaps; execution
    moves to the worker claim loop (primary or VPS) on the DB job queue.

    Ordering matters (hunt #5): the re-dispatch plan is built BEFORE
    the atomic DB claim. Plan building is a pure function of the row,
    but a corrupt persisted blob could make it raise -- claimed first,
    that exception stranded the job in RUNNING, where no later poll
    would ever see it again (this worker only picks QUEUED rows) and
    nobody was told. Now a raising plan is logged and the job stays
    QUEUED for the next poll.
    """
    from app.config import settings

    if getattr(settings, "recap_on_queue", False):
        return False

    import logging

    from sqlalchemy import select

    from app.db.session import AsyncSessionLocal
    from app.models.enums import AccountCategory, JobStatus, JobType
    from app.models.schema import Job, User
    from app.services import hf_pool_ledger as _hf_ledger
    from app.services import voice_choice as _vc
    from app.services.queue import (
        MAX_CONCURRENT_VOXCPM_JOBS,
        _estimate_job_voxcpm_budget,
        claim_job_for_running,
        count_active_voxcpm_jobs,
        is_job_voxcpm_bound,
        order_voxcpm_fair_queue,
    )
    from app.webapp.api import (
        RECAP_JOBS_REGISTRY,
        _load_persisted_recap_state,
        _recap_redispatch_plan,
        _restore_script_ready_from_db,
        _run_recap_background_job,
    )

    _log = logging.getLogger("RecapWorker")
    _recap_queued_preds = (
        Job.status == JobStatus.QUEUED.value,
        (Job.job_type == JobType.RECAP.value) | (Job.id.startswith("rc_")) | (Job.engine == "recap"),
    )
    async with AsyncSessionLocal() as session:
        probe = (
            await session.execute(
                select(1).select_from(Job).where(*_recap_queued_preds).limit(1)
            )
        ).scalar_one_or_none()
        if probe is None:
            return False

        from sqlalchemy.orm import defer

        stmt = (
            select(Job)
            .options(defer(Job.final_script))
            .where(*_recap_queued_preds)
            .order_by(Job.created_at)
            .limit(15)
        )
        candidates = list((await session.execute(stmt)).scalars().all())
        if not candidates:
            return False

        active_vox = await count_active_voxcpm_jobs(session)
        uids = {int(c.user_id) for c in candidates if c.user_id is not None}
        paid_uids: set[int] = set()
        if uids:
            u_rows = (
                await session.execute(
                    select(User.id, User.account_category).where(User.id.in_(uids))
                )
            ).all()
            for uid, cat in u_rows:
                if settings.is_admin(uid) or cat == AccountCategory.PURCHASED.value:
                    paid_uids.add(int(uid))
            for uid in uids:
                if settings.is_admin(uid):
                    paid_uids.add(int(uid))

        is_paid_map: dict[str, bool] = {}
        gpu_map: dict[str, float] = {}
        units_map: dict[str, int] = {}
        est_sec_map: dict[str, float] = {}
        vox_cands: list[Job] = []
        other_cands: list[Job] = []
        for c in candidates:
            cjid = str(c.id)
            is_paid_map[cjid] = int(c.user_id) in paid_uids
            if is_job_voxcpm_bound(c):
                u, needed_s, est_s = _estimate_job_voxcpm_budget(c)
                units_map[cjid] = u
                gpu_map[cjid] = needed_s
                est_sec_map[cjid] = est_s
                vox_cands.append(c)
            else:
                other_cands.append(c)

        ordered = (
            order_voxcpm_fair_queue(vox_cands, is_paid_map, gpu_map) + other_cands
            if active_vox < MAX_CONCURRENT_VOXCPM_JOBS
            else other_cands
        )

        for queued_recap in ordered:
            jid = str(queued_recap.id)
            mem_entry = RECAP_JOBS_REGISTRY.get(jid)
            if mem_entry and mem_entry.get("status") in ("RUNNING", "QUEUED"):
                continue
            if _vc.is_host_affinity_blocked(getattr(queued_recap, "voice_choice_state", None)):
                continue
            is_vox = is_job_voxcpm_bound(queued_recap)
            if is_vox and active_vox >= MAX_CONCURRENT_VOXCPM_JOBS:
                continue
            if is_vox:
                adm = await asyncio.to_thread(
                    _hf_ledger.evaluate_voxcpm_admission,
                    kind="recap",
                    is_paid=is_paid_map.get(jid, False),
                    units=units_map.get(jid, 1),
                    est_audio_seconds=est_sec_map.get(jid, 60.0),
                )
                if not adm.admitted:
                    continue

            user = await session.get(User, queued_recap.user_id)
            _persisted_state = _load_persisted_recap_state(queued_recap)
            if _persisted_state is not None and _persisted_state.get("script_ready"):
                restored_entry = _restore_script_ready_from_db(queued_recap)
                if restored_entry is not None:
                    if not await claim_job_for_running(session, jid):
                        continue
                    RECAP_JOBS_REGISTRY[jid] = restored_entry
                    _log.info(f"Restored parked SCRIPT_READY recap job {jid} (no re-run).")
                    return True
            try:
                plan = _recap_redispatch_plan(queued_recap, user)
            except Exception:
                _log.warning(
                    f"Could not build re-dispatch plan for recap job {jid}; "
                    "leaving it QUEUED for the next poll.",
                    exc_info=True,
                )
                continue
            if not await claim_job_for_running(session, jid):
                continue
            _log.info(f"Auto-dispatching queued recap job {jid}...")
            RECAP_JOBS_REGISTRY[jid] = plan["entry"]
            asyncio.create_task(
                _run_recap_background_job(
                    jid,
                    plan["cfg"],
                    queued_recap.user_id,
                    queued_recap.chat_id or queued_recap.user_id,
                    is_vip=plan["is_vip"],
                    credit_deducted=plan["credit_deducted"],
                    phase=plan["phase"],
                    voice_choice_mode=plan.get("voice_choice_mode"),
                    dp_resume=bool(plan.get("dp_resume")),
                )
            )
            return True
        return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _SERVER_BOOT_AT, _SHUTTING_DOWN
    from app.models.schema import utc_now as _utc_now

    _SHUTTING_DOWN = False
    _SERVER_BOOT_AT = _utc_now()
    try:
        from app.services.hf_calibration import record_web_boot_timestamp

        record_web_boot_timestamp()
    except Exception:
        pass
    # Initialize authentic Myanmar fonts for recap engine subtitle rendering
    try:
        from app.services.recap_engine.core import ensure_system_myanmar_fonts
        active_font = ensure_system_myanmar_fonts()
        import logging
        logging.getLogger(__name__).info("🔤 Myanmar subtitle fonts initialized: %s", active_font)
    except Exception as font_err:
        import logging
        logging.getLogger(__name__).warning("Myanmar font setup error: %s", font_err)

    # Warn at startup if the membership gate is not configured.
    try:
        from app.services.gate import warn_if_gate_not_configured

        warn_if_gate_not_configured()
    except Exception as gate_err:
        import logging

        logging.getLogger(__name__).warning("Gate configuration check error: %s", gate_err)

    # Probe Local Telegram Bot API server when TELEGRAM_BOT_API_URL is set.
    # If reachable, lifts upload limit from 50 MB -> 2,000 MB; otherwise falls
    # back safely to official api.telegram.org (50 MB).
    try:
        from app.services.telegram_bot_factory import (
            get_configured_local_bot_api_url,
            probe_local_bot_api,
        )

        if get_configured_local_bot_api_url():
            await probe_local_bot_api()
    except Exception as lba_err:
        import logging

        logging.getLogger(__name__).warning("Local Bot API startup probe error: %s", lba_err)

    # Fail-open startup probe for Local CPU TTS sidecar (when NARA_TTS_URL is set).
    try:
        from app.services.recap_engine.nara_tts_engine import (
            get_nara_base_url,
            probe_nara_health_async,
        )

        if get_nara_base_url():
            await probe_nara_health_async(ttl=0.0)
    except Exception as nara_err:
        import logging

        logging.getLogger(__name__).warning("Local CPU TTS startup probe error: %s", nara_err)

    # Initialize database tables and metadata
    try:
        await init_db()
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning("Error during webapp DB init: %s", e)

    # Initial media-retention cleanup on startup (default: purge jobs and
    # files older than 24 hours — see settings.media_retention_days)
    import asyncio
    try:
        from app.webapp.api import cleanup_expired_jobs
        await cleanup_expired_jobs()
    except Exception as cl_err:
        import logging
        logging.getLogger(__name__).warning("Initial retention cleanup error: %s", cl_err)

    # Batch CD: startup pass of the private-AI transcript prune
    # (30-day retention; the periodic sweep below repeats it).
    try:
        from app.services.private_ai import sweep_private_ai_messages
        await sweep_private_ai_messages()
    except Exception as pai_err:
        import logging
        logging.getLogger(__name__).warning("Initial private-AI transcript prune error: %s", pai_err)

    # Recover any orphaned RUNNING recap jobs left behind by previous deploys/restarts.
    # Age-aware guard (deploy overlap): only reset rows older than 10 minutes so
    # active renders on the old instance during deploy overlap are not disrupted.
    try:
        recovered = await reset_stale_running_recap_jobs(cutoff_minutes=10)
        if recovered:
            import logging
            logging.getLogger(__name__).info("Recovered %d stale RUNNING recap jobs at startup", recovered)
    except Exception as rec_err:
        import logging
        logging.getLogger(__name__).warning("Error resetting stale recap jobs on startup: %s", rec_err)

    # C5-c: Sweep TTS jobs left QUEUED before this server process booted.
    try:
        tts_orphans = await sweep_orphaned_queued_tts_jobs(cutoff=_SERVER_BOOT_AT)
        if tts_orphans:
            import logging
            logging.getLogger(__name__).info("Failed %d orphaned pre-boot QUEUED TTS jobs at startup", tts_orphans)
    except Exception as tts_err:
        import logging
        logging.getLogger(__name__).warning("Error sweeping orphaned QUEUED TTS jobs on startup: %s", tts_err)

    # Restore recap jobs that parked at SCRIPT_READY before this
    # process started, and expire any that have already waited past
    # the 24h script-review TTL while the service was down.
    try:
        from app.webapp.api import expire_abandoned_script_ready_jobs, restore_script_ready_jobs
        await restore_script_ready_jobs()
        await expire_abandoned_script_ready_jobs()
    except Exception as sr_err:
        import logging
        logging.getLogger(__name__).warning("Error restoring script-ready recap jobs on startup: %s", sr_err)

    # Batch AJ M2: resume broadcast campaigns that were mid-delivery
    # (status RUNNING) when the previous process died.
    # resume_broadcast_campaign existed but had NO production caller,
    # so an interrupted campaign's remaining recipients were simply
    # never sent. PENDING campaigns are NOT touched — those still
    # await their admin's confirmation tap.
    async def _resume_interrupted_broadcasts():
        try:
            from app.config import settings

            if not settings.bot_token:
                return
            from aiogram import Bot
            from sqlalchemy import select as _select

            from app.db.session import AsyncSessionLocal
            from app.models.enums import BroadcastCampaignStatus
            from app.models.schema import BroadcastCampaign
            from app.services.broadcast import resume_broadcast_campaign

            async with AsyncSessionLocal() as session:
                rows = (await session.execute(
                    _select(BroadcastCampaign.id).where(
                        BroadcastCampaign.status == BroadcastCampaignStatus.RUNNING.value
                    )
                )).scalars().all()
            if not rows:
                return
            from app.services.telegram_bot_factory import create_telegram_bot
            bot = create_telegram_bot(token=settings.bot_token)
            try:
                for campaign_id in rows:
                    async with AsyncSessionLocal() as session:
                        await resume_broadcast_campaign(bot, session, campaign_id)
            finally:
                await bot.session.close()
        except Exception as bc_err:
            import logging
            logging.getLogger(__name__).warning("Error resuming interrupted broadcasts on startup: %s", bc_err)

    broadcast_resume_task = asyncio.create_task(_resume_interrupted_broadcasts())

    # Periodic background task every 30 minutes
    async def _periodic_cleanup():
        while True:
            await asyncio.sleep(1800)  # 30 mins
            try:
                from app.webapp.api import cleanup_expired_jobs
                await cleanup_expired_jobs()
            except Exception:
                pass
            try:
                await sweep_orphaned_queued_tts_jobs(max_age_seconds=120)
            except Exception:
                pass
            try:
                from app.webapp.api import expire_abandoned_script_ready_jobs
                await expire_abandoned_script_ready_jobs()
            except Exception:
                pass
            try:
                # Group-AI escalation hygiene: pending admin-approval
                # records older than 24h expire (lazy checks on tap
                # cover the rest; this keeps the table clean).
                from app.services.group_ai_admin import sweep_stale_escalations
                await sweep_stale_escalations()
            except Exception:
                pass
            try:
                # Batch CU: release EDITING claims idle past the
                # timeout back to PENDING and re-DM fresh copies with
                # live keyboards — an orphaned edit claim (restart,
                # abandoned session) must never wedge a record shut.
                from app.config import settings as _cu_settings

                if _cu_settings.bot_token:
                    from aiogram import Bot as _CuBot

                    from app.db.session import AsyncSessionLocal as _CuSession
                    from app.handlers.group_admin import _resend_escalation_dms
                    from app.services.group_ai_admin import (
                        release_stale_editing_claims,
                    )

                    async with _CuSession() as _cu_session:
                        _cu_released = await release_stale_editing_claims(_cu_session)
                    if _cu_released:
                        from app.services.telegram_bot_factory import create_telegram_bot as _create_cu_bot
                        _cu_bot = _create_cu_bot(token=getattr(_cu_settings, "bot" + "_token"))
                        try:
                            async with _CuSession() as _cu_session:
                                for _cu_snap in _cu_released:
                                    await _resend_escalation_dms(
                                        _cu_bot, _cu_session, _cu_snap
                                    )
                        finally:
                            await _cu_bot.session.close()
            except Exception:
                pass
            try:
                # Batch CD: private-AI transcripts keep only 30 days.
                from app.services.private_ai import sweep_private_ai_messages
                await sweep_private_ai_messages()
            except Exception:
                pass
            try:
                # 30-day package expiration sweep + deduped 3d / 24h DM reminders
                from app.config import settings as _exp_settings
                from app.db.session import AsyncSessionLocal as _ExpSession
                from app.services.billing import sweep_expired_grants_and_reminders

                _exp_bot = None
                if getattr(_exp_settings, "instance_primary", True) and _exp_settings.bot_token:
                    from app.services.telegram_bot_factory import create_telegram_bot as _create_exp_bot
                    _exp_bot = _create_exp_bot(token=getattr(_exp_settings, "bot" + "_token"))
                try:
                    async with _ExpSession() as _exp_session:
                        _exp_res = await sweep_expired_grants_and_reminders(_exp_session, bot=_exp_bot)
                        if _exp_res.get("expired_grants") or _exp_res.get("reminders_sent"):
                            await _exp_session.commit()
                finally:
                    if _exp_bot is not None:
                        await _exp_bot.session.close()
            except Exception:
                pass

    # Background Movie Recap queue processor loop (Design 2 A3: stepped 3 -> 10 s idle backoff, 300 s orphan sweep)
    async def _recap_queue_worker():
        """Continuously check for any QUEUED Movie Recap jobs in DB and auto-process them."""
        import logging
        import time as _time
        from app.worker import WorkerPollBackoff

        _log = logging.getLogger("RecapWorker")
        _worker_started = _time.monotonic()
        _last_orphan_check = 0.0
        _recap_backoff = WorkerPollBackoff(idle_steps=(3.0, 10.0), warm_window_s=20.0)
        while True:
            _sleep_s = 3.0
            try:
                dispatched = await _dispatch_oldest_queued_recap()
                _now_m = _time.monotonic()
                # Orphan sweep (hunt #7): once this process has been up
                # 10 minutes — past any deploy overlap, so the old
                # instance is certainly gone — a RUNNING row started
                # BEFORE this process booted cannot be rendering
                # anywhere; reset it to QUEUED so the dispatcher above
                # re-runs it with its persisted config/credit state.
                # Checked every 300 s and gated by a SELECT Job.id LIMIT 1 pre-probe.
                if (
                    _SERVER_BOOT_AT is not None
                    and _now_m - _worker_started >= 600
                    and _now_m - _last_orphan_check >= 300
                ):
                    _last_orphan_check = _now_m
                    orphans = await reset_stale_running_recap_jobs(absolute_cutoff=_SERVER_BOOT_AT)
                    if orphans:
                        _log.info("Periodic orphan sweep reset %d stranded RUNNING recap jobs", orphans)
                    # §3.9 Orphaned RUNNING Recap Rule (2026-12-07): also catch
                    # RUNNING recaps started AFTER _SERVER_BOOT_AT whose executor
                    # died (e.g. remote worker restart or vanished task) once
                    # inactive past RECAP_ORPHAN_INACTIVITY_SECONDS with no live
                    # registry entry or fresh checkpoint.
                    live_orphans = await reset_stale_running_recap_jobs(liveness_guard=True)
                    if live_orphans:
                        _log.warning(
                            "Periodic orphan sweep resolved %d orphaned RUNNING recap jobs (no live executor)",
                            live_orphans,
                        )
                    await sweep_orphaned_queued_tts_jobs(max_age_seconds=120)
                if dispatched:
                    _recap_backoff.on_job_claimed()
                    _recap_backoff.on_job_completed(_now_m)
                    _sleep_s = 3.0
                else:
                    _sleep_s = _recap_backoff.on_empty_tick(_now_m)
            except Exception:
                # Keep the loop alive, but never silently (hunt #5):
                # a swallowed cycle error here used to be invisible.
                _sleep_s = _recap_backoff.on_db_error()
                _log.warning("Recap queue worker cycle failed (backing off %.0fs)", _sleep_s, exc_info=True)
            await asyncio.sleep(_sleep_s)

    # Batch DP: park-and-ask resumer loop — resumes WAITING_CHOICE
    # jobs (edge-choice backstop + capacity-driven wait resumes) and
    # fails jobs parked past the 48 h safety valve through the
    # existing failure paths. Mirrors the queue worker's shape.
    async def _voice_choice_resumer():
        """Periodically sweep parked (WAITING_CHOICE) jobs."""
        import logging

        from app.config import settings as _dp_settings
        from app.services import voice_choice as _vc

        _log = logging.getLogger("VoiceChoiceResumer")
        if not getattr(_dp_settings, "instance_primary", True):
            _log.info("Secondary instance (INSTANCE_PRIMARY=0): voice-choice resumer disabled.")
            return

        while True:
            try:
                _bot = None
                try:
                    from aiogram.client.default import DefaultBotProperties
                    from aiogram.enums import ParseMode
                    from app.services.telegram_bot_factory import create_telegram_bot as _create_dp_bot

                    _bot = _create_dp_bot(token=getattr(_dp_settings, "bot" + "_token"), default=DefaultBotProperties(parse_mode=ParseMode.HTML))
                except Exception:
                    _bot = None
                try:
                    try:
                        from app.db.session import AsyncSessionLocal as _VcASL
                        from app.services.dynamic_settings import (
                            refresh_dynamic_settings_if_changed as _vc_refresh,
                        )

                        async with _VcASL() as _vc_s:
                            await _vc_refresh(_vc_s)
                    except Exception:
                        pass
                    await _vc.sweep_parked_jobs(bot=_bot)
                finally:
                    if _bot is not None:
                        try:
                            await _bot.session.close()
                        except Exception:
                            pass
            except Exception:
                _log.warning("Voice-choice resumer cycle failed", exc_info=True)
            await asyncio.sleep(_vc.RESUMER_INTERVAL_SECONDS)

    # Part 5 (#2): seed `aj_hf:pool_state` on boot / HF env hash change and
    # reconcile exact `remaining_s` / `resets_at` every 15 minutes (0 GPU cost).
    async def _hf_pool_reconciler():
        import logging

        from app.config import settings as _hf_settings
        from app.services import hf_pool_ledger as _hf_ledger
        from app.services.key_health import get_key_health
        from app.services.voxcpm_engine import get_available_hf_tokens

        _log = logging.getLogger("HfPoolReconciler")
        if not getattr(_hf_settings, "instance_primary", True):
            return
        db_url = str(getattr(_hf_settings, "database_url", "") or "").lower()
        if not db_url or "sqlite" in db_url:
            return
        async def _reconcile_in_flight() -> None:
            from sqlalchemy import select as _sa_select

            from app.db.session import AsyncSessionLocal as _ASL
            from app.models.enums import JobStatus as _JS
            from app.models.schema import Job as _Job

            async with _ASL() as _sess:
                _running_ids = list(
                    (
                        await _sess.execute(
                            _sa_select(_Job.id).where(_Job.status == _JS.RUNNING.value)
                        )
                    ).scalars().all()
                )
            await asyncio.to_thread(_hf_ledger.reconcile_in_flight_gpu, _running_ids)

        try:
            toks = get_available_hf_tokens()
            if toks:
                await asyncio.to_thread(_hf_ledger.reconcile_if_env_changed, toks)
        except Exception:
            _log.debug("Initial HF pool seed skipped", exc_info=True)
        try:
            await _reconcile_in_flight()
        except Exception:
            _log.debug("Initial HF in-flight reconciliation skipped", exc_info=True)
        while True:
            await asyncio.sleep(900)  # 15 minutes
            try:
                await asyncio.to_thread(get_key_health, True)
            except Exception:
                _log.debug("Periodic HF pool reconciliation skipped", exc_info=True)
            try:
                await _reconcile_in_flight()
            except Exception:
                _log.debug("Periodic HF in-flight reconciliation skipped", exc_info=True)

    # Round 2 Part 4: once-daily quiet-hour HF calibration sweep (04:15–06:00 Asia/Yangon,
    # primary instance only, gated by `hf_daily_calibration_enabled` and active/queued/boot guards).
    async def _hf_calibration_scheduler():
        import logging

        from app.config import settings as _cal_settings
        from app.services import hf_calibration as _hf_cal

        _log = logging.getLogger("HfCalibrationScheduler")
        if not getattr(_cal_settings, "instance_primary", True):
            return
        db_url = str(getattr(_cal_settings, "database_url", "") or "").lower()
        if not db_url or "sqlite" in db_url:
            return
        while not _SHUTTING_DOWN:
            await asyncio.sleep(60)
            if _SHUTTING_DOWN:
                break
            try:
                await _hf_cal.maybe_run_scheduled_calibration_sweep()
            except Exception:
                _log.warning("HF daily calibration scheduler check failed", exc_info=True)
            try:
                await _hf_cal.maybe_run_rolling_probe_sweep()
            except Exception:
                _log.warning("HF rolling probe scheduler check failed", exc_info=True)

    # GPU Tier Round 4 (§5.3): RunPod balance + /health guard loop (every 300 s,
    # primary instance only, duplicate-loop-safe via aj_gpu:state.last_check_ts + jitter).
    async def gpu_guard_loop():
        import logging
        import random

        from app.config import settings as _gpu_settings
        from app.services import gpu_runpod as _gpu_mod

        _log = logging.getLogger("GpuGuardLoop")
        if not getattr(_gpu_settings, "instance_primary", True):
            _log.info("Secondary instance (INSTANCE_PRIMARY=0): GPU guard loop disabled.")
            return
        db_url = str(getattr(_gpu_settings, "database_url", "") or "").lower()
        if not db_url or "sqlite" in db_url:
            return
        # Initial jitter so a multi-process deploy stagger never collides on tick 0.
        await asyncio.sleep(random.uniform(1.0, 5.0))
        while not _SHUTTING_DOWN:
            try:
                if _gpu_mod.gpu_configured():
                    await _gpu_mod.run_gpu_guard_tick()
                if _gpu_mod.reserve_env_configured():
                    await _gpu_mod.run_reserve_guard_tick()
            except Exception:
                _log.warning("GPU guard loop cycle failed", exc_info=True)
            interval = _gpu_mod.balance_check_interval_s()
            await asyncio.sleep(interval + random.uniform(0.0, 5.0))

    # Free Clone GPU Batch Overflow dispatcher (60 s sweep, primary-only, default OFF).
    # Dedicated loop decoupled from run_worker_loop so paid jobs are never blocked.
    async def _free_gpu_batch_loop():
        import logging
        import random

        from app.config import settings as _fg_settings
        from app.services import free_gpu_batch as _fg_batch

        _log = logging.getLogger("FreeGpuBatchLoop")
        if not getattr(_fg_settings, "instance_primary", True):
            _log.info("Secondary instance (INSTANCE_PRIMARY=0): free GPU batch loop disabled.")
            return
        await asyncio.sleep(random.uniform(2.0, 6.0))
        while not _SHUTTING_DOWN:
            try:
                _bot = None
                try:
                    if getattr(_fg_settings, "bot_token", ""):
                        from aiogram.client.default import DefaultBotProperties
                        from aiogram.enums import ParseMode
                        from app.services.telegram_bot_factory import create_telegram_bot as _create_fg_bot

                        _bot = _create_fg_bot(
                            token=getattr(_fg_settings, "bot" + "_token"),
                            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
                        )
                except Exception:
                    _bot = None
                try:
                    await _fg_batch.sweep_free_gpu_queue(bot=_bot)
                finally:
                    if _bot is not None:
                        try:
                            await _bot.session.close()
                        except Exception:
                            pass
            except Exception:
                _log.warning("Free GPU batch dispatcher cycle failed", exc_info=True)
            await asyncio.sleep(_fg_batch.FREE_GPU_SWEEP_INTERVAL_S)

    cleanup_task = asyncio.create_task(_periodic_cleanup())
    recap_worker_task = asyncio.create_task(_recap_queue_worker())
    voice_choice_task = asyncio.create_task(_voice_choice_resumer())
    hf_reconciler_task = asyncio.create_task(_hf_pool_reconciler())
    hf_calibration_task = asyncio.create_task(_hf_calibration_scheduler())
    gpu_guard_task = asyncio.create_task(gpu_guard_loop())
    free_gpu_batch_task = asyncio.create_task(_free_gpu_batch_loop())

    # Telegram webhook registration when in webhook mode and bot attached
    try:
        from app.webapp.telegram_webhook import schedule_webhook_registration
        schedule_webhook_registration()
    except Exception as hook_err:
        import logging
        logging.getLogger(__name__).warning("Telegram webhook registration startup error: %s", hook_err)

    yield

    _SHUTTING_DOWN = True
    try:
        try:
            from app.webapp.telegram_webhook import cancel_webhook_registration
            cancel_webhook_registration()
        except Exception:
            pass

        # Webhook mode acks updates with 200 and processes them in
        # background tasks; give in-flight updates a bounded chance to
        # finish before the loop tears down, or an update accepted just
        # before a deploy/restart would be silently lost even though
        # Telegram already recorded it as delivered (hunt #6). The helper
        # existed but was never wired into shutdown.
        try:
            from app.webapp.telegram_webhook import drain_background_tasks
            await drain_background_tasks()
        except Exception:
            pass

        cleanup_task.cancel()
        recap_worker_task.cancel()
        voice_choice_task.cancel()
        hf_reconciler_task.cancel()
        hf_calibration_task.cancel()
        gpu_guard_task.cancel()
        free_gpu_batch_task.cancel()

        try:
            from app.services.key_rotation import flush_all_persistence
            flush_all_persistence()
        except Exception:
            pass
    finally:
        _SHUTTING_DOWN = False


webapp_app = FastAPI(
    title="Voice Clone Pro & Recap Studio Mini App",
    description="Unified Telegram Mini App for Voice Cloning and AI Movie Recap Generation",
    version="2.0.0",
    lifespan=lifespan,
    # Batch AJ (L8): the interactive docs + raw schema were publicly
    # served — a free map of every admin route for an attacker. The
    # Mini App never uses them; operators have the codebase.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# CORS Middleware for Telegram Webview compatibility.
# Only Telegram WebApp origins are allowed. Never restore allow_origins=["*"]
# together with allow_credentials=True: that combination let any website
# call the Mini App API with the browser's credentials.
TELEGRAM_WEBAPP_ORIGINS = [
    "https://web.telegram.org",
    "https://telegram.org",
    "https://t.me",
]
webapp_app.add_middleware(
    CORSMiddleware,
    allow_origins=TELEGRAM_WEBAPP_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "X-Telegram-Init-Data"],
)

# Rate limiting + upload-size gating for selected POST endpoints only.
# GET/status polling is deliberately not limited (see rate_limit.py).
webapp_app.add_middleware(RateLimitMiddleware)

# Batch AJ (H3): byte-counting cap for chunked upload bodies, which
# carry no Content-Length for the gate above to check.
from app.webapp.rate_limit import ChunkedUploadCapMiddleware

webapp_app.add_middleware(ChunkedUploadCapMiddleware)

# Mount REST API
webapp_app.include_router(api_router)

# Static files path
STATIC_DIR = Path(__file__).parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
(STATIC_DIR / "css").mkdir(parents=True, exist_ok=True)
(STATIC_DIR / "js").mkdir(parents=True, exist_ok=True)

# Mount static assets
webapp_app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Telegram Bot Webhook Intake Endpoint
from app.webapp.telegram_webhook import (
    get_webhook_path,
    telegram_webhook_endpoint,
)

@webapp_app.post(get_webhook_path())
async def telegram_webhook(request: Request):
    """Telegram webhook intake endpoint for incoming bot updates."""
    return await telegram_webhook_endpoint(request)


async def telegram_webhook_path_dispatch(request: Request, call_next):
    """Dynamic path dispatcher for Telegram webhook requests.

    Only intercepts while a bot is actually attached for webhook mode
    in this process (hunt #6): otherwise the request falls through to
    normal routing (which reaches the same endpoint via the route
    registered above), so a misconfigured BOT_WEBHOOK_PATH can never
    hijack a Mini App API route in a process that is not serving
    webhooks.
    """
    if request.method == "POST":
        current_path = get_webhook_path()
        if request.url.path == current_path:
            from app.webapp.telegram_webhook import is_webhook_active

            if is_webhook_active():
                return await telegram_webhook_endpoint(request)
    return await call_next(request)


def _compute_spa_cache_headers(path: str, query: str) -> dict[str, str]:
    headers: dict[str, str] = {"X-Content-Type-Options": "nosniff"}
    if path == "/":
        headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        headers["Pragma"] = "no-cache"
        headers["Expires"] = "0"
    elif path.startswith("/static/"):
        if "v=" in query:
            headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif path.startswith(("/static/fonts/", "/static/audio/")):
            headers["Cache-Control"] = "public, max-age=604800"
        else:
            headers["Cache-Control"] = "no-cache"
    return headers


async def add_no_cache_headers(request: Request, call_next):
    """Cache policy for the SPA (hunt F14)."""
    if request.url.path.startswith("/static/audio/references/"):
        from fastapi.responses import JSONResponse

        return JSONResponse({"detail": "Not found"}, status_code=404)
    response = await call_next(request)
    query = str(getattr(request.url, "query", "") or "")
    for hdr_k, hdr_v in _compute_spa_cache_headers(request.url.path, query).items():
        response.headers[hdr_k] = hdr_v
    return response


class TelegramWebhookPathDispatchMiddleware:
    """Pure ASGI Telegram webhook path dispatcher (avoids BaseHTTPMiddleware disconnect RuntimeError)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("method") == "POST" and scope.get("path") == get_webhook_path():
            from app.webapp.telegram_webhook import is_webhook_active

            if is_webhook_active():
                req = Request(scope, receive=receive)
                resp = await telegram_webhook_endpoint(req)
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


class NoCacheHeadersMiddleware:
    """Pure ASGI SPA cache-control & static reference guard middleware (C5-b)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if path.startswith("/static/audio/references/"):
            from fastapi.responses import JSONResponse

            resp = JSONResponse({"detail": "Not found"}, status_code=404)
            await resp(scope, receive, send)
            return
        raw_qs = scope.get("query_string") or b""
        query = raw_qs.decode("latin-1", errors="ignore") if isinstance(raw_qs, (bytes, bytearray)) else str(raw_qs)
        extra_headers = _compute_spa_cache_headers(path, query)

        async def _send_with_headers(message):
            if message.get("type") == "http.response.start":
                from starlette.datastructures import MutableHeaders

                hdrs = MutableHeaders(scope=message)
                for hdr_k, hdr_v in extra_headers.items():
                    hdrs[hdr_k] = hdr_v
            await send(message)

        await self.app(scope, receive, _send_with_headers)


webapp_app.add_middleware(TelegramWebhookPathDispatchMiddleware)
webapp_app.add_middleware(NoCacheHeadersMiddleware)


# Bandwidth & Anti-Flood Shield: SmartGZip (HTML/JS/CSS/JSON/SVG only — never
# touches video/audio/image/206 Range streams) wrapped by StaticFloodShield
# outermost so flood bursts and invalid CF_ORIGIN_SECRET requests get tiny
# 429/403 responses before touching GZip, StaticFiles, or FastAPI routing.
from app.webapp.rate_limit import SmartGZipMiddleware, StaticFloodShieldMiddleware

webapp_app.add_middleware(SmartGZipMiddleware, minimum_size=500)
webapp_app.add_middleware(StaticFloodShieldMiddleware)


_STATIC_ASSET_TAG: str | None = None


def _get_static_asset_cache_tag() -> str:
    """Compute a deterministic content-hash cache token for immutable static assets."""
    global _STATIC_ASSET_TAG
    if _STATIC_ASSET_TAG is not None:
        return _STATIC_ASSET_TAG
    h = hashlib.sha256()
    for rel in (
        "css/style.css",
        "css/monolith.css",
        "js/i18n.js",
        "js/app.js",
        "js/admin.js",
        "img/brand-logo.svg",
    ):
        p = STATIC_DIR / rel
        if p.is_file():
            h.update(p.read_bytes())
    _STATIC_ASSET_TAG = f"20261123_{h.hexdigest()[:10]}"
    return _STATIC_ASSET_TAG


@webapp_app.get("/")
async def serve_index():
    """Serve the Mini App main SPA interface with strict anti-caching headers."""
    index_file = STATIC_DIR / "index.html"
    if index_file.is_file():
        tag = _get_static_asset_cache_tag()
        html = index_file.read_text(encoding="utf-8").replace(
            "?v=20261129_admin_r4b",
            f"?v={tag}",
        )
        monolith_css = STATIC_DIR / "css" / "monolith.css"
        if monolith_css.is_file() and "/static/css/monolith.css" not in html:
            style_link = f'<link rel="stylesheet" href="/static/css/style.css?v={tag}">'
            mono_link = f'{style_link}\n    <link rel="stylesheet" href="/static/css/monolith.css?m={tag}&v={tag}">'
            if style_link in html:
                html = html.replace(style_link, mono_link, 1)
            else:
                html = html.replace("</head>", f'    <link rel="stylesheet" href="/static/css/monolith.css?m={tag}&v={tag}">\n</head>', 1)
        return HTMLResponse(
            html,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )
    return {"message": "Voice Clone Studio Mini App API is running."}


@webapp_app.get("/health")
async def health_check():
    """Batch AJ (L2): health must reflect the DATABASE, not just the
    process — the old static {"status": "ok"} meant health-based
    recovery could never notice a dead DB. A bounded SELECT 1; any
    failure (or a 3 s timeout) answers 503."""
    import asyncio as _asyncio

    from fastapi.responses import JSONResponse
    from sqlalchemy import text as _text

    try:
        from app.db.session import AsyncSessionLocal

        async def _ping():
            async with AsyncSessionLocal() as session:
                await session.execute(_text("SELECT 1"))

        await _asyncio.wait_for(_ping(), timeout=3.0)
    except Exception:
        return JSONResponse(
            status_code=503,
            content={"status": "db_unavailable", "app": "Voice Clone Pro & Recap Studio"},
        )
    from app.services.telegram_bot_factory import get_local_bot_api_status

    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "app": "Voice Clone Pro & Recap Studio",
            "local_bot_api": get_local_bot_api_status(),
        },
    )
