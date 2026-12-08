"""Phase B tests (2026-12-08 GPU routing resilience):
- B1: evaluate_hf_viability_for_clone (unseeded permissive, fragmented pool, drift buffer, space floors, cap)
- B2: valve_wait_exceeded viability gate, worker stay-on-GPU retry & park_gpu_congestion, Paid resumer parity
- B3: Gate A structural length ceiling (mid-job <= 3 rem, clean-start <= 5 total)
- B4: Gate B pool-share (<= 5%), post-watermark (>= 40%), home-key reserve (>= 20 untouched)
- B5: Hybrid companion gate (session-ready >= 25, BAND_NORMAL, dark contention yield flag per 2A)
- B6: gpu_route_state extended observability schema & <500 byte serialization budget
"""

from __future__ import annotations

import logging
import time
import wave
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Job, User
from app.services import gpu_runpod as gpu_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import queue as queue_mod
from app.services import voice_choice as vc_mod
from app import worker as worker_mod


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _build_tokens(count: int, rem_s: float, *, base_s: float = 300.0, now_ts: float = 10000.0, prefix: str = "tok"):
    return {
        hf_ledger.token_digest(f"hf_{prefix}_{i}"): {
            "status": "ok",
            "remaining_s": float(rem_s),
            "base_s": float(base_s),
            "resets_at": "",
            "cooldown_until": "",
            "updated_at": _iso(now_ts),
        }
        for i in range(count)
    }


def _write_dummy_wav(path: Path, *, duration_s: float = 0.5, sr: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    nframes = max(1, int(duration_s * sr))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x00\x00" * nframes)
    return path


@pytest.fixture(autouse=True)
def _clean_gpu_and_hf():
    gpu_mod.reset_gpu_state_for_tests()
    hf_ledger.reset_ledger_for_tests(clear_store=False)
    yield
    gpu_mod.reset_gpu_state_for_tests()
    hf_ledger.reset_ledger_for_tests(clear_store=False)


# ── B1: evaluate_hf_viability_for_clone ─────────────────────────────────


def test_b1_unseeded_pool_is_permissive():
    v = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1000],
        state={"tokens": {}, "space_gates": {}, "in_flight_gpu_s": 0},
        force_reload=False,
        slices_on_gpu=1,
        total_slices=2,
    )
    assert v.ok is True
    assert v.seeded is False
    assert v.reason == "unseeded_permissive"


def test_b1_fragmented_pool_rejected_at_session_door():
    """50 tokens at 120 s (= 6,000 s total) fails a 1200-char slice (door_s = 180 s)."""
    now = 20000.0
    st = {
        "tokens": _build_tokens(50, 120.0, now_ts=now),
        "space_gates": {"org/sp1": 60.0},
        "in_flight_gpu_s": 0.0,
    }
    v = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1200],
        state=st,
        force_reload=False,
        now_ts=now,
        slices_on_gpu=1,
        total_slices=2,
        spaces=["org/sp1"],
    )
    assert v.ok is False
    assert v.reason == "insufficient_viable_tokens"
    assert v.door_s == pytest.approx(180.0)
    assert v.viable_tokens == 0


