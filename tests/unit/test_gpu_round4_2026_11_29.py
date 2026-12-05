"""Unit tests for GPU Tier Round 4 — Claim Routing, Valve, Guards, Cost & Admin GPU View (2026-11-29).

Covers Brief §5.1–§5.6:
- Persistence & migration: `migrations/014_job_gpu_route_state.sql` and `_ensure_schema`
  add `gpu_route_state` on both fresh DBs and pre-014 legacy DBs; ignored when
  `gpu_tier_mode='off'`.
- Claim partition (`queue.py`): GPU-eligible paid `VOICE_CLONE` jobs skip
  `evaluate_voxcpm_admission`; `count_active_voxcpm_jobs` excludes `route='gpu'`
  RUNNING rows while `count_active_gpu_jobs` counts them; 2:1 Paid/Free interleave
  is unaffected by GPU dispatches; submit-time `WAITING_CHOICE` park skipped for
  GPU-eligible paid users and unchanged for non-eligible paid & Free users.
- Safety valve: `wait_since` stamped when GPU slots are full, held in `QUEUED` (no
  park card), re-routed after `> gpu_valve_wait_s` (600 s) with sticky `route='hf'`
  surviving a simulated restart; open breaker claims straight onto HF with 0 wait;
  mid-job `GpuUnavailableError` persists sticky `gpu_route_state` in DB.
- Balance guard: `1.5 * projected_job_cost` floor projection, alert-once-per-crossing
  owner DM in Burmese (`ရှင့်`), stale-state (>15 min) margin rule, and duplicate-loop
  suppression.
- Cost telemetry & reconcile: `cost_est = R * (sum(exec) + cold) * k` (never using
  handler `gpu_seconds_used` as cost), `provider='runpod'` + `usd_override` +
  `cost_basis='runpod_reconciled'`, HF jobs stay $0.00, and `guard_tick` reconciles `k`.
- Admin GPU panel: `GET /api/admin/gpu` reads `usage_cost_events` + `aj_gpu:state`;
  `#adm-gpu-card` + `admin.js` single-column full-width controls verified in Node VM.
"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from typing import Any
import wave

import httpx
import numpy as np
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import worker as worker_mod
from app.config import settings
from app.db import session as db_session_mod
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job, JobCostTelemetry, MinuteBalance, User
from app.services import billing as billing_mod
from app.services import gpu_runpod as gpu_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import key_rotation as kr_mod
from app.services import ledger as ledger_mod
from app.services import queue as queue_mod
from app.services import voxcpm_engine as vox_mod
from app.webapp import api as api_mod


ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"


def _synth_pcm16(duration_s: float = 30.0, sr: int = 48000, hz: float = 150.0) -> bytes:
    n = max(200, int(round(duration_s * sr)))
    ts = np.arange(n, dtype=np.float64) / sr
    sig = 0.55 * np.sin(2.0 * np.pi * hz * ts) + 0.20 * np.sin(4.0 * np.pi * hz * ts)
    return np.clip(np.round(sig * 22000.0), -32768, 32767).astype("<i2").tobytes()


def _write_wav(path: Path, *, duration_s: float = 4.0, sr: int = 24000) -> Path:
    pcm = _synth_pcm16(duration_s=duration_s, sr=sr)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return path


def _flac_out(*, duration_s: float = 30.0, gpu_s: float = 9.4, cold_start_s: float = 0.0, worker_id: str = "wk-1") -> dict[str, Any]:
    pcm = _synth_pcm16(duration_s=duration_s, sr=48000)
    sha = hashlib.sha256(pcm).hexdigest()
    flac = gpu_mod.encode_pcm16_to_flac_bytes(pcm, sample_rate=48000)
    d: dict[str, Any] = {
        "ok": True,
        "audio_b64": base64.b64encode(flac).decode("ascii"),
        "format": "flac",
        "sample_rate": 48000,
        "samples": len(pcm) // 2,
        "duration_s": duration_s,
        "gpu_seconds_used": gpu_s,
        "pcm16_sha256": sha,
        "worker_id": worker_id,
        "gpu_name": "NVIDIA GeForce RTX 4090",
    }
    if cold_start_s > 0:
        d["cold_start_s"] = cold_start_s
    return d


@pytest.fixture(autouse=True)
def _isolated_kv(monkeypatch):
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
    for env_k in (
        "RUNPOD_API_KEY",
        "RUNPOD_ENDPOINT_ID",
        "RUNPOD_API_KEY_RESERVE",
        "RUNPOD_ENDPOINT_ID_RESERVE",
    ):
        monkeypatch.delenv(env_k, raising=False)
    monkeypatch.setattr(settings, "gpu_tier_mode", "off")
    monkeypatch.setattr(settings, "gpu_active_account", "primary")
    monkeypatch.setattr(settings, "gpu_canary_user_ids", "")
    monkeypatch.setattr(settings, "gpu_max_concurrent_jobs", 10)
    monkeypatch.setattr(settings, "gpu_valve_wait_s", 600)
    monkeypatch.setattr(settings, "gpu_provider_mode", "hf_spaces")
    gpu_mod.reset_gpu_state_for_tests()
    gpu_mod.set_client_factory_for_tests(None)
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()
    yield kv
    gpu_mod.set_client_factory_for_tests(None)
    gpu_mod.reset_gpu_state_for_tests()
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()


@pytest_asyncio.fixture
async def r4_db(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "bot_token", "")

    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(worker_mod, "AsyncSessionLocal", maker)
    try:
        yield maker, storage, eng
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_migration_014_fresh_and_pre014_upgrade(tmp_path, monkeypatch):
    mig_file = ROOT / "migrations" / "014_job_gpu_route_state.sql"
    assert mig_file.is_file()
    mig_sql = mig_file.read_text(encoding="utf-8")
    assert "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS gpu_route_state TEXT" in mig_sql

    # 1. Fresh DB via Base.metadata + init_db ensure-column.
    fresh_db = tmp_path / "fresh.db"
    eng_fresh = create_async_engine(f"sqlite+aiosqlite:///{fresh_db}", echo=False)
    monkeypatch.setattr(db_session_mod, "engine", eng_fresh)
    monkeypatch.setattr(
        db_session_mod,
        "AsyncSessionLocal",
        async_sessionmaker(eng_fresh, class_=AsyncSession, expire_on_commit=False),
    )
    await db_session_mod.init_db()
    async with eng_fresh.connect() as conn:
        cols = [r[1] for r in (await conn.execute(text("PRAGMA table_info(jobs)"))).fetchall()]
    await eng_fresh.dispose()
    assert "gpu_route_state" in cols

    # 2. Pre-014 DB: create `jobs` WITHOUT `gpu_route_state`, then run `init_db()` -> column added cleanly!
    legacy_db = tmp_path / "pre014.db"
    eng_leg = create_async_engine(f"sqlite+aiosqlite:///{legacy_db}", echo=False)
    async with eng_leg.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE jobs ("
                "id VARCHAR(64) PRIMARY KEY, "
                "user_id INTEGER, "
                "status VARCHAR(32) NOT NULL DEFAULT 'QUEUED', "
                "voice_choice_state TEXT"
                ")"
            )
        )
        cols_before = [r[1] for r in (await conn.execute(text("PRAGMA table_info(jobs)"))).fetchall()]
    assert "gpu_route_state" not in cols_before

    monkeypatch.setattr(db_session_mod, "engine", eng_leg)
    monkeypatch.setattr(
        db_session_mod,
        "AsyncSessionLocal",
        async_sessionmaker(eng_leg, class_=AsyncSession, expire_on_commit=False),
    )
    await db_session_mod.init_db()
    async with eng_leg.connect() as conn:
        cols_after = [r[1] for r in (await conn.execute(text("PRAGMA table_info(jobs)"))).fetchall()]
    await eng_leg.dispose()
    assert "gpu_route_state" in cols_after


@pytest.mark.asyncio
async def test_claim_partition_skips_hf_admission_excludes_hf_cap_preserves_interleave_and_submit_park(
    r4_db, monkeypatch
):
    maker, _storage, _eng = r4_db
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    monkeypatch.setattr(settings, "gpu_canary_user_ids", "5001")
    gpu_mod.save_state({"balance": {"usd": 4.98, "ts": 1000.0, "account": "primary"}})

    # Simulate an EXHAUSTED HF pool (`admitted=False` on every HF admission check).
    def _exhausted_hf_adm(**kw):
        from types import SimpleNamespace

        return SimpleNamespace(
            admitted=False,
            reason="pool_exhausted",
            band="critical",
            needed_gpu_s=60.0,
            available_gpu_s=0.0,
        )

    monkeypatch.setattr(hf_ledger, "evaluate_voxcpm_admission", _exhausted_hf_adm)

    async with maker() as session:
        # Seed paid user (GPU-eligible in 'paid' mode), non-canary paid user (tested in 'canary' mode), and Free user.
        for uid, cat in (
            (5001, AccountCategory.PURCHASED.value),
            (5002, AccountCategory.PURCHASED.value),
            (6001, AccountCategory.FREE.value),
        ):
            session.add(User(id=uid, account_category=cat, language_code="my"))
        await session.flush()
        session.add(MinuteBalance(user_id=5001, purchased_seconds=600))
        session.add(MinuteBalance(user_id=5002, purchased_seconds=600))
        await ledger_mod.grant_daily_free_allowance(session, 6001)
        await session.commit()

        # Submit-time park check (§5.2):
        # 1) In 'canary' mode (only 5001 is canary):
        #    - 5001 (GPU-eligible) -> QUEUED (NOT parked in WAITING_CHOICE even though HF is exhausted!)
        #    - 5002 (paid, NOT GPU-eligible) -> WAITING_CHOICE (existing HF park behaviour preserved!)
        #    - 6001 (Free) -> rejected with VOXCPM_POOL_EXHAUSTED (unchanged!)
        monkeypatch.setattr(settings, "gpu_tier_mode", "canary")
        j_gpu_elig, code_g = await queue_mod.create_voice_clone_job(
            session, user_id=5001, text="မင်္ဂလာပါရှင့်။", preset_voice="komin"
        )
        assert code_g == "OK" or j_gpu_elig is not None
        assert j_gpu_elig.status == JobStatus.QUEUED.value
        assert j_gpu_elig.voice_choice_state is None

        j_paid_hf, _ = await queue_mod.create_voice_clone_job(
            session, user_id=5002, text="မင်္ဂလာပါရှင့်။", preset_voice="komin"
        )
        assert j_paid_hf is not None
        assert j_paid_hf.status == JobStatus.WAITING_CHOICE.value

        j_free_rej, err_free = await queue_mod.create_voice_clone_job(
            session, user_id=6001, text="မင်္ဂလာပါ။", preset_voice="komin"
        )
        assert j_free_rej is None
        assert err_free == "VOXCPM_POOL_EXHAUSTED"
        await session.commit()

        # Put 2 HF RUNNING jobs in DB (saturating MAX_CONCURRENT_VOXCPM_JOBS = 2)!
        for k in (1, 2):
            session.add(
                Job(
                    id=f"hf_run_{k}",
                    user_id=6001,
                    chat_id=6001,
                    status=JobStatus.RUNNING.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    input_text="hf",
                )
            )
        await session.commit()
        assert await queue_mod.count_active_voxcpm_jobs(session) == 2
        assert await queue_mod.count_active_gpu_jobs(session) == 0

        # Despite HF cap == 2 AND HF admission == False, the GPU-eligible job STILL claims RUNNING onto GPU!
        claimed = await queue_mod.claim_next_queued_job(session, now_ts=1005.0)
        assert claimed is not None
        assert claimed.id == j_gpu_elig.id
        assert claimed.status == JobStatus.RUNNING.value
        gr = gpu_mod.parse_gpu_route_state(claimed.gpu_route_state)
        assert gr["route"] == "gpu"

        # HF cap count STILL excludes the GPU RUNNING row; GPU cap count is 1; 2:1 streak stayed 0!
        assert await queue_mod.count_active_voxcpm_jobs(session) == 2
        assert await queue_mod.count_active_gpu_jobs(session) == 1
        assert queue_mod._paid_dispatch_streak == 0

        # Verify 2:1 Paid/Free HF interleave is completely unaffected by GPU rows:
        # Finish the 2 HF RUNNING jobs while `claimed` (GPU) stays RUNNING, allow HF admission,
        # enqueue 3 HF jobs (2 non-canary Paid + 1 Free), and verify Paid -> Paid -> Free!
        for k in (1, 2):
            r_hf = await session.get(Job, f"hf_run_{k}")
            r_hf.status = JobStatus.SUCCESS.value
        from types import SimpleNamespace as _SNS
        monkeypatch.setattr(
            hf_ledger,
            "evaluate_voxcpm_admission",
            lambda **_kw: _SNS(admitted=True, reason="ok", band="healthy", needed_gpu_s=15.0, available_gpu_s=500.0),
        )
        for jid_i, uid_i in (("hf_p1", 5002), ("hf_p2", 5002), ("hf_f1", 6001)):
            session.add(
                Job(
                    id=jid_i,
                    user_id=uid_i,
                    chat_id=uid_i,
                    status=JobStatus.QUEUED.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    input_text="မင်္ဂလာပါ။",
                )
            )
        await session.commit()
        dispatched_hf: list[str] = []
        for step_t in (1010.0, 1011.0, 1012.0):
            w = await queue_mod.claim_next_queued_job(session, now_ts=step_t)
            assert w is not None
            dispatched_hf.append(w.id)
            w.status = JobStatus.SUCCESS.value
            await session.commit()
        assert dispatched_hf == ["hf_p1", "hf_p2", "hf_f1"]

        # When gpu_tier_mode='off', gpu_route_state is ignored (§5.1).
        monkeypatch.setattr(settings, "gpu_tier_mode", "off")
        assert queue_mod.is_job_gpu_routed(claimed) is False


@pytest.mark.asyncio
async def test_safety_valve_wait_since_600s_sticky_across_restart_and_breaker_immediate_hf(
    r4_db, monkeypatch
):
    maker, _storage, _eng = r4_db
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    monkeypatch.setattr(settings, "gpu_max_concurrent_jobs", 1)
    monkeypatch.setattr(settings, "gpu_valve_wait_s", 600)
    gpu_mod.save_state({"balance": {"usd": 4.98, "ts": 1000.0, "account": "primary"}})

    # Allow HF admission so once re-routed to HF, HF can claim it.
    from types import SimpleNamespace

    monkeypatch.setattr(
        hf_ledger,
        "evaluate_voxcpm_admission",
        lambda **_kw: SimpleNamespace(
            admitted=True, reason="ok", band="healthy", needed_gpu_s=20.0, available_gpu_s=500.0
        ),
    )

    async with maker() as session:
        session.add(User(id=7001, account_category=AccountCategory.PURCHASED.value, language_code="my"))
        # Occupy the single GPU slot (`gpu_max_concurrent_jobs = 1`).
        session.add(
            Job(
                id="gpu_busy_slot_1",
                user_id=7001,
                chat_id=7001,
                status=JobStatus.RUNNING.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                input_text="busy",
                gpu_route_state=gpu_mod.dump_gpu_route_state({"route": "gpu"}),
            )
        )
        session.add(
            Job(
                id="gpu_waiting_job",
                user_id=7001,
                chat_id=7001,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                preset_voice="komin",
                input_text="စောင့်ဆိုင်းစမ်းသပ်စာသား။",
            )
        )
        await session.commit()

        # Tick 1 (t=1000): no GPU slot -> stamps wait_since=1000.0, stays QUEUED (not parked!).
        c1 = await queue_mod.claim_next_queued_job(session, now_ts=1000.0)
        assert c1 is None
        j_chk = await session.get(Job, "gpu_waiting_job")
        assert j_chk.status == JobStatus.QUEUED.value
        assert j_chk.voice_choice_state is None
        st1 = gpu_mod.parse_gpu_route_state(j_chk.gpu_route_state)
        assert st1.get("wait_since") == pytest.approx(1000.0)
        assert st1.get("route") is None

    # Simulate process restart at t=1300 (waited 300s <= 600s): still held in QUEUED!
    gpu_mod.reset_gpu_state_for_tests()
    gpu_mod.save_state({"balance": {"usd": 4.98, "ts": 1300.0, "account": "primary"}})
    async with maker() as session2:
        c2 = await queue_mod.claim_next_queued_job(session2, now_ts=1300.0)
        assert c2 is None

    # At t=1601 (waited 601s > 600s), even if HF is temporarily full at this exact tick so claim
    # doesn't complete yet, `route='hf'` is persisted; then after freeing the GPU slot AND restarting,
    # the next tick STILL claims onto HF (sticky across restart, D8)!
    async with maker() as session3:
        # Occupy 2 HF slots briefly at t=1601 so valve transitions state while job stays QUEUED.
        for idx_h in (1, 2):
            session3.add(
                Job(
                    id=f"hf_temp_{idx_h}",
                    user_id=7001,
                    chat_id=7001,
                    status=JobStatus.RUNNING.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    input_text="hf",
                )
            )
        await session3.commit()
        c3 = await queue_mod.claim_next_queued_job(session3, now_ts=1601.0)
        assert c3 is None
        j_valve = await session3.get(Job, "gpu_waiting_job")
        st_valve = gpu_mod.parse_gpu_route_state(j_valve.gpu_route_state)
        assert st_valve["route"] == "hf"
        assert st_valve["reroute_reason"] == "valve_wait_exceeded"

        # Now free BOTH the GPU slot AND the HF slots, and simulate a fresh restart!
        for finish_id in ("gpu_busy_slot_1", "hf_temp_1", "hf_temp_2"):
            row_f = await session3.get(Job, finish_id)
            row_f.status = JobStatus.SUCCESS.value
        await session3.commit()

    gpu_mod.reset_gpu_state_for_tests()
    gpu_mod.save_state({"balance": {"usd": 4.98, "ts": 1605.0, "account": "primary"}})
    async with maker() as session4:
        c4 = await queue_mod.claim_next_queued_job(session4, now_ts=1605.0)
        assert c4 is not None
        assert c4.id == "gpu_waiting_job"
        st4 = gpu_mod.parse_gpu_route_state(c4.gpu_route_state)
        assert st4["route"] == "hf"  # Sticky! Did NOT jump back onto the newly-free GPU slot!

        # Breaker open -> immediate HF claim with 0 wait!
        gpu_mod.trip_breaker("throttled_empty", now=1610.0)
        session4.add(
            Job(
                id="gpu_breaker_job",
                user_id=7001,
                chat_id=7001,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                preset_voice="komin",
                input_text="မင်္ဂလာပါ။",
            )
        )
        await session4.commit()
        c5 = await queue_mod.claim_next_queued_job(session4, now_ts=1611.0)
        assert c5 is not None and c5.id == "gpu_breaker_job"
        st5 = gpu_mod.parse_gpu_route_state(c5.gpu_route_state)
        assert st5["route"] == "hf"
        assert st5["reroute_reason"] == "breaker_open"


@pytest.mark.asyncio
async def test_balance_guard_projection_alert_once_per_crossing_and_stale_state(monkeypatch):
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    monkeypatch.setattr(settings, "gpu_alert_balance_usd", 1.50)
    monkeypatch.setattr(settings, "gpu_low_balance_usd", 0.75)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")

    # 1. Projection check: balance=$0.95 (> $0.75 floor), but a 15,000-char max job projects ~$0.38
    #    -> 0.95 - 1.5 * 0.38 < 0.75 -> denied with 'low_balance_projection'!
    gpu_mod.save_state({"balance": {"usd": 0.95, "ts": 2000.0, "account": "primary"}})
    max_proj = gpu_mod.projected_job_cost_usd(15_000)
    assert 0.15 <= max_proj <= 0.45
    dec_big = gpu_mod.gpu_route_for_user(
        8001, is_paid=True, is_admin=False, projected_cost_usd=max_proj, now=2010.0
    )
    assert dec_big.allowed is False
    assert dec_big.reason == "low_balance_projection"

    # Short job on the same $0.95 balance still fits above the $0.75 floor!
    small_proj = gpu_mod.projected_job_cost_usd(100)
    dec_small = gpu_mod.gpu_route_for_user(
        8001, is_paid=True, is_admin=False, projected_cost_usd=small_proj, now=2010.0
    )
    assert dec_small.allowed is True

    # 2. Stale state (>15 min = 900s): $1.10 is above $0.75, but < 2 * $0.75 ($1.50) comfort margin -> denied!
    gpu_mod.save_state({"balance": {"usd": 1.10, "ts": 1000.0, "account": "primary"}})
    dec_stale_low = gpu_mod.gpu_route_for_user(
        8001, is_paid=True, is_admin=False, projected_cost_usd=small_proj, now=2000.0
    )
    assert dec_stale_low.allowed is False
    assert dec_stale_low.reason == "balance_stale_margin"

    # Stale state with $3.00 (comfortably >= $1.50) -> allowed ('ok_stale')!
    gpu_mod.save_state({"balance": {"usd": 3.00, "ts": 1000.0, "account": "primary"}})
    dec_stale_ok = gpu_mod.gpu_route_for_user(
        8001, is_paid=True, is_admin=False, projected_cost_usd=small_proj, now=2000.0
    )
    assert dec_stale_ok.allowed is True
    assert dec_stale_ok.reason == "ok_stale"

    # 3. Alert fires ONCE per crossing via owner DM (Burmese `ရှင့်`), suppresses duplicate ticks,
    #    and re-arms after recovery above $1.50!
    cur_bal = [1.45]

    def _mock_handler(req: httpx.Request) -> httpx.Response:
        if "graphql" in str(req.url):
            return httpx.Response(200, json={"data": {"myself": {"clientBalance": cur_bal[0]}}})
        return httpx.Response(
            200,
            json={"jobs": {"completed": 1, "failed": 0, "inProgress": 0, "inQueue": 0}, "workers": {"running": 0, "idle": 0}},
        )

    client = gpu_mod.RunPodClient(acct, http=httpx.Client(transport=httpx.MockTransport(_mock_handler)))
    sent_dms: list[tuple[int, str]] = []

    class FakeBot:
        async def send_message(self, chat_id: int, text: str) -> None:
            sent_dms.append((chat_id, text))

    gpu_mod.reset_gpu_state_for_tests()
    s1 = await gpu_mod.run_gpu_guard_tick(bot=FakeBot(), client=client, now=3000.0)
    assert s1["skipped"] is False and s1["alerts"] == 1
    assert len(sent_dms) == 1
    assert sent_dms[0][0] == 999999
    assert "ရှင့်" in sent_dms[0][1]

    # Duplicate-loop check within interval (now=3050, < 0.8 * 300) -> skipped!
    s_dup = await gpu_mod.run_gpu_guard_tick(bot=FakeBot(), client=client, now=3050.0)
    assert s_dup["skipped"] is True and s_dup["reason"] == "recent_check"

    # Next scheduled tick still below $1.50 ($1.30) -> NO duplicate alert!
    cur_bal[0] = 1.30
    s2 = await gpu_mod.run_gpu_guard_tick(bot=FakeBot(), client=client, now=3400.0)
    assert s2["alerts"] == 0
    assert len(sent_dms) == 1

    # Recover to $5.00 -> resets latch; subsequent crossing to $1.40 alerts once again!
    cur_bal[0] = 5.00
    await gpu_mod.run_gpu_guard_tick(bot=FakeBot(), client=client, now=3800.0)
    cur_bal[0] = 1.40
    s4 = await gpu_mod.run_gpu_guard_tick(bot=FakeBot(), client=client, now=4200.0)
    assert s4["alerts"] == 1
    assert len(sent_dms) == 2


@pytest.mark.asyncio
async def test_cost_telemetry_reconcile_hf_zero_rate_and_admin_gpu_endpoint_and_ui(
    r4_db, monkeypatch
):
    maker, storage, _eng = r4_db
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    monkeypatch.setattr(settings, "gpu_tier_mode", "admin")
    monkeypatch.setattr(settings, "gpu_cost_per_s_usd", 0.00037)
    monkeypatch.setattr(settings, "gpu_provider_mode", "hf_spaces")
    monkeypatch.setattr(worker_mod, "is_wav_edge_clipped", lambda _p: False)

    # Seed initial guard snapshot at $5.00 (`day_start_balance = 5.00, k = 1.15`).
    cur_bal = [5.00]

    def _rp_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "graphql" in url:
            return httpx.Response(200, json={"data": {"myself": {"clientBalance": cur_bal[0]}}})
        if url.endswith("/health"):
            return httpx.Response(
                200,
                json={
                    "jobs": {"completed": 4, "failed": 0, "inProgress": 0, "inQueue": 0, "retried": 0},
                    "workers": {"idle": 1, "initializing": 0, "ready": 2, "running": 0, "throttled": 0, "unhealthy": 0},
                },
            )
        if url.endswith("/run"):
            return httpx.Response(200, json={"id": "rp-cost-1", "status": "IN_QUEUE"})
        return httpx.Response(
            200,
            json={
                "id": "rp-cost-1",
                "status": "COMPLETED",
                "delayTime": 1500,
                "executionTime": 100_000,  # 100.0s billed execution
                "output": _flac_out(
                    duration_s=30.0,
                    gpu_s=42.0,       # Handler synthesis wall time (RTF only — must NOT be used as cost!)
                    cold_start_s=20.0,  # 20.0s cold start -> total = 120.0s
                    worker_id="wk-cost-1",
                ),
            },
        )

    def _mk_client(a: gpu_mod.RunPodAccount) -> gpu_mod.RunPodClient:
        return gpu_mod.RunPodClient(
            a,
            http=httpx.Client(transport=httpx.MockTransport(_rp_handler)),
            sleep=lambda _dt: None,
        )

    gpu_mod.set_client_factory_for_tests(_mk_client)
    gpu_mod.guard_tick(now=10_000.0)

    expected_cost = round(0.00037 * (100.0 + 20.0) * 1.15, 6)  # 0.05106

    async with maker() as session:
        u_admin = User(id=999999, account_category=AccountCategory.PURCHASED.value, language_code="my")
        u_free = User(id=4444, account_category=AccountCategory.FREE.value, language_code="my")
        session.add_all([u_admin, u_free])
        await session.flush()
        await ledger_mod.grant_daily_free_allowance(session, 4444)

        j_gpu = Job(
            id="job_r4_gpu_cost",
            user_id=999999,
            chat_id=999999,
            status=JobStatus.QUEUED.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            preset_voice="komin",
            input_text="မင်္ဂလာပါရှင့်။ ယနေ့ အသံစမ်းသပ်မှု ဖြစ်ပါသည်။",
            seconds_estimated=15,
        )
        session.add(j_gpu)
        await session.commit()

        claimed = await queue_mod.claim_next_queued_job(session, now_ts=10_010.0)
        assert claimed is not None and claimed.id == "job_r4_gpu_cost"
        ok = await worker_mod.process_single_job(session, claimed, bot=None)
        assert ok is True

        # Also record an HF-path voxcpm job to prove HF jobs are NEVER priced at the RunPod rate!
        hf_row = await billing_mod.record_cost_telemetry(
            session,
            job_id="job_r4_hf_zero",
            user_id=4444,
            provider="voxcpm",
            model_name="VoxCPM",
            requests_count=2,
            audio_seconds=25.0,
            runtime_seconds=35.0,
        )
        await session.commit()
        assert hf_row.estimated_cost_usd == 0.0

        rows = (
            await session.execute(
                select(JobCostTelemetry).where(
                    JobCostTelemetry.job_id == "job_r4_gpu_cost",
                    JobCostTelemetry.provider == "runpod",
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].provider == "runpod"
        assert rows[0].cost_basis == "runpod_reconciled"
        assert rows[0].estimated_cost_usd == pytest.approx(expected_cost)
        assert rows[0].runtime_seconds == pytest.approx(42.0)  # gpu_seconds_used stored for RTF!

        # Reconcile check: suppose actual RunPod balance dropped by $0.0666 ($5.00 -> $4.9334) vs raw_usd = 0.0444
        # -> k_new = 0.0666 / 0.0444 = 1.5!
        cur_bal[0] = 5.00 - 0.0666
        gpu_mod.guard_tick(now=10_400.0)
        assert gpu_mod.reconcile_k() == pytest.approx(1.5, abs=0.01)

        # Admin GPU endpoint (`GET /api/admin/gpu`) reads from `usage_cost_events` + `aj_gpu:state`.
        gpu_view = await api_mod.get_admin_gpu_status(refresh=0, admin=u_admin, db=session)
        assert gpu_view["configured"] is True
        assert gpu_view["active_account"] == "primary"
        assert gpu_view["endpoint_id"] == "p2qottpynco7iz"
        assert gpu_view["gpu_tier_mode"] == "admin"
        assert gpu_view["reconcile"]["k"] == pytest.approx(1.5, abs=0.01)
        assert gpu_view["health"]["workers"]["idle"] == 1
        assert gpu_view["today"]["jobs_count"] == 1
        assert gpu_view["today"]["jobs"][0]["job_id"] == "job_r4_gpu_cost"
        assert gpu_view["today"]["jobs"][0]["cost_est_usd"] == pytest.approx(expected_cost)
        assert gpu_view["today"]["jobs"][0]["gpu_seconds_used"] == pytest.approx(42.0)

    # Node VM verification of `renderAdminGpuStatus` & `saveAdminGpuQuickSettings` in `admin.js`.
    node = shutil.which("node")
    if node:
        vm_script = f"""
