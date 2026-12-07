"""TTS Completion Resilience Regression Tests (2026-12-07).

Covers §6.5 of the Completion Resilience II specification:
1. Transient DB commit failure after synthesis -> retried with bounded backoff ->
   job ends SUCCESS, referral settled once, delivered once, staging cleaned up.
2. Persistent DB failure exhausting retries -> job NEVER flipped to FAILED and
   NEVER refunded; parked in `WAITING_CHOICE` (`completion_pending=True`, `kind="tts"`)
   with staged `tts_completion_meta.json` + WAV intact; AuditLog + ERROR log emitted;
   later `sweep_parked_jobs` dispatches `execute_tts_job` which completes SUCCESS
   with ZERO re-synthesis and single referral settlement.
3. Commit-ack-drop -> DB committed SUCCESS + settlement before client-side exception ->
   retry detects SUCCESS, avoids double settlement, proceeds to delivery once.
4. Stale recovery (`recover_stale_running_jobs`) and orphan sweep
   (`sweep_orphaned_queued_tts_jobs`) protect staged TTS jobs without failing/refunding.
5. Regression guard: synthesis failure (no valid audio) still ends FAILED with full
   referral refund.
"""
from __future__ import annotations

import asyncio
import logging
import wave
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import exc as sa_exc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config.settings import settings
from app.db import session as db_session_mod
from app.db.base import Base
from app.models.enums import JobStatus, JobType, LedgerDirection
from app.models.schema import AuditLog, Job, MinuteLedgerEvent, utc_now
from app.services import ledger as ledger_mod
from app.services import recovery as recovery_mod
from app.services import tts_service
from app.services import voice_choice as vc_mod
from app.webapp import server as server_mod


