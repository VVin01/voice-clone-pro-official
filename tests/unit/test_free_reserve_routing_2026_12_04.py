"""Unit tests — Free GPU Batch Overflow -> Reserve RunPod Account routing (2026-12-04).

Covers §4 #1–#7 + §3.4/§3.7/§3.9 edge cases:
1. `resolve_reserve_account`: reserve pair present -> reserve account; absent -> falls back
   through `resolve_account()`, logging once per process.
2. Breaker isolation: reserve client receiving 402 / throttled_empty opens ONLY the
   free-scoped breaker in `aj_gpu:free_state`, leaving `aj_gpu:state` closed (and vice versa).
3. `record_spend(account_name="reserve")`: ledgers into `aj_gpu:free_state` and
   `aj_gpu:reserve_state` while leaving `aj_gpu:state` byte-identical; legacy `None` keeps
   writing `aj_gpu:state`.
4. Pre-dispatch guards, projection `reconcile_k`, and `reserve_guard_tick`: read/write
   `aj_gpu:reserve_state` silently without owner DMs and without reading primary balance.
5. Promotion depletion guard & `voice_choice` overflow-disabled cleanup: depleted reserve refuses
   promotion (`reserve_depleted`) leaving normal park intact; disabled overflow does not
   strand previously queued `gpu_overflow` jobs.
6. Stale-recovery exclusion: `recover_stale_running_jobs` skips `lane="free_batch"` RUNNING
   jobs while still recovering stale normal and paid-GPU jobs.
7. Sweep routing + fallback & Admin `/api/admin/gpu` honesty: with `_RESERVE` present,
   dispatch hits only the reserve endpoint and admin reports `free_overflow.account="reserve"`
   with reserve balance; with `_RESERVE` absent, fallback mirrors the round-2/3 path.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import shutil
import struct
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db.base import Base
from app.db import session as db_session_mod
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Job, MinuteBalance, User
from app.services import billing as billing_mod
from app.services import dynamic_settings as ds_mod
from app.services import free_gpu_batch as batch_mod
from app.services import free_gpu_overflow as free_gpu_mod
from app.services import gpu_runpod as gpu_mod
from app.services import hf_pool_ledger as hf_ledger_mod
from app.services import ledger as ledger_mod
from app.services import recovery as recovery_mod
from app.services import voice_choice as vc_mod
from app.webapp import api as api_mod


RESERVE_EP = "nm2223mn57otdq"
PRIMARY_EP = "ep_primary_ut"
RESERVE_KEY = "rp-reserve-ut-placeholder"
PRIMARY_KEY = "rp-primary-ut-placeholder"


def _make_flac_output(*, duration_s: float = 15.0, gpu_s: float = 5.0, cold_s: float = 0.0, worker_id: str = "wk-res-1") -> dict:
    sr = 48000
    n_samples = int(sr * duration_s)
    pcm = struct.pack("<h", 900) * n_samples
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


def _write_wav(path: Path, duration_s: float = 15.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sr = 48000
    n = int(sr * duration_s)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack("<h", 750) * n)
    return path


class _EndpointTrackingServer:
    """Fake RunPod server tracking endpoint IDs and auth headers across requests."""

    def __init__(self, *, cold_s: float = 20.0, exec_ms: int = 8_000):
        self.cold_s = cold_s
        self.exec_ms = exec_ms
        self.requests: list[tuple[str, str]] = []
        self._seq = 0
        self._warm_out = _make_flac_output(gpu_s=exec_ms / 1000.0, cold_s=0.0, worker_id="wk-res-1")
        self._cold_out = dict(self._warm_out, cold_start_s=cold_s)

    def make_client(self, acct: gpu_mod.RunPodAccount) -> gpu_mod.RunPodClient:
        def _handler(req: httpx.Request) -> httpx.Response:
            url = str(req.url)
            auth = str(req.headers.get("Authorization") or "")
            self.requests.append((url, auth))
            if url.endswith("/health"):
                return httpx.Response(200, json={"workers": {"running": 0, "idle": 0, "throttled": 0}, "jobs": {"inQueue": 0, "inProgress": 0}})
            if url.endswith("/run"):
                self._seq += 1
                rp_id = f"rp-res-{self._seq}"
                return httpx.Response(200, json={"id": rp_id, "status": "IN_QUEUE"})
            if "/status/" in url:
                out = self._cold_out if self._seq == 1 else self._warm_out
                return httpx.Response(
                    200,
                    json={
                        "id": url.rsplit("/status/", 1)[1],
                        "status": "COMPLETED",
                        "delayTime": 1000,
                        "executionTime": self.exec_ms,
                        "output": out,
                    },
                )
            if "/cancel/" in url:
                return httpx.Response(200, json={"status": "CANCELLED"})
            return httpx.Response(404)

        http = httpx.Client(transport=httpx.MockTransport(_handler))
        return gpu_mod.RunPodClient(acct, http=http, sleep=lambda _s: None)


@pytest_asyncio.fixture
async def rr_env(tmp_path, monkeypatch):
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

    for var in (
        "RUNPOD_API_KEY",
        "RUNPOD_ENDPOINT_ID",
        "RUNPOD_API_KEY_RESERVE",
        "RUNPOD_ENDPOINT_ID_RESERVE",
    ):
        monkeypatch.delenv(var, raising=False)

    orig = {
        k: getattr(settings, k)
        for k in (
            "gpu_active_account",
            "gpu_tier_mode",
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
        )
    }
    monkeypatch.setattr(settings, "gpu_active_account", "primary")
    monkeypatch.setattr(
        batch_mod,
        "master_voxcpm_audio",
        lambda src, dst, **_kw: shutil.copy2(src, dst) if Path(src).resolve() != Path(dst).resolve() else Path(dst),
    )

    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(batch_mod, "AsyncSessionLocal", maker)

    yield SimpleNamespace(maker=maker, storage=storage, store=store)

    gpu_mod.reset_gpu_state_for_tests()
    for k, v in orig.items():
        setattr(settings, k, v)
    await eng.dispose()


def _set_primary_env(monkeypatch) -> None:
    monkeypatch.setenv("RUNPOD_API_KEY", PRIMARY_KEY)
    monkeypatch.setenv("RUNPOD_ENDPOINT_ID", PRIMARY_EP)


def _set_reserve_env(monkeypatch) -> None:
    monkeypatch.setenv("RUNPOD_API_KEY_RESERVE", RESERVE_KEY)
    monkeypatch.setenv("RUNPOD_ENDPOINT_ID_RESERVE", RESERVE_EP)


# ── §4 #1: resolve_reserve_account ──────────────────────────────────────────

def test_resolve_reserve_account_present_fallback_and_log_once(rr_env, monkeypatch, caplog):
    _set_primary_env(monkeypatch)

    # 1. Absent _RESERVE -> falls back through resolve_account() (primary) and logs once per process
    with caplog.at_level(logging.WARNING, logger="app.services.gpu_runpod"):
        fb1 = gpu_mod.resolve_reserve_account()
        fb2 = gpu_mod.resolve_reserve_account()
    assert fb1 is not None and fb1.name == "primary" and fb1.endpoint_id == PRIMARY_EP
    assert fb2 is not None and fb2.name == "primary"
    assert gpu_mod.reserve_env_configured() is False
    assert gpu_mod.free_gpu_configured() is True
    fallback_logs = [r for r in caplog.records if "free reserve RunPod key/endpoint" in r.message]
    assert len(fallback_logs) == 1

    # 2. Half-set _RESERVE still falls back cleanly
    monkeypatch.setenv("RUNPOD_API_KEY_RESERVE", RESERVE_KEY)
    assert gpu_mod.reserve_env_configured() is False
    assert gpu_mod.resolve_reserve_account().name == "primary"

    # 3. Both _RESERVE env vars present -> resolves reserve WITHOUT altering resolve_account()
    _set_reserve_env(monkeypatch)
    assert gpu_mod.reserve_env_configured() is True
    res_acct = gpu_mod.resolve_reserve_account()
    paid_acct = gpu_mod.resolve_account()
    assert res_acct is not None and res_acct.name == "reserve" and res_acct.endpoint_id == RESERVE_EP
    assert paid_acct is not None and paid_acct.name == "primary" and paid_acct.endpoint_id == PRIMARY_EP

    # 4. When _RESERVE absent and primary unset -> None
    monkeypatch.delenv("RUNPOD_API_KEY_RESERVE", raising=False)
    monkeypatch.delenv("RUNPOD_ENDPOINT_ID_RESERVE", raising=False)
    monkeypatch.delenv("RUNPOD_API_KEY", raising=False)
    monkeypatch.delenv("RUNPOD_ENDPOINT_ID", raising=False)
    assert gpu_mod.resolve_reserve_account() is None
    assert gpu_mod.free_gpu_configured() is False


# ── §4 #2: Breaker isolation (both directions, real RunPodClient paths) ──────

def test_breaker_isolation_between_reserve_and_primary(rr_env, monkeypatch):
    res_acct = gpu_mod.RunPodAccount("reserve", RESERVE_KEY, RESERVE_EP)
    pri_acct = gpu_mod.RunPodAccount("primary", PRIMARY_KEY, PRIMARY_EP)

    # A. Reserve client hitting HTTP 402 on submit trips ONLY free breaker
    def _h_402(req: httpx.Request) -> httpx.Response:
        return httpx.Response(402, text="insufficient funds")

    res_402_cl = gpu_mod.make_client(res_acct, breaker_scope="free")
    assert res_402_cl is not None
    res_402_cl.http.close()
    res_402_cl.http = httpx.Client(transport=httpx.MockTransport(_h_402))

    with pytest.raises(gpu_mod.GpuUnavailableError) as ei:
        res_402_cl.submit({"input": {"ping": 1}})
    assert ei.value.kind == "submit_insufficient_funds"
    assert free_gpu_mod.free_breaker_open() is True
    assert free_gpu_mod.load_free_state()["breaker"]["reason"] == "submit_insufficient_funds"
    assert gpu_mod.breaker_open() is False
    assert gpu_mod.load_state()["breaker"]["reason"] == ""
    res_402_cl.close()

    # B. Reserve client hitting throttled_empty in run_slice trips ONLY free breaker
    rr_env.store.clear()
    gpu_mod.reset_gpu_state_for_tests()
    clk = [0.0]

    def _h_throttled(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.endswith("/run"):
            return httpx.Response(200, json={"id": "rp-thr-1", "status": "IN_QUEUE"})
        if "/status/" in url:
            return httpx.Response(200, json={"id": "rp-thr-1", "status": "IN_QUEUE"})
        if url.endswith("/health"):
            return httpx.Response(
                200,
                json={"workers": {"running": 0, "idle": 0, "initializing": 0, "throttled": 1}, "jobs": {"inQueue": 1, "inProgress": 0}},
            )
        if "/cancel/" in url:
            return httpx.Response(200, json={"status": "CANCELLED"})
        return httpx.Response(404)

    res_thr_cl = gpu_mod.RunPodClient(
        res_acct,
        http=httpx.Client(transport=httpx.MockTransport(_h_throttled)),
        sleep=lambda _s: clk.__setitem__(0, clk[0] + 35.0),
        monotonic=lambda: clk[0],
        breaker_scope="free",
    )
    with pytest.raises(gpu_mod.GpuUnavailableError) as ei2:
        res_thr_cl.run_slice({"input": {}}, queue_limit_s=300.0)
    assert ei2.value.kind == "throttled"
    assert free_gpu_mod.free_breaker_open() is True
    assert free_gpu_mod.load_free_state()["breaker"]["reason"] == "throttled_empty"
    assert gpu_mod.breaker_open() is False
    res_thr_cl.close()

    # C. Reverse: Primary client hitting HTTP 402 trips ONLY global aj_gpu:state breaker
    rr_env.store.clear()
    gpu_mod.reset_gpu_state_for_tests()
    pri_cl = gpu_mod.make_client(pri_acct)
    assert pri_cl is not None
    pri_cl.http.close()
    pri_cl.http = httpx.Client(transport=httpx.MockTransport(_h_402))
    with pytest.raises(gpu_mod.GpuUnavailableError):
        pri_cl.submit({"input": {}})
    assert gpu_mod.breaker_open() is True
    assert gpu_mod.load_state()["breaker"]["reason"] == "submit_insufficient_funds"
    assert free_gpu_mod.free_breaker_open() is False
    pri_cl.close()


# ── §4 #3: record_spend isolation + legacy compatibility ────────────────────

def test_record_spend_reserve_vs_default_isolation(rr_env):
    now_ts = time.time()
    gpu_mod.save_state({
        "balance": {"usd": 12.50, "ts": now_ts, "account": "primary"},
        "spend_since_snapshot_usd": 0.05,
        "reconcile": {"k": 1.12, "est_sum_usd": 0.50, "raw_sum_usd": 0.45},
    })
    gpu_mod.save_reserve_state({
        "balance": {"usd": 1.48, "ts": now_ts, "account": "reserve"},
        "spend_since_snapshot_usd": 0.01,
        "reconcile": {"k": 1.0, "est_sum_usd": 0.0, "raw_sum_usd": 0.0},
    })
    before_primary_json = json.dumps(gpu_mod.load_state(force=True), sort_keys=True)

    gpu_mod.record_spend(
        0.032,
        provider=free_gpu_mod.FREE_GPU_PROVIDER,
        gpu_s=18.0,
        cold_s=12.0,
        now=now_ts,
        account_name="reserve",
    )

    after_primary_json = json.dumps(gpu_mod.load_state(force=True), sort_keys=True)
    assert after_primary_json == before_primary_json

    fst = free_gpu_mod.load_free_state(force=True, now=now_ts)
    assert fst["spend_usd"] == pytest.approx(0.032)
    assert fst["gpu_s"] == pytest.approx(18.0)
    assert fst["cold_s"] == pytest.approx(12.0)

    rst = gpu_mod.load_reserve_state(force=True)
    assert rst["spend_since_snapshot_usd"] == pytest.approx(0.042)
    assert rst["reconcile"]["est_sum_usd"] == pytest.approx(0.032)
    assert rst["reconcile"]["raw_sum_usd"] == pytest.approx(0.032)

    # Opt-in legacy contract (§5 #2): account_name=None still writes aj_gpu:state
    gpu_mod.record_spend(0.023, provider=free_gpu_mod.FREE_GPU_PROVIDER, gpu_s=15.0, cold_s=0.0, now=now_ts)
    assert gpu_mod.load_state(force=True)["spend_since_snapshot_usd"] == pytest.approx(0.073)


# ── §4 #4 & §3.4: Guards, projection, and silent reserve_guard_tick ─────────

def test_guards_projection_and_silent_reserve_guard_tick(rr_env, monkeypatch):
    _set_primary_env(monkeypatch)
    _set_reserve_env(monkeypatch)
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    monkeypatch.setattr(settings, "free_gpu_min_balance_usd", 3.00)
    now_ts = time.time()

    # Rich primary, $1.48 reserve (< $3.00 default floor) -> floor block
    gpu_mod.save_state({"balance": {"usd": 25.00, "ts": now_ts, "account": "primary"}})
    gpu_mod.save_reserve_state({"balance": {"usd": 1.48, "ts": now_ts, "account": "reserve"}, "reconcile": {"k": 1.45}})
    dec_floor = free_gpu_mod.check_pre_dispatch_guards(now=now_ts)
    assert (dec_floor.allowed, dec_floor.reason) == (False, "floor")

    # Lower floor override (simulating enable-time DB setting), primary EMPTY + primary breaker OPEN -> passes!
    monkeypatch.setattr(settings, "free_gpu_min_balance_usd", 0.05)
    gpu_mod.save_state({
        "balance": {"usd": None, "ts": 0.0, "account": ""},
        "breaker": {"open_until": now_ts + 3600.0, "reason": "submit_insufficient_funds", "opened_at": now_ts},
        "reconcile": {"k": 1.0},
    })
    dec_ok = free_gpu_mod.check_pre_dispatch_guards(now=now_ts)
    assert (dec_ok.allowed, dec_ok.reason) == (True, "ok")

    # Projection with k=None uses reserve's reconcile_k (1.45), not primary's (1.0)
    specs = [{"job_id": "j1", "chars": 300, "completed_units": 0, "total_units": 0}]
    proj_res = free_gpu_mod.project_free_batch_cost_usd(specs)
    proj_pri_k1 = free_gpu_mod.project_free_batch_cost_usd(specs, k=1.0)
    assert proj_res == pytest.approx(round(proj_pri_k1 * 1.45, 6), abs=1e-5)

    # Free breaker blocks free dispatch without touching primary breaker
    free_gpu_mod.trip_free_breaker("throttled_empty", cooldown_s=300.0, now=now_ts)
    assert free_gpu_mod.check_pre_dispatch_guards(now=now_ts) == free_gpu_mod.GuardDecision(False, "breaker")
    free_gpu_mod.clear_free_breaker()

    # reserve_guard_tick: updates aj_gpu:reserve_state silently (zero owner DMs even when $1.48 < $1.50 alert threshold)
    from app.services import telegram_bot_factory as tg_factory_mod

    sent_alerts: list[str] = []
    monkeypatch.setattr(settings, "bot_token", "123:test-token")
    monkeypatch.setattr(
        tg_factory_mod,
        "create_telegram_bot",
        lambda **_kw: sent_alerts.append("bot_created") or None,
    )
    primary_before = json.dumps(gpu_mod.load_state(force=True), sort_keys=True)

    def _mk_tick_client(bal_val: float) -> gpu_mod.RunPodClient:
        def _h(req: httpx.Request) -> httpx.Response:
            u = str(req.url)
            if "graphql" in u:
                return httpx.Response(200, json={"data": {"myself": {"clientBalance": bal_val, "currentSpendPerHr": 0.0}}})
            if u.endswith("/health"):
                return httpx.Response(200, json={"workers": {"idle": 0, "running": 0, "throttled": 0}, "jobs": {"inQueue": 0, "inProgress": 0}})
            return httpx.Response(404)

        return gpu_mod.RunPodClient(
            gpu_mod.RunPodAccount("reserve", RESERVE_KEY, RESERVE_EP),
            http=httpx.Client(transport=httpx.MockTransport(_h)),
            breaker_scope="free",
        )

    c1 = _mk_tick_client(1.48)
    tick1 = gpu_mod.reserve_guard_tick(client=c1, now=now_ts + 10.0, min_interval_s=0.0)
    c1.close()
    assert tick1["balance_usd"] == pytest.approx(1.48)
    assert tick1["balance_est_usd"] == pytest.approx(1.48)
    assert "alerts" not in tick1 and "alert_messages" not in tick1
    assert sent_alerts == []
    assert json.dumps(gpu_mod.load_state(force=True), sort_keys=True) == primary_before

    # Zero reserve balance opens free breaker with balance_zero; positive balance clears it
    c0 = _mk_tick_client(0.0)
    gpu_mod.reserve_guard_tick(client=c0, now=now_ts + 50.0, min_interval_s=0.0)
    c0.close()
    assert free_gpu_mod.free_breaker_open(now=now_ts + 50.0) is True
    assert free_gpu_mod.load_free_state(now=now_ts + 50.0)["breaker"]["reason"] == "balance_zero"
    assert gpu_mod.breaker_open(now=now_ts + 50.0) is True  # primary fixture above still had seeded open_until

    c2 = _mk_tick_client(5.00)
    gpu_mod.reserve_guard_tick(client=c2, now=now_ts + 90.0, min_interval_s=0.0)
    c2.close()
    assert free_gpu_mod.free_breaker_open(now=now_ts + 90.0) is False


# ── §4 #5 & §3.7: Depletion promotion skip + overflow-disabled cleanup ──────

@pytest.mark.asyncio
async def test_promotion_skips_when_reserve_depleted_and_disabled_no_strand(rr_env, monkeypatch):
    _set_reserve_env(monkeypatch)
    now_ts = time.time()

    # 1. Depleted reserve (balance=0.0 or free breaker insufficient funds) -> refuse Trigger A promotion
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    monkeypatch.setattr(settings, "free_gpu_promote_after_resumes", 3)
    gpu_mod.save_reserve_state({"balance": {"usd": 0.0, "ts": now_ts, "account": "reserve"}})

    dec_dep = free_gpu_mod.check_promotion_guards(7001, "မင်္ဂလာပါ Reserve zero test", now=now_ts)
    assert (dec_dep.allowed, dec_dep.reason) == (False, "reserve_depleted")

    # Even with positive/None snapshot, submit_insufficient_funds breaker blocks promotion
    gpu_mod.save_reserve_state({"balance": {"usd": 1.48, "ts": now_ts, "account": "reserve"}})
    free_gpu_mod.trip_free_breaker("submit_insufficient_funds", cooldown_s=3600.0, now=now_ts)
    assert free_gpu_mod.check_promotion_guards(7001, "မင်္ဂလာပါ Breaker test", now=now_ts) == free_gpu_mod.GuardDecision(False, "reserve_depleted")

    # End-to-end voice_choice Trigger A sweep: job reaches promote_after_resumes=3 (< cap 6)
    # and keeps its normal WAITING_CHOICE park WITHOUT gpu_overflow stamp
    wav_a = rr_env.storage / "voice_refs" / "dep.wav"
    _write_wav(wav_a)
    monkeypatch.setattr(vc_mod, "_probe_capacity_compat", lambda *_a, **_kw: False)
    pool_st = {"spaces": {"s1": {"ok": True}}}

    async with rr_env.maker() as s:
        s.add(User(id=7001, username="u7001", account_category=AccountCategory.FREE.value, language_code="my"))
        s.add(
            Job(
                id="job_dep_1",
                user_id=7001,
                chat_id=7001,
                job_type=JobType.VOICE_CLONE.value,
                status=JobStatus.WAITING_CHOICE.value,
                input_text="မင်္ဂလာပါ Reserve depleted sweep",
                source_audio_path=str(wav_a),
                voice_choice_state=vc_mod.dump_choice_state({
                    "kind": vc_mod.KIND_CLONE,
                    "tier": vc_mod.TIER_FREE,
                    "choice": "wait",
                    "parked_at": now_ts - 900.0,
                    "first_parked_at": now_ts - 900.0,
                    "resume_count": 3,
                    "ref_audio_path": str(wav_a),
                }),
            )
        )
        await s.commit()

    async with rr_env.maker() as s:
        j = await s.get(Job, "job_dep_1")
        counts = {"resumed": 0, "still_parked": 0, "expired": 0, "errors": 0}
        ctx = {
            "now": now_ts,
            "pool_state": pool_st,
            "metrics": SimpleNamespace(seeded=False, available_gpu_s=100.0, gate_s=45.0),
            "all_spaces_cooling": False,
            "paid_priority_yield": False,
            "still_parked_free": 0,
            "expired_free": 0,
            "resumed_free": 0,
            "free_resumed": 0,
            "virtual_committed_gpu_s": 0.0,
        }
        await vc_mod._sweep_one(s, j, None, counts, sweep_ctx=ctx)
        await s.refresh(j)
        assert j.status == JobStatus.WAITING_CHOICE.value
        assert free_gpu_mod.is_free_gpu_overflow_state(vc_mod.parse_choice_state(j.voice_choice_state)) is False

    # 2. §3.7: Overflow disabled AFTER a job was parked in gpu_overflow.state="queued":
    # _sweep_one no longer strands it; when HF has capacity, it flips to QUEUED & clears gpu_overflow
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", False)
    monkeypatch.setattr(vc_mod, "_probe_capacity_compat", lambda *_a, **_kw: True)
    monkeypatch.setattr(hf_ledger_mod, "has_solvent_token_at_gate", lambda *_a, **_kw: True)
    monkeypatch.setattr(hf_ledger_mod, "has_any_non_cooling_space", lambda *_a, **_kw: True)

    async with rr_env.maker() as s:
        s.add(
            Job(
                id="job_orphan_1",
                user_id=7001,
                chat_id=7001,
                job_type=JobType.VOICE_CLONE.value,
                status=JobStatus.WAITING_CHOICE.value,
                input_text="မင်္ဂလာပါ Orphaned queued job",
                source_audio_path=str(wav_a),
                voice_choice_state=vc_mod.dump_choice_state({
                    "kind": vc_mod.KIND_CLONE,
                    "tier": vc_mod.TIER_FREE,
                    "choice": "wait",
                    "parked_at": now_ts - 600.0,
                    "first_parked_at": now_ts - 600.0,
                    "resume_count": 1,
                    "gpu_overflow": free_gpu_mod.build_gpu_overflow_meta(free_gpu_mod.TRIGGER_RESUME_CAP, now=now_ts - 60.0),
                }),
            )
        )
        await s.commit()

    async with rr_env.maker() as s:
        j2 = await s.get(Job, "job_orphan_1")
        counts2 = {"resumed": 0, "still_parked": 0, "expired": 0, "errors": 0}
        ctx2 = {
            "now": now_ts,
            "pool_state": pool_st,
            "metrics": SimpleNamespace(seeded=False, available_gpu_s=100.0, gate_s=45.0),
            "all_spaces_cooling": False,
            "paid_priority_yield": False,
            "still_parked_free": 0,
            "expired_free": 0,
            "resumed_free": 0,
            "free_resumed": 0,
            "virtual_committed_gpu_s": 0.0,
        }
        await vc_mod._sweep_one(s, j2, None, counts2, sweep_ctx=ctx2)
        await s.refresh(j2)
        assert j2.status == JobStatus.QUEUED.value
        assert "gpu_overflow" not in vc_mod.parse_choice_state(j2.voice_choice_state)


# ── §4 #6 & §3.8: Recovery skips free_batch RUNNING jobs ────────────────────

@pytest.mark.asyncio
async def test_recovery_skips_free_batch_running_but_recovers_normal(rr_env):
    from datetime import datetime, timedelta, timezone

    old_started = datetime.now(timezone.utc) - timedelta(seconds=3600)
    async with rr_env.maker() as s:
        s.add(User(id=7101, username="u7101", account_category=AccountCategory.FREE.value, language_code="my"))
        s.add(MinuteBalance(user_id=7101))
        s.add(
            Job(
                id="job_fb_run",
                user_id=7101,
                chat_id=7101,
                job_type=JobType.VOICE_CLONE.value,
                status=JobStatus.RUNNING.value,
                started_at=old_started,
                gpu_route_state=gpu_mod.dump_gpu_route_state({"route": "gpu", "lane": "free_batch", "batch_id": "fgb_1"}),
            )
        )
        s.add(
            Job(
                id="job_norm_run",
                user_id=7101,
                chat_id=7101,
                job_type=JobType.VOICE_CLONE.value,
                status=JobStatus.RUNNING.value,
                started_at=old_started,
                gpu_route_state=None,
            )
        )
        s.add(
            Job(
                id="job_paid_gpu_run",
                user_id=7101,
                chat_id=7101,
                job_type=JobType.VOICE_CLONE.value,
                status=JobStatus.RUNNING.value,
                started_at=old_started,
                gpu_route_state=gpu_mod.dump_gpu_route_state({"route": "gpu", "wait_since": 123.0}),
            )
        )
        await s.commit()

    async with rr_env.maker() as s:
        recovered = await recovery_mod.recover_stale_running_jobs(s, stale_timeout_seconds=1800)
        assert set(recovered) == {"job_norm_run", "job_paid_gpu_run"}
        j_fb = await s.get(Job, "job_fb_run")
        j_norm = await s.get(Job, "job_norm_run")
        j_paid = await s.get(Job, "job_paid_gpu_run")
        assert j_fb.status == JobStatus.RUNNING.value
        assert j_norm.status == JobStatus.FAILED.value
        assert j_paid.status == JobStatus.FAILED.value


# ── §4 #7, §3.5, §3.9: Sweep reserve routing, primary fallback, admin API ───

@pytest.mark.asyncio
async def test_sweep_routes_to_reserve_when_present_and_admin_reports_honestly(rr_env, monkeypatch):
    _set_primary_env(monkeypatch)
    _set_reserve_env(monkeypatch)
    now_ts = time.time()

    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    monkeypatch.setattr(settings, "free_gpu_min_balance_usd", 0.05)
    monkeypatch.setattr(settings, "free_gpu_backstop_min_jobs", 1)
    monkeypatch.setattr(settings, "free_gpu_backstop_wait_s", 60)

    # Primary rich + global primary breaker OPEN (proves reserve dispatch ignores primary breaker/balance)
    gpu_mod.save_state({
        "balance": {"usd": 20.00, "ts": now_ts, "account": "primary"},
        "spend_since_snapshot_usd": 0.10,
        "reconcile": {"k": 1.0, "est_sum_usd": 0.10, "raw_sum_usd": 0.10},
        "breaker": {"open_until": now_ts + 3600.0, "reason": "manual_test", "opened_at": now_ts},
    })
    gpu_mod.save_reserve_state({
        "balance": {"usd": 1.48, "ts": now_ts, "account": "reserve"},
        "spend_since_snapshot_usd": 0.0,
        "reconcile": {"k": 1.0, "est_sum_usd": 0.0, "raw_sum_usd": 0.0},
    })
    primary_before = json.dumps(gpu_mod.load_state(force=True), sort_keys=True)

    srv = _EndpointTrackingServer()
    gpu_mod.set_client_factory_for_tests(srv.make_client)

    wav = _write_wav(rr_env.storage / "voice_refs" / "swp_res.wav")
    async with rr_env.maker() as s:
        admin = User(id=999999, username="admin", account_category=AccountCategory.FREE.value, language_code="my")
        u = User(id=7201, username="u7201", account_category=AccountCategory.FREE.value, language_code="my")
        s.add_all([admin, u])
        await s.flush()
        await ledger_mod.grant_daily_free_allowance(s, 7201)
        await billing_mod.reserve_for_job(
            s,
            user_id=7201,
            job_id="job_swp_res_1",
            job_type=JobType.VOICE_CLONE.value,
            billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY,
            reserve_voice_seconds=30,
        )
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
            now=now_ts - 120.0,
            queued_at=now_ts - 120.0,
        )
        s.add(
            Job(
                id="job_swp_res_1",
                user_id=7201,
                chat_id=7201,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                preset_voice="komin",
                seconds_estimated=30,
                status=JobStatus.WAITING_CHOICE.value,
                input_text="မင်္ဂလာပါ Reserve dispatch test",
                source_audio_path=str(wav),
                voice_choice_state=vc_mod.dump_choice_state(vc_st),
            )
        )
        await s.commit()

    res = await batch_mod.sweep_free_gpu_queue(
        bot=None, session_maker=rr_env.maker, now=now_ts, probe_health=True
    )
    assert res["dispatched"] is True
    assert res["jobs_completed"] == 1
    assert len(srv.requests) >= 3
    assert all(f"/{RESERVE_EP}/" in url and f"Bearer {RESERVE_KEY}" == auth for url, auth in srv.requests)
    assert all(PRIMARY_EP not in url for url, _ in srv.requests)

    # Spend isolated to reserve_state + free_state; aj_gpu:state untouched
    assert json.dumps(gpu_mod.load_state(force=True), sort_keys=True) == primary_before
    assert gpu_mod.load_reserve_state(force=True)["spend_since_snapshot_usd"] > 0.0
    assert free_gpu_mod.load_free_state(force=True, now=now_ts)["spend_usd"] > 0.0

    # Admin GPU status reports reserve account & balance under free_overflow, while paid stays primary
    async with rr_env.maker() as s:
        admin = await s.get(User, 999999)
        view = await api_mod.get_admin_gpu_status(refresh=0, admin=admin, db=s)
        assert view["active_account"] == "primary"
        assert view["balance"]["balance_est_usd"] == pytest.approx(19.90)
        assert view["free_overflow"]["account"] == "reserve"
        assert view["free_overflow"]["balance"]["balance_est_usd"] < 1.48
        assert view["free_overflow"]["balance"]["above_floor"] is True


@pytest.mark.asyncio
async def test_sweep_and_admin_fallback_cleanly_when_reserve_absent(rr_env, monkeypatch):
    # No _RESERVE env vars set -> falls back to 0-arg resolve_account() (Round 2/3 contract)
    now_ts = time.time()
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
    monkeypatch.setattr(settings, "free_gpu_min_balance_usd", 3.00)
    monkeypatch.setattr(settings, "free_gpu_backstop_min_jobs", 1)
    monkeypatch.setattr(settings, "free_gpu_backstop_wait_s", 60)

    pri_acct = gpu_mod.RunPodAccount("primary", PRIMARY_KEY, PRIMARY_EP)
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: pri_acct)

    gpu_mod.save_state({
        "balance": {"usd": 10.00, "ts": now_ts, "account": "primary"},
        "spend_since_snapshot_usd": 0.0,
        "reconcile": {"k": 1.0, "est_sum_usd": 0.0, "raw_sum_usd": 0.0},
    })
    srv = _EndpointTrackingServer()
    gpu_mod.set_client_factory_for_tests(srv.make_client)

    wav = _write_wav(rr_env.storage / "voice_refs" / "swp_fb.wav")
    async with rr_env.maker() as s:
        admin = User(id=999999, username="admin", account_category=AccountCategory.FREE.value, language_code="my")
        u = User(id=7301, username="u7301", account_category=AccountCategory.FREE.value, language_code="my")
        s.add_all([admin, u])
        await s.flush()
        await ledger_mod.grant_daily_free_allowance(s, 7301)
        await billing_mod.reserve_for_job(
            s,
            user_id=7301,
            job_id="job_swp_fb_1",
            job_type=JobType.VOICE_CLONE.value,
            billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY,
            reserve_voice_seconds=30,
        )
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
            now=now_ts - 120.0,
            queued_at=now_ts - 120.0,
        )
        s.add(
            Job(
                id="job_swp_fb_1",
                user_id=7301,
                chat_id=7301,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                preset_voice="komin",
                seconds_estimated=30,
                status=JobStatus.WAITING_CHOICE.value,
                input_text="မင်္ဂလာပါ Fallback test",
                source_audio_path=str(wav),
                voice_choice_state=vc_mod.dump_choice_state(vc_st),
            )
        )
        await s.commit()

    res = await batch_mod.sweep_free_gpu_queue(
        bot=None, session_maker=rr_env.maker, now=now_ts, probe_health=True
    )
    assert res["dispatched"] is True
    assert res["jobs_completed"] == 1
    assert all(f"/{PRIMARY_EP}/" in url for url, _ in srv.requests)
    assert gpu_mod.load_state(force=True)["spend_since_snapshot_usd"] > 0.0
    assert free_gpu_mod.load_free_state(force=True, now=now_ts)["spend_usd"] > 0.0

    # Admin API reports primary when reserve is absent
    gpu_mod.save_state({"balance": {"usd": 2.40, "ts": now_ts, "account": "primary"}})
    async with rr_env.maker() as s:
        admin = await s.get(User, 999999)
        view = await api_mod.get_admin_gpu_status(refresh=0, admin=admin, db=s)
        assert view["free_overflow"]["account"] == "primary"
        assert view["free_overflow"]["balance"]["balance_est_usd"] == pytest.approx(2.40)
        assert view["free_overflow"]["balance"]["above_floor"] is False
