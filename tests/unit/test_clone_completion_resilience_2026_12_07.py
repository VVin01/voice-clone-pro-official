"""Clone Completion Resilience & MissingGreenlet Root-Cause Regression Tests (2026-12-07).

Covers:
1. Transient DB write failure on first N completion attempts -> retries with bounded
   backoff -> job ends SUCCESS, debit applied exactly once, file delivered once.
2. Persistent DB failure exhausting retries -> job parks in non-terminal resumable
   WAITING_CHOICE (`completion_pending=True`), NEVER FAILED, staged audio preserved,
   admin-visible ERROR log & AuditLog emitted; later sweep + claim + worker pass
   finishes SUCCESS with 0 re-synthesis and exactly 1 debit.
3. Total DB outage (even park DB write fails) -> job stays non-terminal RUNNING,
   staged audio preserved, `recover_stale_running_jobs` re-queues it instead of
   failing/refunding, and a later pass finishes SUCCESS with 0 re-synthesis and 1 debit.
4. Greenlet regression: real SQLAlchemy `AsyncSession` experiencing `QueuePool`
   `TimeoutError` on the post-synthesis cancel-check (the exact production failure
   in `app/worker.py`) never leaves `job` expired or raises `MissingGreenlet`, retries
   cleanly, and completes as SUCCESS with exactly 1 debit.
5. Post-commit ACK-drop idempotency: if commit succeeded on the server before a
   client-side exception, the retry sees SUCCESS and never double-debits.
6. Transaction hygiene: custom-voice clone (`preset_voice=None`, `auto_deliver=True`)
   holds ZERO open DB transaction during Stage 1 `tracker.update_step(1)`,
   `sync_output_to_cloud`, and `bot.send_audio`.
7. Synthesis failure semantics unchanged: a job whose synthesis fails (no valid audio)
   still transitions to FAILED, releases/refunds its reservation, and notifies the user.
"""
from __future__ import annotations

import logging
import time
import wave
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import exc as sa_exc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db import session as db_session_mod
from app.db.base import Base
from app.models.enums import (
    AccountCategory,
    JobStatus,
    JobType,
    LedgerDirection,
    VoiceModelStatus,
    VoiceModelType,
)
from app.models.schema import (
    AuditLog,
    Job,
    MinuteBalance,
    MinuteLedgerEvent,
    User,
    VoiceModel,
    WalletReservation,
    utc_now,
)
from app.services import billing as billing_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import ledger as ledger_mod
from app.services import queue as queue_mod
from app.services import recovery as recovery_mod
from app.services import voice_choice as vc_mod
from app.services import voxcpm_engine as vox_mod
from app import worker as worker_mod


def _write_valid_wav(path: Path, seconds: float = 8.0, rate: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return path


def _mock_bot() -> MagicMock:
    bot = MagicMock()
    bot.send_audio = AsyncMock()
    bot.send_message = AsyncMock()
    bot.edit_message_text = AsyncMock()
    bot.edit_message_reply_markup = AsyncMock()
    return bot


@pytest_asyncio.fixture
async def isolated_db(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "mini_app_url", "https://example.test/app")
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "instance_primary", True)
    monkeypatch.setattr(worker_mod, "COMPLETION_RETRY_BACKOFF_SECONDS", (0.0, 0.0, 0.0, 0.0))
    monkeypatch.setattr(worker_mod, "DELIVERY_RETRY_BACKOFF_SECONDS", (0.0, 0.0))

    db_file = tmp_path / "resilience.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(worker_mod, "AsyncSessionLocal", maker)
    try:
        yield engine, maker, storage
    finally:
        await engine.dispose()


async def _seed_voice_job(
    maker: async_sessionmaker[AsyncSession],
    *,
    user_id: int,
    job_id: str,
    welcome_seconds: int = 300,
    reserve_seconds: int = 60,
    preset_voice: str | None = "mahnin",
    source_audio_path: str | None = None,
    auto_deliver: bool = True,
) -> None:
    async with maker() as s:
        s.add(
            User(
                id=user_id,
                username=f"u{user_id}",
                first_name="Tester",
                language_code="my",
                account_category=AccountCategory.FREE.value,
            )
        )
        s.add(
            MinuteBalance(
                user_id=user_id,
                welcome_seconds=welcome_seconds,
                daily_free_seconds=0,
                monthly_free_seconds=0,
                purchased_seconds=0,
            )
        )
        existing_model = (
            await s.execute(select(VoiceModel).where(VoiceModel.slug == "voxcpm-cloud-ai"))
        ).scalar_one_or_none()
        if existing_model is None:
            existing_model = VoiceModel(
                name="VoxCPM Cloud",
                slug="voxcpm-cloud-ai",
                type=VoiceModelType.SYSTEM.value,
                status=VoiceModelStatus.ACTIVE.value,
                allowed_for_free=True,
                allowed_for_purchased=True,
                is_default_free=True,
                pth_path="voxcpm",
                model_dir="cloud",
            )
            s.add(existing_model)
            await s.flush()
        await s.commit()

        if reserve_seconds > 0:
            await billing_mod.reserve_for_job(
                s,
                user_id=user_id,
                job_id=job_id,
                job_type=JobType.VOICE_CLONE.value,
                billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY,
                reserve_recap_seconds=0,
                reserve_voice_seconds=reserve_seconds,
            )
        s.add(
            Job(
                id=job_id,
                user_id=user_id,
                chat_id=user_id,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                model_id=existing_model.id,
                preset_voice=preset_voice,
                source_audio_path=source_audio_path,
                input_text="မင်္ဂလာပါ ခင်ဗျာ။ ဒီနေ့ အသံစမ်းသပ်ချက် ဖြစ်ပါတယ်။",
                seconds_estimated=reserve_seconds or 15,
            )
        )
        await s.commit()


