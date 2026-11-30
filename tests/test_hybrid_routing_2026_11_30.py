"""Unit tests for Hybrid Small-Job Routing (2026-11-30).

Covers paid VOICE_CLONE HF-first routing for single-slice jobs (<= gpu_hybrid_max_chars)
when the HF ZeroGPU pool is healthy, escalation back to GPU after gpu_hybrid_escalate_s,
existing 600 s GPU valve fallback, dark default (gpu_hybrid_enabled=False), and hard
boundaries (Free, Recap, > max_chars, sticky reroute_reason, breaker/low-balance block).
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job, User
from app.services import dynamic_settings as ds_mod
from app.services import gpu_runpod as gpu_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import key_rotation as kr_mod
from app.services import queue as queue_mod


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _build_pool_state(
    *,
    solvent_count: int = 40,
    per_token_s: float = 150.0,
    extra_tokens: list[dict] | None = None,
    in_flight_gpu_s: float = 0.0,
    space_cooldowns: dict[str, str] | None = None,
    space_timeouts: dict[str, int] | None = None,
    now_ts: float = 1000.0,
) -> dict:
    tokens: dict[str, dict] = {}
    for i in range(solvent_count):
        dig = hf_ledger.token_digest(f"tok_healthy_{i}")
        tokens[dig] = {
            "status": "ok",
            "remaining_s": per_token_s,
            "base_s": max(300.0, per_token_s),
            "resets_at": "",
            "cooldown_until": "",
            "updated_at": _iso(now_ts),
        }
    for j, row in enumerate(extra_tokens or []):
        dig = hf_ledger.token_digest(f"tok_extra_{j}")
        tokens[dig] = {
            "status": "ok",
            "remaining_s": 0.0,
            "base_s": 300.0,
            "resets_at": "",
            "cooldown_until": "",
            "updated_at": _iso(now_ts),
            **row,
        }
    state: dict = {
        "tokens": tokens,
        "space_gates": {"awints001/voxcpm2-a": 60.0},
        "in_flight_gpu_s": in_flight_gpu_s,
    }
    if space_cooldowns:
        state["space_cooldowns"] = dict(space_cooldowns)
    if space_timeouts:
        state["space_timeouts"] = dict(space_timeouts)
    return state


@pytest.fixture(autouse=True)
def _isolated_hybrid_env(monkeypatch):
    kv: dict[str, str] = {}
    for mod in (kr_mod, hf_ledger, gpu_mod):
        if hasattr(mod, "botsetting_sync_read"):
            monkeypatch.setattr(mod, "botsetting_sync_read", lambda k: kv.get(str(k)))
        if hasattr(mod, "botsetting_sync_write"):
            monkeypatch.setattr(
                mod,
                "botsetting_sync_write",
                lambda k, v: (kv.__setitem__(str(k), str(v)) is None) or True,
            )
        if hasattr(mod, "botsetting_sync_delete"):
            monkeypatch.setattr(
                mod,
                "botsetting_sync_delete",
                lambda k: (kv.pop(str(k), None) is not None) or True,
            )

    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "ep-hybrid-test")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    monkeypatch.setattr(settings, "gpu_active_account", "primary")
    monkeypatch.setattr(settings, "gpu_canary_user_ids", "")
    monkeypatch.setattr(settings, "gpu_max_concurrent_jobs", 10)
    monkeypatch.setattr(settings, "gpu_valve_wait_s", 600)
    monkeypatch.setattr(settings, "gpu_low_balance_usd", 0.75)
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", False)
    monkeypatch.setattr(settings, "gpu_hybrid_max_chars", 1050)
    monkeypatch.setattr(settings, "gpu_hybrid_escalate_s", 75)
    monkeypatch.setattr(settings, "gpu_hybrid_min_solvent", 40)
    monkeypatch.setattr(settings, "gpu_hybrid_min_total_s", 6000)

    gpu_mod.reset_gpu_state_for_tests()
    gpu_mod.save_state({"balance": {"usd": 5.00, "ts": 1000.0, "account": "primary"}})
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()
    ds_mod.invalidate_dynamic_settings_cache()
    ds_mod.reset_dynamic_settings_watermark()
    yield kv
    gpu_mod.reset_gpu_state_for_tests()
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()
    ds_mod.invalidate_dynamic_settings_cache()
    ds_mod.reset_dynamic_settings_watermark()


@pytest_asyncio.fixture
async def hybrid_db(monkeypatch):
    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

    monkeypatch.setattr(
        hf_ledger,
        "evaluate_voxcpm_admission",
        lambda **_kw: hf_ledger.AdmissionDecision(
            admitted=True,
            action="start",
            reason="ok",
            band=hf_ledger.BAND_NORMAL,
            units=1,
            gate_s=60.0,
            needed_gpu_s=60.0,
            available_gpu_s=6000.0,
            solvent_slots=40,
            eta_label="",
        ),
    )

    try:
        yield maker
    finally:
        await eng.dispose()


async def _seed_users(session: AsyncSession) -> None:
    session.add_all(
        [
            User(id=1001, account_category=AccountCategory.PURCHASED.value, language_code="my"),
            User(id=1002, account_category=AccountCategory.PURCHASED.value, language_code="my"),
            User(id=2001, account_category=AccountCategory.FREE.value, language_code="my"),
            User(id=999999, account_category=AccountCategory.FREE.value, language_code="my"),
        ]
    )
    await session.commit()


def _make_clone_job(
    jid: str,
    *,
    user_id: int = 1001,
    text: str = "မင်္ဂလာပါ",
    status: str = JobStatus.QUEUED.value,
    gpu_route_state: str | None = None,
    job_type: str = JobType.VOICE_CLONE.value,
    engine: str = "voxcpm",
    recap_config: str | None = None,
) -> Job:
    return Job(
        id=jid,
        user_id=user_id,
        chat_id=user_id,
        status=status,
        job_type=job_type,
        engine=engine,
        preset_voice="komin",
        input_text=text,
        recap_config=recap_config,
        gpu_route_state=gpu_route_state,
    )


@pytest.mark.asyncio
async def test_hybrid_dynamic_settings_registered_and_dark_defaults(hybrid_db, monkeypatch):
    expected = {
        "gpu_hybrid_enabled": (bool, False),
        "gpu_hybrid_max_chars": (int, 1050),
        "gpu_hybrid_escalate_s": (int, 75),
        "gpu_hybrid_min_solvent": (int, 40),
        "gpu_hybrid_min_total_s": (int, 6000),
    }
    fresh_settings = type(settings)()
    for key, (typ, default_val) in expected.items():
        assert ds_mod.SETTING_TYPES.get(key) is typ
        assert key in ds_mod.DYNAMIC_SETTING_KEYS
        assert key in ds_mod.CONFIG_SETTING_KEYS
        assert getattr(fresh_settings, key) == default_val

    maker = hybrid_db
    async with maker() as session:
        await ds_mod.set_dynamic_setting(session, "gpu_hybrid_enabled", True)
        await ds_mod.set_dynamic_setting(session, "gpu_hybrid_max_chars", 900)
        await ds_mod.set_dynamic_setting(session, "gpu_hybrid_escalate_s", 80)
        await ds_mod.set_dynamic_setting(session, "gpu_hybrid_min_solvent", 35)
        await ds_mod.set_dynamic_setting(session, "gpu_hybrid_min_total_s", 5000)
        await session.commit()

        monkeypatch.setattr(settings, "gpu_hybrid_enabled", False)
        loaded = await ds_mod.load_dynamic_settings(session, quiet=True)
        assert loaded["gpu_hybrid_enabled"] == "true"
        assert gpu_mod.hybrid_enabled() is True
        assert gpu_mod.hybrid_max_chars() == 900
        assert gpu_mod.hybrid_escalate_s() == pytest.approx(80.0)
        assert gpu_mod.hybrid_min_solvent() == 35
        assert gpu_mod.hybrid_min_total_s() == pytest.approx(5000.0)


def test_hybrid_pool_healthy_floors_and_space_timeout_window():
    now = 10_000.0
    # 40 solvent tokens * 150s = 6000s, zero space timeouts -> healthy
    healthy_state = _build_pool_state(solvent_count=40, per_token_s=150.0, now_ts=now)
    hf_ledger.save_pool_state(healthy_state, now_ts=now)
    metrics_ok = hf_ledger.compute_pool_metrics(now_ts=now)
    assert metrics_ok.solvent_tokens == 40
    assert metrics_ok.available_gpu_s == pytest.approx(6000.0)
    assert metrics_ok.recent_space_timeouts == 0
    assert gpu_mod.hybrid_pool_healthy(metrics_ok, now=now) is True
    assert gpu_mod.hybrid_pool_healthy(healthy_state, now=now) is True

    # Solvent floor violated independently: 39 solvent tokens + 10 <45s dust tokens (total > 6000s) -> unhealthy
    low_solvent_state = _build_pool_state(
        solvent_count=39,
        per_token_s=180.0,
        extra_tokens=[{"remaining_s": 44.5} for _ in range(10)],
        now_ts=now,
    )
    assert gpu_mod.hybrid_pool_healthy(
        hf_ledger.compute_pool_metrics(state=low_solvent_state, now_ts=now), now=now
    ) is False

    # Total seconds floor violated independently: 40 solvent tokens * 149s = 5960s (< 6000s) -> unhealthy
    low_total_state = _build_pool_state(solvent_count=40, per_token_s=149.0, now_ts=now)
    assert gpu_mod.hybrid_pool_healthy(
        hf_ledger.compute_pool_metrics(state=low_total_state, now_ts=now), now=now
    ) is False

    # Cooling, auth_dead, and <=45s refusal-capped tokens do not count as solvent
    tainted_state = _build_pool_state(
        solvent_count=39,
        per_token_s=200.0,
        extra_tokens=[
            {"status": "auth_dead", "remaining_s": 300.0},
            {"remaining_s": 300.0, "cooldown_until": _iso(now + 600.0)},
            {"remaining_s": 300.0, "refused_gate_s": 45.0, "refused_until": _iso(now + 600.0)},
        ],
        now_ts=now,
    )
    assert gpu_mod.hybrid_pool_healthy(tainted_state, now=now) is False

    # Recent space timeout (within 10m = 600s) -> unhealthy even when quotas are huge
    hf_ledger.save_pool_state(
        _build_pool_state(solvent_count=50, per_token_s=200.0, now_ts=now),
        now_ts=now,
    )
    hf_ledger.record_space_timeout("awints001/voxcpm2-a", now_ts=now)
    assert gpu_mod.hybrid_pool_healthy(
        hf_ledger.compute_pool_metrics(now_ts=now + 300.0), now=now + 300.0
    ) is False

    # >10m later: space_cooldowns expired -> healthy again even though cumulative space_timeouts remains
    after_10m = now + 601.0
    st_after = hf_ledger.load_pool_state(now_ts=after_10m)
    assert st_after.get("space_timeouts") == {"awints001/voxcpm2-a": 1}
    assert "space_cooldowns" not in st_after
    assert gpu_mod.hybrid_pool_healthy(
        hf_ledger.compute_pool_metrics(now_ts=after_10m), now=after_10m
    ) is True

    # Duck-typed summary mapping/object also supported
    assert gpu_mod.hybrid_pool_healthy(
        {"solvent_tokens": 40, "total_remaining_s": 6000.0, "recent_space_timeouts": 0}
    ) is True
    assert gpu_mod.hybrid_pool_healthy(
        SimpleNamespace(solvent_tokens=40, available_gpu_s=6000.0, recent_space_timeouts=1)
    ) is False


@pytest.mark.asyncio
async def test_1_small_paid_healthy_pool_stamps_hybrid_and_claims_hf(hybrid_db, monkeypatch, caplog):
    now = 1000.0
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", True)
    hf_ledger.save_pool_state(
        _build_pool_state(solvent_count=45, per_token_s=150.0, now_ts=now),
        now_ts=now,
    )

    maker = hybrid_db
    async with maker() as session:
        await _seed_users(session)
        # Exact 1050-char boundary -> small paid job
        session.add(_make_clone_job("j_hyb_1050", user_id=1001, text="က" * 1050))
        await session.commit()

        with caplog.at_level(logging.INFO):
            claimed = await queue_mod.claim_next_queued_job(session, now_ts=now)

        assert claimed is not None and claimed.id == "j_hyb_1050"
        assert claimed.status == JobStatus.RUNNING.value
        gr = gpu_mod.parse_gpu_route_state(claimed.gpu_route_state)
        assert gr == {"route": "hf", "hybrid": True, "hybrid_since": 1000.0}
        assert await queue_mod.count_active_voxcpm_jobs(session) == 1
        assert await queue_mod.count_active_gpu_jobs(session) == 0
        assert any(
            "gpu_hybrid_event action=stamped job=j_hyb_1050 user=1001 chars=1050" in r.getMessage()
            for r in caplog.records
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "floor_kind",
    ["low_solvent", "low_total", "recent_space_timeout"],
)
async def test_2_small_paid_unhealthy_pool_each_floor_goes_gpu_no_stamp(
    hybrid_db, monkeypatch, floor_kind
):
    now = 2000.0
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", True)
    if floor_kind == "low_solvent":
        st = _build_pool_state(solvent_count=39, per_token_s=200.0, now_ts=now)  # total=7800 OK, solvent=39 < 40
    elif floor_kind == "low_total":
        st = _build_pool_state(solvent_count=40, per_token_s=100.0, now_ts=now)  # solvent=40 OK, total=4000 < 6000
    else:
        st = _build_pool_state(solvent_count=50, per_token_s=200.0, now_ts=now)
    hf_ledger.save_pool_state(st, now_ts=now)
    if floor_kind == "recent_space_timeout":
        hf_ledger.record_space_timeout("awints001/voxcpm2-a", now_ts=now)

    maker = hybrid_db
    async with maker() as session:
        await _seed_users(session)
        session.add(_make_clone_job(f"j_unhealthy_{floor_kind}", user_id=1001, text="မင်္ဂလာပါ"))
        await session.commit()

        claimed = await queue_mod.claim_next_queued_job(session, now_ts=now + 10.0)
        assert claimed is not None and claimed.id == f"j_unhealthy_{floor_kind}"
        gr = gpu_mod.parse_gpu_route_state(claimed.gpu_route_state)
        assert gr == {"route": "gpu"}
        assert "hybrid" not in gr
        assert "hybrid_since" not in gr


@pytest.mark.asyncio
async def test_3_and_rule6_hybrid_queued_past_escalate_s_escalates_and_valve_fallback(
    hybrid_db, monkeypatch, caplog
):
    now = 3000.0
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", True)
    monkeypatch.setattr(settings, "gpu_hybrid_escalate_s", 75)
    monkeypatch.setattr(settings, "gpu_max_concurrent_jobs", 1)
    monkeypatch.setattr(settings, "gpu_valve_wait_s", 600)
    hf_ledger.save_pool_state(
        _build_pool_state(solvent_count=45, per_token_s=150.0, now_ts=now),
        now_ts=now,
    )

    maker = hybrid_db
    async with maker() as session:
        await _seed_users(session)
        # Occupy both HF VoxCPM slots so the small paid job waits in QUEUED after stamping
        for k in (1, 2):
            session.add(
                _make_clone_job(f"hf_busy_{k}", user_id=2001, status=JobStatus.RUNNING.value)
            )
        session.add(_make_clone_job("j_esc_1", user_id=1001, text="တိုတောင်းသောစာသား"))
        await session.commit()

        # Tick 1 (t=3000): stamped onto HF, stays QUEUED because HF slots are full
        with caplog.at_level(logging.INFO):
            c1 = await queue_mod.claim_next_queued_job(session, now_ts=now)
        assert c1 is None
        j_row = await session.get(Job, "j_esc_1")
        assert j_row.status == JobStatus.QUEUED.value
        assert gpu_mod.parse_gpu_route_state(j_row.gpu_route_state) == {
            "route": "hf",
            "hybrid": True,
            "hybrid_since": 3000.0,
        }

        # Tick 2 (t=3075, exactly escalate_s=75 -> NOT > 75): remains hybrid-stamped on HF track
        caplog.clear()
        c2 = await queue_mod.claim_next_queued_job(session, now_ts=now + 75.0)
        assert c2 is None
        assert not any("gpu_hybrid_event" in r.getMessage() for r in caplog.records)

        # Tick 3 (t=3076, waited_s=76 > 75): escalates -> clears hybrid stamp -> claims onto GPU!
        with caplog.at_level(logging.INFO):
            c3 = await queue_mod.claim_next_queued_job(session, now_ts=now + 76.0)
        assert c3 is not None and c3.id == "j_esc_1"
        gr3 = gpu_mod.parse_gpu_route_state(c3.gpu_route_state)
        assert gr3 == {"route": "gpu"}
        assert any(
            "gpu_hybrid_event action=escalated job=j_esc_1 user=1001" in r.getMessage()
            and "waited_s=76.0" in r.getMessage()
            for r in caplog.records
        )

        # Rule 6: Escalated job when GPU slots are ALSO full follows 600s valve -> sticky HF
        session.add(
            _make_clone_job("j_esc_valve", user_id=1001, text="အစမ်းစာသား")
        )
        await session.commit()
        # j_esc_1 now occupies the single GPU slot (max_concurrent=1), HF slots still busy (2)
        assert await queue_mod.claim_next_queued_job(session, now_ts=now + 100.0) is None
        # Past escalate_s at t+176: escalates, hits GPU full -> stamps wait_since, must NOT re-stamp hybrid
        assert await queue_mod.claim_next_queued_job(session, now_ts=now + 176.0) is None
        j_v = await session.get(Job, "j_esc_valve")
        st_v1 = gpu_mod.parse_gpu_route_state(j_v.gpu_route_state)
        assert "hybrid" not in st_v1
        assert st_v1.get("wait_since") == pytest.approx(now + 176.0)

        # Intermediate tick at t+300: still waiting on GPU track (never re-stamps hybrid)
        assert await queue_mod.claim_next_queued_job(session, now_ts=now + 300.0) is None
        st_v2 = gpu_mod.parse_gpu_route_state((await session.get(Job, "j_esc_valve")).gpu_route_state)
        assert "hybrid" not in st_v2
        assert st_v2.get("wait_since") == pytest.approx(now + 176.0)

        # Past 600s GPU valve (t+777): sticky route='hf' with reroute_reason='valve_wait_exceeded'
        caplog.clear()
        with caplog.at_level(logging.INFO):
            assert await queue_mod.claim_next_queued_job(session, now_ts=now + 777.0) is None
        st_v3 = gpu_mod.parse_gpu_route_state((await session.get(Job, "j_esc_valve")).gpu_route_state)
        assert st_v3["route"] == "hf"
        assert st_v3["reroute_reason"] == "valve_wait_exceeded"
        assert "hybrid" not in st_v3
        assert any("gpu_valve_event action=rerouted_to_hf job=j_esc_valve" in r.getMessage() for r in caplog.records)

        # Even if both HF and GPU free up later, it stays sticky HF and never hybrid-stamps again
        for done_id in ("j_esc_1", "hf_busy_1", "hf_busy_2"):
            row_d = await session.get(Job, done_id)
            row_d.status = JobStatus.SUCCESS.value
        await session.commit()
        claimed_final = await queue_mod.claim_next_queued_job(session, now_ts=now + 780.0)
        assert claimed_final is not None and claimed_final.id == "j_esc_valve"
        st_v4 = gpu_mod.parse_gpu_route_state(claimed_final.gpu_route_state)
        assert st_v4["route"] == "hf"
        assert st_v4["reroute_reason"] == "valve_wait_exceeded"
        assert "hybrid" not in st_v4


@pytest.mark.asyncio
async def test_4_hybrid_stamped_claimed_by_hf_before_deadline_stays_hf(hybrid_db, monkeypatch):
    now = 4000.0
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", True)
    monkeypatch.setattr(settings, "gpu_hybrid_escalate_s", 75)
    hf_ledger.save_pool_state(
        _build_pool_state(solvent_count=45, per_token_s=150.0, now_ts=now),
        now_ts=now,
    )

    maker = hybrid_db
    async with maker() as session:
        await _seed_users(session)
        for k in (1, 2):
            session.add(
                _make_clone_job(f"hf_run_{k}", user_id=2001, status=JobStatus.RUNNING.value)
            )
        session.add(_make_clone_job("j_hf_win", user_id=1001, text="မင်္ဂလာပါ"))
        await session.commit()

        # Tick 1 (t=4000): stamped while HF slots busy
        assert await queue_mod.claim_next_queued_job(session, now_ts=now) is None

        # Free 1 HF slot before deadline (t=4030, waited 30s <= 75s) -> HF worker claims it RUNNING!
        (await session.get(Job, "hf_run_1")).status = JobStatus.SUCCESS.value
        await session.commit()
        claimed = await queue_mod.claim_next_queued_job(session, now_ts=now + 30.0)
        assert claimed is not None and claimed.id == "j_hf_win"
        assert claimed.status == JobStatus.RUNNING.value
        assert gpu_mod.parse_gpu_route_state(claimed.gpu_route_state) == {
            "route": "hf",
            "hybrid": True,
            "hybrid_since": 4000.0,
        }

        # Way past escalate_s while RUNNING -> never touched / never escalated to GPU
        assert await queue_mod.claim_next_queued_job(session, now_ts=now + 500.0) is None
        row_after = await session.get(Job, "j_hf_win")
        assert row_after.status == JobStatus.RUNNING.value
        assert gpu_mod.parse_gpu_route_state(row_after.gpu_route_state)["route"] == "hf"
        assert await queue_mod.count_active_gpu_jobs(session) == 0


@pytest.mark.asyncio
async def test_5_job_over_max_chars_goes_gpu_first_even_when_pool_healthy(hybrid_db, monkeypatch):
    now = 5000.0
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", True)
    monkeypatch.setattr(settings, "gpu_hybrid_max_chars", 1050)
    hf_ledger.save_pool_state(
        _build_pool_state(solvent_count=50, per_token_s=200.0, now_ts=now),
        now_ts=now,
    )

    maker = hybrid_db
    async with maker() as session:
        await _seed_users(session)
        session.add(_make_clone_job("j_long_1051", user_id=1001, text="က" * 1051))
        await session.commit()

        claimed = await queue_mod.claim_next_queued_job(session, now_ts=now)
        assert claimed is not None and claimed.id == "j_long_1051"
        gr = gpu_mod.parse_gpu_route_state(claimed.gpu_route_state)
        assert gr == {"route": "gpu"}
        assert "hybrid" not in gr


@pytest.mark.asyncio
async def test_6_free_recap_and_non_paid_modes_untouched(hybrid_db, monkeypatch):
    now = 6000.0
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", True)
    hf_ledger.save_pool_state(
        _build_pool_state(solvent_count=50, per_token_s=200.0, now_ts=now),
        now_ts=now,
    )

    maker = hybrid_db
    async with maker() as session:
        await _seed_users(session)
        session.add(_make_clone_job("j_free_small", user_id=2001, text="hi"))
        session.add(
            Job(
                id="rc_paid_vox",
                user_id=1001,
                chat_id=1001,
                status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                input_text="recap",
                source_audio_path="https://example.com/v.mp4",
                recap_config='{"config":{"tts_engine":"voxcpm"}}',
            )
        )
        await session.commit()

        c_free = await queue_mod.claim_next_queued_job(session, allow_recap=False, now_ts=now)
        assert c_free is not None and c_free.id == "j_free_small"
        assert c_free.gpu_route_state is None
        assert await queue_mod.count_active_gpu_jobs(session) == 0

        c_recap = await queue_mod.claim_next_queued_job(session, allow_recap=True, now_ts=now + 1.0)
        assert c_recap is not None and c_recap.id == "rc_paid_vox"
        assert c_recap.gpu_route_state is None
        assert await queue_mod.count_active_gpu_jobs(session) == 0

        # Non-'paid' modes ('admin', 'canary') with hybrid flag True -> GPU-first, never hybrid-stamped
        monkeypatch.setattr(settings, "gpu_tier_mode", "admin")
        session.add(_make_clone_job("j_admin_mode", user_id=999999, text="hi"))
        await session.commit()
        c_admin = await queue_mod.claim_next_queued_job(session, now_ts=now + 2.0)
        assert c_admin is not None and c_admin.id == "j_admin_mode"
        assert gpu_mod.parse_gpu_route_state(c_admin.gpu_route_state) == {"route": "gpu"}


@pytest.mark.asyncio
async def test_7_sticky_reroute_reason_never_escalates_or_restamps(hybrid_db, monkeypatch):
    now = 7000.0
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", True)
    monkeypatch.setattr(settings, "gpu_hybrid_escalate_s", 10)
    hf_ledger.save_pool_state(
        _build_pool_state(solvent_count=50, per_token_s=200.0, now_ts=now),
        now_ts=now,
    )

    maker = hybrid_db
    async with maker() as session:
        await _seed_users(session)
        # Even if stale hybrid keys existed alongside reroute_reason, reroute_reason makes it sticky HF
        sticky_state = gpu_mod.dump_gpu_route_state(
            {"route": "hf", "reroute_reason": "unavailable", "hybrid": True, "hybrid_since": 100.0}
        )
        session.add(_make_clone_job("j_sticky", user_id=1001, text="hi", gpu_route_state=sticky_state))
        await session.commit()

        claimed = await queue_mod.claim_next_queued_job(session, now_ts=now)
        assert claimed is not None and claimed.id == "j_sticky"
        gr = gpu_mod.parse_gpu_route_state(claimed.gpu_route_state)
        assert gr["route"] == "hf"
        assert gr["reroute_reason"] == "unavailable"
        assert await queue_mod.count_active_gpu_jobs(session) == 0


@pytest.mark.asyncio
async def test_8_hybrid_disabled_byte_identical_and_single_metrics_eval_per_tick(
    hybrid_db, monkeypatch
):
    now = 8000.0
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", False)
    hf_ledger.save_pool_state(
        _build_pool_state(solvent_count=50, per_token_s=200.0, now_ts=now),
        now_ts=now,
    )

    metrics_calls = 0
    orig_compute = hf_ledger.compute_pool_metrics

    def _spy_compute(**kw):
        nonlocal metrics_calls
        metrics_calls += 1
        return orig_compute(**kw)

    monkeypatch.setattr(hf_ledger, "compute_pool_metrics", _spy_compute)

    maker = hybrid_db
    async with maker() as session:
        await _seed_users(session)
        session.add(_make_clone_job("j_off_small_paid", user_id=1001, text="hello"))
        session.add(_make_clone_job("j_off_large_paid", user_id=1002, text="က" * 1200))
        session.add(_make_clone_job("j_off_free", user_id=2001, text="hello"))
        session.add(
            _make_clone_job(
                "j_off_sticky",
                user_id=1001,
                text="hello",
                gpu_route_state=gpu_mod.dump_gpu_route_state(
                    {"route": "hf", "reroute_reason": "breaker_open"}
                ),
            )
        )
        await session.commit()

        # When gpu_hybrid_enabled=False, small paid goes GPU, large paid goes GPU, free goes HF, sticky stays HF,
        # and compute_pool_metrics is never invoked for hybrid routing.
        c1 = await queue_mod.claim_next_queued_job(session, now_ts=now)
        c2 = await queue_mod.claim_next_queued_job(session, now_ts=now + 1.0)
        c3 = await queue_mod.claim_next_queued_job(session, now_ts=now + 2.0)
        c4 = await queue_mod.claim_next_queued_job(session, now_ts=now + 3.0)
        assert metrics_calls == 0
        assert (c1.id, gpu_mod.parse_gpu_route_state(c1.gpu_route_state)) == ("j_off_small_paid", {"route": "gpu"})
        assert (c2.id, gpu_mod.parse_gpu_route_state(c2.gpu_route_state)) == ("j_off_large_paid", {"route": "gpu"})
        assert (c3.id, gpu_mod.parse_gpu_route_state(c3.gpu_route_state)) == (
            "j_off_sticky",
            {"route": "hf", "reroute_reason": "breaker_open"},
        )
        assert (c4.id, c4.gpu_route_state) == ("j_off_free", None)

        # When gpu_hybrid_enabled=True with multiple small paid candidates in one tick, compute_pool_metrics runs ONCE
        monkeypatch.setattr(settings, "gpu_hybrid_enabled", True)
        for finish_id in ("j_off_small_paid", "j_off_large_paid", "j_off_free", "j_off_sticky"):
            (await session.get(Job, finish_id)).status = JobStatus.SUCCESS.value
        for idx in range(5):
            session.add(_make_clone_job(f"j_batch_{idx}", user_id=1001, text="မင်္ဂလာပါ"))
        await session.commit()

        metrics_calls = 0
        c_batch = await queue_mod.claim_next_queued_job(session, now_ts=now + 10.0)
        assert c_batch is not None
        assert metrics_calls == 1


@pytest.mark.asyncio
async def test_9_escalation_blocked_by_breaker_or_low_balance_stays_hf_and_logs(
    hybrid_db, monkeypatch, caplog
):
    now = 9000.0
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", True)
    monkeypatch.setattr(settings, "gpu_hybrid_escalate_s", 75)
    hf_ledger.save_pool_state(
        _build_pool_state(solvent_count=45, per_token_s=150.0, now_ts=now),
        now_ts=now,
    )

    maker = hybrid_db
    async with maker() as session:
        await _seed_users(session)
        # (a) Escalate while breaker is open -> stays HF, unstamped (no hybrid), logs escalate_blocked
        stamped_breaker = gpu_mod.dump_gpu_route_state(
            {"route": "hf", "hybrid": True, "hybrid_since": now}
        )
        session.add(_make_clone_job("j_blk_breaker", user_id=1001, text="hello", gpu_route_state=stamped_breaker))
        await session.commit()

        gpu_mod.trip_breaker("throttled_empty", now=now + 50.0)
        caplog.clear()
        with caplog.at_level(logging.INFO):
            c_brk = await queue_mod.claim_next_queued_job(session, now_ts=now + 80.0)
        assert c_brk is not None and c_brk.id == "j_blk_breaker"
        gr_brk = gpu_mod.parse_gpu_route_state(c_brk.gpu_route_state)
        assert gr_brk["route"] == "hf"
        assert gr_brk["reroute_reason"] == "breaker_open"
        assert "hybrid" not in gr_brk
        assert "hybrid_since" not in gr_brk
        assert any(
            "gpu_hybrid_event action=escalate_blocked job=j_blk_breaker user=1001 chars=5 waited_s=80.0 reason=breaker_open"
            in r.getMessage()
            for r in caplog.records
        )

        # (b) Escalate while low balance -> stays HF, unstamped, logs escalate_blocked, even if HF slots busy first
        gpu_mod.clear_breaker()
        gpu_mod.save_state({"balance": {"usd": 0.50, "ts": now + 90.0, "account": "primary"}})
        c_brk.status = JobStatus.SUCCESS.value
        # Fill HF slots on first tick so blocked escalation persists unstamped while QUEUED
        session.add(_make_clone_job("hf_occ_1", user_id=2001, status=JobStatus.RUNNING.value))
        session.add(_make_clone_job("hf_occ_2", user_id=2001, status=JobStatus.RUNNING.value))
        stamped_bal = gpu_mod.dump_gpu_route_state(
            {"route": "hf", "hybrid": True, "hybrid_since": now}
        )
        session.add(_make_clone_job("j_blk_bal", user_id=1001, text="hi", gpu_route_state=stamped_bal))
        await session.commit()

        caplog.clear()
        with caplog.at_level(logging.INFO):
            c_bal_hold = await queue_mod.claim_next_queued_job(session, now_ts=now + 100.0)
        assert c_bal_hold is None
        j_bal_row = await session.get(Job, "j_blk_bal")
        gr_bal = gpu_mod.parse_gpu_route_state(j_bal_row.gpu_route_state)
        assert gr_bal == {"route": "hf", "reroute_reason": "low_balance"}
        assert any(
            "gpu_hybrid_event action=escalate_blocked job=j_blk_bal user=1001 chars=2 waited_s=100.0 reason=low_balance"
            in r.getMessage()
            for r in caplog.records
        )

        # Free an HF slot: claims onto HF without re-triggering escalate_blocked
        (await session.get(Job, "hf_occ_1")).status = JobStatus.SUCCESS.value
        await session.commit()
        caplog.clear()
        c_bal_claim = await queue_mod.claim_next_queued_job(session, now_ts=now + 105.0)
        assert c_bal_claim is not None and c_bal_claim.id == "j_blk_bal"
        assert not any("escalate_blocked" in r.getMessage() for r in caplog.records)
