"""Recap Completion Resilience Regression Tests (2026-12-07).

Covers §5 of the Completion Resilience II specification:
1. Transient DB exception on first completion attempt(s) -> retried -> SUCCESS,
   settled exactly once (recap credits + voice seconds), delivered once.
2. Persistent DB failure across all retry attempts -> parked non-terminal
   (`WAITING_CHOICE`, `completion_pending=True`) with staged `completion_meta.json`
   intact; registry NOT FAILED and NOT "Cancelled by Administrator"; NO refund;
   AuditLog + ERROR log emitted; later sweep + resume completes WITHOUT
   re-rendering (render entry point never re-invoked).
3. Genuine admin cancel during render -> cancel path taken, no delivery,
   existing refund/cancel semantics preserved.
4. Commit-ack-drop -> UPDATE + settlement persisted on DB before client-side
   exception -> next retry detects SUCCESS, skips double settle, delivers once.
5. Stale recovery (`recover_stale_running_jobs`, `reset_stale_running_recap_jobs`,
   `_fail_timed_out_recap_job`, and `process_recap_job`) protects RUNNING recaps
   with staged completion metadata by re-queueing instead of failing/refunding,
   and `is_job_voxcpm_bound` returns False for `completion_pending` recaps.
6. Regression guard: recap whose render fails (no output produced) still ends
   FAILED and refunds its reservation.
"""
from __future__ import annotations

import logging
import wave
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import exc as sa_exc, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db import session as db_session_mod
from app.db.base import Base
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import (
    AuditLog,
    Job,
    MinuteBalance,
    RecapCreditLedgerEvent,
    User,
    WalletReservation,
    utc_now,
)
from app.services import billing as billing_mod
from app.services import ledger as ledger_mod
from app.services import queue as queue_mod
from app.services import recovery as recovery_mod
from app.services import voice_choice as vc_mod
from app.webapp import api as api_mod
from app.webapp import server as server_mod
from app import worker as worker_mod


def _write_dummy_wav(path: Path, seconds: float = 5.0, rate: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return path


def _make_fake_recap_outputs(storage: Path, job_id: str) -> dict[str, Path]:
    job_dir = storage / "recap_output" / job_id
    ws_dir = job_dir / "workspace" / "edge_tts_smart_sync"
    ws_dir.mkdir(parents=True, exist_ok=True)
    video_path = ws_dir / "final_edge_tts_smart_sync.mp4"
    video_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 4096)
    audio_path = _write_dummy_wav(ws_dir / "narration.wav", seconds=5.0)
    srt_path = ws_dir / "subtitles.srt"
    srt_path.write_text("1\n00:00:00,000 --> 00:00:05,000\nမင်္ဂလာပါ\n", encoding="utf-8")
    script_path = ws_dir / "script.txt"
    script_path.write_text("မင်္ဂလာပါ ဇာတ်လမ်းအကျဉ်း", encoding="utf-8")
    return {
        "job_dir": job_dir,
        "video": video_path,
        "audio": audio_path,
        "srt": srt_path,
        "script": script_path,
    }


@pytest_asyncio.fixture
async def isolated_recap_db(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "mini_app_url", "https://example.test/app")
    monkeypatch.setattr(settings, "bot_token", "123456:test-recap-bot-token")
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "instance_primary", True)
    monkeypatch.setattr(api_mod, "RECAP_COMPLETION_RETRY_BACKOFF_SECONDS", (0.0, 0.0, 0.0, 0.0))

    db_file = tmp_path / "recap_resilience.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(api_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(worker_mod, "AsyncSessionLocal", maker)

    try:
        yield engine, maker, storage
    finally:
        await engine.dispose()