# ---------------------------------------------------------------------------
# 1. Transient DB write failures on first N attempts -> SUCCESS + 1 debit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transient_db_write_failure_retries_and_succeeds_exactly_once(isolated_db, monkeypatch):
    _engine, maker, _storage = isolated_db
    uid = 700001
    jid = "vc_resil_transient_1"
    await _seed_voice_job(maker, user_id=uid, job_id=jid, welcome_seconds=300, reserve_seconds=60)

    def _fake_synth(self_eng, *, output_wav: Path, **_kw):
        return _write_valid_wav(Path(output_wav), seconds=12.0)

    bot = _mock_bot()
    commit_failures_remaining = {"count": 3}

    async with maker() as s:
        job = await s.get(Job, jid)
        job.auto_deliver = True

        orig_commit = s.commit
        completion_commit_calls = 0

        async def _flaky_commit():
            nonlocal completion_commit_calls
            # Only inject failures AFTER synthesis has staged its output audio.
            if worker_mod.has_staged_clone_completion(jid):
                completion_commit_calls += 1
                if commit_failures_remaining["count"] > 0:
                    commit_failures_remaining["count"] -= 1
                    raise sa_exc.TimeoutError(
                        "QueuePool limit of size 6 overflow 1 reached, connection timed out, timeout 30.00"
                    )
            return await orig_commit()

        monkeypatch.setattr(s, "commit", _flaky_commit)

        with (
            patch.object(vox_mod.VoxCPMEngine, "synthesize", _fake_synth),
            patch("app.worker.get_wav_duration_seconds", return_value=12),
        ):
            ok = await worker_mod.process_single_job(session=s, job=job, bot=bot)

    assert ok is True
    assert completion_commit_calls == 4  # 3 failures + 1 success
    assert bot.send_audio.await_count == 1
    assert worker_mod.has_staged_clone_completion(jid) is False

    async with maker() as verify_s:
        row = await verify_s.get(Job, jid)
        assert row.status == JobStatus.SUCCESS.value
        assert row.seconds_consumed == 12
        assert row.result_path and Path(row.result_path).is_file()
        bal = await ledger_mod.get_minute_balance(verify_s, uid)
        assert bal.welcome_seconds == 300 - 12
        assert bal.reserved_welcome_seconds == 0
        debits = (
            await verify_s.execute(
                select(MinuteLedgerEvent).where(
                    MinuteLedgerEvent.user_id == uid,
                    MinuteLedgerEvent.reference_id == jid,
                    MinuteLedgerEvent.direction == LedgerDirection.DEBIT.value,
                )
            )
        ).scalars().all()
        assert len(debits) == 1
        assert debits[0].seconds == 12
        res_row = (
            await verify_s.execute(select(WalletReservation).where(WalletReservation.job_id == jid))
        ).scalar_one()
        assert res_row.status == "SETTLED"


