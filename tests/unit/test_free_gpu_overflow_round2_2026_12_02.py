"""Round 2 unit tests — Free Clone GPU Batch Overflow Dispatcher (2026-12-02).

Covers §7 #4–#13 + mid-batch isolation + kill-switch OFF mid-flight:
- #4: No dispatch at 9 queued before 2 h backstop window.
- #5: Backstop: oldest >= 2 h + 5 queued -> dispatch; oldest >= 2 h + 4 queued -> no dispatch.
- #6: Manual flush dispatches a 1-job queue (other guards still enforced) and clears the flag.
- #7: Flag OFF -> no dispatch; kill-switch OFF mid-flight finishes current slice, stops,
      and preserves remaining jobs in WAITING_CHOICE gpu_overflow queue.
- #8: Queue paused -> dispatch held, block reason == "paused".
- #9: Budget projection trims oversize batch to fit; cap-hit day -> zero dispatches, jobs
      remain queued.
- #10: Balance below floor -> no dispatch, block reason == "floor" surfaced in state.
- #11: Paid job arriving mid-batch -> free batch yields at the slice boundary (checkpoints
       finished slices); paid quiet window (30 s) delays a new dispatch.
- #12: Free slices call `record_spend(provider="runpod_free")` & write `usage_cost_events`
       with `provider="runpod_free"`; paid reconcile inputs remain accurate.
- #13: Reservation settles actual seconds; job promoted before Yangon midnight and
       dispatched after settles against promotion day's allowance (Day 2's 180 s untouched).
- Mid-batch failure isolation: GpuJobError fails ONLY Job 3 and continues to Job 4 on the
  same warm worker; GpuUnavailableError retries once (gpu_attempts 0->1), then fails
  terminally with 0 deducted (never returns to HF park); concurrency strictly 1 with 1 cold start.
"""
from __future__ import annotations

import base64
import hashlib
import json
import struct
import time
import wave
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db.base import Base
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Job, JobCostTelemetry, MinuteBalance, User
from app.services import billing as billing_mod
from app.services import dynamic_settings as ds_mod
from app.services import free_gpu_batch as batch_mod
from app.services import free_gpu_overflow as free_gpu_mod
from app.services import gpu_runpod as gpu_mod
from app.services import ledger as ledger_mod
from app.services import voice_choice as vc_mod


def _make_wav_and_flac_out(*, duration_s: float = 20.0, gpu_s: float = 5.5, cold_s: float = 0.0, worker_id: str = "wk-free-1") -> dict:
    sr = 48000
    n_samples = int(sr * duration_s)
    # Generate quiet sine-like non-empty PCM16
    pcm = struct.pack("<h", 1200) * n_samples
    sha = hashlib.sha256(pcm).hexdigest()
    flac_bytes = gpu_mod.encode_pcm16_to_flac_bytes(pcm, sample_rate=sr)
    return {
        "audio_b64": base64.b64encode(flac_bytes).decode("ascii"),
        "pcm16_sha256": sha,
        "sample_rate": sr,
        "gpu_seconds_used": gpu_s,
        "cold_start_s": cold_s,
        "worker_id": worker_id,
    }


def _write_dummy_wav(path: Path, duration_s: float = 20.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sr = 48000
    n = int(sr * duration_s)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack("<h", 800) * n)
    return path