async def _seed_recap_with_reservation(
    maker: async_sessionmaker[AsyncSession],
    *,
    user_id: int,
    job_id: str,
    recap_credits_initial: int = 5,
    voice_seconds_initial: int = 600,
    reserve_recap_seconds: int = 60,
    reserve_voice_seconds: int = 60,
    status: str = JobStatus.QUEUED.value,
    started_at=None,
) -> tuple[api_mod.RecapConfigRequest, dict]:
    billing_mode = (
        billing_mod.BILLING_MODE_CREDIT_PLUS_VOICE
        if reserve_voice_seconds > 0
        else billing_mod.BILLING_MODE_CREDIT_ONLY
    )
    req = api_mod.RecapConfigRequest(
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        title="Test Recap Resilience Movie",
        voice_slug="komin",
        tts_engine="edge",
        duration_seconds=60,
    )
    async with maker() as s:
        u = User(
            id=user_id,
            username=f"recap_{user_id}",
            first_name="RecapTester",
            language_code="my",
            account_category=AccountCategory.PURCHASED.value,
            recap_credits=recap_credits_initial,
        )
        s.add(u)
        s.add(
            MinuteBalance(
                user_id=user_id,
                purchased_seconds=voice_seconds_initial,
                welcome_seconds=0,
                daily_free_seconds=0,
                monthly_free_seconds=0,
            )
        )
        await s.commit()

        await billing_mod.reserve_for_job(
            s,
            user_id=user_id,
            job_id=job_id,
            job_type=JobType.RECAP.value,
            billing_mode=billing_mode,
            reserve_recap_seconds=reserve_recap_seconds,
            reserve_voice_seconds=reserve_voice_seconds,
        )
        job = Job(
            id=job_id,
            user_id=user_id,
            chat_id=user_id,
            status=status,
            started_at=started_at,
            job_type=JobType.RECAP.value,
            engine="recap",
            preset_voice="komin",
            input_text="Test Recap Resilience Movie",
            source_audio_path=req.url,
            seconds_estimated=60,
            recap_config=api_mod._persisted_recap_state(
                req,
                credit_deducted=True,
                credits_charged=1.0,
                is_vip=True,
                phase="full",
                estimated_parts=1,
                source_duration_seconds=60.0,
                tiered_pricing=True,
                max_quality_surcharge=0,
                billing_mode=billing_mode,
                recap_seconds_held=reserve_recap_seconds,
                voice_seconds_held=reserve_voice_seconds,
            ),
        )
        s.add(job)
        await s.commit()

    entry = {
        "id": job_id,
        "job_id": job_id,
        "user_id": user_id,
        "chat_id": user_id,
        "status": "QUEUED",
        "progress": 0,
        "step": "Queued",
        "title": "Test Recap Resilience Movie",
        "url": req.url,
        "source_type": "url",
        "credit_deducted": True,
        "credits_charged": 1.0,
        "credit_refunded": False,
        "voice_refunded": False,
        "billing_mode": billing_mode,
        "recap_seconds_held": reserve_recap_seconds,
        "voice_seconds_held": reserve_voice_seconds,
        "is_vip": True,
        "tiered_pricing": True,
        "max_quality_surcharge": 0,
        "created_at": utc_now().timestamp(),
        "stage_timings": {},
    }
    api_mod.RECAP_JOBS_REGISTRY[job_id] = entry
    return req, entry


def _patch_recap_pipeline_stub(
    monkeypatch,
    storage: Path,
    *,
    render_counter: dict,
    fail_with: Exception | None = None,
    on_render_hook=None,
) -> dict:
    """Stub heavy recap render/delivery collaborators so tests run in milliseconds."""
    sent_messages: list[dict] = []
    sent_videos: list[dict] = []

    class _FakeBotSession:
        async def close(self):
            return None

    class _FakeBot:
        def __init__(self, **_kw):
            self.session = _FakeBotSession()

        async def send_message(self, **kw):
            sent_messages.append(kw)
            return MagicMock(message_id=901)

    async def _fake_send_delivery(**kw):
        sent_videos.append(kw)
        return True, None

    def _fake_generate_recap_video(self, **kw):
        render_counter["calls"] += 1
        jid = kw.get("job_id")
        if on_render_hook is not None:
            on_render_hook(jid)
        if fail_with is not None:
            raise fail_with
        files = _make_fake_recap_outputs(storage, jid)
        return {
            "final_video": str(files["video"]),
            "audio": str(files["audio"]),
            "srt": str(files["srt"]),
            "script": str(files["script"]),
            "final_script": "မင်္ဂလာပါ ဇာတ်လမ်းအကျဉ်း",
            "title": "Test Recap Resilience Movie",
            "duration": 55,
            "actual_voice_seconds": 55,
            "audio_duration": 55.0,
            "voice_outcome": {"actual_engine": "edge", "fallback_used": False},
        }

    from app.services import downloader as dl_mod
    from app.services import url_safety as us_mod

    monkeypatch.setattr(dl_mod, "unshorten_url", lambda u: u)
    monkeypatch.setattr(us_mod, "validate_public_url", lambda u: u)
    monkeypatch.setattr(dl_mod.MediaDownloader, "generate_recap_video", _fake_generate_recap_video)
    monkeypatch.setattr(api_mod, "create_telegram_bot", lambda **_kw: _FakeBot())
    monkeypatch.setattr(api_mod, "_send_recap_telegram_delivery", _fake_send_delivery)

    return {"sent_messages": sent_messages, "sent_videos": sent_videos}


