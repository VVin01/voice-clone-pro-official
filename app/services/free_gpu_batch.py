"""Free Clone GPU Batch Overflow — Pipelined Serial Batch Dispatcher (Round 2, 2026-12-02).

Dedicated primary-only dispatcher (`_free_gpu_batch_loop` in `app/webapp/server.py`).
NEVER runs inside `run_worker_loop` and NEVER places free jobs in `JobStatus.QUEUED`.

Execution guarantees:
1. Dispatch Model v2 (Owner Addendum 2):
   - Full batch: `queue_len >= free_gpu_batch_size` (default 10), OR
   - Backstop: `oldest_wait_s >= free_gpu_backstop_wait_s` (2 h) AND
     `queue_len >= free_gpu_backstop_min_jobs` (5), OR
   - Manual flush: `free_gpu_flush_requested_at > 0` (dispatches >=1, cleared when consumed).
   - Below `backstop_min_jobs` without manual flush: jobs keep waiting (no TTL expiry).
2. Pre-dispatch guards: enabled -> not paused -> configured -> breaker -> balance floor
   -> batches/day cap -> budget projection trim-to-fit -> paid priority + 30 s quiet window
   -> RunPod `/health` idle/non-throttled.
3. Single warm RunPod worker amortization:
   - Phase 1: CPU pre-stage ALL selected jobs' slice plans & reference payloads BEFORE waking RunPod.
   - Phase 2: Strict concurrency = 1 slice stream across all jobs on ONE `RunPodClient`,
     with a `<5 ms` between-slice paid-priority yield check and kill-switch re-check.
   - Phase 3: Asynchronous local finalization (`asyncio.create_task`) after each job's last
     slice so ffmpeg mastering + Telegram upload NEVER stall the GPU stream past `idleTimeout`.
4. Mid-batch isolation & failure policy:
   - Job-scoped errors (`GpuJobError`, `GpuEmptyResultError`, user cancel): fail/cancel ONLY
     that job and continue the warm worker immediately onto the next job.
   - Provider errors (`GpuUnavailableError`): checkpoint finished slices; 1 transient retry
     max (`gpu_attempts: 0 -> 1`), else terminal `FAILED` (0 extra deduction, never returns
     to HF park); untouched remaining batch jobs return to `WAITING_CHOICE`.
   - Paid job arrives or kill-switch flips OFF mid-batch: finish current slice, checkpoint
     completed slices, return current + remaining jobs to `WAITING_CHOICE` (state preserved).
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.session import AsyncSessionLocal
from app.models.enums import JobStatus, JobType, VoiceModelStatus, VoiceModelType
from app.models.schema import Job, User, VoiceModel, utc_now
from app.services import billing as _billing
from app.services import clone_prosody as _cp
from app.services import free_gpu_overflow as _free_gpu
from app.services import gpu_runpod as _gpu_mod
from app.services import voice_choice as _vc
from app.services.audio import concat_wav_files, get_output_filename, get_wav_duration_seconds
from app.services.download_names import (
    branded_download_filename,
    resolve_job_custom_voice_name,
    short_job_code,
    voice_filename_label,
)
from app.services.dynamic_settings import (
    refresh_dynamic_settings_if_changed,
    set_dynamic_setting,
)
from app.services.i18n import t
from app.services.number_words import normalize_numbers_for_speech
from app.services.queue import count_active_paid_gpu_jobs, has_queued_paid_job
from app.services.speed import DEFAULT_SPEED, resolve_speed_tempo
from app.services.voice_chunking import plan_session_slices
from app.services.voxcpm_engine import (
    DEFAULT_BURMESE_CONTROL,
    DEFAULT_CLONE_FIDELITY_CONTROL,
    VoxCPMEngine,
    is_voxcpm_reference_only_mode_enabled,
    master_voxcpm_audio,
)

logger = logging.getLogger(__name__)

FREE_GPU_SWEEP_INTERVAL_S = 60.0
import weakref as _weakref

_BATCH_DISPATCH_LOCKS: "_weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = _weakref.WeakKeyDictionary()
_BATCH_DB_LOCKS: "_weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = _weakref.WeakKeyDictionary()


def _get_db_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lk = _BATCH_DB_LOCKS.get(loop)
    if lk is None:
        lk = asyncio.Lock()
        _BATCH_DB_LOCKS[loop] = lk
    return lk


# GpuUnavailableError kinds that are non-retryable for a free batch job
_NON_RETRYABLE_GPU_KINDS = frozenset(
    {
        "submit_insufficient_funds",
        "submit_unauthorized",
        "submit_forbidden",
        "balance_zero",
        "reference_too_large",
    }
)


def _get_dispatch_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lk = _BATCH_DISPATCH_LOCKS.get(loop)
    if lk is None:
        lk = asyncio.Lock()
        _BATCH_DISPATCH_LOCKS[loop] = lk
    return lk


@dataclass
class _StagedFreeGpuJob:
    job_id: str
    user_id: int
    chat_id: int
    status_message_id: Optional[int]
    lang: str
    auto_deliver: bool
    input_text: str
    clean_text: str
    speed_preset: str
    preset_voice: Optional[str]
    gender_preset: str
    edge_voice: Optional[str]
    source_audio_path: Optional[str]
    model_name: str
    display_name: str
    voice_choice_state: dict[str, Any]
    batch_id: str
    temp_dir: Path
    ckpt_dir: Path
    slices: list[str]
    completed_slice_paths: dict[int, Path] = field(default_factory=dict)  # 1-indexed -> temp wav
    control_instruction: str = ""
    prompt_text: str = ""
    use_prompt_text: bool = False
    ref_payload: Optional[dict[str, Any]] = None
    reference_trimmed: bool = False
    active_ref_wav: Optional[Path] = None
    active_ref_secs: float = 0.0
    gpu_attempts: int = 0
    exec_s_total: float = 0.0
    cold_s_total: float = 0.0
    reported_s_total: float = 0.0
    cost_usd_total: float = 0.0
    slice_calls_made: int = 0
    slices_completed_on_gpu: int = 0


def _persist_staged_checkpoint(staged: _StagedFreeGpuJob, done_slices: int) -> None:
    """Persist slice checkpoint manifest under `storage/dp_refs/<job_id>/`."""
    try:
        staged.ckpt_dir.mkdir(parents=True, exist_ok=True)
        ckpt_ref = staged.ckpt_dir / "active_ref.wav"
        if (
            staged.active_ref_wav is not None
            and staged.active_ref_wav.is_file()
            and staged.active_ref_wav.resolve() != ckpt_ref.resolve()
        ):
            shutil.copy2(staged.active_ref_wav, ckpt_ref)
        ordered_status = [
            {
                "index": i,
                "completed": i in staged.completed_slice_paths,
                "fell_back": False,
                "sub_chunks": [],
            }
            for i in range(1, len(staged.slices) + 1)
        ]
        payload = {
            "job_id": staged.job_id,
            "text": staged.clean_text,
            "session_mode": True,
            "session_slices": list(staged.slices),
            "slice_status": ordered_status,
            "completed_units": int(done_slices),
            "total_units": max(1, len(staged.slices)),
            "session_fallback_used": False,
            "pinned_space": None,
            "space_family_switched": False,
            "reference_transcript": staged.prompt_text,
            "active_ref_secs": round(float(staged.active_ref_secs or 0.0), 3),
        }
        (staged.ckpt_dir / "manifest.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        logger.debug("free_gpu_batch: checkpoint write failed for %s", staged.job_id, exc_info=True)


async def _return_job_to_gpu_queue(
    session_maker,
    staged: _StagedFreeGpuJob,
    *,
    increment_attempts: bool = False,
) -> None:
    """Flip a `RUNNING` free-batch job back to `WAITING_CHOICE` with `gpu_overflow` intact."""
    done_u = len(staged.completed_slice_paths)
    _persist_staged_checkpoint(staged, done_u)
    vc_st = dict(staged.voice_choice_state)
    ov = dict(_free_gpu.get_gpu_overflow_meta(vc_st) or _free_gpu.build_gpu_overflow_meta("free_park_resume_cap"))
    ov["state"] = _free_gpu.OVERFLOW_STATE_QUEUED
    ov["batch_id"] = None
    if increment_attempts:
        ov["gpu_attempts"] = int(ov.get("gpu_attempts") or 0) + 1
    vc_st["gpu_overflow"] = ov
    vc_st["completed_units"] = done_u
    vc_st["total_units"] = max(1, len(staged.slices))

    async with _get_db_lock():
        async with session_maker() as session:
            await session.execute(
                update(Job)
                .where(Job.id == staged.job_id, Job.status == JobStatus.RUNNING.value)
                .values(
                    status=JobStatus.WAITING_CHOICE.value,
                    voice_choice_state=_vc.dump_choice_state(vc_st),
                    gpu_route_state=None,
                )
                .execution_options(synchronize_session=False)
            )
            await session.commit()
    shutil.rmtree(staged.temp_dir, ignore_errors=True)


async def _fail_free_gpu_job_terminal(
    session_maker,
    staged: _StagedFreeGpuJob,
    *,
    exc: BaseException,
    bot=None,
    record_partial_telemetry: bool = True,
) -> None:
    """Terminal `FAILED` for a free-batch job: 0 extra deduction, release reservation, clean dp_refs."""
    from app.worker import (
        _user_facing_worker_error,
        build_voice_failure_message,
        safe_edit_status,
    )

    user_error = _user_facing_worker_error(exc, staged.lang)
    async with _get_db_lock(), session_maker() as session:
        job = await session.get(Job, staged.job_id)
        if job is None:
            return
        if job.status == JobStatus.CANCELLED.value:
            if not settings.is_admin(staged.user_id):
                res_ref = await _billing.refund_or_release_job(
                    session, staged.user_id, staged.job_id, reason="USER_CANCELLED"
                )
                if not res_ref.get("found"):
                    from app.services.ledger import refund_job_seconds

                    await refund_job_seconds(session, staged.user_id, staged.job_id)
            await session.commit()
            shutil.rmtree(staged.temp_dir, ignore_errors=True)
            _vc.cleanup_clone_park_artifacts(staged.job_id, staged.source_audio_path)
            return

        if record_partial_telemetry and staged.cost_usd_total > 0.0:
            await _billing.record_cost_telemetry(
                session,
                job_id=staged.job_id,
                user_id=staged.user_id,
                provider=_free_gpu.FREE_GPU_PROVIDER,
                model_name=staged.model_name,
                requests_count=max(1, staged.slice_calls_made),
                audio_seconds=0.0,
                runtime_seconds=round(staged.exec_s_total + staged.cold_s_total, 3),
                usd_override=round(staged.cost_usd_total, 6),
                cost_basis=_free_gpu.FREE_GPU_COST_BASIS,
            )

        res = await session.execute(
            update(Job)
            .where(Job.id == staged.job_id, Job.status == JobStatus.RUNNING.value)
            .values(
                status=JobStatus.FAILED.value,
                error_message=user_error,
                finished_at=utc_now(),
            )
            .execution_options(synchronize_session=False)
        )
        if res.rowcount == 1 and not settings.is_admin(staged.user_id):
            rel = await _billing.refund_or_release_job(
                session, staged.user_id, staged.job_id, reason="JOB_FAILED"
            )
            if not rel.get("found"):
                from app.services.ledger import refund_job_seconds

                await refund_job_seconds(session, staged.user_id, staged.job_id)
        await session.commit()

    _free_gpu.record_free_job_failed()
    shutil.rmtree(staged.temp_dir, ignore_errors=True)
    _vc.cleanup_clone_park_artifacts(staged.job_id, staged.source_audio_path)

    if bot is not None:
        fail_msg = build_voice_failure_message(
            staged.lang,
            job_id=staged.job_id,
            reason=user_error,
            refunded=not settings.is_admin(staged.user_id),
        )
        target_mid = staged.status_message_id or staged.voice_choice_state.get("prompt_message_id")
        target_cid = staged.chat_id or staged.voice_choice_state.get("prompt_chat_id") or staged.user_id
        if target_mid:
            await safe_edit_status(bot, target_cid, target_mid, fail_msg)
        else:
            try:
                await bot.send_message(target_cid, fail_msg, parse_mode="HTML")
            except Exception:
                pass


async def _handle_cancelled_free_gpu_job(session_maker, staged: _StagedFreeGpuJob) -> None:
    async with _get_db_lock(), session_maker() as session:
        if not settings.is_admin(staged.user_id):
            rel = await _billing.refund_or_release_job(
                session, staged.user_id, staged.job_id, reason="USER_CANCELLED"
            )
            if not rel.get("found"):
                from app.services.ledger import refund_job_seconds

                await refund_job_seconds(session, staged.user_id, staged.job_id)
        if staged.cost_usd_total > 0.0:
            await _billing.record_cost_telemetry(
                session,
                job_id=staged.job_id,
                user_id=staged.user_id,
                provider=_free_gpu.FREE_GPU_PROVIDER,
                model_name=staged.model_name,
                requests_count=max(1, staged.slice_calls_made),
                audio_seconds=0.0,
                runtime_seconds=round(staged.exec_s_total + staged.cold_s_total, 3),
                usd_override=round(staged.cost_usd_total, 6),
                cost_basis=_free_gpu.FREE_GPU_COST_BASIS,
            )
        await session.commit()
    shutil.rmtree(staged.temp_dir, ignore_errors=True)
    _vc.cleanup_clone_park_artifacts(staged.job_id, staged.source_audio_path)


async def _finalize_completed_free_gpu_job(
    staged: _StagedFreeGpuJob,
    *,
    bot=None,
    session_maker=None,
) -> bool:
    """Phase 3 async local finalizer: stitch, master, settle reservation, record telemetry & deliver.

    Runs concurrently via `asyncio.create_task` after a job's last RunPod slice completes so
    local ffmpeg mastering and Telegram delivery NEVER introduce a gap in the GPU slice stream.
    """
    from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

    from app.worker import (
        _effective_telegram_send_limit_bytes,
        _end_clean_readonly_txn,
        _implausible_audio_reason,
        _voice_job_cancelled,
        _voice_retention_hours,
        build_voice_completion_keyboard,
        build_voice_completion_message,
        build_voice_direct_caption,
        safe_edit_status,
        sync_output_to_cloud,
    )

    maker = session_maker or AsyncSessionLocal
    out_name = f"voxcpm_{staged.preset_voice}" if staged.preset_voice else staged.model_name
    out_filename = get_output_filename(out_name)
    converted_wav_path = staged.temp_dir / out_filename
    stitched_wav = staged.temp_dir / f"{converted_wav_path.stem}.stitched_raw.wav"

    try:
        ordered_parts = [staged.completed_slice_paths[i] for i in range(1, len(staged.slices) + 1)]
        speed_tempo = resolve_speed_tempo(staged.speed_preset)

        def _assemble_and_master() -> int:
            if len(ordered_parts) == 1:
                master_voxcpm_audio(
                    ordered_parts[0],
                    converted_wav_path,
                    speed=staged.speed_preset,
                    preset_voice=staged.preset_voice,
                )
            else:
                b_specs = _cp.classify_chunk_boundaries(
                    staged.clean_text, staged.slices, speed_tempo=speed_tempo
                )
                slice_pauses = [b.pause_sec for b in b_specs]
                try:
                    concat_wav_files(
                        ordered_parts,
                        stitched_wav,
                        boundary_pause_sec=_cp.CLONE_BOUNDARY_PAUSE_SEC,
                        boundary_pauses_sec=slice_pauses,
                    )
                except TypeError:
                    concat_wav_files(ordered_parts, stitched_wav)
                master_voxcpm_audio(
                    stitched_wav,
                    converted_wav_path,
                    speed=staged.speed_preset,
                    preset_voice=staged.preset_voice,
                )
            return int(get_wav_duration_seconds(converted_wav_path))

        duration_seconds = await asyncio.to_thread(_assemble_and_master)

        implausible = _implausible_audio_reason(
            staged.clean_text, duration_seconds, staged.speed_preset
        )
        if implausible:
            raise RuntimeError(implausible)

        async with _get_db_lock(), maker() as session:
            job = await session.get(Job, staged.job_id)
            if job is None:
                return False

            if await _voice_job_cancelled(session, job):
                if not settings.is_admin(job.user_id):
                    await _billing.release_job_reservation(
                        session,
                        job.user_id,
                        staged.job_id,
                        reason="USER_CANCELLED",
                        note="Voice job cancelled before billing",
                    )
                await session.commit()
                return False

            await _end_clean_readonly_txn(session)
            synced = await sync_output_to_cloud(job.id, converted_wav_path)

            settled_voice_sec = duration_seconds
            if not settings.is_admin(job.user_id):
                settle_res = await _billing.settle_job_reservation(
                    session,
                    user_id=job.user_id,
                    job_id=staged.job_id,
                    actual_recap_seconds=0,
                    actual_voice_seconds=duration_seconds,
                    raise_on_voice_shortfall=True,
                    note=f"Voice clone generation ({staged.model_name}, {duration_seconds}s)",
                )
                if settle_res.get("found"):
                    settled_voice_sec = int(settle_res.get("settled_voice_seconds") or 0)
                else:
                    from app.services.ledger import consume_seconds

                    await consume_seconds(
                        session=session,
                        user_id=job.user_id,
                        seconds_to_consume=duration_seconds,
                        job_id=staged.job_id,
                        note=f"Voice clone generation ({staged.model_name}, {duration_seconds}s)",
                    )

            await _billing.record_cost_telemetry(
                session,
                job_id=staged.job_id,
                user_id=job.user_id,
                provider=_free_gpu.FREE_GPU_PROVIDER,
                model_name=staged.model_name,
                requests_count=max(1, staged.slice_calls_made),
                audio_seconds=float(duration_seconds or 0.0),
                runtime_seconds=round(staged.exec_s_total + staged.cold_s_total, 3),
                usd_override=round(staged.cost_usd_total, 6),
                cost_basis=_free_gpu.FREE_GPU_COST_BASIS,
            )

            job.seconds_consumed = settled_voice_sec
            job.voice_audio_seconds = int(duration_seconds or 0)
            job.output_duration_seconds = int(duration_seconds or 0)
            if staged.reference_trimmed:
                job.reference_trimmed = True

            outputs_dir = settings.storage_root / "outputs"
            outputs_dir.mkdir(parents=True, exist_ok=True)
            permanent_wav_path = outputs_dir / f"{job.id}_{out_filename}"
            if converted_wav_path.resolve() != permanent_wav_path.resolve():
                shutil.copy2(converted_wav_path, permanent_wav_path)
            job.result_path = str(permanent_wav_path)
            out_bytes = int(permanent_wav_path.stat().st_size) if permanent_wav_path.is_file() else 0
            job.output_size_bytes = out_bytes

            if synced and out_bytes > 0:
                await _billing.record_cost_telemetry(
                    session,
                    job_id=staged.job_id,
                    user_id=job.user_id,
                    provider="bandwidth",
                    bytes_transferred=out_bytes,
                )

            await session.commit()

            if await _voice_job_cancelled(session, job):
                rel = await _billing.refund_or_release_job(
                    session, job.user_id, staged.job_id, reason="USER_CANCELLED"
                )
                if not rel.get("found"):
                    from app.services.ledger import refund_job_seconds

                    await refund_job_seconds(session, job.user_id, staged.job_id)
                job.result_path = None
                await session.commit()
                return False

            await _end_clean_readonly_txn(session)

            # Ordinary completion delivery (identical to worker.py)
            target_chat_id = staged.chat_id or job.user_id
            target_msg_id = staged.status_message_id or staged.voice_choice_state.get("prompt_message_id")
            if bot and target_chat_id:
                trim_note = t("worker_ref_trim_note", staged.lang) if staged.reference_trimmed else ""
                if staged.auto_deliver:
                    try:
                        audio_src = permanent_wav_path if permanent_wav_path.is_file() else converted_wav_path
                        if audio_src.stat().st_size > _effective_telegram_send_limit_bytes():
                            app_url = settings.mini_app_url
                            kb = InlineKeyboardMarkup(
                                inline_keyboard=[
                                    [
                                        InlineKeyboardButton(
                                            text=t("clone_btn_miniapp_listen", staged.lang),
                                            web_app=WebAppInfo(url=f"{app_url}?tab=tab-voice"),
                                        )
                                    ]
                                ]
                            )
                            await bot.send_message(
                                chat_id=target_chat_id,
                                text=t("clone_audio_too_large_text", staged.lang, job_id=short_job_code(job.id)) + trim_note,
                                reply_markup=kb,
                                parse_mode="HTML",
                            )
                        else:
                            _custom_voice_label = await resolve_job_custom_voice_name(session, job)
                            audio_file = FSInputFile(
                                str(audio_src),
                                filename=branded_download_filename(
                                    "Voice",
                                    Path(audio_src).suffix.lstrip(".") or "wav",
                                    title=voice_filename_label(
                                        staged.preset_voice,
                                        custom_voice_name=_custom_voice_label,
                                    ),
                                    job_id=job.id,
                                ),
                            )
                            caption = build_voice_direct_caption(
                                staged.lang,
                                model_name=staged.display_name,
                                duration_seconds=duration_seconds,
                                job_id=job.id,
                                retention_hours=_voice_retention_hours(),
                                used_fallback=False,
                                reference_trimmed=staged.reference_trimmed,
                            )
                            await bot.send_audio(
                                chat_id=target_chat_id,
                                audio=audio_file,
                                caption=caption,
                                parse_mode="HTML",
                            )
                        if target_msg_id:
                            await safe_edit_status(bot, target_chat_id, target_msg_id, t("status_completed", staged.lang))
                    except Exception:
                        logger.warning("free_gpu_batch: Telegram audio delivery failed for %s", job.id, exc_info=True)
                else:
                    try:
                        kb = build_voice_completion_keyboard(staged.lang, job_id=job.id, app_url=settings.mini_app_url)
                        notify_text = build_voice_completion_message(
                            staged.lang,
                            model_name=staged.display_name,
                            duration_seconds=duration_seconds,
                            job_id=job.id,
                            retention_hours=_voice_retention_hours(),
                            used_fallback=False,
                            reference_trimmed=staged.reference_trimmed,
                        )
                        await bot.send_message(
                            chat_id=target_chat_id,
                            text=notify_text,
                            reply_markup=kb,
                            parse_mode="HTML",
                        )
                    except Exception:
                        logger.warning("free_gpu_batch: completion alert failed for %s", job.id, exc_info=True)
                    if target_msg_id:
                        await safe_edit_status(bot, target_chat_id, target_msg_id, t("status_completed", staged.lang))

            _succ_res = await session.execute(
                update(Job)
                .where(Job.id == staged.job_id, Job.status == JobStatus.RUNNING.value)
                .values(status=JobStatus.SUCCESS.value, finished_at=utc_now())
                .execution_options(synchronize_session=False)
            )
            if _succ_res.rowcount != 1:
                await session.rollback()
                if await _voice_job_cancelled(session, job):
                    if not settings.is_admin(job.user_id):
                        rel = await _billing.refund_or_release_job(
                            session, job.user_id, staged.job_id, reason="USER_CANCELLED"
                        )
                        if not rel.get("found"):
                            from app.services.ledger import refund_job_seconds

                            await refund_job_seconds(session, job.user_id, staged.job_id)
                    job.result_path = None
                    await session.commit()
                    return False
                job.status = JobStatus.SUCCESS.value
                job.finished_at = utc_now()
                await session.commit()
            else:
                await session.commit()

            if bot is not None:
                await _vc.clear_prompt_for_job(bot, job)

        _free_gpu.record_free_gpu_rescue(
            staged.user_id,
            staged.input_text,
            job_id=staged.job_id,
        )
        logger.info(
            "free_gpu_job_summary job=%s user=%s batch_id=%s outcome=completed "
            "slices=%d slice_calls=%d exec_s=%.3f cold_s=%.2f cost_est_usd=%.6f audio_s=%d",
            staged.job_id,
            staged.user_id,
            staged.batch_id,
            len(staged.slices),
            staged.slice_calls_made,
            staged.exec_s_total,
            staged.cold_s_total,
            staged.cost_usd_total,
            duration_seconds,
        )
        return True
    except Exception as exc:
        logger.warning("free_gpu_batch: finalize failed for %s: %s", staged.job_id, exc, exc_info=True)
        await _fail_free_gpu_job_terminal(maker, staged, exc=exc, bot=bot)
        return False
    finally:
        stitched_wav.unlink(missing_ok=True)
        shutil.rmtree(staged.temp_dir, ignore_errors=True)
        _vc.cleanup_clone_park_artifacts(staged.job_id, staged.source_audio_path)


async def _stage_one_job_on_cpu(
    session: AsyncSession,
    job: Job,
    vc_state: dict[str, Any],
    *,
    batch_id: str,
    bot=None,
) -> tuple[Optional[_StagedFreeGpuJob], Optional[BaseException]]:
    """Claim `WAITING_CHOICE -> RUNNING` and pre-stage slice plan & reference payload on CPU."""
    gr_json = _gpu_mod.dump_gpu_route_state(
        {"route": "gpu", "lane": _free_gpu.FREE_BATCH_LANE, "batch_id": batch_id}
    )
    res = await session.execute(
        update(Job)
        .where(Job.id == job.id, Job.status == JobStatus.WAITING_CHOICE.value)
        .values(
            status=JobStatus.RUNNING.value,
            started_at=utc_now(),
            gpu_route_state=gr_json,
        )
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        await session.rollback()
        return None, None
    await session.commit()

    user = await session.get(User, job.user_id)
    lang = getattr(user, "language_code", None) or "my"

    model = await session.get(VoiceModel, job.model_id) if job.model_id else None
    if model is None:
        res_v = await session.execute(
            select(VoiceModel).where(VoiceModel.slug == "voxcpm-cloud-ai")
        )
        model = res_v.scalar_one_or_none()
    model_name = str(getattr(model, "name", None) or "VoxCPM (Cloud AI)")
    display_name = model_name
    preset_voice = getattr(job, "preset_voice", None)
    if preset_voice:
        try:
            from app.services.curated_voices import get_curated_voice

            p_info = get_curated_voice(preset_voice)
            if p_info:
                display_name = str(p_info.get("name_my" if lang == "my" else "name_en") or p_info["id"])
        except Exception:
            pass

    temp_dir = settings.storage_root / "temp" / f"fgb_{job.id}"
    temp_dir.mkdir(parents=True, exist_ok=True)
    ckpt_dir = settings.storage_root / "dp_refs" / str(job.id)
    clean_text = normalize_numbers_for_speech(job.input_text or "မင်္ဂလာပါခင်ဗျာ")
    ov = _free_gpu.get_gpu_overflow_meta(vc_state) or {}

    staged = _StagedFreeGpuJob(
        job_id=str(job.id),
        user_id=int(job.user_id),
        chat_id=int(job.chat_id or job.user_id),
        status_message_id=getattr(job, "status_message_id", None),
        lang=lang,
        auto_deliver=bool(getattr(job, "auto_deliver", False)),
        input_text=str(job.input_text or ""),
        clean_text=clean_text,
        speed_preset=str(job.speed_preset or DEFAULT_SPEED),
        preset_voice=preset_voice,
        gender_preset=str(getattr(job, "gender_preset", "") or ""),
        edge_voice=getattr(job, "edge_voice", None),
        source_audio_path=getattr(job, "source_audio_path", None),
        model_name=model_name,
        display_name=display_name,
        voice_choice_state=dict(vc_state),
        batch_id=batch_id,
        temp_dir=temp_dir,
        ckpt_dir=ckpt_dir,
        slices=[],
        gpu_attempts=int(ov.get("gpu_attempts") or 0),
    )

    try:
        # Transition Bot prompt out of waiting state cleanly (no GPU/RunPod words).
        if bot is not None:
            from app.worker import safe_edit_status

            target_mid = staged.status_message_id or vc_state.get("prompt_message_id")
            target_cid = staged.chat_id or vc_state.get("prompt_chat_id") or staged.user_id
            if target_mid:
                await _vc.clear_choice_buttons(bot, chat_id=target_cid, message_id=target_mid)
                await safe_edit_status(bot, target_cid, target_mid, "🎙️ အသံ ဖန်တီးနေပါသည်…")

        def _prepare_cpu() -> None:
            manifest: dict[str, Any] = {}
            if (ckpt_dir / "manifest.json").is_file():
                try:
                    manifest = json.loads((ckpt_dir / "manifest.json").read_text(encoding="utf-8"))
                except Exception:
                    manifest = {}

            if (
                manifest.get("text") == clean_text
                and manifest.get("session_mode") is True
                and isinstance(manifest.get("session_slices"), list)
                and len(manifest["session_slices"]) >= 1
            ):
                staged.slices = [str(s) for s in manifest["session_slices"]]
            else:
                staged.slices = plan_session_slices(clean_text)

            # Reuse any already-completed raw slices from dp_refs/<job_id>/
            for idx in range(1, len(staged.slices) + 1):
                ckpt_sl = ckpt_dir / f"slice{idx:02d}.wav"
                if ckpt_sl.is_file() and ckpt_sl.stat().st_size > 0:
                    dst = temp_dir / f"slice{idx:02d}.wav"
                    shutil.copy2(ckpt_sl, dst)
                    staged.completed_slice_paths[idx] = dst

            # Resolve reference audio + conditioning parity with worker.py & _synthesize_gpu
            ref_wav: Optional[Path] = None
            if (ckpt_dir / "active_ref.wav").is_file() and (ckpt_dir / "active_ref.wav").stat().st_size > 0:
                ref_wav = ckpt_dir / "active_ref.wav"
                staged.active_ref_secs = float(manifest.get("active_ref_secs") or 0.0)
            elif staged.source_audio_path and not preset_voice:
                p_src = Path(staged.source_audio_path)
                if not p_src.is_file():
                    raise FileNotFoundError(f"Reference audio missing: {staged.source_audio_path}")
                ref_wav = p_src

            control_instruction: Optional[str] = None
            prompt_text = ""
            eff_ref_only = is_voxcpm_reference_only_mode_enabled()

            if preset_voice:
                from app.services.curated_voices import get_curated_voice, get_persona_reference

                p_info = get_curated_voice(preset_voice)
                if p_info:
                    control_instruction = p_info.get("control_instruction")
                if ref_wav is None:
                    p_ref_path, p_ref_text = get_persona_reference(preset_voice)
                    if p_ref_path and Path(p_ref_path).is_file():
                        ref_wav = Path(p_ref_path)
                    if not eff_ref_only and p_ref_text:
                        prompt_text = p_ref_text

            norm_gender = staged.gender_preset.strip().lower()
            is_gender_flip = norm_gender in ("m2f", "f2m")
            is_custom_clone = bool(ref_wav is not None and not preset_voice)
            if is_custom_clone and ref_wav is not None and ref_wav != (ckpt_dir / "active_ref.wav"):
                try:
                    sliced_wav, sliced_secs, _rp = _cp.select_steady_reference_slice(
                        ref_wav, temp_dir, target_sec=_cp.REFERENCE_SLICE_SECONDS
                    )
                    ref_wav = sliced_wav
                    staged.active_ref_secs = float(sliced_secs or 0.0)
                except Exception:
                    pass

            if not control_instruction:
                if is_custom_clone and not is_gender_flip:
                    control_instruction = DEFAULT_CLONE_FIDELITY_CONTROL
                else:
                    is_female = staged.edge_voice == "my-MM-NilarNeural" or norm_gender in ("m2f", "f2f")
                    control_instruction = (
                        "A sweet, gentle, natural Burmese female speaker with soft melodious voice, "
                        "clear feminine tone, warm studio acoustics, and fluent authentic native pronunciation."
                        if is_female
                        else "A clear, natural, emotionally expressive Burmese male speaker with warm tone, "
                        "deep resonance, velvety cadence, and fluent authentic native pronunciation."
                    )

            ref_payload: Optional[dict[str, Any]] = None
            if ref_wav is not None and ref_wav.is_file():
                eng_tmp = VoxCPMEngine(work_dir=temp_dir)
                adapted = eng_tmp._adapt_reference_for_clone(ref_wav)
                staged.reference_trimmed = bool(getattr(eng_tmp, "last_reference_trimmed", False))
                staged.active_ref_wav = adapted
                ref_payload = _gpu_mod.encode_reference_payload(adapted, temp_dir)

            if ref_payload is not None and not preset_voice:
                eff_pt = ""
                use_pt = False
            else:
                eff_pt = "" if eff_ref_only else (prompt_text or "")
                use_pt = bool(eff_pt.strip())

            eff_ctrl = control_instruction or DEFAULT_BURMESE_CONTROL
            if ref_payload and use_pt:
                eff_ctrl = ""
            elif ref_payload and not use_pt and (
                not control_instruction or control_instruction == DEFAULT_BURMESE_CONTROL
            ):
                eff_ctrl = DEFAULT_CLONE_FIDELITY_CONTROL

            staged.ref_payload = ref_payload
            staged.prompt_text = eff_pt
            staged.use_prompt_text = use_pt
            staged.control_instruction = eff_ctrl

        await asyncio.to_thread(_prepare_cpu)
        return staged, None
    except Exception as exc:
        return staged, exc


async def _should_yield_for_paid(session_maker) -> bool:
    """Fast `<5 ms` between-slice check: yield immediately if any paid job arrived."""
    async with _get_db_lock():
        async with session_maker() as session:
            if await has_queued_paid_job(session):
                return True
            if await count_active_paid_gpu_jobs(session) > 0:
                return True
    return False


async def _is_job_cancelled_fresh(session_maker, job_id: str) -> bool:
    async with _get_db_lock():
        async with session_maker() as session:
            res = await session.execute(select(Job.status).where(Job.id == job_id))
            st = res.scalar_one_or_none()
            return st == JobStatus.CANCELLED.value


async def _load_free_gpu_queue(session: AsyncSession) -> list[tuple[Job, dict[str, Any], float]]:
    """Return FIFO list of `(job, vc_state, queued_at)` for queued free GPU overflow jobs."""
    rows = list(
        (
            await session.execute(
                select(Job).where(
                    Job.status == JobStatus.WAITING_CHOICE.value,
                    Job.job_type == JobType.VOICE_CLONE.value,
                )
            )
        )
        .scalars()
        .all()
    )
    items: list[tuple[Job, dict[str, Any], float]] = []
    for row in rows:
        vc_st = _vc.parse_choice_state(getattr(row, "voice_choice_state", None))
        if not _free_gpu.is_free_gpu_queued(vc_st):
            continue
        ov = _free_gpu.get_gpu_overflow_meta(vc_st) or {}
        q_at = float(ov.get("queued_at") or 0.0)
        if q_at <= 0.0:
            c_dt = getattr(row, "created_at", None)
            q_at = c_dt.timestamp() if c_dt is not None else 0.0
        items.append((row, vc_st, q_at))
    items.sort(key=lambda tup: (tup[2], str(tup[0].id)))
    return items


async def sweep_free_gpu_queue(
    bot=None,
    *,
    now: float | None = None,
    client: Optional[_gpu_mod.RunPodClient] = None,
    session_maker=None,
    refresh_settings: bool = True,
    probe_health: bool = True,
) -> dict[str, Any]:
    """One 60 s dispatcher pass for Free Clone GPU Batch Overflow."""
    maker = session_maker or AsyncSessionLocal
    lock = _get_dispatch_lock()
    async with lock:
        ts = time.time() if now is None else float(now)

        async with maker() as session:
            if refresh_settings:
                try:
                    await refresh_dynamic_settings_if_changed(session, min_interval_s=0.0)
                except Exception:
                    logger.debug("free_gpu_batch: settings refresh skipped", exc_info=True)

            queued_items = await _load_free_gpu_queue(session)
            # Defense-in-depth: at most 1 job per user per batch (oldest first)
            dedup_items: list[tuple[Job, dict[str, Any], float]] = []
            seen_users: set[int] = set()
            for j, st, q_at in queued_items:
                uid = int(j.user_id)
                if uid in seen_users:
                    continue
                seen_users.add(uid)
                dedup_items.append((j, st, q_at))

            q_len = len(dedup_items)
            oldest_wait_s = max(0.0, ts - dedup_items[0][2]) if dedup_items else 0.0

            if not _free_gpu.free_gpu_overflow_enabled():
                if q_len > 0:
                    _free_gpu.record_free_block_reason("disabled", now=ts)
                return {"dispatched": False, "reason": "disabled", "queue_depth": q_len}

            if _free_gpu.free_gpu_queue_paused():
                _free_gpu.record_free_block_reason("paused", now=ts)
                return {"dispatched": False, "reason": "paused", "queue_depth": q_len}

            flush_ts = _free_gpu.free_gpu_flush_requested_at()
            flush_requested = flush_ts > 0.0

            if q_len == 0:
                if flush_requested:
                    try:
                        await set_dynamic_setting(session, "free_gpu_flush_requested_at", 0.0)
                        await session.commit()
                    except Exception:
                        setattr(settings, "free_gpu_flush_requested_at", 0.0)
                return {"dispatched": False, "reason": "empty", "queue_depth": 0}

            trig = _free_gpu.check_dispatch_trigger(
                q_len, oldest_wait_s, flush_requested=flush_requested
            )
            if not trig.allowed:
                return {"dispatched": False, "reason": trig.reason, "queue_depth": q_len}

            # Consume & clear one-shot manual flush flag (§5.2)
            if flush_requested:
                try:
                    await set_dynamic_setting(session, "free_gpu_flush_requested_at", 0.0)
                    await session.commit()
                except Exception:
                    setattr(settings, "free_gpu_flush_requested_at", 0.0)

            queued_paid = await has_queued_paid_job(session)
            active_paid_gpu = await count_active_paid_gpu_jobs(session)

        # Pre-dispatch guards (incl. optional RunPod /health check when configured)
        fst = _free_gpu.load_free_state(force=True, now=ts)
        acct = getattr(client, "account", None) if client is not None else _gpu_mod.resolve_reserve_account()
        acct_name = getattr(acct, "name", None) if acct is not None else None
        is_reserve = acct_name == "reserve"
        breaker_scope = "free" if is_reserve else None
        rst = _gpu_mod.load_reserve_state(force=True) if is_reserve else None
        gst = None if is_reserve else _gpu_mod.load_state(force=True)
        wallet_state = rst if is_reserve else gst

        hp: Optional[dict[str, Any]] = None
        if probe_health and not queued_paid and active_paid_gpu == 0:
            probe_cl = client or (
                _gpu_mod.make_client(acct, breaker_scope=breaker_scope) if acct is not None else None
            )
            if probe_cl is not None:
                try:
                    hp = await asyncio.to_thread(probe_cl.health)
                except Exception:
                    hp = None
                finally:
                    if client is None:
                        probe_cl.close()

        g_dec = _free_gpu.check_pre_dispatch_guards(
            free_state=fst,
            gpu_state=gst,
            reserve_state=rst,
            account_name=acct_name,
            now=ts,
            queued_paid=queued_paid,
            active_paid_gpu=active_paid_gpu,
            health=hp,
            configured=True if client is not None else None,
        )
        if not g_dec.allowed:
            _free_gpu.record_free_block_reason(g_dec.reason, now=ts)
            logger.info(
                "free_gpu_guard_event action=blocked reason=%s trigger=%s queue_depth=%d",
                g_dec.reason,
                trig.reason,
                q_len,
            )
            return {"dispatched": False, "reason": g_dec.reason, "queue_depth": q_len}

        # Budget projection trim-to-fit up to batch_size
        batch_cap = _free_gpu.free_gpu_batch_size()
        cand_slice = dedup_items[:batch_cap]
        specs: list[dict[str, Any]] = []
        by_id: dict[str, tuple[Job, dict[str, Any]]] = {}
        for j, st, _q_at in cand_slice:
            jid = str(j.id)
            by_id[jid] = (j, st)
            specs.append(
                {
                    "job_id": jid,
                    "chars": len(j.input_text or ""),
                    "completed_units": int(st.get("completed_units") or 0),
                    "total_units": int(st.get("total_units") or 0),
                }
            )

        bal_est, _fresh = _gpu_mod.balance_estimate(wallet_state, now=ts)
        fitted_specs, proj_usd, trim_reason = _free_gpu.trim_batch_to_budget(
            specs,
            today_spend_usd=float(fst.get("spend_usd") or 0.0),
            daily_budget_usd=_free_gpu.free_gpu_daily_budget_usd(),
            balance_est_usd=bal_est,
            min_balance_usd=_free_gpu.free_gpu_min_balance_usd(),
            k=_gpu_mod.reconcile_k(wallet_state),
            account_name=acct_name,
        )
        if not fitted_specs:
            _free_gpu.record_free_block_reason(trim_reason, now=ts)
            logger.info(
                "free_gpu_guard_event action=blocked reason=%s trigger=%s queue_depth=%d",
                trim_reason,
                trig.reason,
                q_len,
            )
            return {"dispatched": False, "reason": trim_reason, "queue_depth": q_len}

        # Phase 1: Atomically claim and CPU pre-stage ALL fitted jobs before waking RunPod
        batch_id = f"fgb_{uuid.uuid4().hex[:10]}"
        staged_jobs: list[_StagedFreeGpuJob] = []
        async with maker() as stage_sess:
            for spec in fitted_specs:
                jid = spec["job_id"]
                j_row, vc_st = by_id[jid]
                staged, stage_err = await _stage_one_job_on_cpu(
                    stage_sess, j_row, vc_st, batch_id=batch_id, bot=bot
                )
                if staged is None:
                    continue
                if stage_err is not None:
                    await _fail_free_gpu_job_terminal(
                        maker, staged, exc=stage_err, bot=bot, record_partial_telemetry=False
                    )
                    continue
                staged_jobs.append(staged)

        if not staged_jobs:
            return {"dispatched": False, "reason": "nothing_staged", "queue_depth": q_len}

        _free_gpu.record_free_batch_dispatched(now=ts)
        logger.info(
            "free_gpu_batch_event action=started batch_id=%s trigger=%s jobs=%d proj_usd=%.4f",
            batch_id,
            trig.reason,
            len(staged_jobs),
            proj_usd,
        )

        # Phase 2: Pipelined serial slice stream (strict concurrency=1 on ONE RunPodClient)
        own_client = client is None
        rp_client = client or (
            _gpu_mod.make_client(acct, breaker_scope=breaker_scope) if acct is not None else None
        )
        if rp_client is None:
            for stg in staged_jobs:
                await _return_job_to_gpu_queue(maker, stg, increment_attempts=False)
            _free_gpu.record_free_block_reason("not_configured", now=ts)
            return {"dispatched": False, "reason": "not_configured", "queue_depth": q_len}

        batch_seen_cold_workers: set[str] = set()
        finalizer_tasks: list[asyncio.Task] = []
        is_first_batch_slice = True
        jobs_completed = 0
        jobs_failed = 0
        jobs_returned = 0
        batch_stop_reason = "completed"
        batch_exec_s = 0.0
        batch_cold_s = 0.0
        batch_cost_usd = 0.0

        try:
            for j_idx, staged in enumerate(staged_jobs):
                job_aborted_batch = False
                job_failed_only = False
                job_cancelled = False

                for sl_idx, slice_text in enumerate(staged.slices, 1):
                    if sl_idx in staged.completed_slice_paths:
                        continue

                    # Refresh settings cheaply so mid-flight kill-switch / pause takes effect
                    if refresh_settings:
                        try:
                            async with maker() as r_sess:
                                await refresh_dynamic_settings_if_changed(r_sess, min_interval_s=0.0)
                        except Exception:
                            pass

                    # Kill-switch OFF or Queue Paused mid-flight: stop at slice boundary, preserve state!
                    if not _free_gpu.free_gpu_overflow_enabled() or _free_gpu.free_gpu_queue_paused():
                        stop_r = "disabled" if not _free_gpu.free_gpu_overflow_enabled() else "paused"
                        _free_gpu.record_free_block_reason(stop_r)
                        batch_stop_reason = stop_r
                        for rem_stg in staged_jobs[j_idx:]:
                            await _return_job_to_gpu_queue(maker, rem_stg, increment_attempts=False)
                            jobs_returned += 1
                        job_aborted_batch = True
                        break

                    # Between-slice paid-priority yield check (§2.2, §4 Round 2, §7 #11)
                    if await _should_yield_for_paid(maker):
                        _free_gpu.record_free_block_reason("paid_priority")
                        batch_stop_reason = "yielded_to_paid"
                        logger.info(
                            "free_gpu_batch_event action=yielded_to_paid batch_id=%s at_job=%s slice=%d/%d",
                            batch_id,
                            staged.job_id,
                            sl_idx,
                            len(staged.slices),
                        )
                        for rem_stg in staged_jobs[j_idx:]:
                            await _return_job_to_gpu_queue(maker, rem_stg, increment_attempts=False)
                            jobs_returned += 1
                        job_aborted_batch = True
                        break

                    if await _is_job_cancelled_fresh(maker, staged.job_id):
                        await _handle_cancelled_free_gpu_job(maker, staged)
                        job_cancelled = True
                        break

                    payload: dict[str, Any] = {
                        "op": "synth",
                        "text": slice_text,
                        "control_instruction": staged.control_instruction,
                        "cfg_value": 2.0,
                        "do_normalize": True,
                        "use_prompt_text": staged.use_prompt_text,
                        "prompt_text": staged.prompt_text,
                        "reference": staged.ref_payload,
                    }
                    q_limit_s = (
                        _gpu_mod.cold_allowance_s()
                        if is_first_batch_slice
                        else _gpu_mod.later_slice_queue_wait_s()
                    )
                    exec_timeout_s = _gpu_mod.slice_timeout_s()

                    loop = asyncio.get_running_loop()

                    def _cancel_chk(jid_c: str = staged.job_id) -> bool:
                        try:
                            fut = asyncio.run_coroutine_threadsafe(
                                _is_job_cancelled_fresh(maker, jid_c), loop
                            )
                            return bool(fut.result(timeout=2.0))
                        except Exception:
                            return False

                    staged.slice_calls_made += 1
                    try:
                        sl_res = await asyncio.to_thread(
                            rp_client.run_slice,
                            payload,
                            queue_limit_s=q_limit_s,
                            execution_timeout_s=exec_timeout_s,
                            cancel_check=_cancel_chk,
                        )
                        is_first_batch_slice = False

                        raw_slice_path = staged.temp_dir / f"slice{sl_idx:02d}.wav"
                        audio_b64 = str(sl_res.output.get("audio_b64") or "")
                        expected_sha = str(sl_res.output.get("pcm16_sha256") or "").strip() or None
                        sr_hint = int(sl_res.output.get("sample_rate") or 48000)

                        await asyncio.to_thread(
                            _gpu_mod.decode_audio_to_wav,
                            audio_b64,
                            raw_slice_path,
                            sample_rate=sr_hint,
                            expected_pcm16_sha256=expected_sha,
                        )
                        if not raw_slice_path.is_file() or raw_slice_path.stat().st_size <= 1000:
                            raise _gpu_mod.GpuEmptyResultError("empty slice wav")

                        # Persist slice checkpoint immediately
                        staged.ckpt_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(raw_slice_path, staged.ckpt_dir / f"slice{sl_idx:02d}.wav")
                        staged.completed_slice_paths[sl_idx] = raw_slice_path
                        staged.slices_completed_on_gpu += 1
                        _persist_staged_checkpoint(staged, len(staged.completed_slice_paths))

                        # Cold-start dedup across the batch + mandatory record_spend(provider="runpod_free")
                        reported_gpu_s = max(0.0, float(sl_res.output.get("gpu_seconds_used") or 0.0))
                        raw_cold_s = max(0.0, float(sl_res.output.get("cold_start_s") or 0.0))
                        worker_id = str(sl_res.output.get("worker_id") or "")
                        attr_cold_s = 0.0
                        if raw_cold_s > 0.0:
                            wk_key = worker_id or "__anon_batch_first__"
                            if wk_key not in batch_seen_cold_workers:
                                batch_seen_cold_workers.add(wk_key)
                                attr_cold_s = raw_cold_s

                        slice_cost_usd = _gpu_mod.job_cost_estimate_usd(
                            sl_res.execution_s, attr_cold_s, state=wallet_state
                        )
                        rp_acct = getattr(rp_client, "account", None)
                        rp_acct_name = (
                            getattr(rp_acct, "name", None) if rp_acct is not None else acct_name
                        )
                        _gpu_mod.record_spend(
                            slice_cost_usd,
                            provider=_free_gpu.FREE_GPU_PROVIDER,
                            gpu_s=sl_res.execution_s,
                            cold_s=attr_cold_s,
                            account_name=rp_acct_name,
                        )

                        staged.exec_s_total = round(staged.exec_s_total + sl_res.execution_s, 3)
                        staged.cold_s_total = round(staged.cold_s_total + attr_cold_s, 3)
                        staged.reported_s_total = round(staged.reported_s_total + reported_gpu_s, 3)
                        staged.cost_usd_total = round(staged.cost_usd_total + slice_cost_usd, 6)
                        batch_exec_s = round(batch_exec_s + sl_res.execution_s, 3)
                        batch_cold_s = round(batch_cold_s + attr_cold_s, 3)
                        batch_cost_usd = round(batch_cost_usd + slice_cost_usd, 6)

                    except (_gpu_mod.GpuJobError, _gpu_mod.GpuEmptyResultError) as job_err:
                        # Job-scoped error: fail ONLY this job, keep warm worker for next job!
                        await _fail_free_gpu_job_terminal(maker, staged, exc=job_err, bot=bot)
                        jobs_failed += 1
                        job_failed_only = True
                        break
                    except _gpu_mod.GpuUnavailableError as unavail_err:
                        if unavail_err.kind == "cancelled_by_caller":
                            await _handle_cancelled_free_gpu_job(maker, staged)
                            job_cancelled = True
                            break

                        # Provider error: 1 transient retry max (never back to HF park), else terminal FAILED
                        can_retry = (
                            staged.gpu_attempts == 0
                            and unavail_err.kind not in _NON_RETRYABLE_GPU_KINDS
                            and not unavail_err.kind.startswith("killswitch_")
                        )
                        if can_retry:
                            await _return_job_to_gpu_queue(maker, staged, increment_attempts=True)
                            jobs_returned += 1
                        else:
                            await _fail_free_gpu_job_terminal(maker, staged, exc=unavail_err, bot=bot)
                            jobs_failed += 1

                        # Untouched remaining batch jobs stay queued (gpu_attempts unchanged)
                        for rem_stg in staged_jobs[j_idx + 1 :]:
                            await _return_job_to_gpu_queue(maker, rem_stg, increment_attempts=False)
                            jobs_returned += 1
                        batch_stop_reason = f"unavailable:{unavail_err.kind}"
                        job_aborted_batch = True
                        break
                    except Exception as other_err:
                        await _fail_free_gpu_job_terminal(maker, staged, exc=other_err, bot=bot)
                        jobs_failed += 1
                        job_failed_only = True
                        break

                if job_aborted_batch:
                    break
                if job_failed_only or job_cancelled:
                    continue

                # Phase 3: Launch async local finalizer immediately and proceed to next job (<200 ms gap!)
                finalizer_tasks.append(
                    asyncio.create_task(
                        _finalize_completed_free_gpu_job(staged, bot=bot, session_maker=maker)
                    )
                )
        finally:
            if own_client:
                rp_client.close()

        if finalizer_tasks:
            fin_results = await asyncio.gather(*finalizer_tasks, return_exceptions=True)
            for res_f in fin_results:
                if res_f is True:
                    jobs_completed += 1
                else:
                    jobs_failed += 1

        logger.info(
            "free_gpu_batch_event action=%s batch_id=%s trigger=%s jobs_staged=%d "
            "completed=%d failed=%d returned=%d exec_s=%.3f cold_s=%.2f cost_usd=%.6f workers=%s",
            batch_stop_reason,
            batch_id,
            trig.reason,
            len(staged_jobs),
            jobs_completed,
            jobs_failed,
            jobs_returned,
            batch_exec_s,
            batch_cold_s,
            batch_cost_usd,
            sorted(batch_seen_cold_workers),
        )
        return {
            "dispatched": True,
            "batch_id": batch_id,
            "trigger": trig.reason,
            "stop_reason": batch_stop_reason,
            "jobs_staged": len(staged_jobs),
            "jobs_completed": jobs_completed,
            "jobs_failed": jobs_failed,
            "jobs_returned": jobs_returned,
            "exec_s": batch_exec_s,
            "cold_s": batch_cold_s,
            "cost_usd": batch_cost_usd,
            "workers": sorted(batch_seen_cold_workers),
        }


__all__ = [
    "FREE_GPU_SWEEP_INTERVAL_S",
    "sweep_free_gpu_queue",
]