# ---------------------------------------------------------------------------
# 2. Persistent DB failure -> parks resumable (NEVER FAILED) -> later pass succeeds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persistent_db_failure_parks_resumable_and_later_pass_completes_without_resynthesis(
    isolated_db, monkeypatch, caplog
):
    _engine, maker, _storage = isolated_db
    uid = 700002
    jid = "vc_resil_park_resume_1"
    await _seed_voice_job(maker, user_id=uid, job_id=jid, welcome_seconds=300, reserve_seconds=60)

    synth_calls = 0

    def _fake_synth_once(self_eng, *, output_wav: Path, **_kw):
        nonlocal synth_calls
        synth_calls += 1
        return _write_valid_wav(Path(output_wav), seconds=15.0)

    bot1 = _mock_bot()
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="app.worker"):
        async with maker() as s:
            job = await s.get(Job, jid)
            job.auto_deliver = True

            # Fail ALL 5 settlement attempts (leaving park DB write working).
            orig_settle = worker_mod.settle_job_reservation
            settle_attempts = 0

            async def _always_fail_settle(*args, **kwargs):
                nonlocal settle_attempts
                settle_attempts += 1
                raise sa_exc.OperationalError("SELECT 1", {}, Exception("db overloaded"))

            with (
                patch.object(vox_mod.VoxCPMEngine, "synthesize", _fake_synth_once),
                patch("app.worker.get_wav_duration_seconds", return_value=15),
                patch.object(worker_mod, "settle_job_reservation", side_effect=_always_fail_settle),
            ):
                ok1 = await worker_mod.process_single_job(session=s, job=job, bot=bot1)

    assert ok1 is False
    assert synth_calls == 1
    assert settle_attempts == worker_mod.COMPLETION_RETRY_MAX_ATTEMPTS
    assert worker_mod.has_staged_clone_completion(jid) is True
    assert bot1.send_audio.await_count == 0
    assert bot1.edit_message_text.await_count == 0  # NO failure message sent to user!
    assert any(
        "clone_completion_parked" in r.getMessage() and jid in r.getMessage()
        for r in caplog.records
    )

    async with maker() as verify_s:
        parked_row = await verify_s.get(Job, jid)
        assert parked_row.status == JobStatus.WAITING_CHOICE.value  # NEVER FAILED!
        assert parked_row.status != JobStatus.FAILED.value
        vc_state = vc_mod.parse_choice_state(parked_row.voice_choice_state)
        assert vc_mod.is_completion_pending_state(vc_state) is True
        # Reservation stays held; 0 debited, 0 refunded
        bal_park = await ledger_mod.get_minute_balance(verify_s, uid)
        assert bal_park.welcome_seconds == 300
        assert bal_park.reserved_welcome_seconds == 60
        audit_row = (
            await verify_s.execute(
                select(AuditLog).where(
                    AuditLog.target_id == jid,
                    AuditLog.action == "job.completion_parked",
                )
            )
        ).scalar_one_or_none()
        assert audit_row is not None

    # Resumer sweep re-queues completion_pending jobs even with 0 HF capacity & old park age
    async with maker() as s:
        row_old = await s.get(Job, jid)
        st_old = vc_mod.parse_choice_state(row_old.voice_choice_state)
        st_old["parked_at"] = time.time() - (vc_mod.PARK_SAFETY_VALVE_SECONDS + 3600)
        st_old["first_parked_at"] = st_old["parked_at"]
        row_old.voice_choice_state = vc_mod.dump_choice_state(st_old)
        await s.commit()

    monkeypatch.setattr(vc_mod, "_probe_capacity_compat", lambda *_a, **_kw: False)
    sweep_counts = await vc_mod.sweep_parked_jobs(bot=None)
    assert sweep_counts["resumed"] == 1
    assert sweep_counts["expired"] == 0

    async with maker() as s:
        q_row = await s.get(Job, jid)
        assert q_row.status == JobStatus.QUEUED.value
        assert queue_mod.is_job_voxcpm_bound(q_row) is False
        claimed = await queue_mod.claim_next_queued_job(s, engine_filter="voxcpm")
        assert claimed is not None and claimed.id == jid
        assert claimed.status == JobStatus.RUNNING.value

    # Subsequent worker pass finishes completion with ZERO re-synthesis!
    bot2 = _mock_bot()

    def _forbid_resynth(*_a, **_kw):
        raise AssertionError("MUST NOT re-synthesize a completion-pending job!")

    async with maker() as s:
        resumed_job = await s.get(Job, jid)
        with patch.object(vox_mod.VoxCPMEngine, "synthesize", side_effect=_forbid_resynth):
            ok2 = await worker_mod.process_single_job(session=s, job=resumed_job, bot=bot2)

    assert ok2 is True
    assert synth_calls == 1  # Still exactly 1 synthesis call!
    assert bot2.send_audio.await_count == 1
    assert worker_mod.has_staged_clone_completion(jid) is False

    async with maker() as verify_s:
        done_row = await verify_s.get(Job, jid)
        assert done_row.status == JobStatus.SUCCESS.value
        assert done_row.seconds_consumed == 15
        assert done_row.result_path and Path(done_row.result_path).is_file()
        bal_done = await ledger_mod.get_minute_balance(verify_s, uid)
        assert bal_done.welcome_seconds == 300 - 15
        assert bal_done.reserved_welcome_seconds == 0
        debits = (
            await verify_s.execute(
                select(MinuteLedgerEvent).where(
                    MinuteLedgerEvent.user_id == uid,
                    MinuteLedgerEvent.reference_id == jid,
                    MinuteLedgerEvent.direction == LedgerDirection.DEBIT.value,
                )
            )
        ).scalars().all()
        assert len(debits) == 1
        assert debits[0].seconds == 15


