"""Round 1 unit tests — Free Clone GPU Batch Overflow (2026-12-02).

Covers:
- Dynamic settings registration & exact §3 defaults (`free_gpu_overflow_enabled=False`).
- Pure guard library: Dispatch Model v2 (full batch 10, backstop >=2h & >=5, <5 waits,
  manual flush @1), budget trim-to-fit, balance floor, batches/day cap, per-user cap,
  24h same-user text dedup, cross-account anti-Sybil text dedup, paid quiet window.
- Trigger A: free-park terminal interception at resume cap & 2h valve with dp_refs intact
  and `_expire_parked_job` bypassed; flag OFF preserves legacy expiry; queue paused still
  allows promotion.
- Trigger B: runtime `VoxCPMQuotaExhaustedError` + zero solvent tokens promotes with
  temp -> dp_refs copy & `parked=True`; >=1 solvent token does NOT promote; flag OFF does
  NOT promote.
- Submit-time 503 (`VOXCPM_POOL_EXHAUSTED`) NEVER promotes even with flag ON.
- Telemetry & paid isolation: `record_spend(provider="runpod_free")` keeps paid reconcile
  uncorrupted while ledgering free spend separately; `count_active_gpu_jobs` excludes
  `lane="free_batch"`.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db.base import Base
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Job, User, VoiceModel
from app.services import billing as billing_mod
from app.services import dynamic_settings as ds_mod
from app.services import free_gpu_overflow as free_gpu_mod
from app.services import gpu_runpod as gpu_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import queue as queue_mod
from app.services import voice_choice as vc_mod
from app.services import voxcpm_engine as vox_mod
from app import worker as worker_mod


@pytest_asyncio.fixture
async def r1_db(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "bot_token", "")
    # Isolate BotSetting sync store from real DB
    store: dict[str, str] = {}
    monkeypatch.setattr(gpu_mod, "botsetting_sync_read", lambda k: store.get(k))
    monkeypatch.setattr(gpu_mod, "botsetting_sync_write", lambda k, v: (store.__setitem__(k, v), True)[1])
    monkeypatch.setattr(free_gpu_mod, "botsetting_sync_read", lambda k: store.get(k))
    monkeypatch.setattr(free_gpu_mod, "botsetting_sync_write", lambda k, v: (store.__setitem__(k, v), True)[1])
    gpu_mod.reset_gpu_state_for_tests()
    hf_ledger.reset_ledger_for_tests()

    # Restore all free_gpu_* settings cleanly after each test
    orig = {
        k: getattr(settings, k)
        for k in (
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
            "gpu_tier_mode",
        )
    }

    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

    try:
        yield maker, storage, store
    finally:
        for k, v in orig.items():
            setattr(settings, k, v)
        gpu_mod.reset_gpu_state_for_tests()
        hf_ledger.reset_ledger_for_tests()
        await eng.dispose()


def test_dynamic_settings_registered_with_exact_spec_defaults():
    expected = {
        "free_gpu_overflow_enabled": (bool, False),
        "free_gpu_daily_budget_usd": (float, 0.50),
        "free_gpu_max_batches_per_day": (int, 6),
        "free_gpu_batch_size": (int, 10),
        "free_gpu_backstop_wait_s": (int, 7200),
        "free_gpu_backstop_min_jobs": (int, 5),
        "free_gpu_min_balance_usd": (float, 3.00),
        "free_gpu_max_jobs_per_user_per_day": (int, 1),
        "free_gpu_promote_after_resumes": (int, 6),
        "free_gpu_queue_paused": (bool, False),
        "free_gpu_flush_requested_at": (float, 0.0),
    }
    for key, (typ, default_val) in expected.items():
        assert ds_mod.SETTING_TYPES.get(key) is typ, f"Bad type for {key}"
        assert key in ds_mod.DYNAMIC_SETTING_KEYS
        assert key in ds_mod.CONFIG_SETTING_KEYS
        assert getattr(settings, key) == default_val
    assert free_gpu_mod.FREE_GPU_STATE_STORE_KEY not in ds_mod.CONFIG_SETTING_KEYS


def test_dispatch_model_v2_trigger_rules():
    # Below 10 before 2 h backstop -> no dispatch (even at 9 queued!)
    assert not free_gpu_mod.check_dispatch_trigger(9, 3600.0).allowed
    assert not free_gpu_mod.check_dispatch_trigger(9, 7199.0).allowed
    # Full batch of 10 -> dispatch immediately even at 0 s wait
    dec10 = free_gpu_mod.check_dispatch_trigger(10, 0.0)
    assert dec10.allowed and dec10.reason == "batch_full"
    # Backstop: >= 2 h AND >= 5 queued -> dispatch
    dec_bs5 = free_gpu_mod.check_dispatch_trigger(5, 7200.0)
    assert dec_bs5.allowed and dec_bs5.reason == "backstop"
    # Backstop: >= 2 h AND only 4 queued -> NO dispatch (keeps waiting!)
    assert not free_gpu_mod.check_dispatch_trigger(4, 7200.0).allowed
    assert not free_gpu_mod.check_dispatch_trigger(4, 36000.0).allowed
    # Manual flush dispatches even a 1-job queue
    dec_fl = free_gpu_mod.check_dispatch_trigger(1, 5.0, flush_requested=True)
    assert dec_fl.allowed and dec_fl.reason == "manual_flush"
    # Empty queue never dispatches even on manual flush
    assert not free_gpu_mod.check_dispatch_trigger(0, 0.0, flush_requested=True).allowed


def test_budget_projection_trim_and_balance_floor():
    specs = [{"job_id": f"j{i}", "chars": 1700} for i in range(10)]
    full_cost = free_gpu_mod.project_free_batch_cost_usd(
        specs, cold_start_s=40.0, cost_per_s=0.00037, k=1.15
    )
    assert 0.10 < full_cost < 0.20

    # Oversize batch against remaining budget -> trims to largest fitting prefix
    fitted, proj, reason = free_gpu_mod.trim_batch_to_budget(
        specs,
        today_spend_usd=0.44,
        daily_budget_usd=0.50,
        balance_est_usd=10.0,
        min_balance_usd=3.0,
        cold_start_s=40.0,
        cost_per_s=0.00037,
        k=1.15,
    )
    assert reason == ""
    assert 1 <= len(fitted) < 10
    assert 0.44 + proj <= 0.50 + 1e-9

    # Cap-hit day -> zero dispatches, block reason == "budget"
    fitted_cap, proj_cap, reason_cap = free_gpu_mod.trim_batch_to_budget(
        specs,
        today_spend_usd=0.50,
        daily_budget_usd=0.50,
        balance_est_usd=10.0,
        min_balance_usd=3.0,
    )
    assert fitted_cap == []
    assert proj_cap == 0.0
    assert reason_cap == "budget"

    # Balance below floor -> zero dispatches, block reason == "floor"
    fitted_fl, proj_fl, reason_fl = free_gpu_mod.trim_batch_to_budget(
        specs,
        today_spend_usd=0.0,
        daily_budget_usd=0.50,
        balance_est_usd=2.99,
        min_balance_usd=3.0,
    )
    assert fitted_fl == []
    assert proj_fl == 0.0
    assert reason_fl == "floor"


def test_promotion_guards_per_user_and_dedup_and_sybil(r1_db, monkeypatch):
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    t0 = 1_796_200_000.0
    txt = "မြန်မာစာ အသံပွား စမ်းသပ်ချက် စာသား ဖြစ်ပါသည်။"

    # 1. First user eligible
    assert free_gpu_mod.check_promotion_guards(101, txt, now=t0).allowed is True
    free_gpu_mod.record_free_gpu_promotion(101, txt, job_id="job_a", now=t0)

    # 2. Same user hits per-user/day cap (default 1)
    dec_u = free_gpu_mod.check_promotion_guards(101, "different text", now=t0 + 60)
    assert dec_u.allowed is False and dec_u.reason == "per_user"

    # 3. Even if per-user cap is raised to 2, same user + same text within 24 h is skipped
    dec_dup = free_gpu_mod.check_promotion_guards(
        101, txt, now=t0 + 3600, max_per_user_day=2
    )
    assert dec_dup.allowed is False and dec_dup.reason == "dedup_user_24h"

    # 4. Different text with cap=2 succeeds
    assert free_gpu_mod.check_promotion_guards(
        101, "completely different text", now=t0 + 3600, max_per_user_day=2
    ).allowed is True

    # 5. Second account with same text succeeds (count becomes 2 accounts)
    assert free_gpu_mod.check_promotion_guards(202, txt, now=t0 + 120).allowed is True
    free_gpu_mod.record_free_gpu_promotion(202, txt, job_id="job_b", now=t0 + 120)

    # 6. Third account with same text in same day -> Sybil skip!
    dec_syb = free_gpu_mod.check_promotion_guards(303, txt, now=t0 + 180)
    assert dec_syb.allowed is False and dec_syb.reason == "dedup_sybil"

    # 7. After >24 h (next Yangon day), user 101 + same text is eligible again
    assert free_gpu_mod.check_promotion_guards(101, txt, now=t0 + 90_000).allowed is True


def test_record_spend_free_provider_preserves_paid_reconcile(r1_db):
    gpu_mod.save_state(
        {
            "balance": {"usd": 10.0, "ts": 1000.0, "account": "primary"},
            "reconcile": {
                "k": 1.15,
                "day": "2026-12-02",
                "est_sum_usd": 0.0,
                "raw_sum_usd": 0.0,
                "day_start_balance": 10.0,
            },
        }
    )
    # Paid spend does NOT touch aj_gpu:free_state
    gpu_mod.record_spend(0.05)
    st_after_paid = gpu_mod.load_state(force=True)
    fst_after_paid = free_gpu_mod.load_free_state(force=True)
    assert st_after_paid["spend_since_snapshot_usd"] == pytest.approx(0.05)
    assert st_after_paid["reconcile"]["est_sum_usd"] == pytest.approx(0.05)
    assert fst_after_paid["spend_usd"] == 0.0

    # Free slice calls record_spend(provider="runpod_free"): updates shared wallet + free ledger
    gpu_mod.record_spend(0.023, provider="runpod_free", gpu_s=45.0, cold_s=10.0)
    st_after_free = gpu_mod.load_state(force=True)
    fst_after_free = free_gpu_mod.load_free_state(force=True)
    assert st_after_free["spend_since_snapshot_usd"] == pytest.approx(0.073)
    assert st_after_free["reconcile"]["est_sum_usd"] == pytest.approx(0.073)
    assert st_after_free["reconcile"]["raw_sum_usd"] == pytest.approx(0.073 / 1.15, abs=1e-5)
    assert fst_after_free["spend_usd"] == pytest.approx(0.023)
    assert fst_after_free["gpu_s"] == pytest.approx(45.0)
    assert fst_after_free["cold_s"] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_count_active_gpu_jobs_excludes_free_batch_lane(r1_db, monkeypatch):
    maker, _storage, _store = r1_db
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    async with maker() as session:
        session.add_all(
            [
                User(id=10, account_category=AccountCategory.PURCHASED.value),
                User(id=11, account_category=AccountCategory.FREE.value),
                Job(
                    id="paid_gpu_run",
                    user_id=10,
                    status=JobStatus.RUNNING.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    gpu_route_state=gpu_mod.dump_gpu_route_state({"route": "gpu"}),
                ),
                Job(
                    id="free_batch_run",
                    user_id=11,
                    status=JobStatus.RUNNING.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    gpu_route_state=gpu_mod.dump_gpu_route_state(
                        {"route": "gpu", "lane": "free_batch", "batch_id": "b1"}
                    ),
                ),
            ]
        )
        await session.commit()

        assert await queue_mod.count_active_gpu_jobs(session) == 1
        assert await queue_mod.count_active_paid_gpu_jobs(session) == 1
        assert await queue_mod.count_active_free_gpu_jobs(session) == 1
        assert await queue_mod.count_active_voxcpm_jobs(session) == 0


@pytest.mark.asyncio
async def test_trigger_a_promotes_at_resume_cap_preserves_dp_refs_and_skips_expire(
    r1_db, monkeypatch
):
    maker, storage, _store = r1_db
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    monkeypatch.setattr(settings, "free_gpu_queue_paused", True)  # Paused still promotes!

    dp_dir = storage / "dp_refs" / "job_trig_a"
    dp_dir.mkdir(parents=True, exist_ok=True)
    ref_copy = storage / "dp_refs" / "job_trig_a.wav"
    ref_copy.write_bytes(b"RIFFtestref")
    slice1 = dp_dir / "slice01.wav"
    slice1.write_bytes(b"RIFFslice01")

    now = time.time()
    vc_state = vc_mod.new_choice_state(
        vc_mod.KIND_CLONE,
        completed_units=1,
        total_units=3,
        needed_gpu_s=120.0,
        tier=vc_mod.TIER_FREE,
        park_reason=vc_mod.PARK_REASON_CONGESTION,
        next_door_s=90.0,
    )
    vc_state["resume_count"] = vc_mod.FREE_PARK_RESUME_CAP
    vc_state["first_parked_at"] = now - 1800.0
    vc_state["prompt_chat_id"] = 5001
    vc_state["prompt_message_id"] = 77

    expire_spy = AsyncMock()
    monkeypatch.setattr(vc_mod, "_expire_parked_job", expire_spy)

    bot = AsyncMock()
    bot.edit_message_text = AsyncMock()

    async with maker() as session:
        session.add(User(id=5001, account_category=AccountCategory.FREE.value, language_code="my"))
        j = Job(
            id="job_trig_a",
            user_id=5001,
            chat_id=5001,
            status=JobStatus.WAITING_CHOICE.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            input_text="မင်္ဂလာပါ စမ်းသပ် စာသား ဖြစ်ပါသည်။",
            source_audio_path=str(ref_copy),
            voice_choice_state=vc_mod.dump_choice_state(vc_state),
        )
        session.add(j)
        await session.commit()

        counts = {"resumed": 0, "expired": 0, "still_parked": 0}
        await vc_mod._sweep_one(session, j, bot, counts)

        assert expire_spy.await_count == 0
        assert counts["expired"] == 0
        assert counts["still_parked"] == 1

        refreshed = await session.get(Job, "job_trig_a")
        assert refreshed.status == JobStatus.WAITING_CHOICE.value
        parsed = vc_mod.parse_choice_state(refreshed.voice_choice_state)
        assert free_gpu_mod.is_free_gpu_queued(parsed) is True
        assert parsed["gpu_overflow"]["trigger"] == vc_mod.FREE_PARK_RESUME_CAP_REASON

        # dp_refs checkpoint and reference audio survived completely intact
        assert ref_copy.is_file()
        assert slice1.is_file()

        # Bot prompt edited in-place with §5.3 Burmese copy + Cancel-only keyboard (no GPU/RunPod/ETA)
        assert bot.edit_message_text.await_count == 1
        call_kw = bot.edit_message_text.await_args.kwargs
        assert "အရန်တန်းစီစနစ်" in call_kw["text"]
        assert "GPU" not in call_kw["text"]
        assert "RunPod" not in call_kw["text"]
        assert "မိနစ်အတွင်း" not in call_kw["text"]
        kb = call_kw["reply_markup"]
        assert len(kb.inline_keyboard) == 1
        assert kb.inline_keyboard[0][0].callback_data == "dp:cancel:job_trig_a"

        # Subsequent sweep skips GPU-queued row (neither expires even past 2 h nor resumes on HF)
        parsed["first_parked_at"] = now - 20_000.0
        refreshed.voice_choice_state = vc_mod.dump_choice_state(parsed)
        await session.commit()
        counts2 = {"resumed": 0, "expired": 0, "still_parked": 0}
        await vc_mod._sweep_one(session, refreshed, bot, counts2)
        assert expire_spy.await_count == 0
        assert counts2["resumed"] == 0
        assert counts2["still_parked"] == 1


@pytest.mark.asyncio
async def test_trigger_a_flag_off_keeps_legacy_expiry(r1_db, monkeypatch):
    maker, storage, _store = r1_db
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", False)

    ref_copy = storage / "dp_refs" / "job_flag_off.wav"
    ref_copy.parent.mkdir(parents=True, exist_ok=True)
    ref_copy.write_bytes(b"RIFFref")

    vc_state = vc_mod.new_choice_state(
        vc_mod.KIND_CLONE,
        completed_units=0,
        total_units=2,
        needed_gpu_s=90.0,
        tier=vc_mod.TIER_FREE,
        park_reason=vc_mod.PARK_REASON_CONGESTION,
    )
    vc_state["resume_count"] = vc_mod.FREE_PARK_RESUME_CAP

    async with maker() as session:
        session.add(User(id=5002, account_category=AccountCategory.FREE.value, language_code="my"))
        j = Job(
            id="job_flag_off",
            user_id=5002,
            chat_id=5002,
            status=JobStatus.WAITING_CHOICE.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            input_text="စမ်းသပ် စာသား",
            source_audio_path=str(ref_copy),
            voice_choice_state=vc_mod.dump_choice_state(vc_state),
        )
        session.add(j)
        await session.commit()

        counts = {"resumed": 0, "expired": 0, "still_parked": 0}
        await vc_mod._sweep_one(session, j, None, counts)
        assert counts["expired"] == 1

        refreshed = await session.get(Job, "job_flag_off", populate_existing=True)
        assert refreshed.status == JobStatus.FAILED.value
        assert not ref_copy.exists()


@pytest.mark.asyncio
async def test_trigger_b_runtime_quota_zero_solvent_promotes_and_preserves_dp_refs(
    r1_db, monkeypatch
):
    maker, storage, _store = r1_db
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)

    # Seed ledger with 0 solvent tokens at door
    hf_ledger.save_pool_state(
        {
            "tokens": {
                "tok1": {"remaining_s": 10.0, "base_s": 300.0, "status": "ok"},
                "tok2": {"remaining_s": 0.0, "base_s": 300.0, "status": "ok"},
            }
        }
    )

    temp_upload = storage / "temp" / "voxcpm_refs" / "u_ref_b.wav"
    temp_upload.parent.mkdir(parents=True, exist_ok=True)
    temp_upload.write_bytes(b"RIFFref_audio_bytes_12345")

    def _raise_quota(*_a, **_kw):
        raise vox_mod.VoxCPMQuotaExhaustedError("all tokens below gate")

    monkeypatch.setattr(worker_mod, "_synthesize_voxcpm_voice_job", _raise_quota)

    async with maker() as session:
        session.add(User(id=5010, account_category=AccountCategory.FREE.value, language_code="my"))
        await session.flush()
        from app.services.ledger import grant_daily_free_allowance

        await grant_daily_free_allowance(session, 5010)
        await billing_mod.reserve_for_job(
            session,
            user_id=5010,
            job_id="job_trig_b_zero",
            job_type=JobType.VOICE_CLONE.value,
            billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY,
            reserve_voice_seconds=60,
        )
        j = Job(
            id="job_trig_b_zero",
            user_id=5010,
            chat_id=5010,
            status=JobStatus.QUEUED.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            input_text="မင်္ဂလာပါ ခင်ဗျာ စမ်းသပ် စာသား။",
            source_audio_path=str(temp_upload),
            seconds_estimated=60,
        )
        session.add(j)
        await session.commit()

        res = await worker_mod.process_single_job(session, j, bot=None)
        assert res is False

        refreshed = await session.get(Job, "job_trig_b_zero")
        assert refreshed.status == JobStatus.WAITING_CHOICE.value
        parsed = vc_mod.parse_choice_state(refreshed.voice_choice_state)
        assert free_gpu_mod.is_free_gpu_queued(parsed) is True
        assert parsed["gpu_overflow"]["trigger"] == free_gpu_mod.TRIGGER_RUNTIME_QUOTA
        # Mandatory catch: reference was copied from temp/ to durable dp_refs/ and survived finally!
        assert "dp_refs" in str(refreshed.source_audio_path)
        assert Path(refreshed.source_audio_path).is_file()


@pytest.mark.asyncio
async def test_trigger_b_does_not_promote_when_solvent_token_exists(r1_db, monkeypatch):
    maker, storage, _store = r1_db
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)

    # Seed ledger WITH >= 1 solvent token (>= 180 s)
    hf_ledger.save_pool_state(
        {
            "tokens": {
                "tok_good": {"remaining_s": 250.0, "base_s": 300.0, "status": "ok"},
            }
        }
    )

    def _raise_quota(*_a, **_kw):
        raise vox_mod.VoxCPMQuotaExhaustedError("walk cut early")

    monkeypatch.setattr(worker_mod, "_synthesize_voxcpm_voice_job", _raise_quota)

    async with maker() as session:
        session.add(User(id=5011, account_category=AccountCategory.FREE.value, language_code="my"))
        await session.flush()
        from app.services.ledger import grant_daily_free_allowance

        await grant_daily_free_allowance(session, 5011)
        await billing_mod.reserve_for_job(
            session,
            user_id=5011,
            job_id="job_trig_b_solv",
            job_type=JobType.VOICE_CLONE.value,
            billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY,
            reserve_voice_seconds=30,
        )
        j = Job(
            id="job_trig_b_solv",
            user_id=5011,
            chat_id=5011,
            status=JobStatus.QUEUED.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            preset_voice="komin",
            input_text="မင်္ဂလာပါ ခင်ဗျာ။",
            seconds_estimated=30,
        )
        session.add(j)
        await session.commit()

        await worker_mod.process_single_job(session, j, bot=None)
        refreshed = await session.get(Job, "job_trig_b_solv")
        assert refreshed.status == JobStatus.WAITING_CHOICE.value
        parsed = vc_mod.parse_choice_state(refreshed.voice_choice_state)
        assert free_gpu_mod.is_free_gpu_queued(parsed) is False
        assert parsed["park_reason"] == vc_mod.PARK_REASON_CONGESTION


@pytest.mark.asyncio
async def test_submit_time_503_never_promotes_even_with_flag_on(r1_db, monkeypatch):
    maker, _storage, _store = r1_db
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)

    # Seed completely dry HF pool (< 8% -> BAND_DRY -> VOXCPM_POOL_EXHAUSTED)
    hf_ledger.save_pool_state(
        {
            "tokens": {
                "tok_dry": {"remaining_s": 0.0, "base_s": 300.0, "status": "ok"},
            }
        }
    )

    async with maker() as session:
        session.add(User(id=5020, account_category=AccountCategory.FREE.value, language_code="my"))
        await session.commit()

        job, reason = await queue_mod.create_voice_clone_job(
            session,
            user_id=5020,
            text="မင်္ဂလာပါ စမ်းသပ် စာသား ဖြစ်ပါသည်။",
            preset_voice="komin",
        )
        assert job is None
        assert reason == "VOXCPM_POOL_EXHAUSTED"
