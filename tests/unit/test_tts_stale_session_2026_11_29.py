"""Regression tests for Part B (2026-11-29): stale-session / long-await DB hazards.

Covers:
1. `execute_tts_job`: zero active DB sessions held during `_synthesize_tts_audio_sync`
   and `_deliver_tts_to_chat`; pre-synthesis sessions forcibly invalidated ("connection is closed")
   mid-flight while the job still finishes `SUCCESS` with exact referral & CG pool settlement.
2. `execute_tts_job`: mid-synthesis `CANCELLED` race from an independent DB connection keeps
   `CANCELLED`, refunds 100% of referral draw, records 0 CG pool usage, unlinks `out_path`,
   and skips delivery.
3. `worker.process_single_job`: zero open transaction held during `sync_output_to_cloud`
   (before wallet settlement) and zero open transaction held during `bot.send_audio`
   (before final `SUCCESS` update).
4. `api.save_tts_gemini_key`: `db.in_transaction()` is False during `validate_gemini_key`.
"""

from __future__ import annotations

import sqlite3
import wave
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config.settings import settings
from app.db import session as session_mod
from app.models.enums import AccountCategory, JobStatus, VoiceModelStatus, VoiceModelType
from app.models.schema import Base, Job, User, VoiceModel
from app.services import gemini_key_service as gks
from app.services import tts_service
from app.services.ledger import get_minute_balance, get_or_create_user
from app.services.queue import create_voice_clone_job


def _write_wav(path: Path, seconds: float = 1.0, rate: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return path


class _DeadConnectionError(Exception):
    """Simulates asyncpg.exceptions._base.InterfaceError: connection is closed."""


class _TrackedSessionProxy:
    """Proxy around AsyncSession that tracks open lifetime and supports mid-flight poisoning."""

    def __init__(self, real_session: AsyncSession, tracker: "_TrackingSessionMaker") -> None:
        self._real = real_session
        self._tracker = tracker
        self.poisoned = False
        self.closed = False

    def _check_alive(self) -> None:
        if self.poisoned:
            raise _DeadConnectionError("connection is closed")

    async def __aenter__(self) -> "_TrackedSessionProxy":
        await self._real.__aenter__()
        self._tracker.active_sessions.add(self)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._tracker.active_sessions.discard(self)
        self.closed = True
        await self._real.__aexit__(exc_type, exc, tb)

    async def execute(self, *args, **kwargs):
        self._check_alive()
        return await self._real.execute(*args, **kwargs)

    async def commit(self):
        self._check_alive()
        return await self._real.commit()

    async def flush(self, *args, **kwargs):
        self._check_alive()
        return await self._real.flush(*args, **kwargs)

    async def rollback(self):
        self._check_alive()
        return await self._real.rollback()

    async def refresh(self, *args, **kwargs):
        self._check_alive()
        return await self._real.refresh(*args, **kwargs)

    def add(self, instance, _warn: bool = True) -> None:
        self._check_alive()
        self._real.add(instance, _warn=_warn)

    def expunge(self, instance) -> None:
        self._real.expunge(instance)

    def __getattr__(self, name: str):
        return getattr(self._real, name)


class _TrackingSessionMaker:
    def __init__(self, base_maker: async_sessionmaker[AsyncSession]) -> None:
        self._base_maker = base_maker
        self.all_sessions: list[_TrackedSessionProxy] = []
        self.active_sessions: set[_TrackedSessionProxy] = set()

    def __call__(self) -> _TrackedSessionProxy:
        proxy = _TrackedSessionProxy(self._base_maker(), self)
        self.all_sessions.append(proxy)
        return proxy


@pytest_asyncio.fixture
async def tracked_tts_db(monkeypatch, tmp_path):
    db_file = tmp_path / "tts_stale_session.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    raw_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tracker = _TrackingSessionMaker(raw_maker)
    monkeypatch.setattr(session_mod, "AsyncSessionLocal", tracker)
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "bot_token", "")
    yield db_file, raw_maker, tracker
    await engine.dispose()