def test_b1_tainted_token_requires_15s_drift_buffer():
    """Token at 190 s passes door=180 s when verified, but fails (190 < 195) when tainted."""
    now = 30000.0
    toks = _build_tokens(2, 190.0, now_ts=now, prefix="taint")
    # Add 200 small tokens at 100 s so pool-share (<=5%) and watermark (>=40%) pass
    toks.update(_build_tokens(80, 140.0, now_ts=now, prefix="pad"))
    st = {"tokens": toks, "space_gates": {"org/sp1": 60.0}, "in_flight_gpu_s": 0.0}

    # Verified truth stamp on both 190 s tokens -> viable_tokens == 2 -> passes!
    for i in range(2):
        hf_ledger.record_token_truth_timestamp(f"hf_taint_{i}", truth_ts=now - 10.0)
    v_ok = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1200],
        state=st,
        force_reload=False,
        now_ts=now,
        slices_on_gpu=1,
        total_slices=2,
        spaces=["org/sp1"],
        check_gates=False,
    )
    assert v_ok.ok is True
    assert v_ok.viable_tokens == 2

    # Taint one token AFTER its truth stamp -> eff_door = 195 > 190 -> drops to 1 viable token -> fails!
    hf_ledger.record_token_taint("hf_taint_0", now_ts=now)
    v_bad = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1200],
        state=st,
        force_reload=False,
        now_ts=now,
        slices_on_gpu=1,
        total_slices=2,
        spaces=["org/sp1"],
        check_gates=False,
    )
    assert v_bad.ok is False
    assert v_bad.reason == "insufficient_viable_tokens"
    assert v_bad.viable_tokens == 1


def test_b1_learned_session_space_floor_raises_door():
    now = 35000.0
    st = {
        "tokens": _build_tokens(40, 150.0, now_ts=now),
        "space_gates": {"org/sp1": 60.0},
        "session_space_floors": {"org/sp1": 180.0},
        "in_flight_gpu_s": 0.0,
    }
    # 500-char slice has base door 92 s, but all healthy Spaces have learned floor 180 s
    v = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 500],
        state=st,
        force_reload=False,
        now_ts=now,
        spaces=["org/sp1"],
        check_gates=False,
    )
    assert v.ok is False
    assert v.door_s == pytest.approx(180.0)
    assert v.viable_tokens == 0


# ── B3: Gate A (length ceiling) ─────────────────────────────────────────


def test_b3_gate_a_length_ceiling():
    now = 40000.0
    st = {
        "tokens": _build_tokens(100, 300.0, now_ts=now),
        "space_gates": {"org/sp1": 60.0},
        "in_flight_gpu_s": 0.0,
    }
    # Mid-job: 4 remaining slices > 3 -> rejected
    v_mid_bad = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1000] * 4,
        state=st,
        force_reload=False,
        now_ts=now,
        slices_on_gpu=2,
        total_slices=6,
        spaces=["org/sp1"],
    )
    assert v_mid_bad.ok is False
    assert v_mid_bad.reason == "gate_a_midjob_rem_slices"

    # Mid-job: 3 remaining slices <= 3 -> allowed
    v_mid_ok = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1000] * 3,
        state=st,
        force_reload=False,
        now_ts=now,
        slices_on_gpu=2,
        total_slices=5,
        spaces=["org/sp1"],
    )
    assert v_mid_ok.ok is True

    # Clean-start: 6 total slices > 5 -> rejected
    v_clean_bad = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1000] * 6,
        state=st,
        force_reload=False,
        now_ts=now,
        slices_on_gpu=0,
        total_slices=6,
        spaces=["org/sp1"],
    )
    assert v_clean_bad.ok is False
    assert v_clean_bad.reason == "gate_a_clean_total_slices"

    # Clean-start: 5 total slices <= 5 -> allowed
    v_clean_ok = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1000] * 5,
        state=st,
        force_reload=False,
        now_ts=now,
        slices_on_gpu=0,
        total_slices=5,
        spaces=["org/sp1"],
    )
    assert v_clean_ok.ok is True


# ── B4: Gate B (pool share, post-watermark, home-key reserve) ───────────