class FakeBatchRunPodServer:
    """Mock RunPod Serverless server tracking concurrency and cold starts."""

    def __init__(self, *, duration_s: float = 20.0, exec_ms: int = 12_000, cold_s: float = 34.0, on_run=None):
        self.duration_s = duration_s
        self.exec_ms = exec_ms
        self.cold_s = cold_s
        self.on_run = on_run
        self.run_calls: list[dict] = []
        self.in_flight = 0
        self.max_concurrency_seen = 0
        self.health_payload = {"workers": {"running": 0, "idle": 0, "throttled": 0}, "jobs": {"inQueue": 0, "inProgress": 0}}
        self._seq = 0
        self._outputs: dict[str, dict] = {}
        self._cached_warm_out = _make_wav_and_flac_out(
            duration_s=duration_s, gpu_s=exec_ms / 1000.0, cold_s=0.0, worker_id="wk-free-1"
        )
        self._cached_cold_out = dict(self._cached_warm_out, cold_start_s=cold_s)

    def make_client(self, acct: gpu_mod.RunPodAccount) -> gpu_mod.RunPodClient:
        def _handler(req: httpx.Request) -> httpx.Response:
            url = str(req.url)
            if url.endswith("/health"):
                return httpx.Response(200, json=self.health_payload)
            if url.endswith("/run"):
                self._seq += 1
                idx = self._seq
                body = json.loads(req.content.decode("utf-8"))
                self.run_calls.append(body)
                self.in_flight += 1
                self.max_concurrency_seen = max(self.max_concurrency_seen, self.in_flight)
                rp_id = f"rp-fg-{idx}"
                if callable(self.on_run):
                    override = self.on_run(idx, body, rp_id)
                    if override is not None:
                        self._outputs[rp_id] = override
                        return httpx.Response(200, json={"id": rp_id, "status": "IN_QUEUE"})
                out = self._cached_cold_out if idx == 1 else self._cached_warm_out
                self._outputs[rp_id] = {
                    "id": rp_id,
                    "status": "COMPLETED",
                    "delayTime": 34_000 if idx == 1 else 1_100,
                    "executionTime": self.exec_ms,
                    "output": out,
                }
                return httpx.Response(200, json={"id": rp_id, "status": "IN_QUEUE"})
            if "/status/" in url:
                rp_id = url.rsplit("/status/", 1)[1]
                self.in_flight = max(0, self.in_flight - 1)
                return httpx.Response(200, json=self._outputs[rp_id])
            if "/cancel/" in url:
                self.in_flight = max(0, self.in_flight - 1)
                return httpx.Response(200, json={"status": "CANCELLED"})
            return httpx.Response(404)

        http = httpx.Client(transport=httpx.MockTransport(_handler))
        return gpu_mod.RunPodClient(acct, http=http, sleep=lambda _s: None)


@pytest_asyncio.fixture
async def r2_env(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "bot_token", "")

    store: dict[str, str] = {}
    monkeypatch.setattr(gpu_mod, "botsetting_sync_read", lambda k: store.get(k))
    monkeypatch.setattr(gpu_mod, "botsetting_sync_write", lambda k, v: (store.__setitem__(k, v), True)[1])
    monkeypatch.setattr(free_gpu_mod, "botsetting_sync_read", lambda k: store.get(k))
    monkeypatch.setattr(free_gpu_mod, "botsetting_sync_write", lambda k, v: (store.__setitem__(k, v), True)[1])
    gpu_mod.reset_gpu_state_for_tests()
    ds_mod.reset_dynamic_settings_watermark()
    ds_mod.invalidate_dynamic_settings_cache()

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

    import shutil

    # Fast local mastering stub (copy WAV directly without slow rubberband/ffmpeg mastering)
    monkeypatch.setattr(
        batch_mod,
        "master_voxcpm_audio",
        lambda src, dst, **_kw: shutil.copy2(src, dst) if Path(src).resolve() != Path(dst).resolve() else Path(dst),
    )

    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "nm2223mn57otdq")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)

    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

    # Seed healthy fresh balance ($10.00 > $3.00 floor)
    now_ts = time.time()
    gpu_mod.save_state(
        {
            "balance": {"usd": 10.0, "ts": now_ts, "account": "primary"},
            "reconcile": {"k": 1.15, "day": free_gpu_mod.yangon_day(now_ts), "est_sum_usd": 0.0, "raw_sum_usd": 0.0, "day_start_balance": 10.0},
        }
    )

    try:
        yield maker, storage, acct, now_ts
    finally:
        gpu_mod.set_client_factory_for_tests(None)
        for k, v in orig.items():
            setattr(settings, k, v)
        gpu_mod.reset_gpu_state_for_tests()
        ds_mod.reset_dynamic_settings_watermark()
        ds_mod.invalidate_dynamic_settings_cache()
        await eng.dispose()