@pytest.mark.asyncio
async def test_execute_tts_job_survives_connection_death_during_synthesis(
    tracked_tts_db, monkeypatch, tmp_path
):
    _db_file, raw_maker, tracker = tracked_tts_db

    async with raw_maker() as seed_s:
        user, _ = await get_or_create_user(seed_s, 881001)
        bal = await get_minute_balance(seed_s, user.id)
        bal.referral_seconds = 300
        await seed_s.commit()

        text = "မင်္ဂလာပါ ခင်ဗျာ။ ဒီနေ့ အသံစမ်းသပ်ချက် ဖြစ်ပါတယ်။ " * 12
        job, reason = await tts_service.create_tts_job(
            seed_s,
            user.id,
            text=text,
            engine="gemini",
            voice="Iapetus",
            speed_rate="+0%",
        )
        await seed_s.commit()
        assert job is not None and reason == "QUEUED"
        job_id = job.id
        bal_after_draw = await get_minute_balance(seed_s, user.id)
        drawn_at_submit = 300 - int(bal_after_draw.referral_seconds or 0)
        assert drawn_at_submit > 15

    synth_observations: list[dict] = []
    deliveries: list[tuple[Job, Path]] = []

    def _fake_synth(detached_job: Job):
        # 1. Zero active DB sessions held during long synthesis!
        synth_observations.append(
            {
                "active_count": len(tracker.active_sessions),
                "prior_sessions": len(tracker.all_sessions),
                "is_detached": sa_inspect(detached_job).session is None,
                "has_route_ctx": getattr(detached_job, "_cg_route_ctx", None) is not None,
            }
        )
        # 2. Simulate 60s idle_in_transaction_session_timeout / Supavisor reaping
        #    every session created before synthesis finished.
        for prior in tracker.all_sessions:
            prior.poisoned = True

        out_wav = _write_wav(tmp_path / "outputs" / f"{detached_job.id}.wav", seconds=12.0)
        detached_job.tts_route = "pool"
        detached_job._cg_outcome = {
            "route": "pool",
            "pool_seconds": 12.0,
            "pool_requests": 2,
            "own_key_invalid": False,
            "taste_blocked": False,
        }
        return out_wav, 12.2

    async def _fake_deliver(delivered_job: Job, out_path: Path) -> None:
        assert len(tracker.active_sessions) == 0
        assert sa_inspect(delivered_job).session is None
        deliveries.append((delivered_job, out_path))

    monkeypatch.setattr(tts_service, "_synthesize_tts_audio_sync", _fake_synth)
    monkeypatch.setattr(tts_service, "_deliver_tts_to_chat", _fake_deliver)

    await tts_service.execute_tts_job(job_id)

    assert synth_observations == [
        {
            "active_count": 0,
            "prior_sessions": 1,
            "is_detached": True,
            "has_route_ctx": True,
        }
    ]
    assert len(deliveries) == 1
    assert deliveries[0][0].seconds_consumed == 12
    assert deliveries[0][0].tts_route == "pool"

    async with raw_maker() as verify_s:
        row = (await verify_s.execute(select(Job).where(Job.id == job_id))).scalar_one()
        assert row.status == JobStatus.SUCCESS.value
        assert row.seconds_consumed == 12
        assert row.tts_route == "pool"
        assert Path(row.result_path).is_file()
        final_bal = await get_minute_balance(verify_s, user.id)
        # Settled to actual 12s; unused over-draw refunded cleanly.
        assert int(final_bal.referral_seconds or 0) == 300 - 12
        assert await gks.taste_used_seconds(verify_s, user.id) == pytest.approx(12.0)
        assert await gks.free_budget_used_requests(verify_s) == 2


@pytest.mark.asyncio
async def test_execute_tts_job_mid_synthesis_cancel_keeps_cancelled_and_refunds_full(
    tracked_tts_db, monkeypatch, tmp_path
):
    db_file, raw_maker, tracker = tracked_tts_db

    async with raw_maker() as seed_s:
        user, _ = await get_or_create_user(seed_s, 881002)
        bal = await get_minute_balance(seed_s, user.id)
        bal.referral_seconds = 180
        await seed_s.commit()

        job, reason = await tts_service.create_tts_job(
            seed_s,
            user.id,
            text="မင်္ဂလာပါ ခင်ဗျာ။ " * 15,
            engine="gemini",
            voice="Kore",
            speed_rate="+0%",
        )
        await seed_s.commit()
        assert job is not None and reason == "QUEUED"
        job_id = job.id

    deliveries: list[tuple[Job, Path]] = []
    created_out_paths: list[Path] = []

    def _fake_synth_with_concurrent_cancel(detached_job: Job):
        assert len(tracker.active_sessions) == 0
        for prior in tracker.all_sessions:
            prior.poisoned = True

        # Independent connection cancels the job while synthesis is running.
        conn = sqlite3.connect(str(db_file), timeout=10.0)
        try:
            conn.execute(
                "UPDATE jobs SET status = ? WHERE id = ?",
                (JobStatus.CANCELLED.value, detached_job.id),
            )
            conn.commit()
        finally:
            conn.close()

        out_wav = _write_wav(tmp_path / "outputs" / f"{detached_job.id}.wav", seconds=15.0)
        created_out_paths.append(out_wav)
        detached_job.tts_route = "pool"
        detached_job._cg_outcome = {
            "route": "pool",
            "pool_seconds": 15.0,
            "pool_requests": 3,
            "own_key_invalid": False,
            "taste_blocked": False,
        }
        return out_wav, 15.0

    async def _fake_deliver(delivered_job: Job, out_path: Path) -> None:
        deliveries.append((delivered_job, out_path))

    monkeypatch.setattr(
        tts_service, "_synthesize_tts_audio_sync", _fake_synth_with_concurrent_cancel
    )
    monkeypatch.setattr(tts_service, "_deliver_tts_to_chat", _fake_deliver)

    await tts_service.execute_tts_job(job_id)

    assert deliveries == []
    assert len(created_out_paths) == 1
    assert not created_out_paths[0].exists()

    async with raw_maker() as verify_s:
        row = (await verify_s.execute(select(Job).where(Job.id == job_id))).scalar_one()
        assert row.status == JobStatus.CANCELLED.value
        final_bal = await get_minute_balance(verify_s, user.id)
        assert int(final_bal.referral_seconds or 0) == 180
        assert await gks.taste_used_seconds(verify_s, user.id) == 0.0
        assert await gks.free_budget_used_requests(verify_s) == 0