# ---------------------------------------------------------------------------
# 1. Transient DB error on completion -> retried -> SUCCESS + settled once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recap_transient_db_failure_retries_and_succeeds_once(isolated_recap_db, monkeypatch):
    _engine, maker, storage = isolated_recap_db
    uid, jid = 810001, "rc_resil_transient_01"
    req, _entry = await _seed_recap_with_reservation(
        maker,
        user_id=uid,
        job_id=jid,
        recap_credits_initial=5,
        voice_seconds_initial=600,
        reserve_recap_seconds=60,
        reserve_voice_seconds=60,
    )
    render_counter = {"calls": 0}
    delivery_spy = _patch_recap_pipeline_stub(monkeypatch, storage, render_counter=render_counter)

    failures_left = {"n": 2}
    completion_attempts = {"n": 0}

    class _FlakySessionProxy:
        def __init__(self, inner: AsyncSession):
            self._inner = inner

        async def __aenter__(self):
            await self._inner.__aenter__()
            return self

        async def __aexit__(self, et, ev, tb):
            return await self._inner.__aexit__(et, ev, tb)

        async def commit(self):
            if api_mod.has_staged_recap_completion(jid):
                completion_attempts["n"] += 1
                if failures_left["n"] > 0:
                    failures_left["n"] -= 1
                    raise sa_exc.TimeoutError(
                        "QueuePool limit of size 6 overflow 1 reached, connection timed out"
                    )
            return await self._inner.commit()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", lambda: _FlakySessionProxy(maker()))
    monkeypatch.setattr(api_mod, "AsyncSessionLocal", lambda: _FlakySessionProxy(maker()))

    try:
        await api_mod._execute_recap_background_job(
            job_id=jid, req=req, user_id=uid, chat_id=uid, is_vip=True, credit_deducted=True
        )
    finally:
        api_mod.RECAP_JOBS_REGISTRY.pop(jid, None)

    assert render_counter["calls"] == 1
    assert completion_attempts["n"] >= 3  # 2 timeouts + 1 clean completion commit
    assert len(delivery_spy["sent_messages"]) == 1
    assert api_mod.has_staged_recap_completion(jid) is False

    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.SUCCESS.value
        res_row = (
            await s.execute(select(WalletReservation).where(WalletReservation.job_id == jid))
        ).scalar_one()
        assert res_row.status == "SETTLED"
        # Recap credit settled once (60s == 1 credit), voice settled once (55s actual)
        u = await s.get(User, uid)
        assert int(u.recap_credits or 0) == 4
        bal = await ledger_mod.get_minute_balance(s, uid)
        assert bal.purchased_seconds == 600 - 55
        assert bal.reserved_purchased_seconds == 0