# ---------------------------------------------------------------------------
# 3. Total DB outage (even park DB write fails) -> stale recovery rescues to QUEUED
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_total_db_outage_never_fails_and_stale_recovery_requeues_for_completion(
    isolated_db, monkeypatch
):
    engine, maker, _storage = isolated_db
    uid = 700003
    jid = "vc_resil_total_outage_1"
    await _seed_voice_job(maker, user_id=uid, job_id=jid, welcome_seconds=300, reserve_seconds=60)

    def _fake_synth(self_eng, *, output_wav: Path, **_kw):
        return _write_valid_wav(Path(output_wav), seconds=10.0)

    bot1 = _mock_bot()
    async with maker() as s:
        job = await s.get(Job, jid)
        job.auto_deliver = True

        orig_connect = engine.sync_engine.connect

        def _db_down_after_stage(*args, **kwargs):
            if worker_mod.has_staged_clone_completion(jid):
                raise sa_exc.TimeoutError("QueuePool limit of size 6 overflow 1 reached")
            return orig_connect(*args, **kwargs)

        monkeypatch.setattr(engine.sync_engine, "connect", _db_down_after_stage)
        with (
            patch.object(vox_mod.VoxCPMEngine, "synthesize", _fake_synth),
            patch("app.worker.get_wav_duration_seconds", return_value=10),
        ):
            ok1 = await worker_mod.process_single_job(session=s, job=job, bot=bot1)
        monkeypatch.setattr(engine.sync_engine, "connect", orig_connect)

    assert ok1 is False
    assert worker_mod.has_staged_clone_completion(jid) is True

    # DB recovers; job is still RUNNING (never FAILED), backdate started_at past stale cutoff.
    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.RUNNING.value
        row.started_at = utc_now() - timedelta(hours=2)
        await s.commit()

        recovered = await recovery_mod.recover_stale_running_jobs(
            session=s, stale_timeout_seconds=600, bot=None
        )
        assert jid not in recovered  # NOT failed by stale reaper!
        await s.refresh(row)
        assert row.status == JobStatus.QUEUED.value  # Re-queued for completion!

    # Next worker pass completes without re-synthesis.
    bot2 = _mock_bot()
    async with maker() as s:
        row = await s.get(Job, jid)
        with patch.object(
            vox_mod.VoxCPMEngine,
            "synthesize",
            side_effect=AssertionError("MUST NOT re-synthesize!"),
        ):
            ok2 = await worker_mod.process_single_job(session=s, job=row, bot=bot2)

    assert ok2 is True
    assert bot2.send_audio.await_count == 1
    async with maker() as verify_s:
        final = await verify_s.get(Job, jid)
        assert final.status == JobStatus.SUCCESS.value
        assert final.seconds_consumed == 10
        bal = await ledger_mod.get_minute_balance(verify_s, uid)
        assert bal.welcome_seconds == 300 - 10


# ---------------------------------------------------------------------------
# 4. Greenlet regression: pool TimeoutError during cancel-check (original bug)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_greenlet_regression_pool_timeout_during_cancel_check_never_raises_missing_greenlet(
    isolated_db, monkeypatch
):
    """Exact reproduction of production job 103fad02:
    When the post-synthesis cancel-check hits QueuePool TimeoutError on a real
    SQLAlchemy AsyncSession, the old `_voice_job_cancelled` called `session.refresh(job)`
    (which expired `job` BEFORE the SELECT), swallowed TimeoutError, and caused
    the very next `job.id` read to crash with `MissingGreenlet`.
    """
    engine, maker, _storage = isolated_db
    uid = 700004
    jid = "vc_resil_greenlet_1"
    await _seed_voice_job(maker, user_id=uid, job_id=jid, welcome_seconds=300, reserve_seconds=60)

    # Part A: direct unit check on `_voice_job_cancelled` under pool TimeoutError
    async with maker() as s:
        job = await s.get(Job, jid)
        await s.commit()

        orig_connect = engine.sync_engine.connect
        monkeypatch.setattr(
            engine.sync_engine,
            "connect",
            lambda *a, **kw: (_ for _ in ()).throw(
                sa_exc.TimeoutError("QueuePool limit of size 6 overflow 1 reached, timeout 30.00")
            ),
        )
        cancelled = await worker_mod._voice_job_cancelled(s, job)
        monkeypatch.setattr(engine.sync_engine, "connect", orig_connect)

        assert cancelled is False
        # Reading attributes directly on `job` MUST NOT raise MissingGreenlet!
        assert job.id == jid
        assert job.user_id == uid
        assert job.status == JobStatus.QUEUED.value

    # Part B: full `process_single_job` with a pool TimeoutError on the very first
    # post-synthesis DB checkout (the exact moment job 103fad02 failed in production).
    def _fake_synth(self_eng, *, output_wav: Path, **_kw):
        return _write_valid_wav(Path(output_wav), seconds=9.0)

    bot = _mock_bot()
    async with maker() as s:
        job = await s.get(Job, jid)
        job.auto_deliver = True

        orig_connect = engine.sync_engine.connect
        post_synth_timeouts = {"remaining": 2}

        def _timeout_twice_after_synth(*args, **kwargs):
            if worker_mod.has_staged_clone_completion(jid) and post_synth_timeouts["remaining"] > 0:
                post_synth_timeouts["remaining"] -= 1
                raise sa_exc.TimeoutError(
                    "QueuePool limit of size 6 overflow 1 reached, connection timed out, timeout 30.00"
                )
            return orig_connect(*args, **kwargs)

        monkeypatch.setattr(engine.sync_engine, "connect", _timeout_twice_after_synth)
        try:
            with (
                patch.object(vox_mod.VoxCPMEngine, "synthesize", _fake_synth),
                patch("app.worker.get_wav_duration_seconds", return_value=9),
            ):
                ok = await worker_mod.process_single_job(session=s, job=job, bot=bot)
        finally:
            monkeypatch.setattr(engine.sync_engine, "connect", orig_connect)

    assert ok is True
    assert post_synth_timeouts["remaining"] == 0
    assert bot.send_audio.await_count == 1
    async with maker() as verify_s:
        row = await verify_s.get(Job, jid)
        assert row.status == JobStatus.SUCCESS.value
        assert row.seconds_consumed == 9
        bal = await ledger_mod.get_minute_balance(verify_s, uid)
        assert bal.welcome_seconds == 300 - 9