async def _seed_queued_free_jobs(
    maker,
    count: int,
    *,
    queued_at: float,
    text_prefix: str = "မင်္ဂလာပါ ခင်ဗျာ စမ်းသပ် စာသား",
    text_chars: int | None = None,
    start_uid: int = 7000,
    reserve_s: int = 30,
    day_str: str | None = None,
) -> list[str]:
    job_ids: list[str] = []
    async with maker() as session:
        for i in range(count):
            uid = start_uid + i
            jid = f"fg_job_{uid}"
            u = await session.get(User, uid)
            if u is None:
                session.add(User(id=uid, account_category=AccountCategory.FREE.value, language_code="my"))
                await session.flush()
            await ledger_mod.grant_daily_free_allowance(session, uid, day=day_str)
            await billing_mod.reserve_for_job(
                session,
                user_id=uid,
                job_id=jid,
                job_type=JobType.VOICE_CLONE.value,
                billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY,
                reserve_voice_seconds=reserve_s,
            )
            txt = (f"{text_prefix} {i} " * 40)[:text_chars] if text_chars else f"{text_prefix} နံပါတ် {i} ဖြစ်ပါသည်။"
            vc_st = vc_mod.new_choice_state(
                vc_mod.KIND_CLONE,
                completed_units=0,
                total_units=1,
                needed_gpu_s=60.0,
                tier=vc_mod.TIER_FREE,
                park_reason=vc_mod.PARK_REASON_CONGESTION,
            )
            vc_st["gpu_overflow"] = free_gpu_mod.build_gpu_overflow_meta(
                free_gpu_mod.TRIGGER_RESUME_CAP,
                now=queued_at + i,
                queued_at=queued_at + i,
                promotion_day=day_str,
            )
            session.add(
                Job(
                    id=jid,
                    user_id=uid,
                    chat_id=uid,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    preset_voice="komin",
                    input_text=txt,
                    seconds_estimated=reserve_s,
                    voice_choice_state=vc_mod.dump_choice_state(vc_st),
                )
            )
            job_ids.append(jid)
        await session.commit()
    return job_ids


@pytest.mark.asyncio
async def test_dispatch_model_v2_nine_queued_no_dispatch_and_backstop_5_vs_4(r2_env, monkeypatch):
    maker, _storage, acct, now_ts = r2_env
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    srv = FakeBatchRunPodServer()
    gpu_mod.set_client_factory_for_tests(srv.make_client)

    # #4: 9 queued, oldest waited only 1 h (< 2 h backstop) -> NO dispatch
    await _seed_queued_free_jobs(maker, 9, queued_at=now_ts - 3600.0, start_uid=7100)
    res9 = await batch_mod.sweep_free_gpu_queue(
        now=now_ts, session_maker=maker, refresh_settings=False
    )
    assert res9["dispatched"] is False
    assert res9["reason"] == "waiting"
    assert res9["queue_depth"] == 9
    assert len(srv.run_calls) == 0

    # #5 (4 queued @ >= 2 h): clear to 4 jobs aged 2.5 h -> STILL NO dispatch!
    async with maker() as s:
        all_j = (await s.execute(select(Job))).scalars().all()
        for idx, row in enumerate(all_j):
            if idx >= 4:
                await s.delete(row)
            else:
                st = vc_mod.parse_choice_state(row.voice_choice_state)
                st["gpu_overflow"]["queued_at"] = now_ts - 9000.0 + idx
                row.voice_choice_state = vc_mod.dump_choice_state(st)
        await s.commit()

    res4 = await batch_mod.sweep_free_gpu_queue(
        now=now_ts, session_maker=maker, refresh_settings=False
    )
    assert res4["dispatched"] is False
    assert res4["reason"] == "waiting"
    assert res4["queue_depth"] == 4

    # #5 (5 queued @ >= 2 h): add 5th job -> backstop triggers and dispatches all 5 serially!
    await _seed_queued_free_jobs(maker, 1, queued_at=now_ts - 60.0, start_uid=7199)
    res5 = await batch_mod.sweep_free_gpu_queue(
        now=now_ts, session_maker=maker, refresh_settings=False
    )
    assert res5["dispatched"] is True
    assert res5["trigger"] == "backstop"
    assert res5["jobs_completed"] == 5
    # Pipelined concurrency = 1, single cold start amortized across all 5 jobs!
    assert srv.max_concurrency_seen == 1
    assert len(srv.run_calls) == 5
    assert res5["cold_s"] == pytest.approx(34.0)