# ---------------------------------------------------------------------------
# 2. Persistent DB failure -> parks non-terminal -> resumes with 0 re-render
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recap_persistent_db_failure_parks_and_resumes_without_rerender(
    isolated_recap_db, monkeypatch, caplog
):
    _engine, maker, storage = isolated_recap_db
    uid, jid = 810002, "rc_resil_park_02"
    req, _entry = await _seed_recap_with_reservation(
        maker,
        user_id=uid,
        job_id=jid,
        recap_credits_initial=5,
        voice_seconds_initial=600,
        reserve_recap_seconds=60,
        reserve_voice_seconds=60,
    )
    render_counter = {"calls": 0}
    delivery_spy = _patch_recap_pipeline_stub(monkeypatch, storage, render_counter=render_counter)

    # Fail every completion commit during Pass 1, but allow the park write so
    # the job parks cleanly into WAITING_CHOICE + AuditLog.
    fail_completion_commits = {"enabled": True}

    class _CompletionOutageProxy:
        def __init__(self, inner: AsyncSession):
            self._inner = inner
            self._saw_success_update = False

        async def __aenter__(self):
            await self._inner.__aenter__()
            return self

        async def __aexit__(self, et, ev, tb):
            return await self._inner.__aexit__(et, ev, tb)

        async def execute(self, stmt, *args, **kwargs):
            if fail_completion_commits["enabled"] and api_mod.has_staged_recap_completion(jid):
                sql_txt = str(stmt)
                if "UPDATE jobs" in sql_txt and "voice_choice_state" not in sql_txt.lower():
                    self._saw_success_update = True
            return await self._inner.execute(stmt, *args, **kwargs)

        async def commit(self):
            if fail_completion_commits["enabled"] and self._saw_success_update:
                raise sa_exc.OperationalError("commit failed", {}, Exception("DB outage"))
            return await self._inner.commit()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", lambda: _CompletionOutageProxy(maker()))
    monkeypatch.setattr(api_mod, "AsyncSessionLocal", lambda: _CompletionOutageProxy(maker()))

    try:
        with caplog.at_level(logging.ERROR):
            await api_mod._execute_recap_background_job(
                job_id=jid, req=req, user_id=uid, chat_id=uid, is_vip=True, credit_deducted=True
            )

        assert render_counter["calls"] == 1
        assert len(delivery_spy["sent_messages"]) == 0
        assert api_mod.has_staged_recap_completion(jid) is True
        # Registry MUST NOT be FAILED or "Cancelled by Administrator"
        reg_entry = api_mod.RECAP_JOBS_REGISTRY[jid]
        assert reg_entry["status"] != "FAILED"
        assert "Cancelled by Administrator" not in str(reg_entry.get("error_message") or "")
        assert reg_entry.get("credit_refunded") is False
        assert any("recap_completion_parked" in r.message for r in caplog.records)

        async with maker() as s:
            row = await s.get(Job, jid)
            assert row.status == JobStatus.WAITING_CHOICE.value
            vc_state = vc_mod.parse_choice_state(row.voice_choice_state)
            assert vc_mod.is_completion_pending_state(vc_state) is True
            assert queue_mod.is_job_voxcpm_bound(row) is False
            res_row = (
                await s.execute(select(WalletReservation).where(WalletReservation.job_id == jid))
            ).scalar_one()
            assert res_row.status == "RESERVED"
            audits = (
                await s.execute(
                    select(AuditLog).where(
                        AuditLog.action == "job.completion_parked",
                        AuditLog.target_id == jid,
                    )
                )
            ).scalars().all()
            assert len(audits) == 1

        # Pass 2: DB recovers -> sweep_parked_jobs re-queues -> resume completes with 0 re-render
        fail_completion_commits["enabled"] = False
        monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
        monkeypatch.setattr(api_mod, "AsyncSessionLocal", maker)
        monkeypatch.setattr(vc_mod, "voxcpm_capacity_available", lambda *_a, **_kw: False)
        sweep_counts = await vc_mod.sweep_parked_jobs(bot=None)
        assert sweep_counts["resumed"] >= 1

        async with maker() as s:
            row_after_sweep = await s.get(Job, jid)
            assert row_after_sweep.status == JobStatus.QUEUED.value

        await api_mod._execute_recap_background_job(
            job_id=jid, req=req, user_id=uid, chat_id=uid, is_vip=True, credit_deducted=True
        )
    finally:
        api_mod.RECAP_JOBS_REGISTRY.pop(jid, None)

    # Render pipeline was NEVER called a second time!
    assert render_counter["calls"] == 1
    assert len(delivery_spy["sent_messages"]) == 1
    assert api_mod.has_staged_recap_completion(jid) is False

    async with maker() as s:
        row_final = await s.get(Job, jid)
        assert row_final.status == JobStatus.SUCCESS.value
        res_row = (
            await s.execute(select(WalletReservation).where(WalletReservation.job_id == jid))
        ).scalar_one()
        assert res_row.status == "SETTLED"
        u = await s.get(User, uid)
        assert int(u.recap_credits or 0) == 4


