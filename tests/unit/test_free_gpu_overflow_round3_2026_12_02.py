"""Unit tests for Free Clone GPU Batch Overflow — Round 3 Admin & User Surfaces (2026-12-02).

Covers Brief §5.1–§5.3 and §7 #10, #15, #16:
- GET /api/admin/gpu `free_overflow` object exposes every §5.1 status field
  (today spend vs budget + pct, batches vs cap, rescued/failed, queue depth +
  oldest wait, balance vs floor, last_block_reason, settings + defaults).
- POST /api/admin/settings accepts, validates, and persists all 11 `free_gpu_*`
  settings; edits take effect on the next `sweep_free_gpu_queue` without restart;
  manual flush via `free_gpu_flush_requested_at` dispatches a 1-job queue and clears.
- Admin P&L (`get_admin_financial_overview`) counts `runpod_free` inside `gpu_usd`
  and surfaces `gpu_free_overflow_usd`.
- Mini App payloads (`_serialize_voice_choice_meta`, `_serialize_live_job`) set
  `overflow=True` with zero time promise and zero GPU/RunPod/provider words;
  cancel cleanup releases the daily rescue slot.
- Node VM verification of `#adm-gpu-card` Free Overflow controls in `admin.js`,
  Mini App queued-job card in `app.js`, and 1-to-1 MY/EN parity in `i18n.js`.
"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any
import wave

import httpx
import numpy as np
import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db import session as db_session_mod
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job, JobCostTelemetry, User
from app.services import billing as billing_mod
from app.services import free_gpu_batch as fgb_mod
from app.services import free_gpu_overflow as fg_mod
from app.services import gpu_runpod as gpu_mod
from app.services import voice_choice as vc_mod
from app.webapp import api as api_mod


ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"


def _synth_pcm16(duration_s: float = 12.0, sr: int = 48000, hz: float = 160.0) -> bytes:
    n = max(200, int(round(duration_s * sr)))
    ts = np.arange(n, dtype=np.float64) / sr
    sig = 0.50 * np.sin(2.0 * np.pi * hz * ts) + 0.15 * np.sin(4.0 * np.pi * hz * ts)
    return np.clip(np.round(sig * 22000.0), -32768, 32767).astype("<i2").tobytes()


def _write_wav(path: Path, *, duration_s: float = 3.0, sr: int = 24000) -> Path:
    pcm = _synth_pcm16(duration_s=duration_s, sr=sr)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return path


def _flac_out(*, duration_s: float = 12.0, gpu_s: float = 5.0, worker_id: str = "wk-r3") -> dict[str, Any]:
    pcm = _synth_pcm16(duration_s=duration_s, sr=48000)
    sha = hashlib.sha256(pcm).hexdigest()
    flac = gpu_mod.encode_pcm16_to_flac_bytes(pcm, sample_rate=48000)
    return {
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


@pytest_asyncio.fixture
async def r3_db(tmp_path: Path, monkeypatch):
    storage = tmp_path / "storage"
    (storage / "temp").mkdir(parents=True, exist_ok=True)
    (storage / "outputs").mkdir(parents=True, exist_ok=True)
    (storage / "voices").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "bot_token", "")
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", False)
    monkeypatch.setattr(settings, "free_gpu_daily_budget_usd", 0.50)
    monkeypatch.setattr(settings, "free_gpu_max_batches_per_day", 6)
    monkeypatch.setattr(settings, "free_gpu_batch_size", 10)
    monkeypatch.setattr(settings, "free_gpu_backstop_wait_s", 7200)
    monkeypatch.setattr(settings, "free_gpu_backstop_min_jobs", 5)
    monkeypatch.setattr(settings, "free_gpu_min_balance_usd", 3.00)
    monkeypatch.setattr(settings, "free_gpu_max_jobs_per_user_per_day", 1)
    monkeypatch.setattr(settings, "free_gpu_promote_after_resumes", 6)
    monkeypatch.setattr(settings, "free_gpu_queue_paused", False)
    monkeypatch.setattr(settings, "free_gpu_flush_requested_at", 0.0)

    monkeypatch.setattr(gpu_mod, "botsetting_sync_read", lambda _k: None)
    monkeypatch.setattr(gpu_mod, "botsetting_sync_write", lambda _k, _v: True)
    monkeypatch.setattr(fg_mod, "botsetting_sync_read", lambda _k: None)
    monkeypatch.setattr(fg_mod, "botsetting_sync_write", lambda _k, _v: True)
    gpu_mod.reset_gpu_state_for_tests()

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    from app.services import dynamic_settings as ds_mod
    ds_mod.reset_dynamic_settings_watermark()
    ds_mod.invalidate_dynamic_settings_cache()
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(fgb_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(
        fgb_mod,
        "master_voxcpm_audio",
        lambda src, dst, **_kw: shutil.copy2(src, dst) if Path(src).resolve() != Path(dst).resolve() else Path(dst),
    )

    yield maker, storage
    gpu_mod.reset_gpu_state_for_tests()
    await engine.dispose()


async def _seed_user(session: AsyncSession, uid: int, *, is_admin: bool = False) -> User:
    u = User(
        id=uid,
        username=f"u_{uid}",
        account_category=AccountCategory.FREE.value,
        language_code="my",
    )
    session.add(u)
    await session.flush()
    return u


@pytest.mark.asyncio
async def test_admin_gpu_endpoint_returns_every_section_5_1_field(r3_db, monkeypatch):
    maker, storage = r3_db
    acct = gpu_mod.RunPodAccount("primary", "unit-test-key", "ep-r3")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    now_ts = time.time()

    gpu_mod.save_state({
        "balance": {"usd": 2.40, "ts": now_ts, "account": "primary"},
        "spend_since_snapshot_usd": 0.0,
        "health": {"ts": now_ts, "workers": {"idle": 1}, "jobs": {"completed": 3}},
        "reconcile": {"k": 1.15},
    })
    fg_mod.save_free_state({
        "day": fg_mod.yangon_day(now_ts),
        "spend_usd": 0.14,
        "gpu_s": 95.0,
        "cold_s": 18.0,
        "batches_dispatched": 2,
        "jobs_rescued": 14,
        "jobs_failed": 1,
        "last_block_reason": "floor",
        "last_block_ts": now_ts - 30.0,
    }, now=now_ts)

    async with maker() as s:
        admin = await _seed_user(s, 999999, is_admin=True)
        await _seed_user(s, 5101)
        await _seed_user(s, 5102)
        for idx, (uid, age_s) in enumerate([(5101, 5700.0), (5102, 1200.0)], start=1):
            st = {
                "kind": vc_mod.KIND_CLONE,
                "tier": vc_mod.TIER_FREE,
                "choice": "wait",
                "parked_at": now_ts - age_s,
                "gpu_overflow": fg_mod.build_gpu_overflow_meta(
                    fg_mod.TRIGGER_RESUME_CAP, now=now_ts - age_s
                ),
            }
            s.add(Job(
                id=f"job_r3_q_{idx}",
                user_id=uid,
                chat_id=uid,
                job_type=JobType.VOICE_CLONE.value,
                status=JobStatus.WAITING_CHOICE.value,
                input_text="မင်္ဂလာပါ စမ်းသပ်ချက်",
                voice_choice_state=vc_mod.dump_choice_state(st),
            ))
        s.add(JobCostTelemetry(
            job_id="job_r3_done_1",
            user_id=5101,
            provider=fg_mod.FREE_GPU_PROVIDER,
            cost_basis=fg_mod.FREE_GPU_COST_BASIS,
            requests_count=2,
            audio_seconds=45.0,
            runtime_seconds=95.0,
            estimated_cost_usd=0.14,
        ))
        await s.commit()

        # 1. With flag OFF -> last_block_reason surfaces "disabled"
        view_off = await api_mod.get_admin_gpu_status(refresh=0, admin=admin, db=s)
        fg_off = view_off["free_overflow"]
        assert fg_off["enabled"] is False
        assert fg_off["paused"] is False
        assert fg_off["last_block_reason"] == "disabled"
        assert fg_off["today"]["spend_usd"] == pytest.approx(0.14)
        assert fg_off["today"]["daily_budget_usd"] == pytest.approx(0.50)
        assert fg_off["today"]["budget_pct"] == pytest.approx(28.0)
        assert fg_off["today"]["batches_dispatched"] == 2
        assert fg_off["today"]["max_batches_per_day"] == 6
        assert fg_off["today"]["jobs_rescued"] == 14
        assert fg_off["today"]["jobs_failed"] == 1
        assert fg_off["queue"]["depth"] == 2
        assert fg_off["queue"]["oldest_wait_s"] >= 5650.0
        assert fg_off["balance"]["balance_est_usd"] == pytest.approx(2.40)
        assert fg_off["balance"]["min_balance_usd"] == pytest.approx(3.00)
        assert fg_off["balance"]["above_floor"] is False
        assert set(fg_off["settings"].keys()) == {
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
        }
        assert fg_off["defaults"]["free_gpu_overflow_enabled"] is False
        assert fg_off["defaults"]["free_gpu_daily_budget_usd"] == pytest.approx(0.50)
        assert fg_off["defaults"]["free_gpu_batch_size"] == 10
        assert fg_off["defaults"]["free_gpu_backstop_wait_s"] == 7200
        assert fg_off["defaults"]["free_gpu_backstop_min_jobs"] == 5
        assert fg_off["defaults"]["free_gpu_min_balance_usd"] == pytest.approx(3.00)

        # 2. With flag ON and balance below floor -> surfaces "floor"
        monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)
        view_on = await api_mod.get_admin_gpu_status(refresh=0, admin=admin, db=s)
        assert view_on["free_overflow"]["enabled"] is True
        assert view_on["free_overflow"]["last_block_reason"] == "floor"

        # 3. With paused ON -> surfaces "paused"
        monkeypatch.setattr(settings, "free_gpu_queue_paused", True)
        view_paused = await api_mod.get_admin_gpu_status(refresh=0, admin=admin, db=s)
        assert view_paused["free_overflow"]["paused"] is True
        assert view_paused["free_overflow"]["last_block_reason"] == "paused"


@pytest.mark.asyncio
async def test_admin_settings_edit_honored_by_next_sweep_and_validation(r3_db, monkeypatch):
    maker, storage = r3_db
    acct = gpu_mod.RunPodAccount("primary", "unit-test-key", "ep-r3")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    from app.services import audio as audio_mod
    monkeypatch.setattr(audio_mod, "is_wav_edge_clipped", lambda _p: False)
    now_ts = time.time()
    gpu_mod.save_state({
        "balance": {"usd": 6.00, "ts": now_ts, "account": "primary"},
        "spend_since_snapshot_usd": 0.0,
        "reconcile": {"k": 1.15},
    })

    # Seed 1 queued overflow job with ref wav + reservation
    async with maker() as s:
        admin = await _seed_user(s, 999999, is_admin=True)
        await _seed_user(s, 5201)
        from app.services import ledger as ledger_mod
        await ledger_mod.grant_daily_free_allowance(s, 5201, day=fg_mod.yangon_day(now_ts))
        await billing_mod.reserve_for_job(
            s, 5201, "job_r3_edit_1",
            job_type=JobType.VOICE_CLONE.value,
            billing_mode="voice",
            reserve_voice_seconds=30,
        )
        ref_wav = _write_wav(storage / "temp" / "dp_refs" / "job_r3_edit_1" / "ref.wav")
        vc_state = {
            "kind": vc_mod.KIND_CLONE,
            "tier": vc_mod.TIER_FREE,
            "choice": "wait",
            "parked_at": now_ts - 60.0,
            "gpu_overflow": fg_mod.build_gpu_overflow_meta(
                fg_mod.TRIGGER_RESUME_CAP, now=now_ts - 60.0
            ),
        }
        s.add(Job(
            id="job_r3_edit_1",
            user_id=5201,
            chat_id=5201,
            job_type=JobType.VOICE_CLONE.value,
            status=JobStatus.WAITING_CHOICE.value,
            input_text="မင်္ဂလာပါ အရန်တန်းစီ စမ်းသပ်ချက် ဖြစ်ပါတယ်။",
            source_audio_path=str(ref_wav),
            voice_choice_state=vc_mod.dump_choice_state(vc_state),
        ))
        await s.commit()

        # Validation guards reject out-of-range inputs cleanly (HTTP 400)
        with pytest.raises(HTTPException) as exc_b:
            api_mod._validate_admin_settings_updates({"free_gpu_daily_budget_usd": -0.5})
        assert exc_b.value.status_code == 400
        with pytest.raises(HTTPException) as exc_bs:
            api_mod._validate_admin_settings_updates({"free_gpu_batch_size": 0})
        assert exc_bs.value.status_code == 400
        with pytest.raises(HTTPException) as exc_pr:
            api_mod._validate_admin_settings_updates({"free_gpu_promote_after_resumes": 7})
        assert exc_pr.value.status_code == 400

        # Apply live settings via POST /api/admin/settings (no restart!)
        payload = api_mod.AdminSettingsPayload(
            free_gpu_overflow_enabled=True,
            free_gpu_daily_budget_usd=0.25,
            free_gpu_max_batches_per_day=3,
            free_gpu_batch_size=4,
            free_gpu_backstop_wait_s=3600,
            free_gpu_backstop_min_jobs=2,
            free_gpu_min_balance_usd=2.50,
            free_gpu_max_jobs_per_user_per_day=2,
            free_gpu_promote_after_resumes=4,
            free_gpu_queue_paused=False,
        )
        res = await api_mod.update_admin_settings(payload, admin=admin, db=s)
        assert res["success"] is True

        got = await api_mod.get_admin_settings(admin=admin, db=s)
        assert got["free_gpu_overflow_enabled"] is True
        assert got["free_gpu_daily_budget_usd"] == pytest.approx(0.25)
        assert got["free_gpu_max_batches_per_day"] == 3
        assert got["free_gpu_batch_size"] == 4
        assert got["free_gpu_backstop_wait_s"] == 3600
        assert got["free_gpu_backstop_min_jobs"] == 2
        assert got["free_gpu_min_balance_usd"] == pytest.approx(2.50)
        assert got["free_gpu_max_jobs_per_user_per_day"] == 2
        assert got["free_gpu_promote_after_resumes"] == 4

    # Next sweep sees 1 job < batch_size=4 -> holds in queue
    out_wait = await fgb_mod.sweep_free_gpu_queue(now=now_ts)
    assert out_wait["dispatched"] == 0
    assert out_wait["reason"] == "waiting"

    # Admin presses Flush Now via POST /api/admin/settings -> next sweep dispatches 1 job & clears flag
    def _mock_rp(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.endswith("/health"):
            return httpx.Response(200, json={"workers": {"idle": 1}, "jobs": {"inQueue": 0}})
        if url.endswith("/run"):
            return httpx.Response(200, json={"id": "rp-r3-1", "status": "IN_QUEUE"})
        if "/status/" in url:
            return httpx.Response(
                200,
                json={"id": "rp-r3-1", "status": "COMPLETED", "executionTime": 5000, "output": _flac_out()},
            )
        return httpx.Response(404)

    async with maker() as s:
        admin = await s.get(User, 999999)
        await api_mod.update_admin_settings(
            api_mod.AdminSettingsPayload(free_gpu_flush_requested_at=now_ts),
            admin=admin,
            db=s,
        )

    out_flush = await fgb_mod.sweep_free_gpu_queue(
        now=now_ts + 1.0,
        client=gpu_mod.RunPodClient(
            acct, http=httpx.Client(transport=httpx.MockTransport(_mock_rp)), sleep=lambda _s: None
        ),
    )
    assert out_flush["dispatched"] is True
    assert out_flush["jobs_completed"] == 1
    assert fg_mod.free_gpu_flush_requested_at() == 0.0


@pytest.mark.asyncio
async def test_admin_pnl_includes_runpod_free_cost(r3_db):
    maker, _storage = r3_db
    async with maker() as s:
        admin = await _seed_user(s, 999999, is_admin=True)
        await _seed_user(s, 5301)
        s.add(JobCostTelemetry(
            job_id="job_pnl_paid",
            user_id=5301,
            provider="runpod",
            cost_basis="runpod_reconciled",
            requests_count=2,
            audio_seconds=60.0,
            runtime_seconds=260.0,
            estimated_cost_usd=0.40,
        ))
        s.add(JobCostTelemetry(
            job_id="job_pnl_free",
            user_id=5301,
            provider=fg_mod.FREE_GPU_PROVIDER,
            cost_basis=fg_mod.FREE_GPU_COST_BASIS,
            requests_count=1,
            audio_seconds=30.0,
            runtime_seconds=120.0,
            estimated_cost_usd=0.18,
        ))
        await s.commit()

        pnl = await api_mod.get_admin_analytics(days=7, admin=admin, db=s)
        assert pnl["costs"]["gpu_usd"] == pytest.approx(0.58, abs=1e-5)
        assert pnl["costs"]["gpu_free_overflow_usd"] == pytest.approx(0.18, abs=1e-5)
        assert pnl["costs"]["telemetry_summary"]["gpu_runtime_seconds"] == pytest.approx(380.0)


@pytest.mark.asyncio
async def test_mini_app_payload_and_cancel_cleanup_for_free_overflow(r3_db):
    maker, _storage = r3_db
    now_ts = time.time()
    vc_state = {
        "kind": vc_mod.KIND_CLONE,
        "tier": vc_mod.TIER_FREE,
        "choice": "wait",
        "parked_at": now_ts - 300.0,
        "gpu_overflow": fg_mod.build_gpu_overflow_meta(
            fg_mod.TRIGGER_RESUME_CAP, now=now_ts - 300.0
        ),
    }

    # 1. _serialize_voice_choice_meta: overflow=True, eta="", exact §5.3 copy, zero provider words
    meta = api_mod._serialize_voice_choice_meta(vc_mod.dump_choice_state(vc_state), lang="my")
    assert meta is not None
    assert meta["overflow"] is True
    assert meta["eta"] == ""
    assert "အရန်တန်းစီစနစ်" in meta["prompt_text"]
    assert "အခမဲ့ မိနစ် လုံးဝ မဖြတ်ထားပါ" in meta["prompt_text"]
    low = meta["prompt_text"].lower()
    for forbidden in ("gpu", "runpod", "hf", "huggingface", "space", "25 min", "၂၅"):
        assert forbidden not in low

    # 2. GET /api/jobs/live: overflow=True and no ETA
    async with maker() as s:
        u = await _seed_user(s, 5401)
        job = Job(
            id="job_r3_live_1",
            user_id=5401,
            chat_id=5401,
            job_type=JobType.VOICE_CLONE.value,
            status=JobStatus.WAITING_CHOICE.value,
            input_text="မင်္ဂလာပါ စမ်းသပ်ချက်",
            voice_choice_state=vc_mod.dump_choice_state(vc_state),
        )
        s.add(job)
        await s.commit()
        live_resp = await api_mod.get_live_jobs(user=u, db=s)
        live_rows = [r for r in live_resp["jobs"] if r["id"] == "job_r3_live_1"]
        assert len(live_rows) == 1
        live_payload = live_rows[0]
        assert live_payload["overflow"] is True
        assert live_payload["eta_seconds"] is None
        assert live_payload["eta_range_seconds"] is None
        assert live_payload["eta_overrun"] is False

    # 3. _cleanup_cancelled_parked_voice_job releases the user's daily free-overflow slot
    fg_mod.record_free_gpu_promotion(5401, "မင်္ဂလာပါ စမ်းသပ်ချက်", job_id="job_r3_live_1", now=now_ts)
    assert "job_r3_live_1" in (fg_mod.load_free_state(force=True, now=now_ts).get("per_user_job_ids") or {}).get("5401", [])
    await api_mod._cleanup_cancelled_parked_voice_job(job)
    assert "job_r3_live_1" not in (fg_mod.load_free_state(force=True, now=now_ts).get("per_user_job_ids") or {}).get("5401", [])


def test_admin_js_free_overflow_controls_and_app_js_card_in_node_vm():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    gpu_view = {
        "configured": True,
        "active_account": "primary",
        "configured_account_setting": "primary",
        "gpu_tier_mode": "paid",
        "balance": {"live_usd": 4.90, "balance_est_usd": 4.82},
        "health": {"workers": {"running": 0, "idle": 1}, "jobs": {"completed": 4, "failed": 0}},
        "breaker": {"is_open": False},
        "reconcile": {"k": 1.15},
        "today": {"jobs_count": 1, "total_cost_est_usd": 0.04, "total_gpu_seconds_used": 32.0, "jobs": []},
        "free_overflow": {
            "enabled": True,
            "paused": False,
            "flush_requested_at": 0.0,
            "today": {
                "spend_usd": 0.16,
                "daily_budget_usd": 0.50,
                "budget_pct": 32.0,
                "batches_dispatched": 2,
                "max_batches_per_day": 6,
                "jobs_rescued": 18,
                "jobs_failed": 1,
                "gpu_seconds_used": 110.5,
                "cold_start_s": 22.0,
            },
            "queue": {"depth": 7, "oldest_wait_s": 2700.0},
            "balance": {"balance_est_usd": 4.82, "min_balance_usd": 3.00, "above_floor": True},
            "last_block_reason": "",
            "last_block_ts": 0.0,
            "settings": {
                "free_gpu_overflow_enabled": True,
                "free_gpu_daily_budget_usd": 0.50,
                "free_gpu_max_batches_per_day": 6,
                "free_gpu_batch_size": 10,
                "free_gpu_backstop_wait_s": 7200,
                "free_gpu_backstop_min_jobs": 5,
                "free_gpu_min_balance_usd": 3.00,
                "free_gpu_max_jobs_per_user_per_day": 1,
                "free_gpu_promote_after_resumes": 6,
                "free_gpu_queue_paused": False,
            },
            "defaults": {
                "free_gpu_overflow_enabled": False,
                "free_gpu_daily_budget_usd": 0.50,
                "free_gpu_max_batches_per_day": 6,
                "free_gpu_batch_size": 10,
                "free_gpu_backstop_wait_s": 7200,
                "free_gpu_backstop_min_jobs": 5,
                "free_gpu_min_balance_usd": 3.00,
                "free_gpu_max_jobs_per_user_per_day": 1,
                "free_gpu_promote_after_resumes": 6,
                "free_gpu_queue_paused": False,
            },
        },
    }

    vm_script = rf"""