def test_b4_gate_b_pool_share_watermark_and_home_key_reserve(monkeypatch):
    now = 50000.0
    # 1) Pool share: 3 slices * 120 * 1.2 = 432 s; avail = 3000 s -> 432 / 3000 = 14.4% > 5% -> rejected
    st_small = {
        "tokens": _build_tokens(10, 300.0, now_ts=now),
        "space_gates": {"org/sp1": 60.0},
        "in_flight_gpu_s": 0.0,
    }
    v_share = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1200] * 3,
        state=st_small,
        force_reload=False,
        now_ts=now,
        slices_on_gpu=1,
        total_slices=4,
        spaces=["org/sp1"],
    )
    assert v_share.ok is False
    assert v_share.reason == "gate_b_pool_share"

    # 2) Post-watermark < 40%: 50 tokens at 121s (not enough for door) -> instead 20 tokens at 290s + 30 tokens at 10s
    # total_base = 50 * 300 = 15000; usable = 20 * 290 = 5800 (38.7% < 40%) -> rejected by gate_b_post_watermark
    toks_wm = _build_tokens(20, 290.0, now_ts=now, prefix="hi")
    toks_wm.update(_build_tokens(30, 10.0, now_ts=now, prefix="lo"))
    st_wm = {"tokens": toks_wm, "space_gates": {"org/sp1": 60.0}, "in_flight_gpu_s": 0.0}
    v_wm = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1000],
        state=st_wm,
        force_reload=False,
        now_ts=now,
        slices_on_gpu=1,
        total_slices=2,
        spaces=["org/sp1"],
    )
    assert v_wm.ok is False
    assert v_wm.reason == "gate_b_post_watermark"

    # 3) Home-key reserve: hf_home_key_enabled=True with only 20 untouched >=285s tokens -> subtracting ceil(1/2)=1 leaves 19 < 20!
    monkeypatch.setattr(settings, "hf_home_key_enabled", True)
    toks_hk = _build_tokens(20, 295.0, now_ts=now, prefix="hk")
    toks_hk.update(_build_tokens(40, 200.0, now_ts=now, prefix="mid"))
    st_hk = {"tokens": toks_hk, "space_gates": {"org/sp1": 60.0}, "in_flight_gpu_s": 0.0}
    v_hk_bad = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1000],
        state=st_hk,
        force_reload=False,
        now_ts=now,
        slices_on_gpu=1,
        total_slices=2,
        spaces=["org/sp1"],
    )
    assert v_hk_bad.ok is False
    assert v_hk_bad.reason == "gate_b_home_key_reserve"
    assert v_hk_bad.home_keys_remaining == 19

    # With 21 untouched >=285s tokens -> subtracting 1 leaves 20 >= 20 -> passes!
    toks_hk.update(_build_tokens(1, 295.0, now_ts=now, prefix="hk_extra"))
    v_hk_ok = hf_ledger.evaluate_hf_viability_for_clone(
        ["a" * 1000],
        state=st_hk,
        force_reload=False,
        now_ts=now,
        slices_on_gpu=1,
        total_slices=2,
        spaces=["org/sp1"],
    )
    assert v_hk_ok.ok is True
    assert v_hk_ok.home_keys_remaining == 20


# ── B5: Hybrid companion gate & dark contention yield flag (owner 2A) ───