# ---------------------------------------------------------------------------
# 3. Genuine admin cancel during render -> cancel path taken, no delivery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recap_genuine_admin_cancel_during_render_not_resurrected(
    isolated_recap_db, monkeypatch
):
    _engine, maker, storage = isolated_recap_db
    uid, jid = 810003, "rc_resil_cancel_03"
    req, _entry = await _seed_recap_with_reservation(
        maker,
        user_id=uid,
        job_id=jid,
        recap_credits_initial=5,
        voice_seconds_initial=0,
        reserve_recap_seconds=60,
        reserve_voice_seconds=0,
    )
    render_counter = {"calls": 0}

    def _cancel_in_db_mid_render(_jid):
        # Simulate an admin cancelling the job in DB while the render thread is running.
        import sqlite3

        db_path = str(_engine.url.database)
        conn = sqlite3.connect(db_path)
        conn.execute(
            "UPDATE jobs SET status = ?, error_message = ? WHERE id = ?",
            (JobStatus.CANCELLED.value, "Cancelled by Administrator", jid),
        )
        conn.commit()
        conn.close()

    delivery_spy = _patch_recap_pipeline_stub(
        monkeypatch, storage, render_counter=render_counter, on_render_hook=_cancel_in_db_mid_render
    )

    try:
        await api_mod._execute_recap_background_job(
            job_id=jid, req=req, user_id=uid, chat_id=uid, is_vip=True, credit_deducted=True
        )
        reg_entry = api_mod.RECAP_JOBS_REGISTRY[jid]
        assert reg_entry["status"] == "FAILED"
        assert "Cancelled by Administrator" in str(reg_entry.get("error_message") or "")
    finally:
        api_mod.RECAP_JOBS_REGISTRY.pop(jid, None)

    assert render_counter["calls"] == 1
    assert len(delivery_spy["sent_videos"]) == 0
    assert len(delivery_spy["sent_messages"]) == 0
    assert api_mod.has_staged_recap_completion(jid) is False

    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.CANCELLED.value


# ---------------------------------------------------------------------------
# 4. Commit-ack-drop -> retry sees SUCCESS, no double settle, delivers once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recap_commit_ack_drop_idempotent_no_double_settle(isolated_recap_db, monkeypatch):
    _engine, maker, storage = isolated_recap_db
    uid, jid = 810004, "rc_resil_ackdrop_04"
    req, _entry = await _seed_recap_with_reservation(
        maker,
        user_id=uid,
        job_id=jid,
        recap_credits_initial=5,
        voice_seconds_initial=600,
        reserve_recap_seconds=60,
        reserve_voice_seconds=60,
    )
    render_counter = {"calls": 0}
    delivery_spy = _patch_recap_pipeline_stub(monkeypatch, storage, render_counter=render_counter)

    dropped_once = {"done": False}

    class _AckDropProxy:
        def __init__(self, inner: AsyncSession):
            self._inner = inner

        async def __aenter__(self):
            await self._inner.__aenter__()
            return self

        async def __aexit__(self, et, ev, tb):
            return await self._inner.__aexit__(et, ev, tb)

        async def commit(self):
            await self._inner.commit()
            if api_mod.has_staged_recap_completion(jid) and not dropped_once["done"]:
                dropped_once["done"] = True
                raise ConnectionResetError("connection closed after server commit")

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", lambda: _AckDropProxy(maker()))
    monkeypatch.setattr(api_mod, "AsyncSessionLocal", lambda: _AckDropProxy(maker()))

    try:
        await api_mod._execute_recap_background_job(
            job_id=jid, req=req, user_id=uid, chat_id=uid, is_vip=True, credit_deducted=True
        )
    finally:
        api_mod.RECAP_JOBS_REGISTRY.pop(jid, None)

    assert dropped_once["done"] is True
    assert render_counter["calls"] == 1
    assert len(delivery_spy["sent_messages"]) == 1
    assert api_mod.has_staged_recap_completion(jid) is False

    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.SUCCESS.value
        res_row = (
            await s.execute(select(WalletReservation).where(WalletReservation.job_id == jid))
        ).scalar_one()
        assert res_row.status == "SETTLED"
        u = await s.get(User, uid)
        assert int(u.recap_credits or 0) == 4
        bal = await ledger_mod.get_minute_balance(s, uid)
        assert bal.purchased_seconds == 600 - 55