const fs = require("fs");
const vm = require("vm");
const posts = [];
const els = {{}};
const mk = (id, tag="div") => ({{
    id, tagName: tag.toUpperCase(), value: "", checked: false, open: false,
    innerText: "", textContent: "", innerHTML: "", disabled: false, style: {{}}, dataset: {{}},
    attrs: {{}},
    setAttribute(k, v) {{ this.attrs[k] = v; }},
    getAttribute(k) {{ return this.attrs[k] || null; }},
    classList: {{
        _s: new Set(),
        add(...a) {{ a.forEach(x => this._s.add(x)); }},
        remove(...a) {{ a.forEach(x => this._s.delete(x)); }},
        toggle(k, force) {{ if (force === undefined) {{ if (this._s.has(k)) this._s.delete(k); else this._s.add(k); }} else if (force) this._s.add(k); else this._s.delete(k); }},
        contains(k) {{ return this._s.has(k); }},
    }},
    addEventListener(){{}}, querySelectorAll(){{return [];}}, querySelector(){{return null;}},
}});
const ids = [
    "adm-gpu-bal-val","adm-gpu-bal-sub","adm-gpu-today-val","adm-gpu-today-sub",
    "adm-gpu-workers-val","adm-gpu-workers-sub","adm-gpu-breaker-val","adm-gpu-breaker-sub",
    "adm-gpu-mode-sel","adm-gpu-account-sel","adm-gpu-jobs-list","btn-adm-gpu-save",
    "adm-fg-status-pill","adm-fg-spend-val","adm-fg-spend-sub","adm-fg-spend-bar",
    "adm-fg-batches-val","adm-fg-batches-sub","adm-fg-queue-val","adm-fg-queue-sub",
    "adm-fg-floor-val","adm-fg-floor-sub","adm-fg-block-val","adm-fg-block-sub",
    "adm-fg-enabled-toggle","btn-adm-fg-flush","btn-adm-fg-pause","btn-adm-fg-save",
    "adm-fg-budget","adm-fg-max-batches","adm-fg-batch-size","adm-fg-backstop-wait",
    "adm-fg-backstop-min","adm-fg-min-balance","adm-fg-per-user","adm-fg-promote-resumes",
    "adm-fg-budget-def","adm-fg-max-batches-def","adm-fg-batch-size-def","adm-fg-backstop-wait-def",
    "adm-fg-backstop-min-def","adm-fg-min-balance-def","adm-fg-per-user-def","adm-fg-promote-resumes-def",
];
for (const id of ids) els[id] = mk(id);