# ---------------------------------------------------------------------------
# 5. Post-commit ACK drop idempotency: commit succeeded before error -> 1 debit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_commit_ack_drop_idempotency_never_double_debits(isolated_db, monkeypatch):
    _engine, maker, _storage = isolated_db
    uid = 700005
    jid = "vc_resil_ackdrop_1"
    await _seed_voice_job(maker, user_id=uid, job_id=jid, welcome_seconds=300, reserve_seconds=60)

    def _fake_synth(self_eng, *, output_wav: Path, **_kw):
        return _write_valid_wav(Path(output_wav), seconds=11.0)

    bot = _mock_bot()
    async with maker() as s:
        job = await s.get(Job, jid)
        job.auto_deliver = True

        orig_commit = s.commit
        dropped_once = {"done": False}

        async def _commit_then_drop_ack():
            await orig_commit()
            if worker_mod.has_staged_clone_completion(jid) and not dropped_once["done"]:
                dropped_once["done"] = True
                raise sa_exc.OperationalError("COMMIT", {}, Exception("connection reset after commit"))

        monkeypatch.setattr(s, "commit", _commit_then_drop_ack)
        with (
            patch.object(vox_mod.VoxCPMEngine, "synthesize", _fake_synth),
            patch("app.worker.get_wav_duration_seconds", return_value=11),
        ):
            ok = await worker_mod.process_single_job(session=s, job=job, bot=bot)

    assert ok is True
    assert dropped_once["done"] is True
    assert bot.send_audio.await_count == 1
    async with maker() as verify_s:
        row = await verify_s.get(Job, jid)
        assert row.status == JobStatus.SUCCESS.value
        assert row.seconds_consumed == 11
        bal = await ledger_mod.get_minute_balance(verify_s, uid)
        assert bal.welcome_seconds == 300 - 11
        debits = (
            await verify_s.execute(
                select(MinuteLedgerEvent).where(
                    MinuteLedgerEvent.user_id == uid,
                    MinuteLedgerEvent.reference_id == jid,
                    MinuteLedgerEvent.direction == LedgerDirection.DEBIT.value,
                )
            )
        ).scalars().all()
        assert len(debits) == 1
        assert debits[0].seconds == 11


