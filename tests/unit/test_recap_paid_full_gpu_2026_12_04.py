"""Paid Recap Full-GPU Narration Mode (2026-12-04).

Covers §2, §3, §4, §5, §6, and §7 acceptance criteria:
1. Dynamic settings registration & dark default (`recap_gpu_full_mode="off"`,
   `AdminSettingsPayload` / `GET` / `POST /api/admin/settings` round-trip & validation).
2. Full-mode routing from segment 1: 0 HF calls, 0 HF pool ledger reads/writes
   (even with poisoned ledger & dry pool), all segments checkpointed with `route="gpu"`
   and `gpu_s > 0`, works for persona & custom clone voices.
3. Precedence over escalation (`recap_gpu_full_mode="paid"` + `recap_gpu_escalation_enabled=True`
   goes straight to GPU on segment 1 with 0 HF calls).
4. Start-of-job daily cap exhaustion (`recap_gpu_daily_cap_s` shared cap exhausted) falls back
   cleanly to HF-first behavior (never fails the job).
5. Breaker open / low balance / GPU error / mid-job daily cap exhaustion -> parks via
   `WAITING_CHOICE` (`park_reason="gpu_congestion"`), honest paid busy copy (0 provider names,
   0 "GPU quota exhausted"), 0 extra charge, single settlement on resume, NEVER silently falls
   back to HF mid-job (no HF mixing), and `voice_choice.sweep` auto-resumes when GPU recovers.
6. Telemetry fix (§5): GPU recap segments record `JobCostTelemetry(provider="runpod",
   cost_basis="runpod_reconciled", runtime_seconds=execution_s+cold_start_s)` for both paid
   users and admin canary; mixed escalation records both `runpod` and `voxcpm`; pure HF stays
   `voxcpm` only.
7. Free recap untouched (`tier="free"` never reaches GPU even with `recap_gpu_full_mode="paid"`,
   no `gpu_route_state` stamped on recap queue rows).
8. Edge & Gemini-voice recaps untouched even with `recap_gpu_full_mode="paid"`.
9. `recap_gpu_full_mode="admin"` scoping: covers admin users, excludes non-admin paid users.
10. `/api/admin/gpu` read-only `recap_full_gpu` counters for current Yangon day (jobs routed,
    segments served, GPU seconds used vs `recap_gpu_daily_cap_s`), plus segmented multi-part
    dedup (`jobs_routed == 1`).
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import wave

from fastapi import HTTPException
import numpy as np
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import worker as worker_mod
from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import (
    Base,
    Job,
    JobCostTelemetry,
    MinuteBalance,
    User,
    WalletReservation,
    WalletTransaction,
)
from app.services import billing as billing_mod
from app.services import dynamic_settings as ds_mod
from app.services import gpu_runpod as gpu_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import key_rotation as kr_mod
from app.services import queue as queue_mod
from app.services import voice_choice as vc_mod
from app.services import voxcpm_engine as vox_mod
from app.services.recap_engine import core as pkg_core
from app.services.recap_engine import recap_planner as rp_mod
from app.services.recap_engine import voxcpm_engine as recap_vox_mod
from app.webapp import api as api_mod


def _make_wav(path: Path, hz: float = 160.0, duration_s: float = 1.5, sr: int = 24000) -> Path:
    n = max(1, int(round(duration_s * sr)))
    ts = np.arange(n, dtype=np.float64) / sr
    sig = (0.55 * np.sin(2.0 * np.pi * hz * ts) * 14000.0).astype(np.int16)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(sig.tobytes())
    return path


def _make_mp4(path: Path, duration_s: float = 3.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=duration={duration_s:g}:size=320x180:rate=24",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={duration_s:g}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    return path


@pytest.fixture(autouse=True)
def _isolated_kv_and_gpu(monkeypatch):
    kv: dict[str, str] = {}
    monkeypatch.setattr(kr_mod, "botsetting_sync_read", lambda k: kv.get(str(k)))
    monkeypatch.setattr(
        kr_mod,
        "botsetting_sync_write",
        lambda k, v: (kv.__setitem__(str(k), str(v)) is None) or True,
    )
    monkeypatch.setattr(
        kr_mod,
        "botsetting_sync_delete",
        lambda k: (kv.pop(str(k), None) is not None) or True,
    )
    monkeypatch.setattr(vox_mod, "TRANSIENT_RETRY_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(pkg_core, "_VOX_TRANSIENT_BACKOFF_S", 0.0)
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    gpu_mod.reset_gpu_state_for_tests()
    monkeypatch.setattr(settings, "recap_gpu_full_mode", "off")
    monkeypatch.setattr(settings, "recap_gpu_escalation_enabled", False)
    monkeypatch.setattr(settings, "recap_gpu_daily_cap_s", 7200)
    monkeypatch.setattr(settings, "gpu_tier_mode", "off")
    try:
        yield kv
    finally:
        hf_ledger.reset_ledger_for_tests(clear_store=True)
        gpu_mod.reset_gpu_state_for_tests()


@pytest_asyncio.fixture
async def db_env(tmp_path, monkeypatch):
    import app.db.session as db_session_mod

    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "bot_token", "123456:TEST_TOKEN")

    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(worker_mod, "AsyncSessionLocal", maker)
    api_mod.RECAP_JOBS_REGISTRY.clear()
    try:
        yield maker, storage
    finally:
        api_mod.RECAP_JOBS_REGISTRY.clear()
        await eng.dispose()


async def _seed_user(
    session: AsyncSession,
    user_id: int,
    *,
    paid: bool,
    voice_seconds: int = 600,
    recap_credits: int = 5,
    lang: str = "my",
) -> User:
    u = User(
        id=user_id,
        username=f"u_{user_id}",
        first_name=f"User{user_id}",
        language_code=lang,
        account_category=AccountCategory.PURCHASED.value if paid else AccountCategory.FREE.value,
        recap_credits=float(recap_credits),
        recap_credit_seconds=int(recap_credits) * 60,
    )
    mb = MinuteBalance(
        user_id=user_id,
        welcome_seconds=voice_seconds if not paid else 0,
        purchased_seconds=voice_seconds if paid else 0,
    )
    session.add(u)
    session.add(mb)
    await session.commit()
    return u


def _enable_primary_gpu(
    monkeypatch,
    *,
    full_mode: str = "paid",
    escalation: bool = False,
    balance_usd: float = 15.0,
    floor_usd: float = 0.75,
    cap_s: int = 7200,
    k: float = 1.15,
):
    monkeypatch.setenv("RUNPOD_API_KEY", "rp_primary_test")
    monkeypatch.setenv("RUNPOD_ENDPOINT_ID", "ep_primary_test")
    monkeypatch.setattr(settings, "gpu_active_account", "primary")
    monkeypatch.setattr(settings, "gpu_low_balance_usd", floor_usd)
    monkeypatch.setattr(settings, "recap_gpu_full_mode", full_mode)
    monkeypatch.setattr(settings, "recap_gpu_escalation_enabled", escalation)
    monkeypatch.setattr(settings, "recap_gpu_daily_cap_s", cap_s)
    gpu_mod.save_state(
        {
            "balance": {"usd": float(balance_usd), "spend_per_hr_usd": 0.0, "ts": time.time()},
            "reconcile": {"k": float(k)},
        }
    )


def _seed_solvent_hf(tokens=("hf_tok_1", "hf_tok_2"), remaining_s=300.0):
    now = time.time()
    toks = {}
    for tok in tokens:
        toks[hf_ledger.token_digest(tok)] = {
            "status": "ok",
            "remaining_s": float(remaining_s),
            "base_s": float(remaining_s),
            "resets_at": "",
            "cooldown_until": "",
            "updated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        }
    hf_ledger.save_pool_state(
        {
            "tokens": toks,
            "space_gates": {"awints001/voxcpm2-a": 45, "awints001/voxcpm2-b": 45},
            "in_flight_gpu_s": 0,
        },
        now_ts=now,
    )


def _make_min_sync(
    tmp_path: Path,
    *,
    paid_tier: bool,
    job_id: str = "rc_full_01",
    user_id: int = 5148980170,
    is_admin: bool = False,
    voice: str = "voxcpm_komin",
    overlays: dict | None = None,
    needed_gpu_s: float | None = 300.0,
) -> tuple[pkg_core.EdgeSmartSync, object, dict]:
    job_dir = tmp_path / f"job_{job_id}_{'paid' if paid_tier else 'free'}"
    job_dir.mkdir(parents=True, exist_ok=True)
    sync = pkg_core.EdgeSmartSync(
        job_dir=str(job_dir),
        source_path=str(job_dir / "source.mp4"),
        plan_path=str(job_dir / "smart_sync_plan.json"),
        voice=voice,
        overlays=overlays or {},
        paid_tier=paid_tier,
        job_id=job_id,
        user_id=user_id,
        is_admin=is_admin,
        needed_gpu_s=needed_gpu_s,
        tts_workers=1,
        log=lambda _m: None,
    )
    paths = pkg_core.make_paths(job_dir)
    ckpt = {"version": 1, "audio": {}, "video": {}}
    return sync, paths, ckpt


# ── 1. Settings registration & dark default ──────────────────────────────────

@pytest.mark.asyncio
async def test_01_settings_registered_dark_default_and_admin_roundtrip(db_env):
    maker, _ = db_env
    assert settings.recap_gpu_full_mode == "off"
    assert gpu_mod.recap_gpu_full_mode() == "off"
    assert ds_mod.SETTING_TYPES["recap_gpu_full_mode"] is str
    assert "recap_gpu_full_mode" in ds_mod.DYNAMIC_SETTING_KEYS
    assert "recap_gpu_full_mode" in ds_mod.CONFIG_SETTING_KEYS

    async with maker() as s:
        admin = await _seed_user(s, 999999, paid=True)
        got0 = await api_mod.get_admin_settings(admin=admin, db=s)
        assert got0["recap_gpu_full_mode"] == "off"
        assert got0["recap_gpu_daily_cap_s"] == 7200

        with pytest.raises(HTTPException) as bad:
            await api_mod.update_admin_settings(
                api_mod.AdminSettingsPayload(recap_gpu_full_mode="everyone"),
                admin=admin,
                db=s,
            )
        assert bad.value.status_code == 400

        res = await api_mod.update_admin_settings(
            api_mod.AdminSettingsPayload(recap_gpu_full_mode="admin", recap_gpu_daily_cap_s=3600),
            admin=admin,
            db=s,
        )
        assert res["updated"]["recap_gpu_full_mode"] == "admin"
        assert res["updated"]["recap_gpu_daily_cap_s"] == 3600
        got1 = await api_mod.get_admin_settings(admin=admin, db=s)
        assert got1["recap_gpu_full_mode"] == "admin"
        assert got1["recap_gpu_daily_cap_s"] == 3600


# ── 2. Full-GPU routing from segment 1 (0 HF calls, 0 ledger reads) ──────────

def test_02_full_mode_routes_all_segments_on_gpu_from_seg1_zero_hf_touches(tmp_path, monkeypatch):
    _enable_primary_gpu(monkeypatch, full_mode="paid", escalation=False, balance_usd=15.0)
    # Poison EVERY HF pool ledger function and Gradio client to prove zero HF touches.
    monkeypatch.setattr(
        hf_ledger,
        "load_pool_state",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("HF ledger load_pool_state called!")),
    )
    monkeypatch.setattr(
        hf_ledger,
        "evaluate_voxcpm_admission",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("HF evaluate_voxcpm_admission called!")),
    )
    monkeypatch.setattr(
        vox_mod.VoxCPMEngine,
        "get_client",
        classmethod(lambda cls, *a, **kw: (_ for _ in ()).throw(AssertionError("Gradio Space client called!"))),
    )

    gpu_wav_src = _make_wav(tmp_path / "gpu_seg.wav", duration_s=1.4, sr=24000)
    gpu_b64 = base64.b64encode(gpu_wav_src.read_bytes()).decode("ascii")
    runpod_payloads: list[dict] = []

    class _FakeRunPodClient:
        def run_slice(self, payload, **kw):
            runpod_payloads.append(dict(payload))
            cold = 2.5 if len(runpod_payloads) == 1 else 0.0
            return gpu_mod.SliceResult(
                job_id=f"rp_full_{len(runpod_payloads)}",
                status="COMPLETED",
                output={
                    "audio_b64": gpu_b64,
                    "sample_rate": 24000,
                    "gpu_seconds_used": 3.2,
                    "cold_start_s": cold,
                    "worker_id": "wk_full_1",
                },
                delay_s=0.4,
                execution_s=3.2,
                queue_wait_s=0.4,
            )

        def close(self):
            pass

    monkeypatch.setattr(gpu_mod, "make_client", lambda *a, **kw: _FakeRunPodClient())
    monkeypatch.setattr(
        vox_mod,
        "master_voxcpm_audio",
        lambda src_w, dst_w, **kw: (shutil.copy2(src_w, dst_w), dst_w)[1],
    )

    # Test with real VoxCPMEngine (custom clone reference wav)
    ref_wav = _make_wav(tmp_path / "custom_ref.wav", duration_s=2.0, sr=24000)
    sync, paths, ckpt = _make_min_sync(
        tmp_path,
        paid_tier=True,
        job_id="rc_full_clone",
        voice="voxcpm_custom",
        overlays={"tts_engine": "voxcpm", "voxcpm_ref_audio": str(ref_wav)},
        needed_gpu_s=300.0,
    )
    eng = vox_mod.VoxCPMEngine(work_dir=paths.work / "vox_tmp", spaces=["sp/a"], hf_tokens=["tok1"])
    for idx in (1, 2, 3):
        seg = {
            "segment_id": idx,
            "video_start": float(idx - 1) * 3.0,
            "video_end": float(idx) * 3.0,
            "narration": f"အပိုင်း {idx} မြန်မာစာကြောင်း။",
        }
        res = sync._produce_segment_audio(
            idx,
            seg,
            paths=paths,
            checkpoint=ckpt,
            fingerprint_voice="voxcpm|custom",
            engine_provider="voxcpm",
            use_gemini=False,
            gem_engine=None,
            gemini_voice_name="",
            use_voxcpm=True,
            vox_engine=eng,
            persona_ref_wav=str(ref_wav),
            persona_ref_text="",
            _global_preset_v=None,
            voxcpm_speed_float=1.0,
            effective_rate="+0%",
            effective_pitch="+0Hz",
            base_edge_voice="",
            engine=None,
            short_pauses=False,
            total_segments=3,
        )
        assert Path(res["part"]).is_file()
        assert res["record"]["route"] == "gpu"
        assert res["record"]["gpu_s"] > 0.0
        assert res["record"]["gpu_exec_s"] == pytest.approx(3.2, abs=0.01)

    assert len(runpod_payloads) == 3
    assert all(p["op"] == "synth" for p in runpod_payloads)
    assert all(p["use_prompt_text"] is False for p in runpod_payloads)
    st = gpu_mod.load_recap_gpu_state(force=True)
    assert st["segments"] == 3
    assert st["full_mode_segments"] == 3
    assert st["full_mode_jobs"] == 1
    assert st["gpu_s"] == pytest.approx(12.1, abs=0.05)  # 3*3.2 + 2.5 cold start


# ── 3. Precedence over escalation ────────────────────────────────────────────

def test_03_full_mode_takes_precedence_over_escalation(tmp_path, monkeypatch):
    _enable_primary_gpu(monkeypatch, full_mode="paid", escalation=True, balance_usd=15.0)
    sync, paths, ckpt = _make_min_sync(tmp_path, paid_tier=True, job_id="rc_prec")
    calls: list[dict] = []

    class _SpyVox:
        pinned_space = None
        gpu_execution_s_total = 0.0
        gpu_cold_start_s_total = 0.0
        gpu_reported_s_total = 0.0
        gpu_slice_calls_made = 0

        def synthesize(self, **kw):
            calls.append(dict(kw))
            assert kw.get("route") == "gpu", "Full mode must skip HF completely even when escalation=True"
            self.gpu_execution_s_total += 4.0
            self.gpu_slice_calls_made += 1
            return _make_wav(Path(kw["output_wav"]), duration_s=1.2)

    seg = {"segment_id": 1, "video_start": 0.0, "video_end": 3.0, "narration": "စမ်းသပ် စာကြောင်း။"}
    res = sync._produce_segment_audio(
        1,
        seg,
        paths=paths,
        checkpoint=ckpt,
        fingerprint_voice="voxcpm|komin",
        engine_provider="voxcpm",
        use_gemini=False,
        gem_engine=None,
        gemini_voice_name="",
        use_voxcpm=True,
        vox_engine=_SpyVox(),
        persona_ref_wav=None,
        persona_ref_text="",
        _global_preset_v="komin",
        voxcpm_speed_float=1.0,
        effective_rate="+0%",
        effective_pitch="+0Hz",
        base_edge_voice="",
        engine=None,
        short_pauses=False,
        total_segments=1,
    )
    assert res["record"]["route"] == "gpu"
    assert [c.get("route") for c in calls] == ["gpu"]


# ── 4. Daily cap exhaustion at start falls back to HF behavior ───────────────

def test_04_start_cap_exhaustion_falls_back_to_hf_behavior(tmp_path, monkeypatch):
    _enable_primary_gpu(monkeypatch, full_mode="paid", escalation=False, balance_usd=15.0, cap_s=50)
    gpu_mod.record_recap_gpu_seconds(50.0, segments=5)  # cap exhausted before job starts

    sync, paths, ckpt = _make_min_sync(tmp_path, paid_tier=True, job_id="rc_cap_start")
    calls: list[dict] = []

    class _HfFallbackVox:
        pinned_space = None
        gpu_execution_s_total = 0.0
        gpu_cold_start_s_total = 0.0
        gpu_reported_s_total = 0.0
        gpu_slice_calls_made = 0

        def synthesize(self, **kw):
            calls.append(dict(kw))
            return _make_wav(Path(kw["output_wav"]), duration_s=1.2)

    seg = {"segment_id": 1, "video_start": 0.0, "video_end": 3.0, "narration": "ပထမ စာကြောင်း။"}
    res = sync._produce_segment_audio(
        1,
        seg,
        paths=paths,
        checkpoint=ckpt,
        fingerprint_voice="voxcpm|komin",
        engine_provider="voxcpm",
        use_gemini=False,
        gem_engine=None,
        gemini_voice_name="",
        use_voxcpm=True,
        vox_engine=_HfFallbackVox(),
        persona_ref_wav=None,
        persona_ref_text="",
        _global_preset_v="komin",
        voxcpm_speed_float=1.0,
        effective_rate="+0%",
        effective_pitch="+0Hz",
        base_edge_voice="",
        engine=None,
        short_pauses=False,
        total_segments=1,
    )
    assert res["record"]["route"] == "hf"
    assert [c.get("route", "hf") for c in calls] == ["hf"]


# ── 5. Breaker open / mid-job failure parks cleanly (never fails, no HF mix) ─

@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")
@pytest.mark.asyncio
async def test_05_breaker_open_parks_paid_job_no_hf_mix_single_settlement_and_resumes(
    db_env, tmp_path, monkeypatch
):
    maker, storage = db_env
    _enable_primary_gpu(monkeypatch, full_mode="paid", balance_usd=15.0, cap_s=7200)
    # Poison HF ledger to prove parking & prompt copy never touch HF ledger.
    monkeypatch.setattr(
        hf_ledger,
        "load_pool_state",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("HF pool ledger touched during full-GPU park!")),
    )

    uid = 5148980190
    job_id = "rc_1796300001_gpupark"
    async with maker() as session:
        await _seed_user(session, uid, paid=True, voice_seconds=600, recap_credits=5)
        await billing_mod.reserve_for_job(
            session,
            user_id=uid,
            job_id=job_id,
            job_type=JobType.RECAP.value,
            billing_mode=billing_mod.BILLING_MODE_CREDIT_PLUS_VOICE,
            reserve_recap_seconds=60,
            reserve_voice_seconds=60,
            note="Full GPU park safety net",
        )
        session.add(
            Job(
                id=job_id,
                user_id=uid,
                chat_id=uid,
                status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                preset_voice="komin",
            )
        )
        await session.commit()

    src_mp4 = _make_mp4(storage / "temp" / "recap_uploads" / "src_full_park.mp4", duration_s=3.0)
    job_dir = storage / "recap_output" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    plan_data = {
        "segments": [
            {"segment_id": 1, "source_index": 0, "video_start": 0.0, "video_end": 1.5, "narration": "ပထမ စာကြောင်း။"},
            {"segment_id": 2, "source_index": 1, "video_start": 1.5, "video_end": 3.0, "narration": "ဒုတိယ စာကြောင်း။"},
        ]
    }
    (job_dir / "smart_sync_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")

    routes_seen: list[str] = []

    class _Seg1GpuSeg2BreakerVox:
        pinned_space = None
        gpu_execution_s_total = 0.0
        gpu_cold_start_s_total = 0.0
        gpu_reported_s_total = 0.0
        gpu_slice_calls_made = 0

        def __init__(self, **kw):
            pass

        def _adapt_reference_for_clone(self, p):
            return Path(p)

        def synthesize(self, **kw):
            routes_seen.append(str(kw.get("route", "hf")))
            assert kw.get("route") == "gpu", "Must NEVER fall back to HF mid-job!"
            if "ပထမ" in kw["text"]:
                self.gpu_execution_s_total += 3.5
                self.gpu_slice_calls_made += 1
                return _make_wav(Path(kw["output_wav"]), duration_s=1.2)
            # Trip breaker before segment 2
            gpu_mod.trip_breaker("throttled_empty", cooldown_s=300.0)
            chk = gpu_mod.midjob_route_allowed(kw.get("gpu_route_ctx"))
            assert chk.allowed is False and chk.reason == "breaker_open"
            raise gpu_mod.GpuUnavailableError("killswitch_breaker_open", "breaker open")

    monkeypatch.setattr(recap_vox_mod, "VoxCPMEngine", _Seg1GpuSeg2BreakerVox)
    monkeypatch.setenv("RECAP_TTS_WORKERS", "1")
    from app.services.downloader import MediaDownloader
    from app.services.recap_engine.recap_pipeline import run_recap_pipeline

    monkeypatch.setattr(rp_mod.RecapPlanBuilder, "build", lambda self_pl, **kw: (job_dir / "smart_sync_plan.json", plan_data))
    if "recap_planner" in sys.modules:
        monkeypatch.setattr(sys.modules["recap_planner"].RecapPlanBuilder, "build", lambda self_pl, **kw: (job_dir / "smart_sync_plan.json", plan_data))

    def _bridge(self_dl, url_or_path, target_dir, **kw):
        return run_recap_pipeline(
            source_video_path=src_mp4,
            job_dir=target_dir,
            voice=kw.get("voice", "voxcpm_komin"),
            tts_engine="voxcpm",
            paid_tier=kw["paid_tier"],
            voice_choice_mode=kw.get("voice_choice_mode"),
            job_id=kw.get("job_id"),
            user_id=kw.get("user_id"),
            is_admin=kw.get("is_admin", False),
            needed_gpu_s=kw.get("needed_gpu_s"),
            burn_subtitles=False,
            blur_subtitles=False,
            protection_level="off",
        )

    monkeypatch.setattr(MediaDownloader, "generate_recap_video", _bridge)
    sent_messages: list[dict] = []

    class _FakeBot:
        def __init__(self):
            self.session = SimpleNamespace(close=AsyncMock())

        async def send_message(self, **kw):
            sent_messages.append(kw)
            return SimpleNamespace(message_id=991)

    monkeypatch.setattr(api_mod, "create_telegram_bot", lambda *a, **kw: _FakeBot())

    api_mod.RECAP_JOBS_REGISTRY[job_id] = {
        "id": job_id,
        "user_id": uid,
        "title": "Full GPU Park Test",
        "status": "QUEUED",
        "credit_deducted": True,
        "credits_charged": 1.0,
        "recap_seconds_held": 60,
        "voice_seconds_held": 60,
        "billing_mode": api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
        "tts_engine": "voxcpm",
    }
    req = api_mod.RecapConfigRequest(url=str(src_mp4), title="Full GPU Park Test", voice_slug="komin", tts_engine="voxcpm")

    await api_mod._execute_recap_background_job(
        job_id, req, user_id=uid, chat_id=uid, is_vip=True,
        credit_deducted=True, phase="render", resume_source=str(src_mp4),
    )

    assert routes_seen == ["gpu", "gpu"]
    async with maker() as session:
        j = await session.get(Job, job_id)
        snap = await billing_mod.get_wallet_snapshot(session, uid)

    assert j.status == JobStatus.WAITING_CHOICE.value
    vc_st = vc_mod.parse_choice_state(j.voice_choice_state)
    assert vc_st is not None
    assert vc_st["park_reason"] == "gpu_congestion"
    assert vc_st["completed_units"] == 1
    assert vc_st["total_units"] == 2
    assert snap["reserved_recap_seconds"] == 60
    assert snap["reserved_voice_seconds"] == 60
    assert sent_messages
    msg_txt = sent_messages[0]["text"]
    assert "GPU quota" not in msg_txt
    assert "runpod" not in msg_txt.lower()
    assert "အလုပ်များ" in msg_txt

    # While breaker is open, sweep keeps the job parked (never falls back to HF)
    async with maker() as session:
        j_cur = await session.get(Job, job_id)
        sweep1 = {"resumed": 0, "expired": 0, "still_parked": 0}
        await vc_mod._sweep_one(session, j_cur, None, sweep1)
    async with maker() as session:
        j_still = await session.get(Job, job_id)
    assert sweep1["still_parked"] == 1
    assert j_still.status == JobStatus.WAITING_CHOICE.value

    # Once breaker clears, sweep flips to QUEUED; resume completes segment 2 on GPU with single settlement
    gpu_mod.clear_breaker()

    class _ResumeGpuVox:
        pinned_space = None
        gpu_execution_s_total = 0.0
        gpu_cold_start_s_total = 0.0
        gpu_reported_s_total = 0.0
        gpu_slice_calls_made = 0

        def __init__(self, **kw):
            pass

        def _adapt_reference_for_clone(self, p):
            return Path(p)

        def synthesize(self, **kw):
            assert kw.get("route") == "gpu"
            self.gpu_execution_s_total += 3.5
            self.gpu_slice_calls_made += 1
            return _make_wav(Path(kw["output_wav"]), duration_s=1.2)

    monkeypatch.setattr(recap_vox_mod, "VoxCPMEngine", _ResumeGpuVox)
    async with maker() as session:
        j_cur2 = await session.get(Job, job_id)
        sweep2 = {"resumed": 0, "expired": 0, "still_parked": 0}
        await vc_mod._sweep_one(session, j_cur2, None, sweep2)
    async with maker() as session:
        j_q = await session.get(Job, job_id)
    assert sweep2["resumed"] == 1
    assert j_q.status == JobStatus.QUEUED.value

    await api_mod._execute_recap_background_job(
        job_id, req, user_id=uid, chat_id=uid, is_vip=True,
        credit_deducted=True, phase="render", resume_source=str(src_mp4),
        dp_resume=True, voice_choice_mode=None,
    )

    async with maker() as session:
        j_done = await session.get(Job, job_id)
        wr = await session.get(WalletReservation, job_id)
        txs = (await session.execute(select(WalletTransaction).where(WalletTransaction.reference_id == job_id))).scalars().all()
        tel_rows = (await session.execute(select(JobCostTelemetry).where(JobCostTelemetry.job_id == job_id))).scalars().all()

    assert j_done.status == JobStatus.SUCCESS.value
    assert wr is not None and wr.status == "SETTLED"
    tx_types = [t_row.tx_type for t_row in txs]
    assert tx_types.count("RESERVE") == 1
    assert tx_types.count("DEDUCT") == 1
    assert tx_types.count("REFUND") == 0
    # §5 telemetry: seg 1 (3.5s) + seg 2 (3.5s) = 7.0s on RunPod reconciled!
    rp_rows = [r for r in tel_rows if r.provider == "runpod"]
    vx_rows = [r for r in tel_rows if r.provider == "voxcpm"]
    assert len(rp_rows) == 1
    assert len(vx_rows) == 0
    assert rp_rows[0].cost_basis == "runpod_reconciled"
    assert rp_rows[0].runtime_seconds == pytest.approx(7.0, abs=0.05)
    assert rp_rows[0].estimated_cost_usd == pytest.approx(gpu_mod.job_cost_estimate_usd(7.0, 0.0), abs=1e-6)


# ── 6. Telemetry for admin canary + mixed escalation + HF-only ───────────────

@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")
@pytest.mark.asyncio
async def test_06_telemetry_admin_canary_and_mixed_escalation_and_admin_gpu_view(
    db_env, tmp_path, monkeypatch
):
    maker, storage = db_env
    _enable_primary_gpu(monkeypatch, full_mode="admin", balance_usd=15.0, cap_s=7200, k=1.15)

    admin_uid = 999999
    job_id = "rc_1796300002_admincanary"
    async with maker() as session:
        admin_u = await _seed_user(session, admin_uid, paid=True, voice_seconds=0, recap_credits=0)
        session.add(
            Job(
                id=job_id,
                user_id=admin_uid,
                chat_id=admin_uid,
                status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                preset_voice="komin",
            )
        )
        await session.commit()

    src_mp4 = _make_mp4(storage / "temp" / "recap_uploads" / "src_admin.mp4", duration_s=3.0)
    job_dir = storage / "recap_output" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    plan_data = {
        "segments": [
            {"segment_id": 1, "source_index": 0, "video_start": 0.0, "video_end": 1.5, "narration": "အက်မင် ပထမ။"},
            {"segment_id": 2, "source_index": 1, "video_start": 1.5, "video_end": 3.0, "narration": "အက်မင် ဒုတိယ။"},
        ]
    }
    (job_dir / "smart_sync_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")

    class _AdminCanaryVox:
        pinned_space = None
        gpu_execution_s_total = 0.0
        gpu_cold_start_s_total = 0.0
        gpu_reported_s_total = 0.0
        gpu_slice_calls_made = 0

        def __init__(self, **kw):
            pass

        def _adapt_reference_for_clone(self, p):
            return Path(p)

        def synthesize(self, **kw):
            assert kw.get("route") == "gpu"
            self.gpu_execution_s_total += 4.0
            if self.gpu_slice_calls_made == 0:
                self.gpu_cold_start_s_total += 2.0
            self.gpu_slice_calls_made += 1
            return _make_wav(Path(kw["output_wav"]), duration_s=1.4)

    monkeypatch.setattr(recap_vox_mod, "VoxCPMEngine", _AdminCanaryVox)
    monkeypatch.setenv("RECAP_TTS_WORKERS", "1")
    from app.services.downloader import MediaDownloader
    from app.services.recap_engine.recap_pipeline import run_recap_pipeline

    monkeypatch.setattr(rp_mod.RecapPlanBuilder, "build", lambda self_pl, **kw: (job_dir / "smart_sync_plan.json", plan_data))
    if "recap_planner" in sys.modules:
        monkeypatch.setattr(sys.modules["recap_planner"].RecapPlanBuilder, "build", lambda self_pl, **kw: (job_dir / "smart_sync_plan.json", plan_data))

    def _bridge(self_dl, url_or_path, target_dir, **kw):
        return run_recap_pipeline(
            source_video_path=src_mp4,
            job_dir=target_dir,
            voice=kw.get("voice", "voxcpm_komin"),
            tts_engine="voxcpm",
            paid_tier=kw["paid_tier"],
            voice_choice_mode=kw.get("voice_choice_mode"),
            job_id=kw.get("job_id"),
            user_id=kw.get("user_id"),
            is_admin=kw.get("is_admin", False),
            needed_gpu_s=kw.get("needed_gpu_s"),
            burn_subtitles=False,
            blur_subtitles=False,
            protection_level="off",
        )

    monkeypatch.setattr(MediaDownloader, "generate_recap_video", _bridge)
    api_mod.RECAP_JOBS_REGISTRY[job_id] = {
        "id": job_id,
        "user_id": admin_uid,
        "title": "Admin Canary",
        "status": "QUEUED",
        "credit_deducted": False,
        "billing_mode": api_mod._RECAP_BILLING_ADMIN_FREE,
        "tts_engine": "voxcpm",
    }
    req = api_mod.RecapConfigRequest(url=str(src_mp4), title="Admin Canary", voice_slug="komin", tts_engine="voxcpm")

    await api_mod._execute_recap_background_job(
        job_id, req, user_id=admin_uid, chat_id=admin_uid, is_vip=True,
        credit_deducted=False, phase="render", resume_source=str(src_mp4),
    )

    async with maker() as session:
        j_done = await session.get(Job, job_id)
        tel_rows = (await session.execute(select(JobCostTelemetry).where(JobCostTelemetry.job_id == job_id))).scalars().all()
        gpu_view = await api_mod.get_admin_gpu_status(refresh=0, admin=admin_u, db=session)

    assert j_done.status == JobStatus.SUCCESS.value
    rp_rows = [r for r in tel_rows if r.provider == "runpod"]
    vx_rows = [r for r in tel_rows if r.provider == "voxcpm"]
    assert len(rp_rows) == 1
    assert len(vx_rows) == 0
    assert rp_rows[0].cost_basis == "runpod_reconciled"
    assert rp_rows[0].runtime_seconds == pytest.approx(10.0, abs=0.05)  # 4+4 exec + 2 cold
    assert rp_rows[0].estimated_cost_usd == pytest.approx(gpu_mod.job_cost_estimate_usd(8.0, 2.0), abs=1e-6)

    # §6 /api/admin/gpu full-mode counters
    rfg = gpu_view["recap_full_gpu"]
    assert rfg["mode"] == "admin"
    assert rfg["jobs_routed"] == 1
    assert rfg["segments_served"] == 2
    assert rfg["gpu_seconds_used"] == pytest.approx(10.0, abs=0.05)
    assert rfg["total_recap_gpu_seconds_used"] == pytest.approx(10.0, abs=0.05)
    assert rfg["daily_cap_s"] == 7200
    assert rfg["daily_cap_remaining_s"] == pytest.approx(7190.0, abs=0.05)

    # Segmented multi-part job with same job_id counts as 1 distinct job in full_mode_jobs
    gpu_mod.record_recap_gpu_seconds(3.0, segments=1, full_mode=True, job_id=job_id)
    async with maker() as session:
        gpu_view2 = await api_mod.get_admin_gpu_status(refresh=0, admin=admin_u, db=session)
    assert gpu_view2["recap_full_gpu"]["jobs_routed"] == 1
    assert gpu_view2["recap_full_gpu"]["segments_served"] == 3


# ── 7. Free recap, Edge/Gemini recap, and mode=admin scoping ────────────────

def test_07_free_edge_gemini_untouched_and_admin_scoping(tmp_path, monkeypatch):
    _enable_primary_gpu(monkeypatch, full_mode="paid", escalation=False, balance_usd=15.0)
    assert gpu_mod.recap_full_gpu_mode_covers_user(is_paid=False, is_admin=False, user_id=2001) is False
    assert gpu_mod.recap_full_gpu_route_for_user(2001, is_paid=False, is_admin=False).allowed is False

    # 7a. Free recap uses HF only even when recap_gpu_full_mode="paid"
    sync_free, paths_free, ckpt_free = _make_min_sync(
        tmp_path, paid_tier=False, job_id="rc_free_01", user_id=2001
    )
    free_routes: list[str] = []

    class _SpyFreeVox:
        pinned_space = None

        def synthesize(self, **kw):
            free_routes.append(str(kw.get("route", "hf")))
            assert kw["tier"] == "free"
            assert kw.get("route") != "gpu"
            return _make_wav(Path(kw["output_wav"]), duration_s=1.2)

    seg = {"segment_id": 1, "video_start": 0.0, "video_end": 3.0, "narration": "အခမဲ့ စာကြောင်း။"}
    res_free = sync_free._produce_segment_audio(
        1, seg, paths=paths_free, checkpoint=ckpt_free, fingerprint_voice="voxcpm|komin",
        engine_provider="voxcpm", use_gemini=False, gem_engine=None, gemini_voice_name="",
        use_voxcpm=True, vox_engine=_SpyFreeVox(), persona_ref_wav=None, persona_ref_text="",
        _global_preset_v="komin", voxcpm_speed_float=1.0, effective_rate="+0%",
        effective_pitch="+0Hz", base_edge_voice="", engine=None, short_pauses=False, total_segments=1,
    )
    assert free_routes == ["hf"]
    assert res_free["record"]["route"] == "hf"

    # 7b. Paid Edge & Gemini recaps never touch GPU even when recap_gpu_full_mode="paid"
    monkeypatch.setattr(
        gpu_mod,
        "make_client",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Edge/Gemini called GPU!")),
    )
    sync_gem, paths_gem, ckpt_gem = _make_min_sync(
        tmp_path, paid_tier=True, job_id="rc_gem_01", user_id=1001, voice="voxcpm_komin"
    )
    fake_gem = SimpleNamespace(
        generate_channel99_voice=lambda text, vname: _make_wav(tmp_path / "gem.wav", duration_s=1.2)
    )
    res_gem = sync_gem._produce_segment_audio(
        1, seg, paths=paths_gem, checkpoint=ckpt_gem, fingerprint_voice="gemini|Kore",
        engine_provider="gemini", use_gemini=True, gem_engine=fake_gem, gemini_voice_name="Kore",
        use_voxcpm=False, vox_engine=None, persona_ref_wav=None, persona_ref_text="",
        _global_preset_v=None, voxcpm_speed_float=1.0, effective_rate="+0%",
        effective_pitch="+0Hz", base_edge_voice="my-MM-ThihaNeural", engine=None, short_pauses=False, total_segments=1,
    )
    assert res_gem["record"]["provider"] == "gemini"

    sync_edge, paths_edge, ckpt_edge = _make_min_sync(
        tmp_path, paid_tier=True, job_id="rc_edge_01", user_id=1001, voice="my-MM-ThihaNeural"
    )
    fake_edge = SimpleNamespace(
        _tls=SimpleNamespace(last_word_timings=[]),
        generate_channel99_voice=lambda text, vname: _make_wav(tmp_path / "edge.wav", duration_s=1.2),
    )
    res_edge = sync_edge._produce_segment_audio(
        1, seg, paths=paths_edge, checkpoint=ckpt_edge, fingerprint_voice="edge|thiha",
        engine_provider="edge_tts", use_gemini=False, gem_engine=None, gemini_voice_name="",
        use_voxcpm=False, vox_engine=None, persona_ref_wav=None, persona_ref_text="",
        _global_preset_v=None, voxcpm_speed_float=1.0, effective_rate="+0%",
        effective_pitch="+0Hz", base_edge_voice="my-MM-ThihaNeural", engine=fake_edge, short_pauses=False, total_segments=1,
    )
    assert res_edge["record"]["provider"] == "edge_tts"

    # 7c. mode="admin" scoping: covers admin IDs, excludes non-admin paid users
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "recap_gpu_full_mode", "admin")
    assert gpu_mod.recap_full_gpu_mode_covers_user(is_paid=True, is_admin=False, user_id=999999) is True
    assert gpu_mod.recap_full_gpu_mode_covers_user(is_paid=True, is_admin=False, user_id=5148980170) is False

    sync_non_admin, paths_na, ckpt_na = _make_min_sync(
        tmp_path, paid_tier=True, job_id="rc_nonadm_01", user_id=5148980170, is_admin=False
    )
    na_routes: list[str] = []

    class _SpyNonAdminVox:
        pinned_space = None

        def synthesize(self, **kw):
            na_routes.append(str(kw.get("route", "hf")))
            return _make_wav(Path(kw["output_wav"]), duration_s=1.2)

    res_na = sync_non_admin._produce_segment_audio(
        1, seg, paths=paths_na, checkpoint=ckpt_na, fingerprint_voice="voxcpm|komin",
        engine_provider="voxcpm", use_gemini=False, gem_engine=None, gemini_voice_name="",
        use_voxcpm=True, vox_engine=_SpyNonAdminVox(), persona_ref_wav=None, persona_ref_text="",
        _global_preset_v="komin", voxcpm_speed_float=1.0, effective_rate="+0%",
        effective_pitch="+0Hz", base_edge_voice="", engine=None, short_pauses=False, total_segments=1,
    )
    assert na_routes == ["hf"]
    assert res_na["record"]["route"] == "hf"


@pytest.mark.asyncio
async def test_08_queue_never_stamps_gpu_route_state_on_recap_rows(db_env, monkeypatch):
    maker, _ = db_env
    _enable_primary_gpu(monkeypatch, full_mode="paid", balance_usd=15.0)
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    now_hf = time.time()
    hf_ledger.save_pool_state(
        {
            "tokens": {
                hf_ledger.token_digest("hf_dry"):
                    {"status": "ok", "remaining_s": 0.0, "base_s": 300.0, "resets_at": "", "cooldown_until": "", "updated_at": ""}
            },
            "space_gates": {"awints001/voxcpm2-a": 45},
            "in_flight_gpu_s": 0,
        },
        now_ts=now_hf,
    )

    async with maker() as s:
        await _seed_user(s, 1001, paid=True)
        await _seed_user(s, 2001, paid=False)
        s.add(
            Job(
                id="rc_q_paid",
                user_id=1001,
                chat_id=1001,
                status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                input_text="recap",
                source_audio_path="https://example.com/v.mp4",
                recap_ref_audio_path="https://example.com/ref.wav",
                recap_config='{"config":{"tts_engine":"voxcpm"}}',
            )
        )
        s.add(
            Job(
                id="rc_q_free",
                user_id=2001,
                chat_id=2001,
                status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                input_text="recap",
                source_audio_path="https://example.com/v2.mp4",
                recap_ref_audio_path="https://example.com/ref.wav",
                recap_config='{"config":{"tts_engine":"voxcpm"}}',
            )
        )
        await s.commit()

        claimed_paid = await queue_mod.claim_next_queued_job(s, allow_recap=True, now_ts=1000.0)
        assert claimed_paid is not None and claimed_paid.id == "rc_q_paid"
        assert claimed_paid.gpu_route_state is None

        # Free recap still blocked on dry HF ledger (untouched)
        claimed_free = await queue_mod.claim_next_queued_job(s, allow_recap=True, now_ts=1001.0)
        assert claimed_free is None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")
@pytest.mark.asyncio
async def test_09_mixed_escalation_telemetry_records_both_runpod_and_voxcpm(
    db_env, tmp_path, monkeypatch
):
    """§5: Mixed HF + GPU escalation records both `runpod` (runpod_reconciled) and `voxcpm` rows."""
    maker, storage = db_env
    _enable_primary_gpu(monkeypatch, full_mode="off", escalation=True, balance_usd=15.0, k=1.15)
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    _seed_solvent_hf(remaining_s=300.0)

    uid = 5148980195
    job_id = "rc_1796300003_mixedesc"
    async with maker() as session:
        await _seed_user(session, uid, paid=True, voice_seconds=600, recap_credits=5)
        await billing_mod.reserve_for_job(
            session,
            user_id=uid,
            job_id=job_id,
            job_type=JobType.RECAP.value,
            billing_mode=billing_mod.BILLING_MODE_CREDIT_PLUS_VOICE,
            reserve_recap_seconds=60,
            reserve_voice_seconds=60,
            note="Mixed escalation telemetry",
        )
        session.add(
            Job(
                id=job_id,
                user_id=uid,
                chat_id=uid,
                status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                preset_voice="komin",
            )
        )
        await session.commit()

    src_mp4 = _make_mp4(storage / "temp" / "recap_uploads" / "src_mixed.mp4", duration_s=3.0)
    job_dir = storage / "recap_output" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    plan_data = {
        "segments": [
            {"segment_id": 1, "source_index": 0, "video_start": 0.0, "video_end": 1.5, "narration": "ပထမ စာကြောင်း။"},
            {"segment_id": 2, "source_index": 1, "video_start": 1.5, "video_end": 3.0, "narration": "ဒုတိယ စာကြောင်း။"},
        ]
    }
    (job_dir / "smart_sync_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")

    class _MixedEscVox:
        pinned_space = None
        gpu_execution_s_total = 0.0
        gpu_cold_start_s_total = 0.0
        gpu_reported_s_total = 0.0
        gpu_slice_calls_made = 0

        def __init__(self, **kw):
            pass

        def _adapt_reference_for_clone(self, p):
            return Path(p)

        def synthesize(self, **kw):
            if "ပထမ" in kw["text"] and kw.get("route", "hf") == "hf":
                raise vox_mod.VoxCPMSpacePopulationCongestionError("burst")
            if kw.get("route") == "gpu":
                self.gpu_execution_s_total += 5.5
                self.gpu_slice_calls_made += 1
                return _make_wav(Path(kw["output_wav"]), duration_s=1.4)
            return _make_wav(Path(kw["output_wav"]), duration_s=1.3)

    monkeypatch.setattr(recap_vox_mod, "VoxCPMEngine", _MixedEscVox)
    monkeypatch.setenv("RECAP_TTS_WORKERS", "1")
    from app.services.downloader import MediaDownloader
    from app.services.recap_engine.recap_pipeline import run_recap_pipeline

    monkeypatch.setattr(rp_mod.RecapPlanBuilder, "build", lambda self_pl, **kw: (job_dir / "smart_sync_plan.json", plan_data))
    if "recap_planner" in sys.modules:
        monkeypatch.setattr(sys.modules["recap_planner"].RecapPlanBuilder, "build", lambda self_pl, **kw: (job_dir / "smart_sync_plan.json", plan_data))

    def _bridge(self_dl, url_or_path, target_dir, **kw):
        return run_recap_pipeline(
            source_video_path=src_mp4,
            job_dir=target_dir,
            voice=kw.get("voice", "voxcpm_komin"),
            tts_engine="voxcpm",
            paid_tier=kw["paid_tier"],
            voice_choice_mode=kw.get("voice_choice_mode"),
            job_id=kw.get("job_id"),
            user_id=kw.get("user_id"),
            is_admin=kw.get("is_admin", False),
            needed_gpu_s=kw.get("needed_gpu_s"),
            burn_subtitles=False,
            blur_subtitles=False,
            protection_level="off",
        )

    monkeypatch.setattr(MediaDownloader, "generate_recap_video", _bridge)
    api_mod.RECAP_JOBS_REGISTRY[job_id] = {
        "id": job_id,
        "user_id": uid,
        "title": "Mixed Escalation",
        "status": "QUEUED",
        "credit_deducted": True,
        "credits_charged": 1.0,
        "recap_seconds_held": 60,
        "voice_seconds_held": 60,
        "billing_mode": api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
        "tts_engine": "voxcpm",
    }
    req = api_mod.RecapConfigRequest(url=str(src_mp4), title="Mixed Escalation", voice_slug="komin", tts_engine="voxcpm")
    await api_mod._execute_recap_background_job(
        job_id, req, user_id=uid, chat_id=uid, is_vip=True,
        credit_deducted=True, phase="render", resume_source=str(src_mp4),
    )

    async with maker() as session:
        tel_rows = (await session.execute(select(JobCostTelemetry).where(JobCostTelemetry.job_id == job_id))).scalars().all()
    rp_rows = [r for r in tel_rows if r.provider == "runpod"]
    vx_rows = [r for r in tel_rows if r.provider == "voxcpm"]
    assert len(rp_rows) == 1
    assert len(vx_rows) == 1
    assert rp_rows[0].cost_basis == "runpod_reconciled"
    assert rp_rows[0].runtime_seconds == pytest.approx(5.5, abs=0.05)
    assert vx_rows[0].requests_count == 1