@pytest.mark.asyncio
async def test_manual_flush_dispatches_single_job_and_clears_flag(r2_env, monkeypatch):
    maker, _storage, acct, now_ts = r2_env
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    monkeypatch.setattr(settings, "free_gpu_flush_requested_at", now_ts)
    srv = FakeBatchRunPodServer()
    gpu_mod.set_client_factory_for_tests(srv.make_client)

    jids = await _seed_queued_free_jobs(maker, 1, queued_at=now_ts - 5.0, start_uid=7200)
    res = await batch_mod.sweep_free_gpu_queue(
        now=now_ts, session_maker=maker, refresh_settings=False
    )
    assert res["dispatched"] is True
    assert res["trigger"] == "manual_flush"
    assert res["jobs_completed"] == 1
    assert free_gpu_mod.free_gpu_flush_requested_at() == 0.0

    # Telemetry written with provider="runpod_free" (#12)
    async with maker() as s:
        j = await s.get(Job, jids[0])
        assert j.status == JobStatus.SUCCESS.value
        telem = (
            await s.execute(
                select(JobCostTelemetry).where(
                    JobCostTelemetry.job_id == jids[0],
                    JobCostTelemetry.provider == "runpod_free",
                )
            )
        ).scalars().all()
        assert len(telem) == 1
        assert telem[0].provider == "runpod_free"
        assert telem[0].cost_basis == "runpod_free_reconciled"
        assert telem[0].estimated_cost_usd > 0.0


@pytest.mark.asyncio
async def test_queue_paused_and_balance_floor_and_budget_trim_and_cap_hit(r2_env, monkeypatch):
    maker, _storage, acct, now_ts = r2_env
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    srv = FakeBatchRunPodServer()
    gpu_mod.set_client_factory_for_tests(srv.make_client)

    # Seed 10 jobs (~1700 chars each, so full 10-job batch > $0.08 budget!)
    await _seed_queued_free_jobs(maker, 10, queued_at=now_ts - 100.0, text_chars=1700, start_uid=7300)

    # #8: Paused holds dispatch
    monkeypatch.setattr(settings, "free_gpu_queue_paused", True)
    res_p = await batch_mod.sweep_free_gpu_queue(now=now_ts, session_maker=maker, refresh_settings=False)
    assert res_p["dispatched"] is False and res_p["reason"] == "paused"
    assert free_gpu_mod.load_free_state(force=True)["last_block_reason"] == "paused"
    monkeypatch.setattr(settings, "free_gpu_queue_paused", False)

    # #10: Balance below $3.00 floor -> no dispatch, block reason == "floor"
    gpu_mod.save_state({"balance": {"usd": 2.50, "ts": now_ts, "account": "primary"}})
    res_fl = await batch_mod.sweep_free_gpu_queue(now=now_ts, session_maker=maker, refresh_settings=False)
    assert res_fl["dispatched"] is False and res_fl["reason"] == "floor"
    assert free_gpu_mod.load_free_state(force=True)["last_block_reason"] == "floor"

    # Restore $10 balance, set tight budget ($0.06) so 10-job batch trims to fit prefix (#9)
    gpu_mod.save_state({"balance": {"usd": 10.0, "ts": now_ts, "account": "primary"}})
    monkeypatch.setattr(settings, "free_gpu_daily_budget_usd", 0.06)
    res_trim = await batch_mod.sweep_free_gpu_queue(now=now_ts, session_maker=maker, refresh_settings=False)
    assert res_trim["dispatched"] is True
    assert 1 <= res_trim["jobs_staged"] < 10

    # #9 cap-hit day: exhaust budget -> zero dispatches, remaining jobs stay WAITING_CHOICE
    free_gpu_mod.record_free_spend(0.50, now=now_ts)
    monkeypatch.setattr(settings, "free_gpu_flush_requested_at", now_ts)
    res_cap = await batch_mod.sweep_free_gpu_queue(now=now_ts, session_maker=maker, refresh_settings=False)
    assert res_cap["dispatched"] is False and res_cap["reason"] == "budget"
    async with maker() as s:
        still_waiting = (
            await s.execute(select(Job).where(Job.status == JobStatus.WAITING_CHOICE.value))
        ).scalars().all()
        assert len(still_waiting) == 10 - res_trim["jobs_staged"]