# ---------------------------------------------------------------------------
# 6. Transaction hygiene: custom voice clone holds 0 open txn during IO
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_voice_clone_holds_no_open_txn_during_telegram_or_cloud_io(
    isolated_db, monkeypatch
):
    _engine, maker, storage = isolated_db
    uid = 700006
    jid = "vc_resil_tx_hygiene_1"
    ref_wav = _write_valid_wav(storage / "temp" / "uploads" / "custom_ref.wav", seconds=5.0)
    await _seed_voice_job(
        maker,
        user_id=uid,
        job_id=jid,
        welcome_seconds=300,
        reserve_seconds=60,
        preset_voice=None,
        source_audio_path=str(ref_wav),
    )

    in_tx_step1: list[bool] = []
    in_tx_synth: list[bool] = []
    in_tx_sync: list[bool] = []
    in_tx_send: list[bool] = []

    bot = _mock_bot()
    async with maker() as s:
        job = await s.get(Job, jid)
        job.auto_deliver = True

        orig_update_step = worker_mod.JobProgressTracker.update_step

        async def _spy_update_step(self, step, *a, **kw):
            if step == 1:
                in_tx_step1.append(bool(s.in_transaction()))
            return await orig_update_step(self, step, *a, **kw)

        def _spy_synth(self_eng, *, output_wav: Path, **_kw):
            in_tx_synth.append(bool(s.in_transaction()))
            return _write_valid_wav(Path(output_wav), seconds=8.0)

        async def _spy_cloud_sync(_jid: str, _path: Path) -> bool:
            in_tx_sync.append(bool(s.in_transaction()))
            return True

        async def _spy_send_audio(**_kw):
            in_tx_send.append(bool(s.in_transaction()))

        bot.send_audio = AsyncMock(side_effect=_spy_send_audio)

        with (
            patch.object(worker_mod.JobProgressTracker, "update_step", _spy_update_step),
            patch.object(vox_mod.VoxCPMEngine, "synthesize", _spy_synth),
            patch("app.worker.get_wav_duration_seconds", return_value=8),
            patch("app.worker.sync_output_to_cloud", side_effect=_spy_cloud_sync),
        ):
            ok = await worker_mod.process_single_job(session=s, job=job, bot=bot)

    assert ok is True
    assert in_tx_step1 == [False]
    assert in_tx_synth == [False]
    assert in_tx_sync == [False]
    assert in_tx_send == [False]


# ---------------------------------------------------------------------------
# 7. Synthesis failure semantics unchanged -> FAILED + full refund
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_synthesis_failure_still_marks_failed_and_refunds_unchanged(isolated_db):
    _engine, maker, _storage = isolated_db
    uid = 700007
    jid = "vc_resil_synth_fail_1"
    await _seed_voice_job(maker, user_id=uid, job_id=jid, welcome_seconds=300, reserve_seconds=60)

    def _boom_synth(self_eng, *, output_wav: Path, **_kw):
        raise RuntimeError("corrupted reference audio codec")

    bot = _mock_bot()
    async with maker() as s:
        job = await s.get(Job, jid)
        with patch.object(vox_mod.VoxCPMEngine, "synthesize", side_effect=_boom_synth):
            ok = await worker_mod.process_single_job(
                session=s, job=job, bot=bot, chat_id=uid, status_msg_id=123
            )

    assert ok is False
    assert worker_mod.has_staged_clone_completion(jid) is False
    assert bot.send_audio.await_count == 0
    assert bot.edit_message_text.await_count >= 1

    async with maker() as verify_s:
        row = await verify_s.get(Job, jid)
        assert row.status == JobStatus.FAILED.value
        assert row.seconds_consumed in (0, None)
        assert not row.result_path
        bal = await ledger_mod.get_minute_balance(verify_s, uid)
        assert bal.welcome_seconds == 300
        assert bal.reserved_welcome_seconds == 0
        res_row = (
            await verify_s.execute(select(WalletReservation).where(WalletReservation.job_id == jid))
        ).scalar_one()
        assert res_row.status == "RELEASED"