def test_b5_hybrid_companion_gate_and_dark_contention_flag(monkeypatch):
    now = 60000.0
    assert settings.gpu_hybrid_min_session_ready_tokens == 25
    assert settings.gpu_hybrid_contention_yield_enabled is False

    # 50 tokens at 120 s = 6000 s -> hybrid_pool_healthy is True (pinned), but session-ready (<145s) = 0 -> companion blocks!
    st_frag = {"tokens": _build_tokens(50, 120.0, now_ts=now), "space_gates": {}, "in_flight_gpu_s": 0.0}
    m_frag = hf_ledger.compute_pool_metrics(state=st_frag, now_ts=now)
    assert gpu_mod.hybrid_pool_healthy(m_frag, now=now) is True
    ok_frag, reason_frag = gpu_mod.hybrid_companion_gate_allows(st_frag, m_frag, now=now)
    assert ok_frag is False
    assert reason_frag in ("below_band_normal", "insufficient_session_ready_tokens")

    # 30 tokens at 250 s + 20 tokens at 50 s -> usable_fraction = 8500/15000 = 0.567 > 0.40, session_ready = 30 >= 25 -> passes!
    toks_good = _build_tokens(30, 250.0, now_ts=now, prefix="sr")
    toks_good.update(_build_tokens(20, 50.0, now_ts=now, prefix="sm"))
    st_good = {"tokens": toks_good, "space_gates": {}, "in_flight_gpu_s": 0.0}
    m_good = hf_ledger.compute_pool_metrics(state=st_good, now_ts=now)

    # With default gpu_hybrid_contention_yield_enabled=False, active_voxcpm=2 is still allowed (preserves pinned tests)
    ok_dark, _ = gpu_mod.hybrid_companion_gate_allows(
        st_good, m_good, active_voxcpm=2, free_parked_count=3, now=now
    )
    assert ok_dark is True

    # Flip gpu_hybrid_contention_yield_enabled=True -> yields on active_voxcpm>=1 OR free_parked_count>0
    monkeypatch.setattr(settings, "gpu_hybrid_contention_yield_enabled", True)
    ok_busy, r_busy = gpu_mod.hybrid_companion_gate_allows(
        st_good, m_good, active_voxcpm=1, free_parked_count=0, now=now
    )
    assert ok_busy is False
    assert r_busy == "contention_active_voxcpm"

    ok_park, r_park = gpu_mod.hybrid_companion_gate_allows(
        st_good, m_good, active_voxcpm=0, free_parked_count=1, now=now
    )
    assert ok_park is False
    assert r_park == "contention_free_parked"

    ok_idle, _ = gpu_mod.hybrid_companion_gate_allows(
        st_good, m_good, active_voxcpm=0, free_parked_count=0, now=now
    )
    assert ok_idle is True


# ── B6: gpu_route_state extended schema & < 500 byte budget ─────────────


def test_b6_gpu_route_state_observability_and_500_byte_cap():
    raw_in = {
        "route": "hf",
        "reroute_reason": "queue_wait",
        "slices_on_gpu": 3,
        "hops": 1,
        "last_hop_ts": 1700000123.4567,
        "cum_slices_on_gpu": 3,
        "cum_gpu_calls": 4,
        "cum_gpu_cost_usd": 0.01234567,
        "hf_viability": {
            "ok": True,
            "r": "ok",
            "d": 180.0,
            "vt": 42,
            "vc": 84,
            "av": 12500.5,
        },
        "hop_history": [
            {"fr": "gpu", "to": "stay_gpu", "r": f"stay:reason_{i}_very_long_string", "ts": 1700000000 + i, "sl": i}
            for i in range(8)
        ],
    }
    dumped = gpu_mod.dump_gpu_route_state(raw_in)
    assert len(dumped.encode("utf-8")) < 500
    parsed = gpu_mod.parse_gpu_route_state(dumped)
    assert parsed["hops"] == 1
    assert parsed["cum_slices_on_gpu"] == 3
    assert parsed["cum_gpu_calls"] == 4
    assert parsed["cum_gpu_cost_usd"] == pytest.approx(0.012346)
    assert parsed["hf_viability"]["vt"] == 42
    assert len(parsed["hop_history"]) <= 4


# ── B2: Paid gpu_congestion clone resumer & Paid HF resumer parity ──────