# ---------------------------------------------------------------------------
# 5. Stale recovery & worker timeout rescue staged recap instead of failing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recap_stale_recovery_requeues_staged_job_instead_of_failing(
    isolated_recap_db, monkeypatch
):
    _engine, maker, storage = isolated_recap_db
    stale_time = utc_now() - timedelta(hours=2)

    # 5a: recover_stale_running_jobs
    jid_a = "rc_resil_stale_rec_a"
    await _seed_recap_with_reservation(
        maker, user_id=810011, job_id=jid_a, status=JobStatus.RUNNING.value, started_at=stale_time
    )
    files_a = _make_fake_recap_outputs(storage, jid_a)
    api_mod._save_staged_recap_completion(jid_a, {"db_video_path": str(files_a["video"]), "real_seconds": 55})

    async with maker() as s:
        recovered = await recovery_mod.recover_stale_running_jobs(
            s, bot=None, recap_stale_timeout_seconds=60
        )
    assert jid_a not in recovered

    async with maker() as s:
        row_a = await s.get(Job, jid_a)
        assert row_a.status == JobStatus.QUEUED.value
        assert vc_mod.is_completion_pending_state(vc_mod.parse_choice_state(row_a.voice_choice_state))
        assert queue_mod.is_job_voxcpm_bound(row_a) is False
        res_a = (
            await s.execute(select(WalletReservation).where(WalletReservation.job_id == jid_a))
        ).scalar_one()
        assert res_a.status == "RESERVED"

    # 5b: reset_stale_running_recap_jobs (server.py)
    jid_b = "rc_resil_stale_srv_b"
    await _seed_recap_with_reservation(
        maker, user_id=810012, job_id=jid_b, status=JobStatus.RUNNING.value, started_at=stale_time
    )
    files_b = _make_fake_recap_outputs(storage, jid_b)
    api_mod._save_staged_recap_completion(jid_b, {"db_video_path": str(files_b["video"]), "real_seconds": 55})
    api_mod.RECAP_JOBS_REGISTRY.pop(jid_b, None)

    reset_count = await server_mod.reset_stale_running_recap_jobs()
    assert reset_count >= 1

    async with maker() as s:
        row_b = await s.get(Job, jid_b)
        assert row_b.status == JobStatus.QUEUED.value
        assert vc_mod.is_completion_pending_state(vc_mod.parse_choice_state(row_b.voice_choice_state))
        res_b = (
            await s.execute(select(WalletReservation).where(WalletReservation.job_id == jid_b))
        ).scalar_one()
        assert res_b.status == "RESERVED"

    # 5c: worker._fail_timed_out_recap_job rescues staged recap
    jid_c = "rc_resil_worker_to_c"
    await _seed_recap_with_reservation(
        maker, user_id=810013, job_id=jid_c, status=JobStatus.RUNNING.value, started_at=stale_time
    )
    files_c = _make_fake_recap_outputs(storage, jid_c)
    api_mod._save_staged_recap_completion(jid_c, {"db_video_path": str(files_c["video"]), "real_seconds": 55})

    await worker_mod._fail_timed_out_recap_job(jid_c)
    async with maker() as s:
        row_c = await s.get(Job, jid_c)
        assert row_c.status == JobStatus.QUEUED.value
        assert vc_mod.is_completion_pending_state(vc_mod.parse_choice_state(row_c.voice_choice_state))

    # 5d: worker.process_recap_job does not mark FAILED when parked/staged
    jid_d = "rc_resil_worker_proc_d"
    await _seed_recap_with_reservation(
        maker, user_id=810014, job_id=jid_d, status=JobStatus.RUNNING.value, started_at=utc_now()
    )
    files_d = _make_fake_recap_outputs(storage, jid_d)
    api_mod._save_staged_recap_completion(jid_d, {"db_video_path": str(files_d["video"]), "real_seconds": 55})

    async def _boom_exec(*_a, **_kw):
        raise RuntimeError("transient post-render error")

    monkeypatch.setattr(api_mod, "_execute_recap_background_job", _boom_exec)
    async with maker() as s:
        job_d = await s.get(Job, jid_d)
        ok = await worker_mod.process_recap_job(s, job_d)
    assert ok is False
    async with maker() as s:
        row_d = await s.get(Job, jid_d)
        assert row_d.status != JobStatus.FAILED.value

    for j in (jid_a, jid_b, jid_c, jid_d):
        api_mod.RECAP_JOBS_REGISTRY.pop(j, None)