const i18nCode = fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8");
const adminCode = fs.readFileSync({json.dumps(str(STATIC / "js" / "admin.js"))}, "utf8");
const appCode = fs.readFileSync({json.dumps(str(STATIC / "js" / "app.js"))}, "utf8");

const ctx = {{
    window: {{ addEventListener(){{}} }},
    document: {{
        documentElement: {{ lang: "my", setAttribute(){{}} }},
        body: {{ classList: {{ toggle(){{}}, add(){{}}, remove(){{}} }} }},
        getElementById: (id) => els[id] || null,
        querySelectorAll: () => [],
        querySelector: () => null,
        addEventListener(){{}},
        createElement: (t) => mk(t, t),
    }},
    localStorage: {{ getItem: () => "my", setItem(){{}} }},
    state: {{ user: {{ is_admin: true }} }},
    escapeHtml: (s) => String(s ?? ""),
    admFmtDate: () => "2026-12-02", admFmtYangon: () => "2026-12-02",
    getAuthHeaders: () => ({{}}), haptic(){{}}, showStudioToast(){{}},
    showStudioConfirm: (_m, cb) => cb && cb(),
    fetch: async (url, opts) => {{
        if (opts && opts.method === "POST") posts.push({{ url, body: JSON.parse(opts.body) }});
        return {{ ok: true, json: async () => ({{ success: true, message: "ok" }}) }};
    }},
    fetchWithTimeout: async (url, opts) => {{
        if (opts && opts.method === "POST") posts.push({{ url, body: JSON.parse(opts.body) }});
        return {{ ok: true, json: async () => ({json.dumps(gpu_view)}) }};
    }},
    setTimeout, clearTimeout, URLSearchParams, console, Date, Math, Number, String, Array, Object, Set, Map, JSON,
}};
const vctx = vm.createContext(ctx);
vm.runInContext(i18nCode + "; window.__translations = translations;", vctx);
vm.runInContext(adminCode, vctx);