@pytest.mark.asyncio
async def test_b2_paid_gpu_congestion_clone_resumes_onto_gpu(db_session: AsyncSession, monkeypatch):
    now = 70000.0
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    acct = gpu_mod.RunPodAccount("primary", "k", "ep1")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.save_state({"balance": {"usd": 5.0, "ts": now, "account": "primary"}})

    class _HealthyClient:
        def health(self):
            return {"workers": {"ready": 1, "idle": 1, "running": 0, "initializing": 0, "throttled": 0}}

    gpu_mod.set_client_factory_for_tests(lambda _a: _HealthyClient())

    u = User(id=88001, username="paid_res", account_category=AccountCategory.PURCHASED.value, language_code="my")
    db_session.add(u)
    await db_session.flush()
    vc_st = vc_mod.new_choice_state(
        vc_mod.KIND_CLONE,
        completed_units=2,
        total_units=6,
        needed_gpu_s=500.0,
    )
    vc_st["park_reason"] = "gpu_congestion"
    vc_st["next_door_s"] = 180.0
    j = Job(
        id="paid_gpu_cong_1",
        user_id=88001,
        chat_id=88001,
        status=JobStatus.WAITING_CHOICE.value,
        job_type=JobType.VOICE_CLONE.value,
        engine="voxcpm",
        input_text="a" * 6000,
        voice_choice_state=vc_mod.dump_choice_state(vc_st),
        gpu_route_state=gpu_mod.dump_gpu_route_state({"route": "gpu", "slices_on_gpu": 2}),
    )
    db_session.add(j)
    await db_session.commit()

    counts = {"resumed": 0, "expired": 0, "still_parked": 0}
    await vc_mod._sweep_one(db_session, j, None, counts, sweep_ctx={"resumed_paid": 0, "still_parked_paid": 0, "expired_paid": 0})
    j_after = await db_session.get(Job, "paid_gpu_cong_1", populate_existing=True)
    assert counts["resumed"] == 1
    assert j_after.status == JobStatus.QUEUED.value
    gr_after = gpu_mod.parse_gpu_route_state(j_after.gpu_route_state)
    assert gr_after["route"] == "gpu"
    assert "reroute_reason" not in gr_after


@pytest.mark.asyncio
async def test_b2_paid_hf_resumer_blocks_fragmented_pool(db_session: AsyncSession, monkeypatch):
    """Paid clone parked on HF with next_door_s=180 must NOT resume onto a fragmented 120s pool."""
    now = 75000.0
    st_frag = {"tokens": _build_tokens(60, 120.0, now_ts=now), "space_gates": {}, "in_flight_gpu_s": 0.0}
    monkeypatch.setattr(vc_mod, "_probe_capacity_compat", lambda _need: True)

    u = User(id=88002, username="paid_frag", account_category=AccountCategory.PURCHASED.value, language_code="my")
    db_session.add(u)
    await db_session.flush()
    vc_st = vc_mod.new_choice_state(
        vc_mod.KIND_CLONE,
        completed_units=1,
        total_units=4,
        needed_gpu_s=360.0,
    )
    vc_st["next_door_s"] = 180.0
    j = Job(
        id="paid_hf_frag_1",
        user_id=88002,
        chat_id=88002,
        status=JobStatus.WAITING_CHOICE.value,
        job_type=JobType.VOICE_CLONE.value,
        engine="voxcpm",
        input_text="a" * 4000,
        voice_choice_state=vc_mod.dump_choice_state(vc_st),
        gpu_route_state=gpu_mod.dump_gpu_route_state({"route": "hf", "reroute_reason": "queue_wait"}),
    )
    db_session.add(j)
    await db_session.commit()

    counts = {"resumed": 0, "expired": 0, "still_parked": 0}
    await vc_mod._sweep_one(
        db_session,
        j,
        None,
        counts,
        sweep_ctx={"pool_state": st_frag, "resumed_paid": 0, "still_parked_paid": 0, "expired_paid": 0},
    )
    j_after = await db_session.get(Job, "paid_hf_frag_1")
    assert counts["resumed"] == 0
    assert counts["still_parked"] == 1
    assert j_after.status == JobStatus.WAITING_CHOICE.value