def _write_valid_wav(path: Path, seconds: float = 10.0, rate: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return path


@pytest_asyncio.fixture
async def isolated_tts_db(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "bot_token", "")
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(tts_service, "TTS_COMPLETION_RETRY_BACKOFF_SECONDS", (0.0, 0.0, 0.0, 0.0))

    db_file = tmp_path / "tts_resilience.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)

    try:
        yield engine, maker, storage
    finally:
        await engine.dispose()


async def _create_seeded_tts_job(
    maker: async_sessionmaker[AsyncSession],
    *,
    user_id: int,
    referral_seconds: int = 300,
) -> tuple[str, int]:
    async with maker() as s:
        user, _ = await ledger_mod.get_or_create_user(s, user_id)
        bal = await ledger_mod.get_minute_balance(s, user.id)
        bal.referral_seconds = referral_seconds
        await s.commit()

        text = "မင်္ဂလာပါ ခင်ဗျာ။ ဒီနေ့ အသံစမ်းသပ်ချက် ဖြစ်ပါတယ်။ " * 10
        job, reason = await tts_service.create_tts_job(
            s,
            user.id,
            text=text,
            engine="gemini",
            voice="Iapetus",
            speed_rate="+0%",
        )
        await s.commit()
        assert job is not None and reason == "QUEUED"
        bal_after = await ledger_mod.get_minute_balance(s, user.id)
        drawn = referral_seconds - int(bal_after.referral_seconds or 0)
        return str(job.id), drawn


# ---------------------------------------------------------------------------
# 1. Transient commit failure -> retried -> SUCCESS, settled once, delivered once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tts_transient_commit_failure_retries_and_succeeds_once(isolated_tts_db, monkeypatch):
    _engine, maker, storage = isolated_tts_db
    uid = 820001
    jid, drawn = await _create_seeded_tts_job(maker, user_id=uid, referral_seconds=300)
    assert drawn >= 12

    synth_calls = {"n": 0}
    deliveries: list[tuple[str, Path]] = []

    def _fake_synth(detached_job: Job):
        synth_calls["n"] += 1
        out_wav = _write_valid_wav(storage / "outputs" / f"{detached_job.id}.wav", seconds=12.0)
        detached_job.tts_route = "pool"
        detached_job._cg_outcome = {"route": "pool", "pool_seconds": 12.0, "pool_requests": 1}
        return out_wav, 12.0

    async def _fake_deliver(delivered_job: Job, out_path: Path):
        deliveries.append((str(delivered_job.id), out_path))

    failures_left = {"n": 2}
    commit_calls = {"n": 0}

    class _FlakySession:
        def __init__(self, inner: AsyncSession):
            self._inner = inner

        async def __aenter__(self):
            await self._inner.__aenter__()
            return self

        async def __aexit__(self, et, ev, tb):
            return await self._inner.__aexit__(et, ev, tb)

        async def commit(self):
            if tts_service.has_staged_tts_completion(jid):
                commit_calls["n"] += 1
                if failures_left["n"] > 0:
                    failures_left["n"] -= 1
                    raise sa_exc.TimeoutError("QueuePool timeout during TTS commit")
            return await self._inner.commit()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(tts_service, "_synthesize_tts_audio_sync", _fake_synth)
    monkeypatch.setattr(tts_service, "_deliver_tts_to_chat", _fake_deliver)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", lambda: _FlakySession(maker()))

    await tts_service.execute_tts_job(jid)

    assert synth_calls["n"] == 1
    assert commit_calls["n"] == 3
    assert len(deliveries) == 1
    assert tts_service.has_staged_tts_completion(jid) is False

    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.SUCCESS.value
        assert row.seconds_consumed == 12
        bal = await ledger_mod.get_minute_balance(s, uid)
        assert int(bal.referral_seconds or 0) == 300 - 12


# ---------------------------------------------------------------------------
# 2. Persistent DB failure -> parks non-terminal -> sweep resumes with 0 re-synth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tts_persistent_db_failure_parks_and_resumes_without_resynth(
    isolated_tts_db, monkeypatch, caplog
):
    _engine, maker, storage = isolated_tts_db
    uid = 820002
    jid, drawn = await _create_seeded_tts_job(maker, user_id=uid, referral_seconds=300)
    assert drawn >= 12

    synth_calls = {"n": 0}
    deliveries: list[tuple[str, Path]] = []

    def _fake_synth(detached_job: Job):
        synth_calls["n"] += 1
        out_wav = _write_valid_wav(storage / "outputs" / f"{detached_job.id}.wav", seconds=12.0)
        detached_job.tts_route = "pool"
        detached_job._cg_outcome = {"route": "pool", "pool_seconds": 12.0, "pool_requests": 1}
        return out_wav, 12.0

    async def _fake_deliver(delivered_job: Job, out_path: Path):
        deliveries.append((str(delivered_job.id), out_path))

    outage_on = {"active": True}

    class _OutageSession:
        def __init__(self, inner: AsyncSession):
            self._inner = inner
            self._is_park_write = False

        async def __aenter__(self):
            await self._inner.__aenter__()
            return self

        async def __aexit__(self, et, ev, tb):
            return await self._inner.__aexit__(et, ev, tb)

        async def execute(self, stmt, *args, **kwargs):
            sql_l = str(stmt).lower()
            if "update jobs" in sql_l and "voice_choice_state" in sql_l:
                self._is_park_write = True
            return await self._inner.execute(stmt, *args, **kwargs)

        async def commit(self):
            if outage_on["active"] and tts_service.has_staged_tts_completion(jid) and not self._is_park_write:
                raise sa_exc.OperationalError("commit failed", {}, Exception("persistent DB outage"))
            return await self._inner.commit()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(tts_service, "_synthesize_tts_audio_sync", _fake_synth)
    monkeypatch.setattr(tts_service, "_deliver_tts_to_chat", _fake_deliver)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", lambda: _OutageSession(maker()))

    with caplog.at_level(logging.ERROR):
        await tts_service.execute_tts_job(jid)

    assert synth_calls["n"] == 1
    assert len(deliveries) == 0
    assert tts_service.has_staged_tts_completion(jid) is True
    assert (storage / "outputs" / f"{jid}.wav").is_file()
    assert any("tts_completion_parked" in r.message for r in caplog.records)

    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.WAITING_CHOICE.value
        st = vc_mod.parse_choice_state(row.voice_choice_state)
        assert vc_mod.is_completion_pending_state(st) is True
        assert st.get("kind") == "tts"
        # Not refunded while parked
        bal = await ledger_mod.get_minute_balance(s, uid)
        assert int(bal.referral_seconds or 0) == 300 - drawn
        audits = (
            await s.execute(
                select(AuditLog).where(
                    AuditLog.action == "job.completion_parked",
                    AuditLog.target_id == jid,
                )
            )
        ).scalars().all()
        assert len(audits) == 1

    # DB recovers -> sweep_parked_jobs flips to QUEUED and spawns execute_tts_job
    outage_on["active"] = False
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(vc_mod, "voxcpm_capacity_available", lambda *_a, **_kw: False)

    dispatched_tasks: list[asyncio.Task] = []
    orig_create_task = asyncio.create_task

    def _capture_task(coro, *args, **kwargs):
        t = orig_create_task(coro, *args, **kwargs)
        if getattr(coro, "__qualname__", "") == "execute_tts_job":
            dispatched_tasks.append(t)
        return t

    monkeypatch.setattr(vc_mod.asyncio, "create_task", _capture_task)
    counts = await vc_mod.sweep_parked_jobs(bot=None)
    assert counts["resumed"] >= 1
    assert len(dispatched_tasks) == 1
    await asyncio.gather(*dispatched_tasks)

    # Zero re-synthesis, delivered once, settled once!
    assert synth_calls["n"] == 1
    assert len(deliveries) == 1
    assert tts_service.has_staged_tts_completion(jid) is False

    async with maker() as s:
        row_final = await s.get(Job, jid)
        assert row_final.status == JobStatus.SUCCESS.value
        assert row_final.seconds_consumed == 12
        bal_final = await ledger_mod.get_minute_balance(s, uid)
        assert int(bal_final.referral_seconds or 0) == 300 - 12