# ---------------------------------------------------------------------------
# 8. Production retry ladder preserved + injectable sleep / backoff overrides
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_production_retry_constants_and_injectable_sleep_and_env_override(
    isolated_db, monkeypatch
):
    _engine, maker, _storage = isolated_db
    # Restore module constants to verify real production ladder is untouched.
    monkeypatch.undo()
    assert worker_mod.COMPLETION_RETRY_MAX_ATTEMPTS == 5
    assert worker_mod.COMPLETION_RETRY_BACKOFF_SECONDS == (5.0, 15.0, 30.0, 60.0)
    assert worker_mod.DELIVERY_RETRY_MAX_ATTEMPTS == 3
    assert worker_mod.DELIVERY_RETRY_BACKOFF_SECONDS == (1.0, 3.0)

    # Env override honored by helper without mutating module constants.
    monkeypatch.setenv("VCP_COMPLETION_RETRY_BACKOFF_SECONDS", "0.25,0.5")
    assert worker_mod._resolve_retry_backoffs(
        worker_mod.COMPLETION_RETRY_BACKOFF_SECONDS,
        env_var="VCP_COMPLETION_RETRY_BACKOFF_SECONDS",
    ) == (0.25, 0.5)
    # Explicit override beats env var.
    assert worker_mod._resolve_retry_backoffs(
        worker_mod.COMPLETION_RETRY_BACKOFF_SECONDS,
        override=(0.1, 0.2),
        env_var="VCP_COMPLETION_RETRY_BACKOFF_SECONDS",
    ) == (0.1, 0.2)
    monkeypatch.delenv("VCP_COMPLETION_RETRY_BACKOFF_SECONDS", raising=False)

    # Injectable sleep_fn receives the exact production (5, 15, 30, 60) ladder instantaneously.
    uid = 700008
    jid = "vc_resil_sleep_ladder_1"
    storage = _storage
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "instance_primary", True)
    monkeypatch.setattr(worker_mod, "AsyncSessionLocal", maker)
    await _seed_voice_job(maker, user_id=uid, job_id=jid, welcome_seconds=300, reserve_seconds=60)

    staged = _write_valid_wav(storage / "dp_refs" / jid / "completed_output.wav", seconds=6.0)
    meta = {
        "duration_seconds": 6,
        "staged_wav_path": str(staged),
        "out_filename": f"{jid}.wav",
        "model_name": "VoxCPM Cloud",
        "auto_deliver": False,
    }
    recorded_delays: list[float] = []

    async def _record_sleep(delay_s: float) -> None:
        recorded_delays.append(delay_s)

    async def _always_fail_settle(*_a, **_kw):
        raise sa_exc.OperationalError("SELECT 1", {}, Exception("transient db down"))

    async with maker() as s:
        job = await s.get(Job, jid)
        with patch.object(worker_mod, "settle_job_reservation", side_effect=_always_fail_settle):
            ok, parked = await worker_mod._complete_synthesized_voice_job(
                session=s,
                job=job,
                bot=None,
                job_id=jid,
                user_id=uid,
                target_chat_id=uid,
                target_msg_id=None,
                meta=meta,
                prior_dp_choice_state=None,
                sleep_fn=_record_sleep,
            )

    assert ok is False and parked is True
    assert recorded_delays == [5.0, 15.0, 30.0, 60.0]


# ---------------------------------------------------------------------------
# 9. Secondary worker cloud-sync failure -> parks resumable -> resumes cleanly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_secondary_worker_cloud_sync_failure_parks_and_resumes_without_resynthesis(
    isolated_db, monkeypatch
):
    _engine, maker, _storage = isolated_db
    uid = 700009
    jid = "vc_resil_sec_sync_1"
    await _seed_voice_job(maker, user_id=uid, job_id=jid, welcome_seconds=300, reserve_seconds=60)

    monkeypatch.setattr(settings, "instance_primary", False)
    monkeypatch.setattr(settings, "worker_token", "wk-secondary-test")

    synth_calls = 0

    def _fake_synth(self_eng, *, output_wav: Path, **_kw):
        nonlocal synth_calls
        synth_calls += 1
        return _write_valid_wav(Path(output_wav), seconds=14.0)

    upload_attempts = 0
    cloud_up = {"ok": False}

    async def _flaky_cloud_sync(_jid: str, _path: Path) -> bool:
        nonlocal upload_attempts
        upload_attempts += 1
        return cloud_up["ok"]

    bot1 = _mock_bot()
    async with maker() as s:
        job = await s.get(Job, jid)
        job.auto_deliver = False  # Mini App job: cloud copy is required for delivery
        with (
            patch.object(vox_mod.VoxCPMEngine, "synthesize", _fake_synth),
            patch("app.worker.get_wav_duration_seconds", return_value=14),
            patch("app.worker.sync_output_to_cloud", side_effect=_flaky_cloud_sync),
        ):
            ok1 = await worker_mod.process_single_job(session=s, job=job, bot=bot1)

    assert ok1 is False
    assert synth_calls == 1
    assert upload_attempts == worker_mod.COMPLETION_RETRY_MAX_ATTEMPTS
    assert worker_mod.has_staged_clone_completion(jid) is True

    async with maker() as verify_s:
        parked = await verify_s.get(Job, jid)
        assert parked.status == JobStatus.WAITING_CHOICE.value
        assert vc_mod.is_completion_pending_state(vc_mod.parse_choice_state(parked.voice_choice_state))
        bal_mid = await ledger_mod.get_minute_balance(verify_s, uid)
        assert bal_mid.welcome_seconds == 300
        assert bal_mid.reserved_welcome_seconds == 60

    # Cloud web recovers; sweep re-queues; next worker pass uploads & completes with 0 re-synthesis.
    cloud_up["ok"] = True
    sweep_res = await vc_mod.sweep_parked_jobs(bot=None)
    assert sweep_res["resumed"] == 1

    async with maker() as s:
        claimed = await queue_mod.claim_next_queued_job(s, engine_filter="voxcpm")
        assert claimed is not None and claimed.id == jid

    bot2 = _mock_bot()
    async with maker() as s:
        resumed = await s.get(Job, jid)
        with (
            patch.object(
                vox_mod.VoxCPMEngine,
                "synthesize",
                side_effect=AssertionError("MUST NOT re-synthesize on cloud-sync resume!"),
            ),
            patch("app.worker.sync_output_to_cloud", side_effect=_flaky_cloud_sync),
        ):
            ok2 = await worker_mod.process_single_job(session=s, job=resumed, bot=bot2)

    assert ok2 is True
    assert synth_calls == 1
    assert upload_attempts == worker_mod.COMPLETION_RETRY_MAX_ATTEMPTS + 1
    assert worker_mod.has_staged_clone_completion(jid) is False

    async with maker() as verify_s:
        done = await verify_s.get(Job, jid)
        assert done.status == JobStatus.SUCCESS.value
        assert done.seconds_consumed == 14
        bal_end = await ledger_mod.get_minute_balance(verify_s, uid)
        assert bal_end.welcome_seconds == 300 - 14
        assert bal_end.reserved_welcome_seconds == 0