# ---------------------------------------------------------------------------
# 6. Regression guard: render failure (no output) still ends FAILED + refunded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recap_render_failure_still_fails_and_refunds(isolated_recap_db, monkeypatch):
    _engine, maker, storage = isolated_recap_db
    uid, jid = 810006, "rc_resil_renderfail_06"
    req, _entry = await _seed_recap_with_reservation(
        maker,
        user_id=uid,
        job_id=jid,
        recap_credits_initial=5,
        voice_seconds_initial=600,
        reserve_recap_seconds=60,
        reserve_voice_seconds=60,
    )
    render_counter = {"calls": 0}
    delivery_spy = _patch_recap_pipeline_stub(
        monkeypatch,
        storage,
        render_counter=render_counter,
        fail_with=RuntimeError("ffmpeg render crashed"),
    )

    try:
        await api_mod._execute_recap_background_job(
            job_id=jid, req=req, user_id=uid, chat_id=uid, is_vip=True, credit_deducted=True
        )
    finally:
        api_mod.RECAP_JOBS_REGISTRY.pop(jid, None)

    assert render_counter["calls"] == 1
    assert len(delivery_spy["sent_videos"]) == 0
    assert api_mod.has_staged_recap_completion(jid) is False

    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.FAILED.value
        res_row = (
            await s.execute(select(WalletReservation).where(WalletReservation.job_id == jid))
        ).scalar_one()
        assert res_row.status == "RELEASED"
        u = await s.get(User, uid)
        assert int(u.recap_credits or 0) == 5
        bal = await ledger_mod.get_minute_balance(s, uid)
        assert bal.purchased_seconds == 600
        assert bal.reserved_purchased_seconds == 0


# ---------------------------------------------------------------------------
# 7. §3.9 Orphaned RUNNING Recaps (2026-12-07 Addendum)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recap_orphan_stale_checkpoint_fails_and_settles_once(
    isolated_recap_db, monkeypatch, caplog
):
    """§3.9 (5a): RUNNING recap with no registry entry and stale checkpoint/witness
    (no resumable pipeline checkpoint) is resolved to FAILED + 100% refund via
    settle_job_reservation(actual=0) exactly once, with AuditLog + ERROR log."""
    import json
    import os
    import time

    _engine, maker, storage = isolated_recap_db
    uid, jid = 810091, "rc_orphan_stale_01"
    stale_time = utc_now() - timedelta(hours=2)
    await _seed_recap_with_reservation(
        maker,
        user_id=uid,
        job_id=jid,
        recap_credits_initial=5,
        voice_seconds_initial=600,
        reserve_recap_seconds=60,
        reserve_voice_seconds=60,
        status=JobStatus.RUNNING.value,
        started_at=stale_time,
    )
    # Simulate container restart: in-memory registry vanished
    api_mod.RECAP_JOBS_REGISTRY.pop(jid, None)

    # Stale stage witness file (mtime 2 hours ago, no resumable pipeline checkpoint)
    job_dir = storage / "recap_output" / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    witness = job_dir / "progress_stage.json"
    witness.write_text(json.dumps({"stage": "overlay"}), encoding="utf-8")
    old_epoch = time.time() - 7200
    os.utime(witness, (old_epoch, old_epoch))

    monkeypatch.setattr(api_mod, "_send_recap_failure_dm", AsyncMock(return_value=False))

    with caplog.at_level(logging.ERROR):
        handled_1 = await server_mod.reset_stale_running_recap_jobs(
            liveness_guard=True, inactivity_seconds=2700
        )
    assert handled_1 == 1
    assert any("recap_orphan_failed" in r.message for r in caplog.records)

    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.FAILED.value
        assert row.finished_at is not None
        res_row = (
            await s.execute(select(WalletReservation).where(WalletReservation.job_id == jid))
        ).scalar_one()
        assert res_row.status == "SETTLED"
        assert int(res_row.settled_recap_seconds or 0) == 0
        assert int(res_row.settled_voice_seconds or 0) == 0
        assert int(res_row.refunded_recap_seconds or 0) == 60
        assert int(res_row.refunded_voice_seconds or 0) == 60
        u = await s.get(User, uid)
        assert int(u.recap_credits or 0) == 5
        bal = await ledger_mod.get_minute_balance(s, uid)
        assert bal.purchased_seconds == 600
        assert bal.reserved_purchased_seconds == 0
        audits = (
            await s.execute(
                select(AuditLog).where(
                    AuditLog.action == "recap.orphan_failed",
                    AuditLog.target_id == jid,
                )
            )
        ).scalars().all()
        assert len(audits) == 1

    # Second sweep is a strict no-op — settlement/refund happens exactly once
    handled_2 = await server_mod.reset_stale_running_recap_jobs(
        liveness_guard=True, inactivity_seconds=2700
    )
    assert handled_2 == 0
    async with maker() as s:
        u2 = await s.get(User, uid)
        assert int(u2.recap_credits or 0) == 5
        bal2 = await ledger_mod.get_minute_balance(s, uid)
        assert bal2.purchased_seconds == 600


