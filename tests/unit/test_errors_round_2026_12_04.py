"""Regression tests for Errors Fix Round (2026-12-04):
- Item 1: `yt-dlp-ejs==0.8.0` pinned identically in `requirements.txt` and `requirements.lock` (`yt-dlp==2026.11.23` untouched).
- Item 2: Concurrent `PUT /api/user/preferences` partial-save upsert race (no UniqueViolationError / lost update).
- Item 3: ASGI `POST /api/jobs/{job_id}/voice-choice` cancel race after rollback returns 409 (no MissingGreenlet/500),
          plus `sweep_parked_jobs` loop scalar preservation across rollbacks.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.base import Base
from app.db.session import get_db_session
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Job, User, UserPreference
from app.services import voice_choice as vc_mod
from app.services.i18n import t
from app.webapp import api as api_mod
from app.webapp.server import webapp_app


async def _open_file_db(tmp_path, name: str):
    db_file = tmp_path / name
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        echo=False,
        future=True,
        connect_args={"check_same_thread": False, "timeout": 15.0},
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _connection_record):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=15000")
        cur.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    maker = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    return engine, maker


def test_item1_yt_dlp_ejs_pinned_in_requirements_and_lock():
    """Verify yt-dlp-ejs==0.8.0 is pinned identically in both requirements files."""
    root = Path(__file__).resolve().parents[2]
    req_raw = (root / "requirements.txt").read_text(encoding="utf-8")
    lock_raw = (root / "requirements.lock").read_text(encoding="utf-8")
    assert req_raw == lock_raw
    for fname in ("requirements.txt", "requirements.lock"):
        lines = [
            ln.strip()
            for ln in (root / fname).read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        ejs_lines = [ln for ln in lines if ln.startswith("yt-dlp-ejs==")]
        ytdlp_lines = [ln for ln in lines if ln.startswith("yt-dlp==")]
        assert ejs_lines == ["yt-dlp-ejs==0.8.0"], f"Unexpected yt-dlp-ejs pin in {fname}: {ejs_lines}"
        assert ytdlp_lines == ["yt-dlp==2026.11.23"], f"Unexpected yt-dlp pin in {fname}: {ytdlp_lines}"


@pytest.mark.asyncio
async def test_item2_put_user_preferences_concurrent_new_user_no_duplicate_key_and_merges(tmp_path):
    engine, maker = await _open_file_db(tmp_path, "prefs_race.db")
    uid = 8467192770
    try:
        async with maker() as seed_s:
            seed_s.add(
                User(
                    id=uid,
                    first_name="PrefsUser",
                    language_code="my",
                    account_category=AccountCategory.FREE.value,
                )
            )
            await seed_s.commit()

        # Verify GET remains read-only before any PUT.
        async with maker() as read_s:
            u_read = await read_s.get(User, uid)
            pre = await api_mod.get_user_preferences(user=u_read, db=read_s)
            assert pre["is_new"] is True
            assert await read_s.get(UserPreference, uid) is None

        # Synchronize two independent sessions right after _sanitize_user_prefs / before DB upsert.
        barrier = asyncio.Barrier(2)

        async def _run_put(prefs: dict):
            async with maker() as req_db:
                req_user = await req_db.get(User, uid)
                await barrier.wait()
                return await api_mod.put_user_preferences(
                    api_mod.UserPreferencesPayload(preferences=prefs),
                    user=req_user,
                    db=req_db,
                )

        res_a, res_b = await asyncio.gather(
            _run_put({"recapFontSize": 22}),
            _run_put({"recapLines": 2}),
        )
        assert res_a["success"] is True
        assert res_b["success"] is True

        async with maker() as verify_s:
            u_final = await verify_s.get(User, uid)
            final = await api_mod.get_user_preferences(user=u_final, db=verify_s)
            assert final["is_new"] is False
            assert final["preferences"]["recapFontSize"] == 22
            assert final["preferences"]["recapLines"] == 2

            row = await verify_s.get(UserPreference, uid)
            assert row is not None
            stored = json.loads(row.prefs_json or "{}")
            assert stored["recapFontSize"] == 22
            assert stored["recapLines"] == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_item3_voice_choice_cancel_race_through_real_asgi_middleware_returns_409(
    tmp_path, monkeypatch
):
    engine, maker = await _open_file_db(tmp_path, "voice_choice_race.db")
    uid = 8467192771
    jid = "vc_race_asgi_1"
    try:
        async with maker() as seed_s:
            seed_s.add(
                User(
                    id=uid,
                    first_name="ChoiceUser",
                    language_code="my",
                    account_category=AccountCategory.PURCHASED.value,
                )
            )
            await seed_s.flush()
            seed_s.add(
                Job(
                    id=jid,
                    user_id=uid,
                    chat_id=uid,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(
                        vc_mod.new_choice_state(vc_mod.KIND_CLONE)
                    ),
                )
            )
            await seed_s.commit()

        # Simulate a concurrent transition between endpoint `db.get(Job, ...)`
        # and `_cancel_and_refund_parked_job`'s conditional UPDATE.
        orig_apply = vc_mod.apply_user_choice

        async def _racing_apply(session, job, choice, actor_id):
            async with maker() as racer_s:
                await racer_s.execute(
                    update(Job)
                    .where(Job.id == jid)
                    .values(status=JobStatus.CANCELLED.value)
                )
                await racer_s.commit()
            return await orig_apply(session, job, choice, actor_id)

        monkeypatch.setattr(vc_mod, "apply_user_choice", _racing_apply)
        monkeypatch.setattr(api_mod, "parse_and_verify_init_data", lambda _raw: {"id": uid})

        async def _override_db():
            async with maker() as s:
                yield s

        webapp_app.dependency_overrides[get_db_session] = _override_db
        try:
            transport = ASGITransport(app=webapp_app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                resp = await client.post(
                    f"/api/jobs/{jid}/voice-choice",
                    headers={"X-Telegram-Init-Data": "test-init"},
                    json={"choice": "cancel"},
                )
            assert resp.status_code == 409, resp.text
            assert resp.json()["detail"] == t("dp_choice_not_parked", "my")
        finally:
            webapp_app.dependency_overrides.clear()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_item3_sweep_parked_jobs_preserves_remaining_rows_across_rollback(
    tmp_path, monkeypatch
):
    engine, maker = await _open_file_db(tmp_path, "sweep_rollback.db")
    uid = 8467192772
    try:
        async with maker() as seed_s:
            seed_s.add(
                User(
                    id=uid,
                    first_name="SweepUser",
                    language_code="my",
                    account_category=AccountCategory.PURCHASED.value,
                )
            )
            await seed_s.flush()
            st_fail = vc_mod.new_choice_state(vc_mod.KIND_RECAP)
            st_fail["parked_at"] = 100.0
            st_ok = vc_mod.new_choice_state(vc_mod.KIND_RECAP)
            st_ok["parked_at"] = 200.0
            st_ok["choice"] = vc_mod.CHOICE_EDGE_ALL
            seed_s.add_all(
                [
                    Job(
                        id="rc_sweep_fail",
                        user_id=uid,
                        chat_id=uid,
                        status=JobStatus.WAITING_CHOICE.value,
                        job_type=JobType.RECAP.value,
                        engine="recap",
                        voice_choice_state=vc_mod.dump_choice_state(st_fail),
                    ),
                    Job(
                        id="rc_sweep_ok",
                        user_id=uid,
                        chat_id=uid,
                        status=JobStatus.WAITING_CHOICE.value,
                        job_type=JobType.RECAP.value,
                        engine="recap",
                        voice_choice_state=vc_mod.dump_choice_state(st_ok),
                    ),
                ]
            )
            await seed_s.commit()

        import app.db.session as db_session_mod
        from app.services import hf_pool_ledger as hf_ledger_mod

        monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
        monkeypatch.setattr(
            hf_ledger_mod,
            "load_pool_state",
            lambda **_kw: {"spaces": [], "tokens": []},
        )
        monkeypatch.setattr(
            hf_ledger_mod,
            "compute_pool_metrics",
            lambda **_kw: SimpleNamespace(seeded=False, gate_s=60.0, available_gpu_s=0.0),
        )
        monkeypatch.setattr(
            hf_ledger_mod,
            "has_any_non_cooling_space",
            lambda **_kw: False,
        )

        orig_sweep_one = vc_mod._sweep_one

        async def _flaky_sweep_one(session, job, bot, counts, *, sweep_ctx=None):
            if job.id == "rc_sweep_fail":
                job.error_message = "dirty-before-crash"
                raise RuntimeError("boom on first parked row")
            return await orig_sweep_one(session, job, bot, counts, sweep_ctx=sweep_ctx)

        monkeypatch.setattr(vc_mod, "_sweep_one", _flaky_sweep_one)

        counts = await vc_mod.sweep_parked_jobs(bot=None)
        assert counts["still_parked"] == 1
        assert counts["resumed"] == 1

        async with maker() as verify_s:
            j_ok = await verify_s.get(Job, "rc_sweep_ok")
            assert j_ok is not None
            assert j_ok.status == JobStatus.QUEUED.value
    finally:
        await engine.dispose()