# ---------------------------------------------------------------------------
# 10. sync_output_to_cloud URL fallback & X-Origin-Secret + cancel short-circuit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_output_to_cloud_uses_settings_mini_app_url_and_origin_secret(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "instance_primary", False)
    monkeypatch.setattr(settings, "worker_token", "wk-url-test")
    monkeypatch.setattr(settings, "mini_app_url", "https://vcp-web.example.test/")
    monkeypatch.setattr(settings, "cf_origin_secret", "origin-sec-123")
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    monkeypatch.delenv("MINI_APP_URL", raising=False)

    wav = _write_valid_wav(tmp_path / "out.wav", seconds=2.0)
    captured: dict[str, object] = {}

    class _FakeResp:
        is_success = True
        status_code = 200
        text = "ok"

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, *, files=None, headers=None):
            captured["url"] = url
            captured["headers"] = dict(headers or {})
            return _FakeResp()

    with patch("httpx.AsyncClient", _FakeClient):
        ok = await worker_mod.sync_output_to_cloud("job-url-1", wav)

    assert ok is True
    assert captured["url"] == "https://vcp-web.example.test/api/internal/worker/upload-result/job-url-1"
    assert captured["headers"]["X-Worker-Token"] == "wk-url-test"
    assert captured["headers"]["X-Worker-Defer-Status"] == "1"
    assert captured["headers"]["X-Origin-Secret"] == "origin-sec-123"


@pytest.mark.asyncio
async def test_cancel_during_failing_cloud_sync_exits_cancelled_without_retries(
    isolated_db, monkeypatch
):
    from sqlalchemy import update

    _engine, maker, _storage = isolated_db
    uid = 700010
    jid = "vc_resil_cancel_sync_1"
    await _seed_voice_job(maker, user_id=uid, job_id=jid, welcome_seconds=300, reserve_seconds=60)

    monkeypatch.setattr(settings, "instance_primary", False)
    monkeypatch.setattr(settings, "worker_token", "wk-cancel-sync")

    sync_calls = 0

    async def _cancel_and_fail_upload(_jid: str, _path: Path) -> bool:
        nonlocal sync_calls
        sync_calls += 1
        async with maker() as cs:
            await cs.execute(update(Job).where(Job.id == _jid).values(status=JobStatus.CANCELLED.value))
            await cs.commit()
        return False  # Simulates 409 from upload_worker_job_result on CANCELLED row

    def _fake_synth(self_eng, *, output_wav: Path, **_kw):
        return _write_valid_wav(Path(output_wav), seconds=8.0)

    async with maker() as s:
        job = await s.get(Job, jid)
        with (
            patch.object(vox_mod.VoxCPMEngine, "synthesize", _fake_synth),
            patch("app.worker.get_wav_duration_seconds", return_value=8),
            patch("app.worker.sync_output_to_cloud", side_effect=_cancel_and_fail_upload),
        ):
            ok = await worker_mod.process_single_job(session=s, job=job, bot=_mock_bot())

    assert ok is False
    assert sync_calls == 1  # Zero retry loops burned on a cancelled job!
    async with maker() as verify_s:
        row = await verify_s.get(Job, jid)
        assert row.status == JobStatus.CANCELLED.value
        bal = await ledger_mod.get_minute_balance(verify_s, uid)
        assert bal.welcome_seconds == 300
        assert bal.reserved_welcome_seconds == 0


# ---------------------------------------------------------------------------
# 11. Test harness .env isolation (VPS Gate 1 parity)
# ---------------------------------------------------------------------------


def test_conftest_isolates_settings_from_dotenv_while_honoring_os_environ(monkeypatch):
    from app.config.settings import Settings

    assert Settings.model_config.get("env_file") is None
    assert settings.instance_primary is True
    assert settings.worker_token == ""
    monkeypatch.setenv("MINI_APP_URL", "https://env-check.example.test")
    assert Settings().mini_app_url == "https://env-check.example.test"