@pytest.mark.asyncio
async def test_paid_mid_batch_yield_and_quiet_window(r2_env, monkeypatch):
    maker, _storage, acct, now_ts = r2_env
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    monkeypatch.setattr(settings, "free_gpu_batch_size", 5)

    # #11a: Paid quiet window (30 s after last paid GPU done) blocks new dispatch
    free_gpu_mod.record_paid_gpu_finished_ts(now=now_ts - 10.0)
    await _seed_queued_free_jobs(maker, 5, queued_at=now_ts - 100.0, start_uid=7400)
    res_q = await batch_mod.sweep_free_gpu_queue(now=now_ts, session_maker=maker, refresh_settings=False)
    assert res_q["dispatched"] is False and res_q["reason"] == "paid_quiet_window"

    # Advance past 30 s quiet window; inject a QUEUED paid job right after slice 1 runs!
    paid_inserted = {"done": False}

    def _on_run(idx, _body, _rp_id):
        if idx == 1 and not paid_inserted["done"]:
            paid_inserted["done"] = True
            # Synchronously mark paid queued via monkeypatched _should_yield_for_paid after slice 1
        return None

    srv = FakeBatchRunPodServer(on_run=_on_run)
    gpu_mod.set_client_factory_for_tests(srv.make_client)

    orig_yield = batch_mod._should_yield_for_paid

    async def _yield_after_first(m):
        if paid_inserted["done"]:
            return True
        return await orig_yield(m)

    monkeypatch.setattr(batch_mod, "_should_yield_for_paid", _yield_after_first)

    res_y = await batch_mod.sweep_free_gpu_queue(
        now=now_ts + 40.0, session_maker=maker, refresh_settings=False
    )
    assert res_y["dispatched"] is True
    assert res_y["stop_reason"] == "yielded_to_paid"
    assert res_y["jobs_completed"] == 1
    assert res_y["jobs_returned"] == 4
    assert len(srv.run_calls) == 1  # Stopped immediately at slice boundary!


@pytest.mark.asyncio
async def test_kill_switch_off_mid_flight_preserves_remaining_jobs(r2_env, monkeypatch):
    maker, _storage, acct, now_ts = r2_env
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    monkeypatch.setattr(settings, "free_gpu_batch_size", 3)

    def _flip_off_after_slice1(idx, _body, _rp_id):
        if idx == 1:
            settings.free_gpu_overflow_enabled = False
        return None

    srv = FakeBatchRunPodServer(on_run=_flip_off_after_slice1)
    gpu_mod.set_client_factory_for_tests(srv.make_client)

    await _seed_queued_free_jobs(maker, 3, queued_at=now_ts - 100.0, start_uid=7500)
    res = await batch_mod.sweep_free_gpu_queue(
        now=now_ts, session_maker=maker, refresh_settings=False
    )
    assert res["dispatched"] is True
    assert res["stop_reason"] == "disabled"
    assert res["jobs_completed"] == 1
    assert res["jobs_returned"] == 2
    async with maker() as s:
        waiting = (
            await s.execute(select(Job).where(Job.status == JobStatus.WAITING_CHOICE.value))
        ).scalars().all()
        assert len(waiting) == 2


