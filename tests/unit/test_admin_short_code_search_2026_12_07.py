"""Admin job search by short code for /admin/history and /admin/queue (2026-12-07)."""
from __future__ import annotations

import pytest

from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Job, User
from app.webapp import api as api_mod

ADMIN_TG = 99120701
USER_TG = 99120702
UUID_JOB_ID = "7dd098ed-e20a-4ab3-a103-90fa0afc1078"
RECAP_JOB_ID = "rc_1796593018_8f7590"


async def _seed_admin_and_jobs(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_ids_raw", str(ADMIN_TG))
    admin = User(
        id=ADMIN_TG,
        username="admin_sc",
        first_name="Admin",
        language_code="en",
        account_category=AccountCategory.PURCHASED.value,
    )
    user = User(
        id=USER_TG,
        username="user_sc",
        first_name="User",
        language_code="my",
        account_category=AccountCategory.FREE.value,
    )
    j_uuid = Job(
        id=UUID_JOB_ID,
        user_id=USER_TG,
        status=JobStatus.SUCCESS.value,
        job_type=JobType.VOICE_CLONE.value,
        engine="nara",
        preset_voice="kobanyar",
        input_text="Voice clone test",
    )
    j_recap = Job(
        id=RECAP_JOB_ID,
        user_id=USER_TG,
        status=JobStatus.SUCCESS.value,
        job_type=JobType.RECAP.value,
        engine="recap",
        preset_voice="komin",
        input_text="Bagan Travel Guide",
    )
    db_session.add_all([admin, user])
    await db_session.flush()
    db_session.add_all([j_uuid, j_recap])
    await db_session.commit()
    return admin


@pytest.mark.asyncio
async def test_admin_history_finds_jobs_by_short_code_and_prefix(db_session, monkeypatch):
    admin = await _seed_admin_and_jobs(db_session, monkeypatch)

    # 1. Uppercase short code matches lowercase UUID job
    res_uuid = await api_mod.get_admin_global_history(
        timeframe="all", status="all", job_type="all", job_id="7DD09", user=admin, db=db_session
    )
    assert [r["id"] for r in res_uuid["history"]] == [UUID_JOB_ID]

    # 2. Recap short code (uppercase & lowercase & trailing prefix) matches rc_ job
    for term in ("8F7590", "8f7590", "8F75"):
        res_rc = await api_mod.get_admin_global_history(
            timeframe="all", status="all", job_type="all", job_id=term, user=admin, db=db_session
        )
        assert [r["id"] for r in res_rc["history"]] == [RECAP_JOB_ID], term

    # 3. Plain prefix searches continue to work
    res_pref_uuid = await api_mod.get_admin_global_history(
        timeframe="all", status="all", job_type="all", job_id="7dd098ed", user=admin, db=db_session
    )
    assert [r["id"] for r in res_pref_uuid["history"]] == [UUID_JOB_ID]

    res_pref_rc = await api_mod.get_admin_global_history(
        timeframe="all", status="all", job_type="all", job_id="rc_179659", user=admin, db=db_session
    )
    assert [r["id"] for r in res_pref_rc["history"]] == [RECAP_JOB_ID]

    # 4. Non-matching term returns nothing
    res_none = await api_mod.get_admin_global_history(
        timeframe="all", status="all", job_type="all", job_id="ZZZZZ", user=admin, db=db_session
    )
    assert res_none["history"] == []


@pytest.mark.asyncio
async def test_admin_queue_finds_jobs_by_short_code_and_prefix(db_session, monkeypatch):
    admin = await _seed_admin_and_jobs(db_session, monkeypatch)

    # 1. Uppercase short code matches lowercase UUID job
    res_uuid = await api_mod.get_admin_queue(
        status="all", engine="all", timeframe="all", job_type="all", job_id="7DD09", admin=admin, db=db_session
    )
    assert [r["id"] for r in res_uuid["jobs"]] == [UUID_JOB_ID]

    # 2. Recap short code (uppercase & lowercase & trailing prefix) matches rc_ job
    for term in ("8F7590", "8f7590", "8F75"):
        res_rc = await api_mod.get_admin_queue(
            status="all", engine="all", timeframe="all", job_type="all", job_id=term, admin=admin, db=db_session
        )
        assert [r["id"] for r in res_rc["jobs"]] == [RECAP_JOB_ID], term

    # 3. Plain prefix searches continue to work
    res_pref_uuid = await api_mod.get_admin_queue(
        status="all", engine="all", timeframe="all", job_type="all", job_id="7dd098ed", admin=admin, db=db_session
    )
    assert [r["id"] for r in res_pref_uuid["jobs"]] == [UUID_JOB_ID]

    res_pref_rc = await api_mod.get_admin_queue(
        status="all", engine="all", timeframe="all", job_type="all", job_id="rc_179659", admin=admin, db=db_session
    )
    assert [r["id"] for r in res_pref_rc["jobs"]] == [RECAP_JOB_ID]

    # 4. Non-matching term returns nothing
    res_none = await api_mod.get_admin_queue(
        status="all", engine="all", timeframe="all", job_type="all", job_id="ZZZZZ", admin=admin, db=db_session
    )
    assert res_none["jobs"] == []