# ---------------------------------------------------------------------------
# 3. Commit-ack-drop -> retry sees SUCCESS, no double settle, delivers once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tts_commit_ack_drop_idempotent_no_double_settle(isolated_tts_db, monkeypatch):
    _engine, maker, storage = isolated_tts_db
    uid = 820003
    jid, _drawn = await _create_seeded_tts_job(maker, user_id=uid, referral_seconds=300)

    deliveries: list[str] = []

    def _fake_synth(detached_job: Job):
        out_wav = _write_valid_wav(storage / "outputs" / f"{detached_job.id}.wav", seconds=12.0)
        detached_job.tts_route = "pool"
        detached_job._cg_outcome = {"route": "pool", "pool_seconds": 12.0, "pool_requests": 1}
        return out_wav, 12.0

    async def _fake_deliver(delivered_job: Job, _out_path: Path):
        deliveries.append(str(delivered_job.id))

    dropped_once = {"done": False}

    class _AckDropSession:
        def __init__(self, inner: AsyncSession):
            self._inner = inner

        async def __aenter__(self):
            await self._inner.__aenter__()
            return self

        async def __aexit__(self, et, ev, tb):
            return await self._inner.__aexit__(et, ev, tb)

        async def commit(self):
            await self._inner.commit()
            if tts_service.has_staged_tts_completion(jid) and not dropped_once["done"]:
                dropped_once["done"] = True
                raise ConnectionResetError("connection closed after TTS commit")

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(tts_service, "_synthesize_tts_audio_sync", _fake_synth)
    monkeypatch.setattr(tts_service, "_deliver_tts_to_chat", _fake_deliver)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", lambda: _AckDropSession(maker()))

    await tts_service.execute_tts_job(jid)

    assert dropped_once["done"] is True
    assert deliveries == [jid]
    assert tts_service.has_staged_tts_completion(jid) is False

    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.SUCCESS.value
        bal = await ledger_mod.get_minute_balance(s, uid)
        assert int(bal.referral_seconds or 0) == 300 - 12