const fs = require("fs");
const vm = require("vm");
let posted = null;
const els = {{}};
const mk = (id, tag="div") => ({{
    id, tagName: tag.toUpperCase(), value: "", checked: false, open: false,
    innerText: "", textContent: "", innerHTML: "", disabled: false, style: {{}}, dataset: {{}},
    classList: {{ add(){{}}, remove(){{}}, toggle(){{}}, contains(){{return false;}} }},
    addEventListener(){{}}, querySelectorAll(){{return [];}}, querySelector(){{return null;}},
}});
for (const id of [
    "adm-gpu-bal-val","adm-gpu-bal-sub","adm-gpu-today-val","adm-gpu-today-sub",
    "adm-gpu-workers-val","adm-gpu-workers-sub","adm-gpu-breaker-val","adm-gpu-breaker-sub",
    "adm-gpu-mode-sel","adm-gpu-account-sel","adm-gpu-recap-full-sel","adm-gpu-recap-cap",
    "adm-gpu-canary-ids","adm-gpu-jobs-list","btn-adm-gpu-save"
]) els[id] = mk(id, id.endsWith("-sel") ? "select" : "div");
const ctx = {{
    window: {{ addEventListener(){{}} }},
    document: {{ getElementById: (id) => els[id] || null, querySelectorAll: () => [], addEventListener(){{}}, createElement: (t) => mk(t, t) }},
    localStorage: {{ getItem: () => "my", setItem(){{}} }},
    state: {{ user: {{ is_admin: true }} }},
    t: (k) => k, tf: (k) => k, escapeHtml: (s) => String(s ?? ""),
    admFmtDate: () => "2026-11-29", admFmtYangon: () => "2026-11-29",
    getAuthHeaders: () => ({{}}), haptic(){{}}, showStudioToast(){{}},
    showStudioConfirm: (_m, cb) => cb && cb(),
    fetch: async (url, opts) => {{
        if (opts && opts.method === "POST") posted = {{ url, body: JSON.parse(opts.body) }};
        return {{ ok: true, json: async () => ({{ success: true, message: "ok" }}) }};
    }},
    fetchWithTimeout: async (url, opts) => {{
        if (opts && opts.method === "POST") posted = {{ url, body: JSON.parse(opts.body) }};
        return {{ ok: true, json: async () => ({json.dumps(gpu_view)}) }};
    }},
    setTimeout, clearTimeout, URLSearchParams, console,
}};
vm.runInNewContext(fs.readFileSync({json.dumps(str(STATIC / "js" / "admin.js"))}, "utf8"), ctx);
ctx.window.renderAdminGpuStatus({json.dumps(gpu_view)});
els["adm-gpu-mode-sel"].value = "paid";
els["adm-gpu-account-sel"].value = "primary";
els["adm-gpu-recap-full-sel"].value = "admin";
els["adm-gpu-recap-cap"].value = "3600";
els["adm-gpu-canary-ids"].value = "101, 202";
(async () => {{
    await ctx.window.saveAdminGpuQuickSettings(els["btn-adm-gpu-save"]);
    console.log(JSON.stringify({{
        balVal: els["adm-gpu-bal-val"].innerText,
        todayVal: els["adm-gpu-today-val"].innerText,
        jobsHtml: els["adm-gpu-jobs-list"].innerHTML,
        posted,
    }}));
}})();
"""
        proc = subprocess.run([node, "-e", vm_script], capture_output=True, text=True, check=True)
        vm_out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert "$" in vm_out["balVal"]
        assert "job_r4_gpu_c" in vm_out["jobsHtml"]
        assert vm_out["posted"] == {
            "url": "/api/admin/settings",
            "body": {
                "gpu_tier_mode": "paid",
                "gpu_active_account": "primary",
                "recap_gpu_full_mode": "admin",
                "recap_gpu_daily_cap_s": 3600,
                "gpu_canary_user_ids": "101, 202",
            },
        }


@pytest.mark.asyncio
async def test_midjob_gpu_unavailable_persists_sticky_gpu_route_state_in_db(r4_db, monkeypatch):
    maker, _storage, _eng = r4_db
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    monkeypatch.setattr(settings, "gpu_tier_mode", "admin")
    monkeypatch.setattr(worker_mod, "is_wav_edge_clipped", lambda _p: False)
    gpu_mod.save_state({"balance": {"usd": 4.98, "ts": 5000.0, "account": "primary"}})

    seq_box = [0]

    def _mid_fail_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.endswith("/run"):
            seq_box[0] += 1
            return httpx.Response(200, json={"id": f"rp-mid-{seq_box[0]}", "status": "IN_QUEUE"})
        jid = url.rsplit("/status/", 1)[1]
        if jid == "rp-mid-1":
            return httpx.Response(
                200,
                json={
                    "id": jid,
                    "status": "COMPLETED",
                    "delayTime": 900,
                    "executionTime": 20_000,
                    "output": _flac_out(duration_s=30.0, gpu_s=19.2, worker_id="wk-mid"),
                },
            )
        return httpx.Response(
            200,
            json={"id": jid, "status": "FAILED", "error": "[oom] CUDA out of memory", "output": {"refresh_worker": True}},
        )

    gpu_mod.set_client_factory_for_tests(
        lambda a: gpu_mod.RunPodClient(
            a, http=httpx.Client(transport=httpx.MockTransport(_mid_fail_handler)), sleep=lambda _d: None
        )
    )

    sentence = "မြန်မာနိုင်ငံ၏ တောင်တန်းများနှင့် မြစ်ချောင်းများသည် အလွန်သာယာလှပပါသည်။ "
    two_slice_text = sentence * 20

    async with maker() as session:
        session.add(User(id=999999, account_category=AccountCategory.PURCHASED.value, language_code="my"))
        session.add(
            Job(
                id="job_r4_mid_reroute",
                user_id=999999,
                chat_id=999999,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                preset_voice="komin",
                input_text=two_slice_text,
                seconds_estimated=45,
            )
        )
        await session.commit()

        claimed = await queue_mod.claim_next_queued_job(session, now_ts=5005.0)
        assert claimed is not None
        assert gpu_mod.parse_gpu_route_state(claimed.gpu_route_state)["route"] == "gpu"

        ok1 = await worker_mod.process_single_job(session, claimed, bot=None)
        assert ok1 is False

    # Clear all in-memory state (simulating worker restart!) and verify DB `gpu_route_state`
    # holds sticky `route='hf'`, `reroute_reason='worker_oom'`, `slices_on_gpu=1`.
    gpu_mod.reset_gpu_state_for_tests()
    async with maker() as session2:
        j_db = await session2.get(Job, "job_r4_mid_reroute")
        assert j_db.status == JobStatus.QUEUED.value
        gr_db = gpu_mod.parse_gpu_route_state(j_db.gpu_route_state)
        assert gr_db["route"] == "hf"
        assert gr_db["reroute_reason"] == "worker_oom"
        assert gr_db["slices_on_gpu"] == 1
        partial_cost_rows = (
            await session2.execute(
                select(JobCostTelemetry).where(JobCostTelemetry.job_id == "job_r4_mid_reroute")
            )
        ).scalars().all()
        assert len(partial_cost_rows) == 1
        assert partial_cost_rows[0].provider == "runpod"
        assert partial_cost_rows[0].estimated_cost_usd > 0.0