// Extract pure functions from app.js to test queued overflow card directly
const appNorm = appCode.replace(/\r\n/g, "\n");
const stageMatch = appNorm.match(/function liveJobStageText\(job\) \{{[\s\S]*?\n\}}/);
const rowMatch = appNorm.match(/function liveJobsSheetRowHtml\(job\) \{{[\s\S]*?\n\}}/);
if (!stageMatch || !rowMatch) throw new Error("Failed to extract app.js helpers");
vm.runInContext(
    "const liveJobsIsTerminal = (s) => ['SUCCESS','FAILED','CANCELLED'].includes(s);" +
    "const liveJobsIsActive = (s) => ['QUEUED','RUNNING','WAITING_CHOICE','SCRIPT_READY'].includes(s);" +
    stageMatch[0] + "\n" + rowMatch[0] + "\nwindow.__stage = liveJobStageText; window.__row = liveJobsSheetRowHtml;",
    vctx
);

ctx.window.renderAdminGpuStatus({json.dumps(gpu_view)});

(async () => {{
    // 1. Edit a parameter & save Free Overflow settings
    els["adm-fg-budget"].value = "0.25";
    els["adm-fg-batch-size"].value = "8";
    await ctx.window.saveAdminFreeGpuSettings(els["btn-adm-fg-save"]);

    // 2. Toggle Pause Queue
    await ctx.window.toggleAdminFreeGpuPause(els["btn-adm-fg-pause"]);

    // 3. Trigger manual Flush Now
    ctx.window.flushAdminFreeGpuQueue(els["btn-adm-fg-flush"]);
    await new Promise(r => setTimeout(r, 20));

    // 4. Paid tier quick save STILL only sends gpu_tier_mode + gpu_active_account (pin guard!)
    els["adm-gpu-mode-sel"].value = "paid";
    els["adm-gpu-account-sel"].value = "primary";
    await ctx.window.saveAdminGpuQuickSettings(els["btn-adm-gpu-save"]);

    const ovJob = {{
        id: "job_ov_ui_1",
        kind: "voice",
        status: "WAITING_CHOICE",
        choice: "wait",
        tier: "free",
        overflow: true,
        title: "မင်္ဂလာပါ ဇာတ်လမ်း",
        progress_percent: 0,
    }};
    const stageTxt = ctx.window.__stage(ovJob);
    const rowHtml = ctx.window.__row(ovJob);
    const myKeys = Object.keys(ctx.window.__translations.my).sort();
    const enKeys = Object.keys(ctx.window.__translations.en).sort();

    console.log(JSON.stringify({{
        spendVal: els["adm-fg-spend-val"].innerText,
        barWidth: els["adm-fg-spend-bar"].style.width,
        batchesVal: els["adm-fg-batches-val"].innerText,
        queueVal: els["adm-fg-queue-val"].innerText,
        queueSub: els["adm-fg-queue-sub"].innerText,
        floorVal: els["adm-fg-floor-val"].innerText,
        budgetDef: els["adm-fg-budget-def"].innerText,
        posts,
        stageTxt,
        rowHtml,
        i18nParity: JSON.stringify(myKeys) === JSON.stringify(enKeys),
    }}));
}})();
"""
    proc = subprocess.run([node, "-e", vm_script], capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, f"Node stderr: {proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    assert out["i18nParity"] is True
    assert out["spendVal"] == "$0.1600 / $0.50"
    assert out["barWidth"] == "32%"
    assert out["batchesVal"] == "2 / 6"
    assert "7" in out["queueVal"]
    assert "45m" in out["queueSub"]
    assert "$4.82 / $3.00" == out["floorVal"]
    assert "$0.50" in out["budgetDef"]

    # Verify POST payloads
    assert out["posts"][0]["url"] == "/api/admin/settings"
    assert out["posts"][0]["body"]["free_gpu_daily_budget_usd"] == 0.25
    assert out["posts"][0]["body"]["free_gpu_batch_size"] == 8
    assert out["posts"][0]["body"]["free_gpu_overflow_enabled"] is True

    assert out["posts"][1] == {"url": "/api/admin/settings", "body": {"free_gpu_queue_paused": True}}

    assert out["posts"][2]["url"] == "/api/admin/settings"
    assert out["posts"][2]["body"]["free_gpu_flush_requested_at"] > 1_700_000_000

    # Paid tier quick save pin remains untouched
    assert out["posts"][3] == {
        "url": "/api/admin/settings",
        "body": {"gpu_tier_mode": "paid", "gpu_active_account": "primary"},
    }

    # Mini App queued-job card (§5.3)
    assert out["stageTxt"] == "အရန်တန်းစီ · အလှည့် စောင့်နေပါတယ်"
    assert "အရန်တန်းစီ · အလှည့် စောင့်နေပါတယ်" in out["rowHtml"]
    assert "submitLiveJobVoiceChoice('job_ov_ui_1','cancel')" in out["rowHtml"]
    assert "submitLiveJobVoiceChoice('job_ov_ui_1','wait')" not in out["rowHtml"]
    low_row = out["rowHtml"].lower()
    for forbidden in ("gpu", "runpod", "huggingface"):
        assert forbidden not in low_row