# ---------------------------------------------------------------------------
# 4. Stale recovery + orphan sweep rescue staged TTS job
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tts_stale_recovery_and_orphan_sweep_rescue_staged_job(isolated_tts_db, monkeypatch):
    _engine, maker, storage = isolated_tts_db
    uid = 820004
    jid, drawn = await _create_seeded_tts_job(maker, user_id=uid, referral_seconds=300)

    out_wav = _write_valid_wav(storage / "outputs" / f"{jid}.wav", seconds=12.0)
    tts_service._save_staged_tts_completion(
        jid,
        {
            "out_path": str(out_wav),
            "duration_sec": 12.0,
            "tts_route": "pool",
            "tts_fallback_used": False,
            "cg_outcome": {"route": "pool", "pool_seconds": 12.0, "pool_requests": 1},
        },
    )

    # Mark job as stale RUNNING
    async with maker() as s:
        job = await s.get(Job, jid)
        job.status = JobStatus.RUNNING.value
        job.started_at = utc_now() - timedelta(hours=2)
        job.created_at = utc_now() - timedelta(hours=2)
        await s.commit()

    async with maker() as s:
        recovered = await recovery_mod.recover_stale_running_jobs(
            s, bot=None, stale_timeout_seconds=60
        )
    assert jid not in recovered

    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.QUEUED.value
        assert row.started_at is None
        assert vc_mod.is_completion_pending_state(vc_mod.parse_choice_state(row.voice_choice_state))
        bal = await ledger_mod.get_minute_balance(s, uid)
        assert int(bal.referral_seconds or 0) == 300 - drawn

    # Now orphan sweep sees QUEUED + started_at=None + old created_at -> dispatches execute_tts_job
    deliveries: list[str] = []

    def _never_synth(_detached_job: Job):
        raise AssertionError("Should not re-synthesize staged TTS job!")

    async def _fake_deliver(delivered_job: Job, _out_path: Path):
        deliveries.append(str(delivered_job.id))

    monkeypatch.setattr(tts_service, "_synthesize_tts_audio_sync", _never_synth)
    monkeypatch.setattr(tts_service, "_deliver_tts_to_chat", _fake_deliver)

    spawned: list[asyncio.Task] = []
    orig_ct = asyncio.create_task

    def _cap(coro, *a, **kw):
        t = orig_ct(coro, *a, **kw)
        if getattr(coro, "__qualname__", "") == "execute_tts_job":
            spawned.append(t)
        return t

    monkeypatch.setattr(server_mod.asyncio, "create_task", _cap)
    swept = await server_mod.sweep_orphaned_queued_tts_jobs()
    assert swept == 0  # not failed!
    assert len(spawned) == 1
    await asyncio.gather(*spawned)

    assert deliveries == [jid]
    async with maker() as s:
        row_final = await s.get(Job, jid)
        assert row_final.status == JobStatus.SUCCESS.value


# ---------------------------------------------------------------------------
# 5. Regression guard: synthesis failure still ends FAILED + full refund
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tts_synthesis_failure_still_fails_and_refunds(isolated_tts_db, monkeypatch):
    _engine, maker, _storage = isolated_tts_db
    uid = 820005
    jid, drawn = await _create_seeded_tts_job(maker, user_id=uid, referral_seconds=300)
    assert drawn > 0

    def _failing_synth(_detached_job: Job):
        raise RuntimeError("upstream Gemini TTS 500")

    monkeypatch.setattr(tts_service, "_synthesize_tts_audio_sync", _failing_synth)

    await tts_service.execute_tts_job(jid)

    assert tts_service.has_staged_tts_completion(jid) is False
    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.FAILED.value
        bal = await ledger_mod.get_minute_balance(s, uid)
        assert int(bal.referral_seconds or 0) == 300
        credits = (
            await s.execute(
                select(MinuteLedgerEvent).where(
                    MinuteLedgerEvent.user_id == uid,
                    MinuteLedgerEvent.reference_id == jid,
                )
            )
        ).scalars().all()
        assert any(int(ev.seconds or 0) == drawn for ev in credits)