@pytest.mark.asyncio
async def test_b2_queue_valve_wait_exceeded_stays_on_gpu_when_hf_unviable(
    db_session: AsyncSession, monkeypatch, caplog
):
    """When GPU slots are full past gpu_valve_wait_s and HF is fragmented/unviable, queue.py does NOT stamp sticky HF."""
    now = 80000.0
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    monkeypatch.setattr(settings, "gpu_max_concurrent_jobs", 1)
    monkeypatch.setattr(settings, "gpu_valve_wait_s", 60.0)
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", False)
    monkeypatch.setattr(settings, "clone_session_slices_enabled", True)
    acct = gpu_mod.RunPodAccount("primary", "k", "ep1")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.save_state({"balance": {"usd": 5.0, "ts": now, "account": "primary"}})

    # Seed fragmented HF pool (50 tokens at 120s -> fails 180s door for 1200-char slice)
    hf_ledger.save_pool_state(
        {"tokens": _build_tokens(50, 120.0, now_ts=now), "space_gates": {"org/sp1": 60.0}, "in_flight_gpu_s": 0.0},
        now_ts=now,
    )

    u = User(id=88003, username="paid_vstay", account_category=AccountCategory.PURCHASED.value, language_code="my")
    db_session.add(u)
    await db_session.flush()
    db_session.add(
        Job(
            id="gpu_busy_slot_b2",
            user_id=88003,
            chat_id=88003,
            status=JobStatus.RUNNING.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            input_text="busy",
            gpu_route_state=gpu_mod.dump_gpu_route_state({"route": "gpu"}),
        )
    )
    db_session.add(
        Job(
            id="gpu_valve_stay_b2",
            user_id=88003,
            chat_id=88003,
            status=JobStatus.QUEUED.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            input_text="a" * 1200,
            gpu_route_state=gpu_mod.dump_gpu_route_state({"wait_since": now - 100.0}),
        )
    )
    await db_session.commit()

    with caplog.at_level(logging.INFO, logger="app.services.queue"):
        claimed = await queue_mod.claim_next_queued_job(db_session, now_ts=now)

    assert claimed is None
    j_after = await db_session.get(Job, "gpu_valve_stay_b2")
    gr_after = gpu_mod.parse_gpu_route_state(j_after.gpu_route_state)
    assert gr_after.get("route") != "hf"
    assert "reroute_reason" not in gr_after
    assert any(
        "gpu_reroute_eval" in r.message
        and "job=gpu_valve_stay_b2" in r.message
        and "decision=stay_gpu_hf_unviable" in r.message
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_b2_worker_queue_wait_unviable_hf_stays_on_gpu_and_retries_with_extended_caps(
    db_session: AsyncSession, tmp_path, monkeypatch, caplog
):
    """On GpuUnavailableError('queue_wait') with unviable HF + healthy RunPod, worker stays on GPU and retries with 180s/900s caps."""
    now = 85000.0
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    monkeypatch.setattr(settings, "clone_session_slices_enabled", True)
    acct = gpu_mod.RunPodAccount("primary", "k", "ep1")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.save_state({"balance": {"usd": 5.0, "ts": now, "account": "primary"}})

    class _HealthyClient:
        def health(self):
            return {"workers": {"ready": 1, "idle": 0, "running": 1, "initializing": 0, "throttled": 0}}

    gpu_mod.set_client_factory_for_tests(lambda _a: _HealthyClient())

    # Fragmented HF pool (unviable for 180s door)
    hf_ledger.save_pool_state(
        {"tokens": _build_tokens(50, 120.0, now_ts=now), "space_gates": {"org/sp1": 60.0}, "in_flight_gpu_s": 0.0},
        now_ts=now,
    )

    u = User(id=88004, username="paid_stay_w", account_category=AccountCategory.PURCHASED.value, language_code="my")
    db_session.add(u)
    await db_session.flush()
    j = Job(
        id="gpu_stay_retry_w1",
        user_id=88004,
        chat_id=88004,
        status=JobStatus.RUNNING.value,
        job_type=JobType.VOICE_CLONE.value,
        engine="voxcpm",
        preset_voice="komin",
        input_text="a" * 1200,
        gpu_route_state=gpu_mod.dump_gpu_route_state({"route": "gpu"}),
    )
    db_session.add(j)
    await db_session.commit()

    seen_ctx_caps: list[tuple[float | None, float | None]] = []

    def _fake_synth(engine, *, output_wav, gpu_route_ctx=None, **_kw):
        later_ov = (gpu_route_ctx or {}).get("later_slice_cap_override_s")
        valve_ov = (gpu_route_ctx or {}).get("valve_wait_override_s")
        seen_ctx_caps.append((later_ov, valve_ov))
        if len(seen_ctx_caps) == 1:
            raise gpu_mod.GpuUnavailableError("queue_wait", "no worker within 90s")
        _write_dummy_wav(Path(output_wav), duration_s=1.0)
        engine.gpu_slices_completed = 1
        engine.gpu_slice_calls_made = 1
        return Path(output_wav)

    monkeypatch.setattr(worker_mod, "_synthesize_voxcpm_voice_job", _fake_synth)
    async def _fake_complete(**_kw):
        return True, False
    monkeypatch.setattr(worker_mod, "_complete_synthesized_voice_job", _fake_complete)

    with caplog.at_level(logging.INFO, logger="app.worker"):
        await worker_mod.process_single_job(db_session, j, bot=None)

    assert len(seen_ctx_caps) == 2
    assert seen_ctx_caps[0] == (None, None)
    assert seen_ctx_caps[1] == (gpu_mod.GPU_STAY_LATER_CAP_S, gpu_mod.GPU_STAY_VALVE_CAP_S)
    assert any(
        "gpu_reroute_eval" in r.message
        and "job=gpu_stay_retry_w1" in r.message
        and "decision=stay_gpu_hf_unviable" in r.message
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_b2_worker_throttled_unviable_hf_parks_gpu_congestion_keeping_gpu_route(
    db_session: AsyncSession, tmp_path, monkeypatch, caplog
):
    """On GpuUnavailableError('throttled') with unviable HF, worker parks WAITING_CHOICE (gpu_congestion) keeping route='gpu'."""
    now = 88000.0
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    monkeypatch.setattr(settings, "clone_session_slices_enabled", True)
    acct = gpu_mod.RunPodAccount("primary", "k", "ep1")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.save_state({"balance": {"usd": 5.0, "ts": now, "account": "primary"}})

    hf_ledger.save_pool_state(
        {"tokens": _build_tokens(50, 120.0, now_ts=now), "space_gates": {"org/sp1": 60.0}, "in_flight_gpu_s": 0.0},
        now_ts=now,
    )

    u = User(id=88005, username="paid_park_w", account_category=AccountCategory.PURCHASED.value, language_code="my")
    db_session.add(u)
    await db_session.flush()
    j = Job(
        id="gpu_park_cong_w1",
        user_id=88005,
        chat_id=88005,
        status=JobStatus.RUNNING.value,
        job_type=JobType.VOICE_CLONE.value,
        engine="voxcpm",
        preset_voice="komin",
        input_text="a" * 1200,
        gpu_route_state=gpu_mod.dump_gpu_route_state({"route": "gpu"}),
    )
    db_session.add(j)
    await db_session.commit()

    def _fake_synth_throttled(engine, **_kw):
        raise gpu_mod.GpuUnavailableError("throttled", "endpoint throttled with no workers")

    monkeypatch.setattr(worker_mod, "_synthesize_voxcpm_voice_job", _fake_synth_throttled)

    with caplog.at_level(logging.INFO, logger="app.worker"):
        res = await worker_mod.process_single_job(db_session, j, bot=None)

    assert res is False
    j_after = await db_session.get(Job, "gpu_park_cong_w1")
    assert j_after.status == JobStatus.WAITING_CHOICE.value
    gr_after = gpu_mod.parse_gpu_route_state(j_after.gpu_route_state)
    assert gr_after["route"] == "gpu"
    assert "reroute_reason" not in gr_after
    vc_after = vc_mod.parse_choice_state(j_after.voice_choice_state)
    assert vc_after["park_reason"] == "gpu_congestion"
    assert any(
        "gpu_reroute_eval" in r.message
        and "job=gpu_park_cong_w1" in r.message
        and "decision=park_gpu_congestion" in r.message
        for r in caplog.records
    )