@pytest.mark.asyncio
async def test_worker_clone_closes_readonly_txn_before_cloud_sync_and_send_audio(
    tmp_path, monkeypatch
):
    from app.worker import process_single_job

    db_file = tmp_path / "worker_tx_discipline.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "mini_app_url", "https://example.test/app")

    try:
        async with maker() as s:
            user, _ = await get_or_create_user(s, 881003)
            bal = await get_minute_balance(s, user.id)
            bal.welcome_seconds = 300
            s.add(
                VoiceModel(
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
            )
            await s.commit()

            job, reason = await create_voice_clone_job(
                s, user.id, text="မင်္ဂလာပါ ခင်ဗျာ။", preset_voice="komin"
            )
            assert job is not None and reason == "QUEUED"
            job.auto_deliver = True
            await s.commit()

            in_tx_during_sync: list[bool] = []
            in_tx_during_send: list[bool] = []

            def _fake_vox_synth(self_eng, *, output_wav: Path, **_kw):
                _write_wav(Path(output_wav), seconds=8.0)
                return Path(output_wav)

            async def _fake_cloud_sync(_jid: str, _path: Path) -> bool:
                in_tx_during_sync.append(bool(s.in_transaction()))
                return True

            mock_bot = MagicMock()
            mock_bot.edit_message_text = AsyncMock()
            mock_bot.send_message = AsyncMock()

            async def _fake_send_audio(**_kw):
                in_tx_during_send.append(bool(s.in_transaction()))

            mock_bot.send_audio = AsyncMock(side_effect=_fake_send_audio)

            with (
                patch(
                    "app.services.voxcpm_engine.VoxCPMEngine.synthesize",
                    _fake_vox_synth,
                ),
                patch("app.worker.get_wav_duration_seconds", return_value=8),
                patch("app.worker.sync_output_to_cloud", side_effect=_fake_cloud_sync),
            ):
                ok = await process_single_job(
                    session=s, job=job, bot=mock_bot, chat_id=user.id, status_msg_id=None
                )

            assert ok is True
            assert in_tx_during_sync == [False]
            assert in_tx_during_send == [False]
            await s.refresh(job)
            assert job.status == JobStatus.SUCCESS.value
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_byok_key_save_ends_readonly_txn_before_validate_to_thread(
    tmp_path, monkeypatch
):
    from app.webapp import api as api_mod

    db_file = tmp_path / "byok_tx.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with maker() as seed_db:
            seed_db.add(
                User(id=881004, account_category=AccountCategory.FREE.value, language_code="my")
            )
            await seed_db.commit()

        async with maker() as db:
            # Simulate get_current_user opening an autobegun read transaction on a fresh request `db`.
            loaded_user = await db.get(User, 881004)
            assert loaded_user is not None
            assert db.in_transaction() is True

            in_tx_inside_validate: list[bool] = []

            def _fake_validate(cand: str):
                in_tx_inside_validate.append(bool(db.in_transaction()))
                return True, "ok"

            monkeypatch.setattr(gks, "validate_gemini_key", _fake_validate)
            payload = api_mod.GeminiKeyPayload(key="AIzaSyTestKeyValue1234567890")
            resp = await api_mod.save_tts_gemini_key(
                payload=payload, user=loaded_user, db=db, _gate=loaded_user
            )

            assert in_tx_inside_validate == [False]
            assert resp["has_key"] is True
            assert resp["masked"] == "••••7890"
    finally:
        await engine.dispose()