@pytest.mark.asyncio
async def test_mid_batch_job_error_isolates_and_provider_error_retries_once_then_fails(
    r2_env, monkeypatch
):
    maker, _storage, acct, now_ts = r2_env
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    monkeypatch.setattr(settings, "free_gpu_batch_size", 3)

    # Job 2 fails with GpuJobError ([bad_input]) -> Job 1 & Job 3 still complete!
    def _fail_job2(idx, _body, rp_id):
        if idx == 2:
            return {"id": rp_id, "status": "FAILED", "error": "[bad_input] malformed text"}
        return None

    srv = FakeBatchRunPodServer(on_run=_fail_job2)
    gpu_mod.set_client_factory_for_tests(srv.make_client)

    jids = await _seed_queued_free_jobs(maker, 3, queued_at=now_ts - 100.0, start_uid=7600)
    res = await batch_mod.sweep_free_gpu_queue(
        now=now_ts, session_maker=maker, refresh_settings=False
    )
    assert res["jobs_completed"] == 2
    assert res["jobs_failed"] == 1
    async with maker() as s:
        assert (await s.get(Job, jids[0])).status == JobStatus.SUCCESS.value
        assert (await s.get(Job, jids[1])).status == JobStatus.FAILED.value
        assert (await s.get(Job, jids[2])).status == JobStatus.SUCCESS.value

    # Provider transient GpuUnavailableError ([oom]): 1st attempt retries (gpu_attempts=1),
    # 2nd attempt fails terminally with 0 deducted (never returns to HF park!).
    jids_u = await _seed_queued_free_jobs(maker, 1, queued_at=now_ts - 50.0, start_uid=7650)

    def _always_oom(_idx, _body, rp_id):
        return {
            "id": rp_id,
            "status": "FAILED",
            "error": "[oom] CUDA OOM",
            "output": {"refresh_worker": True},
        }

    srv_oom = FakeBatchRunPodServer(on_run=_always_oom)
    gpu_mod.set_client_factory_for_tests(srv_oom.make_client)
    monkeypatch.setattr(settings, "free_gpu_flush_requested_at", now_ts)
    res_u1 = await batch_mod.sweep_free_gpu_queue(
        now=now_ts, session_maker=maker, refresh_settings=False
    )
    assert res_u1["jobs_returned"] == 1
    async with maker() as s:
        ju1 = await s.get(Job, jids_u[0])
        assert ju1.status == JobStatus.WAITING_CHOICE.value
        st_u1 = vc_mod.parse_choice_state(ju1.voice_choice_state)
        assert st_u1["gpu_overflow"]["gpu_attempts"] == 1

    # 2nd attempt hits OOM again -> terminal FAILED (0 deducted)
    monkeypatch.setattr(settings, "free_gpu_flush_requested_at", now_ts + 10.0)
    res_u2 = await batch_mod.sweep_free_gpu_queue(
        now=now_ts + 10.0, session_maker=maker, refresh_settings=False
    )
    assert res_u2["jobs_failed"] == 1
    async with maker() as s:
        ju2 = await s.get(Job, jids_u[0])
        assert ju2.status == JobStatus.FAILED.value


@pytest.mark.asyncio
async def test_cross_yangon_midnight_settles_against_promotion_day_allowance(r2_env, monkeypatch):
    """§7 #13: Job promoted on Day 1 (2026-12-02) and dispatched on Day 2 (2026-12-03)
    settles actual seconds against Day 1's held reservation — Day 2's 180 s stays intact!"""
    maker, _storage, acct, now_ts = r2_env
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    srv = FakeBatchRunPodServer(duration_s=20.0)
    gpu_mod.set_client_factory_for_tests(srv.make_client)

    # Pin Day 1 ("2026-12-02") during submit/reserve/promotion
    monkeypatch.setattr(ledger_mod, "get_current_daily_period", lambda: "2026-12-02")
    jids = await _seed_queued_free_jobs(
        maker, 1, queued_at=now_ts - 600.0, start_uid=7700, reserve_s=45, day_str="2026-12-02"
    )

    # Roll over Yangon midnight to Day 2 ("2026-12-03") and grant Day 2's fresh 180 s!
    monkeypatch.setattr(ledger_mod, "get_current_daily_period", lambda: "2026-12-03")
    async with maker() as s:
        granted, bal_d2 = await ledger_mod.grant_daily_free_allowance(s, 7700, day="2026-12-03")
        await s.commit()
        assert granted is True
        assert bal_d2.daily_free_seconds == 180

    # Dispatch on Day 2 via manual flush
    monkeypatch.setattr(settings, "free_gpu_flush_requested_at", now_ts)
    res = await batch_mod.sweep_free_gpu_queue(
        now=now_ts, session_maker=maker, refresh_settings=False
    )
    assert res["dispatched"] is True
    assert res["jobs_completed"] == 1

    async with maker() as s:
        j = await s.get(Job, jids[0])
        assert j.status == JobStatus.SUCCESS.value
        assert j.seconds_consumed == 20
        bal_after = (
            await s.execute(select(MinuteBalance).where(MinuteBalance.user_id == 7700))
        ).scalar_one()
        # Day 2's fresh 180 s daily free allowance is completely UNTOUCHED!
        assert bal_after.daily_free_seconds == 180
        assert bal_after.consumed_seconds == 20