@pytest.mark.asyncio
async def test_recap_orphan_with_valid_checkpoint_resumes_safely(
    isolated_recap_db, monkeypatch
):
    """§3.9 (2): Orphaned RUNNING recap with intact resumable checkpoint on disk
    and under the reset cap is safely re-queued to resume from checkpoint."""
    import json
    import os
    import time

    _engine, maker, storage = isolated_recap_db
    uid, jid = 810092, "rc_orphan_resume_02"
    stale_time = utc_now() - timedelta(hours=2)
    await _seed_recap_with_reservation(
        maker,
        user_id=uid,
        job_id=jid,
        recap_credits_initial=5,
        voice_seconds_initial=600,
        reserve_recap_seconds=60,
        reserve_voice_seconds=60,
        status=JobStatus.RUNNING.value,
        started_at=stale_time,
    )
    api_mod.RECAP_JOBS_REGISTRY.pop(jid, None)

    job_dir = storage / "recap_output" / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    plan_ckpt = job_dir / "recap_plan.json"
    plan_ckpt.write_text(json.dumps({"segments": [{"id": 1, "text": "hello"}]}), encoding="utf-8")
    old_epoch = time.time() - 7200
    os.utime(plan_ckpt, (old_epoch, old_epoch))

    handled = await server_mod.reset_stale_running_recap_jobs(
        liveness_guard=True, inactivity_seconds=2700
    )
    assert handled == 1

    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.QUEUED.value
        assert row.started_at is None
        res_row = (
            await s.execute(select(WalletReservation).where(WalletReservation.job_id == jid))
        ).scalar_one()
        assert res_row.status == "RESERVED"
        audits = (
            await s.execute(
                select(AuditLog).where(
                    AuditLog.action == "recap.orphan_resumed",
                    AuditLog.target_id == jid,
                )
            )
        ).scalars().all()
        assert len(audits) == 1


@pytest.mark.asyncio
async def test_recap_live_job_with_fresh_checkpoint_or_registry_untouched(
    isolated_recap_db, monkeypatch
):
    """§3.9 (5b): Live RUNNING recaps (fresh checkpoint file OR active in-process
    registry entry) are NEVER touched even when started_at exceeds the threshold."""
    import json

    _engine, maker, storage = isolated_recap_db
    stale_started = utc_now() - timedelta(hours=2)

    # Job A: no registry entry, but fresh checkpoint file written moments ago
    jid_fresh_ckpt = "rc_live_fresh_ckpt_01"
    await _seed_recap_with_reservation(
        maker,
        user_id=810093,
        job_id=jid_fresh_ckpt,
        status=JobStatus.RUNNING.value,
        started_at=stale_started,
    )
    api_mod.RECAP_JOBS_REGISTRY.pop(jid_fresh_ckpt, None)
    job_dir_a = storage / "recap_output" / jid_fresh_ckpt
    job_dir_a.mkdir(parents=True, exist_ok=True)
    (job_dir_a / "progress_stage.json").write_text(
        json.dumps({"stage": "tts"}), encoding="utf-8"
    )

    # Job B: no disk checkpoint, but active entry in RECAP_JOBS_REGISTRY
    jid_live_reg = "rc_live_registry_02"
    await _seed_recap_with_reservation(
        maker,
        user_id=810094,
        job_id=jid_live_reg,
        status=JobStatus.RUNNING.value,
        started_at=stale_started,
    )
    api_mod.RECAP_JOBS_REGISTRY[jid_live_reg]["status"] = "RUNNING"

    try:
        handled_srv = await server_mod.reset_stale_running_recap_jobs(
            liveness_guard=True, inactivity_seconds=2700
        )
        assert handled_srv == 0

        async with maker() as s:
            recovered_worker = await recovery_mod.recover_stale_running_jobs(
                s, bot=None, recap_stale_timeout_seconds=2700
            )
        assert jid_fresh_ckpt not in recovered_worker
        assert jid_live_reg not in recovered_worker

        async with maker() as s:
            for jid in (jid_fresh_ckpt, jid_live_reg):
                row = await s.get(Job, jid)
                assert row.status == JobStatus.RUNNING.value
                res_row = (
                    await s.execute(select(WalletReservation).where(WalletReservation.job_id == jid))
                ).scalar_one()
                assert res_row.status == "RESERVED"
    finally:
        api_mod.RECAP_JOBS_REGISTRY.pop(jid_live_reg, None)

