"""Paid Recap Reliability: Paid Tier Semantics + Hybrid GPU Escalation (2026-12-03).

Covers all §1, §2, and §3 acceptance tests:
1. Paid recap segment call passes `tier="paid"`; free still passes `tier="free"` (spy on `synthesize`),
   and `tier="paid"` gets the full paid budget without free refusal sub-budget cuts.
2. §1.3 bounded Space-wide non-quota burst rule (PAID tier only):
   - >=2 distinct Spaces fail with the same error class -> `VoxCPMSpacePopulationCongestionError` (congestion)
   - single-Space error -> real `RuntimeError` (not congestion)
   - reproducible input-validation error -> real `RuntimeError` (not congestion)
   - free tier unchanged (`RuntimeError`, not congestion).
3. Escalation trigger (a): HF walk exceeding `recap_gpu_escalate_after_s` (75 s) re-issues the
   segment with `route="gpu"` (mock engine + fake clock), next segment tries HF first again.
4. Escalation trigger (b): congestion-classified walk failure (burst & quota) escalates immediately.
5. Kill switch OFF (`recap_gpu_escalation_enabled=False`) -> no GPU call is ever made; preserves
   240 s paid budget + parks cleanly; dynamic settings & defaults registered.
6. Balance below floor (`low_balance_usd`) -> skips escalation, parks paid job with honest §1.2 copy.
7. Per-job cap exceeded (`needed_gpu_s`) -> logs warning, no further GPU calls, falls through to park
   (plus daily cap + concurrency discipline checks).
8. GPU call failure -> paid park (`WAITING_CHOICE`, never `FAILED`), 0 extra user charge,
   and single reservation + single settlement preserved end-to-end on resume.
9. i18n parity (`dp_park_prompt_recap_busy` in `en` and `my`): honest Burmese busy copy, no quota
   exhausted claim when ledger is solvent, no provider names, dry ledger preserves legacy copy.
10. E2E replay of 2026-12-03 ValueError storm: paid Starter user, healthy ledger, segment 1 fails
    Space-wide across >=2 Spaces (`AppError: ValueError`) -> escalates & completes on `route="gpu"`,
    segment 2 tries `route="hf"` first and succeeds on HF, checkpoint records per-segment `route` +
    `gpu_s`, single settlement completes cleanly.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import wave

import numpy as np
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import worker as worker_mod
from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import (
    Base,
    Job,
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
from app.services import voice_choice as vc_mod
from app.services import voxcpm_engine as vox_mod
from app.services.recap_engine import core as pkg_core
from app.services.recap_engine import exceptions as recap_exc
from app.services.recap_engine import voxcpm_engine as recap_vox_mod
from app.webapp import api as api_mod


def _make_wav(path: Path, hz: float = 160.0, duration_s: float = 1.6, sr: int = 24000) -> Path:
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
def _isolated_kv_and_gpu_state(monkeypatch):
    """Isolate KV bot_settings, HF pool ledger, GPU RunPod state, and escalation settings."""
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


def _seed_solvent_ledger(tokens=("hf_tok_1", "hf_tok_2"), remaining_s=300.0):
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
            "space_gates": {
                "awints001/voxcpm2-a": 45,
                "awints001/voxcpm2-b": 45,
            },
            "in_flight_gpu_s": 0,
        },
        now_ts=now,
    )


def _enable_gpu_env(monkeypatch, *, balance_usd: float = 5.0, floor_usd: float = 0.30, cap_s: int = 7200):
    monkeypatch.setenv("RUNPOD_API_KEY", "rp_test_key")
    monkeypatch.setenv("RUNPOD_ENDPOINT_ID", "ep_test_123")
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    monkeypatch.setattr(settings, "gpu_low_balance_usd", floor_usd)
    monkeypatch.setattr(settings, "recap_gpu_escalation_enabled", True)
    monkeypatch.setattr(settings, "recap_gpu_escalate_after_s", 75)
    monkeypatch.setattr(settings, "recap_gpu_daily_cap_s", cap_s)
    gpu_mod.save_state(
        {
            "balance": {
                "usd": float(balance_usd),
                "spend_per_hr_usd": 0.0,
                "ts": time.time(),
            }
        }
    )


def _make_min_sync(
    tmp_path: Path,
    *,
    paid_tier: bool,
    job_id: str = "rc_test_01",
    user_id: int = 5148980170,
    is_admin: bool = False,
    needed_gpu_s: float | None = 120.0,
) -> tuple[pkg_core.EdgeSmartSync, Any, dict[str, Any]]:
    job_dir = tmp_path / f"job_{job_id}_{'paid' if paid_tier else 'free'}"
    job_dir.mkdir(parents=True, exist_ok=True)
    sync = pkg_core.EdgeSmartSync(
        job_dir=str(job_dir),
        source_path=str(job_dir / "source.mp4"),
        plan_path=str(job_dir / "smart_sync_plan.json"),
        voice="voxcpm_komin",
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


def _make_fake_AppError(msg: str) -> Exception:
    AppError = type("AppError", (Exception,), {})
    return AppError(msg)


def _patch_fake_hf_clients(monkeypatch, vox_module, spaces, tokens, fn_for_pair):
    monkeypatch.setattr(vox_module, "get_configured_spaces", lambda: list(spaces), raising=False)
    monkeypatch.setattr(vox_module, "get_available_hf_tokens", lambda: list(tokens), raising=False)
    monkeypatch.setattr(vox_module.VoxCPMEngine, "_token_rr_counter", 0)
    monkeypatch.setattr(vox_module.VoxCPMEngine, "_token_bind_rr_counters", {})
    monkeypatch.setattr(vox_module.VoxCPMEngine, "_space_admission_prices", {})
    monkeypatch.setattr(vox_module.VoxCPMEngine, "_token_cooldowns", {})
    monkeypatch.setattr(
        vox_module,
        "master_voxcpm_audio",
        lambda src_w, dst_w, **kw: (shutil.copy2(src_w, dst_w), dst_w)[1],
        raising=False,
    )

    class _FakeClient:
        def __init__(self, space_name: str, token: str | None):
            self.space_name = space_name
            self.token = token

        def submit(self, **kwargs):
            return fn_for_pair(self.space_name, self.token, kwargs)

    monkeypatch.setattr(
        vox_module.VoxCPMEngine,
        "get_client",
        classmethod(lambda cls, space_name, hf_token=None: _FakeClient(space_name, hf_token)),
    )


# ── Test 1: Real tier passed into VoxCPMEngine.synthesize ────────────────────

@pytest.mark.parametrize("paid_tier,expected_tier,expected_budget", [
    (True, "paid", 240.0),
    (False, "free", 120.0),
])
def test_01_paid_vs_free_tier_passed_to_vox_synthesize(
    tmp_path, monkeypatch, paid_tier, expected_tier, expected_budget
):
    monkeypatch.setattr(settings, "recap_gpu_escalation_enabled", False)
    sync, paths, ckpt = _make_min_sync(
        tmp_path, paid_tier=paid_tier, job_id=f"rc_tier_{expected_tier}"
    )
    calls: list[dict] = []

    class _SpyVox:
        pinned_space = None

        def synthesize(self, **kw):
            calls.append(dict(kw))
            return _make_wav(Path(kw["output_wav"]), duration_s=1.2)

    seg = {"segment_id": 1, "video_start": 0.0, "video_end": 4.0, "narration": "စမ်းသပ် စာကြောင်း။"}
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
        total_segments=3,
    )
    assert Path(res["part"]).is_file()
    assert len(calls) == 1
    assert calls[0]["tier"] == expected_tier
    assert calls[0]["allow_fallback"] is False
    assert calls[0]["total_timeout"] <= expected_budget
    if paid_tier:
        assert calls[0]["total_timeout"] == 240.0
    assert res["record"]["route"] == "hf"
    assert res["record"]["gpu_s"] == 0.0


def test_01b_paid_tier_gets_full_walk_beyond_free_6_refusal_cap(tmp_path, monkeypatch):
    """Passing tier='paid' skips the free 6-refusal/20s sub-budget cut and reaches the 7th pair."""
    spaces = ["sp/a", "sp/b"]
    tokens = [f"hf_tok_{i}" for i in range(8)]
    _seed_solvent_ledger(tokens=tokens, remaining_s=300.0)
    ok_wav = _make_wav(tmp_path / "ok7.wav", duration_s=1.2)
    attempted: list[str] = []

    def _fn(sp, tok, _kw):
        attempted.append(f"{sp}:{tok}")
        if len(attempted) < 7:
            raise _make_fake_AppError(
                "You have exceeded your free ZeroGPU quota (45s requested vs. 10s left)"
            )
        return SimpleNamespace(done=lambda: True, status=lambda: None, result=lambda: str(ok_wav))

    _patch_fake_hf_clients(monkeypatch, vox_mod, spaces, tokens, _fn)

    # Free cuts after 6 refusals (even though MAX_ATTEMPTS_PER_SPACE * 2 = 8 pairs exist)
    eng_free = vox_mod.VoxCPMEngine(work_dir=tmp_path / "w_free", spaces=spaces, hf_tokens=tokens)
    with pytest.raises(vox_mod.VoxCPMQuotaExhaustedError):
        eng_free.synthesize(
            text="စမ်းသပ်ပါ။",
            output_wav=tmp_path / "free.wav",
            allow_fallback=False,
            tier="free",
        )
    assert len(attempted) == 6

    # Paid skips the free sub-budget cut, walks past 6 refusals, and succeeds on attempt 7
    attempted.clear()
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    _seed_solvent_ledger(tokens=tokens, remaining_s=300.0)
    _patch_fake_hf_clients(monkeypatch, vox_mod, spaces, tokens, _fn)
    eng_paid = vox_mod.VoxCPMEngine(work_dir=tmp_path / "w_paid", spaces=spaces, hf_tokens=tokens)
    out = eng_paid.synthesize(
        text="စမ်းသပ်ပါ။",
        output_wav=tmp_path / "paid.wav",
        allow_fallback=False,
        tier="paid",
    )
    assert Path(out).is_file()
    assert len(attempted) == 7


# ── Test 2: Bounded Space-wide non-quota burst rule (§1.3) ───────────────────

def test_02_space_wide_non_quota_burst_classifier_paid_only(tmp_path, monkeypatch):
    # (a) Paid walk: >=2 distinct Spaces fail with AppError: ValueError -> Congestion error
    spaces = ["sp/a", "sp/b"]
    tokens = ["hf_tok_1", "hf_tok_2"]
    _seed_solvent_ledger(tokens=tokens, remaining_s=300.0)
    _patch_fake_hf_clients(
        monkeypatch,
        vox_mod,
        spaces,
        tokens,
        lambda sp, tok, kw: (_ for _ in ()).throw(
            _make_fake_AppError("The upstream Gradio app has raised an exception: ValueError")
        ),
    )
    eng = vox_mod.VoxCPMEngine(work_dir=tmp_path / "w_2sp", spaces=spaces, hf_tokens=tokens)
    with pytest.raises(vox_mod.VoxCPMSpacePopulationCongestionError) as exc_2sp:
        eng.synthesize(
            text="စမ်းသပ်ပါ။",
            output_wav=tmp_path / "o_2sp.wav",
            allow_fallback=False,
            tier="paid",
        )
    assert vox_mod.is_voxcpm_capacity_or_congestion_error(exc_2sp.value) is True
    assert not isinstance(exc_2sp.value, vox_mod.VoxCPMQuotaExhaustedError)

    # (b) Paid walk: transport HTTP 502/503 across >=2 distinct Spaces -> Congestion error
    _patch_fake_hf_clients(
        monkeypatch,
        vox_mod,
        spaces,
        tokens,
        lambda sp, tok, kw: (_ for _ in ()).throw(ConnectionError("HTTP 502 Bad Gateway")),
    )
    eng_tr = vox_mod.VoxCPMEngine(work_dir=tmp_path / "w_tr", spaces=spaces, hf_tokens=tokens)
    with pytest.raises(vox_mod.VoxCPMSpacePopulationCongestionError):
        eng_tr.synthesize(
            text="စမ်းသပ်ပါ။",
            output_wav=tmp_path / "o_tr.wav",
            allow_fallback=False,
            tier="paid",
        )

    # (c) Paid walk: ONLY 1 Space fails with AppError: ValueError -> real RuntimeError (NOT congestion)
    _patch_fake_hf_clients(
        monkeypatch,
        vox_mod,
        ["sp/only_one"],
        tokens,
        lambda sp, tok, kw: (_ for _ in ()).throw(
            _make_fake_AppError("The upstream Gradio app has raised an exception: ValueError")
        ),
    )
    eng_1sp = vox_mod.VoxCPMEngine(work_dir=tmp_path / "w_1sp", spaces=["sp/only_one"], hf_tokens=tokens)
    with pytest.raises(RuntimeError) as exc_1sp:
        eng_1sp.synthesize(
            text="စမ်းသပ်ပါ။",
            output_wav=tmp_path / "o_1sp.wav",
            allow_fallback=False,
            tier="paid",
        )
    assert not isinstance(exc_1sp.value, vox_mod.VoxCPMSpacePopulationCongestionError)
    assert vox_mod.is_voxcpm_capacity_or_congestion_error(exc_1sp.value) is False

    # (d) Paid walk: >=2 distinct Spaces fail with reproducible input-validation error -> real error
    _patch_fake_hf_clients(
        monkeypatch,
        vox_mod,
        spaces,
        tokens,
        lambda sp, tok, kw: (_ for _ in ()).throw(
            _make_fake_AppError("HTTP 422 Unprocessable Entity: validation error in text")
        ),
    )
    eng_val = vox_mod.VoxCPMEngine(work_dir=tmp_path / "w_val", spaces=spaces, hf_tokens=tokens)
    with pytest.raises(RuntimeError) as exc_val:
        eng_val.synthesize(
            text="စမ်းသပ်ပါ။",
            output_wav=tmp_path / "o_val.wav",
            allow_fallback=False,
            tier="paid",
        )
    assert not isinstance(exc_val.value, vox_mod.VoxCPMSpacePopulationCongestionError)
    assert vox_mod.is_voxcpm_capacity_or_congestion_error(exc_val.value) is False

    # (e) Free tier unchanged on >=2 Spaces failing with AppError: ValueError
    _patch_fake_hf_clients(
        monkeypatch,
        vox_mod,
        spaces,
        tokens,
        lambda sp, tok, kw: (_ for _ in ()).throw(
            _make_fake_AppError("The upstream Gradio app has raised an exception: ValueError")
        ),
    )
    eng_free = vox_mod.VoxCPMEngine(work_dir=tmp_path / "w_fr", spaces=spaces, hf_tokens=tokens)
    with pytest.raises(RuntimeError) as exc_free:
        eng_free.synthesize(
            text="စမ်းသပ်ပါ။",
            output_wav=tmp_path / "o_fr.wav",
            allow_fallback=False,
            tier="free",
        )
    assert not isinstance(exc_free.value, vox_mod.VoxCPMSpacePopulationCongestionError)
    assert vox_mod.is_voxcpm_capacity_or_congestion_error(exc_free.value) is False


# ── Test 3: Escalation Trigger (a) — HF walk exceeds threshold ───────────────

def test_03_escalation_trigger_a_slow_hf_walk_reissues_on_gpu_and_next_seg_tries_hf_first(
    tmp_path, monkeypatch
):
    _enable_gpu_env(monkeypatch, balance_usd=5.0)
    sync, paths, ckpt = _make_min_sync(tmp_path, paid_tier=True, job_id="rc_trig_a", needed_gpu_s=150.0)

    fake_clock = {"t": 1000.0}
    monkeypatch.setattr(pkg_core.time, "monotonic", lambda: fake_clock["t"])
    recorded_calls: list[dict] = []

    class _SlowThenGpuVox:
        pinned_space = "awints001/voxcpm2-a"
        gpu_execution_s_total = 0.0
        gpu_cold_start_s_total = 0.0
        gpu_reported_s_total = 0.0

        def synthesize(self, **kw):
            recorded_calls.append(dict(kw))
            route = kw.get("route", "hf")
            if "ပထမ" in kw["text"] and route == "hf":
                # Simulate slow HF walk crossing 75s threshold
                fake_clock["t"] += 80.0
                raise RuntimeError("transient slow space stall")
            if route == "gpu":
                self.gpu_execution_s_total += 12.5
                fake_clock["t"] += 12.5
                return _make_wav(Path(kw["output_wav"]), duration_s=1.5)
            # Second segment must try HF first and succeed cleanly
            fake_clock["t"] += 3.0
            return _make_wav(Path(kw["output_wav"]), duration_s=1.4)

    eng = _SlowThenGpuVox()
    seg1 = {"segment_id": 1, "video_start": 0.0, "video_end": 4.0, "narration": "ပထမ စာကြောင်း 100 ခု။"}
    res1 = sync._produce_segment_audio(
        1, seg1, paths=paths, checkpoint=ckpt, fingerprint_voice="voxcpm|komin",
        engine_provider="voxcpm", use_gemini=False, gem_engine=None, gemini_voice_name="",
        use_voxcpm=True, vox_engine=eng, persona_ref_wav=None, persona_ref_text="",
        _global_preset_v="komin", voxcpm_speed_float=1.0, effective_rate="+0%",
        effective_pitch="+0Hz", base_edge_voice="", engine=None, short_pauses=False,
        total_segments=2,
    )
    assert Path(res1["part"]).is_file()
    assert res1["record"]["route"] == "gpu"
    assert res1["record"]["gpu_s"] == pytest.approx(12.5, abs=0.01)
    assert gpu_mod.get_recap_gpu_daily_used_s() == pytest.approx(12.5, abs=0.01)

    seg2 = {"segment_id": 2, "video_start": 4.0, "video_end": 8.0, "narration": "ဒုတိယ စာကြောင်း။"}
    res2 = sync._produce_segment_audio(
        2, seg2, paths=paths, checkpoint=ckpt, fingerprint_voice="voxcpm|komin",
        engine_provider="voxcpm", use_gemini=False, gem_engine=None, gemini_voice_name="",
        use_voxcpm=True, vox_engine=eng, persona_ref_wav=None, persona_ref_text="",
        _global_preset_v="komin", voxcpm_speed_float=1.0, effective_rate="+0%",
        effective_pitch="+0Hz", base_edge_voice="", engine=None, short_pauses=False,
        total_segments=2,
    )
    assert res2["record"]["route"] == "hf"
    assert res2["record"]["gpu_s"] == 0.0
    # Call pattern: [seg1 HF (timed out at 80s -> cut 2nd HF attempt), seg1 GPU, seg2 HF]
    assert [c.get("route", "hf") for c in recorded_calls] == ["hf", "gpu", "hf"]
    gpu_call = recorded_calls[1]
    assert gpu_call["tier"] == "paid"
    assert gpu_call["allow_fallback"] is False
    assert gpu_call["gpu_route_ctx"]["job_id"] == "rc_trig_a"
    assert gpu_call["gpu_route_ctx"]["user_id"] == 5148980170
    assert gpu_call["gpu_route_ctx"]["is_paid"] is True
    assert gpu_call["gpu_route_ctx"]["needed_gpu_s"] == 150.0


# ── Test 4: Escalation Trigger (b) — Immediate congestion escalation ─────────

@pytest.mark.parametrize("hf_exc_factory", [
    lambda: vox_mod.VoxCPMSpacePopulationCongestionError("burst across 2 Spaces"),
    lambda: vox_mod.VoxCPMQuotaExhaustedError("all pairs exhausted"),
])
def test_04_escalation_trigger_b_congestion_escalates_immediately(tmp_path, monkeypatch, hf_exc_factory):
    _enable_gpu_env(monkeypatch, balance_usd=4.0)
    sync, paths, ckpt = _make_min_sync(tmp_path, paid_tier=True, job_id="rc_trig_b", needed_gpu_s=100.0)
    calls: list[dict] = []

    class _CongestedVox:
        pinned_space = None
        gpu_execution_s_total = 0.0
        gpu_cold_start_s_total = 0.0
        gpu_reported_s_total = 0.0

        def synthesize(self, **kw):
            calls.append(dict(kw))
            if kw.get("route", "hf") == "hf":
                raise hf_exc_factory()
            self.gpu_execution_s_total += 9.0
            return _make_wav(Path(kw["output_wav"]), duration_s=1.3)

    seg = {"segment_id": 1, "video_start": 0.0, "video_end": 3.0, "narration": "မြန်မာ စာကြောင်း။"}
    res = sync._produce_segment_audio(
        1, seg, paths=paths, checkpoint=ckpt, fingerprint_voice="voxcpm|komin",
        engine_provider="voxcpm", use_gemini=False, gem_engine=None, gemini_voice_name="",
        use_voxcpm=True, vox_engine=_CongestedVox(), persona_ref_wav=None, persona_ref_text="",
        _global_preset_v="komin", voxcpm_speed_float=1.0, effective_rate="+0%",
        effective_pitch="+0Hz", base_edge_voice="", engine=None, short_pauses=False,
        total_segments=1,
    )
    assert res["record"]["route"] == "gpu"
    assert res["record"]["gpu_s"] == 9.0
    # Exactly 1 HF attempt (no redundant 2nd HF walk) + 1 GPU attempt
    assert [c.get("route", "hf") for c in calls] == ["hf", "gpu"]


# ── Test 5: Kill switch OFF + Dynamic setting registration ──────────────────

def test_05_kill_switch_off_never_calls_gpu_and_settings_registered(tmp_path, monkeypatch):
    # Settings & dynamic_settings registration check
    assert ds_mod.SETTING_TYPES["recap_gpu_escalation_enabled"] is bool
    assert ds_mod.SETTING_TYPES["recap_gpu_escalate_after_s"] is int
    assert ds_mod.SETTING_TYPES["recap_gpu_daily_cap_s"] is int
    for k in ("recap_gpu_escalation_enabled", "recap_gpu_escalate_after_s", "recap_gpu_daily_cap_s"):
        assert k in ds_mod.DYNAMIC_SETTING_KEYS
        assert k in ds_mod.CONFIG_SETTING_KEYS
    assert gpu_mod.RECAP_GPU_STATE_STORE_KEY not in ds_mod.CONFIG_SETTING_KEYS
    assert settings.recap_gpu_escalation_enabled is False
    assert settings.recap_gpu_escalate_after_s == 75
    assert settings.recap_gpu_daily_cap_s == 7200

    # Even with RunPod healthy, kill switch False -> NEVER calls GPU
    _enable_gpu_env(monkeypatch, balance_usd=5.0)
    monkeypatch.setattr(settings, "recap_gpu_escalation_enabled", False)

    sync, paths, ckpt = _make_min_sync(tmp_path, paid_tier=True, job_id="rc_dark")
    calls: list[dict] = []

    class _CongestedDarkVox:
        pinned_space = "awints001/voxcpm2-a"

        def synthesize(self, **kw):
            calls.append(dict(kw))
            raise vox_mod.VoxCPMSpacePopulationCongestionError("ValueError storm")

    seg = {"segment_id": 1, "video_start": 0.0, "video_end": 3.0, "narration": "စမ်းသပ် စာကြောင်း။"}
    with pytest.raises(pkg_core.RecapParkRequested):
        sync._produce_segment_audio(
            1, seg, paths=paths, checkpoint=ckpt, fingerprint_voice="voxcpm|komin",
            engine_provider="voxcpm", use_gemini=False, gem_engine=None, gemini_voice_name="",
            use_voxcpm=True, vox_engine=_CongestedDarkVox(), persona_ref_wav=None, persona_ref_text="",
            _global_preset_v="komin", voxcpm_speed_float=1.0, effective_rate="+0%",
            effective_pitch="+0Hz", base_edge_voice="", engine=None, short_pauses=False,
            total_segments=2,
        )
    assert all(c.get("route", "hf") == "hf" for c in calls)
    assert all(c["total_timeout"] == 240.0 for c in calls)


# ── Test 6: Balance below floor -> skips escalation & parks with §1.2 copy ──

def test_06_balance_below_floor_skips_escalation_and_parks_with_honest_copy(tmp_path, monkeypatch):
    _enable_gpu_env(monkeypatch, balance_usd=0.20, floor_usd=0.30)
    _seed_solvent_ledger(remaining_s=300.0)

    sync, paths, ckpt = _make_min_sync(tmp_path, paid_tier=True, job_id="rc_lowbal")
    calls: list[dict] = []

    class _CongestedLowBalVox:
        pinned_space = None

        def synthesize(self, **kw):
            calls.append(dict(kw))
            raise vox_mod.VoxCPMSpacePopulationCongestionError("ValueError burst")

    seg = {"segment_id": 1, "video_start": 0.0, "video_end": 3.0, "narration": "စမ်းသပ်။"}
    with pytest.raises(pkg_core.RecapParkRequested) as park_exc:
        sync._produce_segment_audio(
            1, seg, paths=paths, checkpoint=ckpt, fingerprint_voice="voxcpm|komin",
            engine_provider="voxcpm", use_gemini=False, gem_engine=None, gemini_voice_name="",
            use_voxcpm=True, vox_engine=_CongestedLowBalVox(), persona_ref_wav=None, persona_ref_text="",
            _global_preset_v="komin", voxcpm_speed_float=1.0, effective_rate="+0%",
            effective_pitch="+0Hz", base_edge_voice="", engine=None, short_pauses=False,
            total_segments=3,
        )
    assert all(c.get("route", "hf") == "hf" for c in calls)

    park_state = vc_mod.new_choice_state(
        vc_mod.KIND_RECAP,
        completed_units=park_exc.value.completed_units,
        total_units=3,
        needed_gpu_s=135.0,
    )
    dm_my = vc_mod.choice_prompt_text(vc_mod.KIND_RECAP, "my", state=park_state)
    dm_en = vc_mod.choice_prompt_text(vc_mod.KIND_RECAP, "en", state=park_state)
    assert "GPU quota" not in dm_my
    assert "အလုပ်များ" in dm_my and "မဖြတ်ထား" in dm_my
    assert "quota is full" not in dm_en.lower()
    assert "temporarily busy" in dm_en.lower()


# ── Test 7: Per-job cap, daily cap, and concurrency slot discipline ───────────

def test_07_per_job_cap_and_daily_cap_and_concurrency_discipline(tmp_path, monkeypatch, caplog):
    _enable_gpu_env(monkeypatch, balance_usd=5.0, cap_s=7200)
    sync, paths, ckpt = _make_min_sync(
        tmp_path, paid_tier=True, job_id="rc_jobcap", needed_gpu_s=30.0
    )
    gpu_calls: list[int] = []

    class _CapTestVox:
        pinned_space = None
        gpu_execution_s_total = 0.0
        gpu_cold_start_s_total = 0.0
        gpu_reported_s_total = 0.0

        def synthesize(self, **kw):
            if kw.get("route", "hf") == "gpu":
                gpu_calls.append(1)
                self.gpu_execution_s_total += 35.0  # exceeds job cap 30.0s after seg 1
                return _make_wav(Path(kw["output_wav"]), duration_s=1.2)
            raise vox_mod.VoxCPMSpacePopulationCongestionError("storm")

    eng = _CapTestVox()
    seg1 = {"segment_id": 1, "video_start": 0.0, "video_end": 3.0, "narration": "ပထမ။"}
    res1 = sync._produce_segment_audio(
        1, seg1, paths=paths, checkpoint=ckpt, fingerprint_voice="voxcpm|komin",
        engine_provider="voxcpm", use_gemini=False, gem_engine=None, gemini_voice_name="",
        use_voxcpm=True, vox_engine=eng, persona_ref_wav=None, persona_ref_text="",
        _global_preset_v="komin", voxcpm_speed_float=1.0, effective_rate="+0%",
        effective_pitch="+0Hz", base_edge_voice="", engine=None, short_pauses=False,
        total_segments=2,
    )
    assert res1["record"]["route"] == "gpu"
    assert len(gpu_calls) == 1

    # Segment 2 must log a warning, make zero further GPU calls, and park
    seg2 = {"segment_id": 2, "video_start": 3.0, "video_end": 6.0, "narration": "ဒုတိယ။"}
    with caplog.at_level(logging.WARNING):
        with pytest.raises(pkg_core.RecapParkRequested):
            sync._produce_segment_audio(
                2, seg2, paths=paths, checkpoint=ckpt, fingerprint_voice="voxcpm|komin",
                engine_provider="voxcpm", use_gemini=False, gem_engine=None, gemini_voice_name="",
                use_voxcpm=True, vox_engine=eng, persona_ref_wav=None, persona_ref_text="",
                _global_preset_v="komin", voxcpm_speed_float=1.0, effective_rate="+0%",
                effective_pitch="+0Hz", base_edge_voice="", engine=None, short_pauses=False,
                total_segments=2,
            )
    assert len(gpu_calls) == 1
    assert any("per-job cap exceeded" in r.getMessage() for r in caplog.records)

    # Daily cap reached -> blocks escalation cleanly
    monkeypatch.setattr(settings, "recap_gpu_daily_cap_s", 30)
    sync_new, paths_new, ckpt_new = _make_min_sync(
        tmp_path, paid_tier=True, job_id="rc_dailycap", needed_gpu_s=100.0
    )
    with caplog.at_level(logging.WARNING):
        with pytest.raises(pkg_core.RecapParkRequested):
            sync_new._produce_segment_audio(
                1, seg1, paths=paths_new, checkpoint=ckpt_new, fingerprint_voice="voxcpm|komin",
                engine_provider="voxcpm", use_gemini=False, gem_engine=None, gemini_voice_name="",
                use_voxcpm=True, vox_engine=eng, persona_ref_wav=None, persona_ref_text="",
                _global_preset_v="komin", voxcpm_speed_float=1.0, effective_rate="+0%",
                effective_pitch="+0Hz", base_edge_voice="", engine=None, short_pauses=False,
                total_segments=2,
            )
    assert len(gpu_calls) == 1
    assert any("daily GPU escalation cap exceeded" in r.getMessage() for r in caplog.records)

    # Concurrency discipline: cap=1 serializes two threads cleanly without exceeding 1 in-flight
    monkeypatch.setattr(settings, "gpu_max_concurrent_jobs", 1)
    peak_active = {"v": 0}
    cur_active = {"v": 0}
    lock = threading.Lock()

    def _slot_worker():
        with gpu_mod.recap_gpu_slot(timeout_s=5.0):
            with lock:
                cur_active["v"] += 1
                peak_active["v"] = max(peak_active["v"], cur_active["v"])
            time.sleep(0.05)
            with lock:
                cur_active["v"] -= 1

    t1 = threading.Thread(target=_slot_worker)
    t2 = threading.Thread(target=_slot_worker)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert peak_active["v"] == 1
    assert gpu_mod.current_active_recap_gpu_slots() == 0


# ── Test 8: GPU failure -> paid park, 0 extra charge, single settlement ──────

@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")
@pytest.mark.asyncio
async def test_08_gpu_failure_parks_paid_job_zero_extra_charge_single_settlement(
    db_env, tmp_path, monkeypatch
):
    maker, storage = db_env
    _enable_gpu_env(monkeypatch, balance_usd=5.0)
    _seed_solvent_ledger(remaining_s=300.0)

    uid = 5148980171
    job_id = "rc_1796290001_gpufail"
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
            note="GPU fail safety net E2E",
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

    src_mp4 = _make_mp4(storage / "temp" / "recap_uploads" / "src_gpufail.mp4", duration_s=3.0)
    job_dir = storage / "recap_output" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    plan_data = {
        "segments": [
            {"segment_id": 1, "source_index": 0, "video_start": 0.0, "video_end": 1.5, "narration": "ပထမ စာကြောင်း။"},
            {"segment_id": 2, "source_index": 1, "video_start": 1.5, "video_end": 3.0, "narration": "ဒုတိယ စာကြောင်း။"},
        ]
    }
    (job_dir / "smart_sync_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")

    mode = {"hf_recovers": False}
    edge_calls: list[int] = []

    class _Seg2FailBothVox:
        pinned_space = None
        gpu_execution_s_total = 0.0
        gpu_cold_start_s_total = 0.0
        gpu_reported_s_total = 0.0

        def __init__(self, **kw):
            pass

        def _adapt_reference_for_clone(self, p):
            return Path(p)

        def synthesize(self, **kw):
            if "ပထမ" in kw["text"] or mode["hf_recovers"]:
                return _make_wav(Path(kw["output_wav"]), duration_s=1.2)
            if kw.get("route") == "gpu":
                raise gpu_mod.GpuUnavailableError("runpod_down", "simulated GPU worker outage")
            raise vox_mod.VoxCPMSpacePopulationCongestionError("ValueError storm across Spaces")

    monkeypatch.setattr(recap_vox_mod, "VoxCPMEngine", _Seg2FailBothVox)
    monkeypatch.setenv("RECAP_TTS_WORKERS", "1")
    import app.services.curated_voices as cv_mod
    monkeypatch.setattr(cv_mod, "synthesize_curated_persona", lambda *a, **kw: edge_calls.append(1))

    from app.services.downloader import MediaDownloader
    from app.services.recap_engine import recap_planner as rp_mod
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
            return SimpleNamespace(message_id=888)

    monkeypatch.setattr(api_mod, "create_telegram_bot", lambda *a, **kw: _FakeBot())

    api_mod.RECAP_JOBS_REGISTRY[job_id] = {
        "id": job_id,
        "user_id": uid,
        "title": "GPU Fail Safety Net",
        "status": "QUEUED",
        "credit_deducted": True,
        "credits_charged": 1.0,
        "recap_seconds_held": 60,
        "voice_seconds_held": 60,
        "billing_mode": api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
        "tts_engine": "voxcpm",
    }
    req = api_mod.RecapConfigRequest(url=str(src_mp4), title="GPU Fail Safety Net", voice_slug="komin", tts_engine="voxcpm")

    await api_mod._execute_recap_background_job(
        job_id, req, user_id=uid, chat_id=uid, is_vip=True,
        credit_deducted=True, phase="render", resume_source=str(src_mp4),
    )

    async with maker() as session:
        j = await session.get(Job, job_id)
        snap_parked = await billing_mod.get_wallet_snapshot(session, uid)

    assert j.status == JobStatus.WAITING_CHOICE.value  # Paid park, NEVER FAILED!
    assert edge_calls == []
    assert snap_parked["reserved_recap_seconds"] == 60
    assert snap_parked["reserved_voice_seconds"] == 60
    assert "GPU quota" not in sent_messages[0]["text"]
    assert "အလုပ်များ" in sent_messages[0]["text"]

    # Now resume once HF recovers and confirm single settlement (0 extra charge)
    mode["hf_recovers"] = True
    async with maker() as session:
        j_upd = await session.get(Job, job_id)
        j_upd.status = JobStatus.QUEUED.value
        await session.commit()
    await api_mod._execute_recap_background_job(
        job_id, req, user_id=uid, chat_id=uid, is_vip=True,
        credit_deducted=True, phase="render", resume_source=str(src_mp4),
        dp_resume=True, voice_choice_mode="wait",
    )

    async with maker() as session:
        j_done = await session.get(Job, job_id)
        snap_done = await billing_mod.get_wallet_snapshot(session, uid)
        wr = await session.get(WalletReservation, job_id)
        txs = (
            await session.execute(
                select(WalletTransaction).where(WalletTransaction.reference_id == job_id)
            )
        ).scalars().all()

    assert j_done.status == JobStatus.SUCCESS.value
    assert wr is not None and wr.status == "SETTLED"
    assert snap_done["reserved_recap_seconds"] == 0
    assert snap_done["reserved_voice_seconds"] == 0
    tx_types = [tx.tx_type for tx in txs]
    assert tx_types.count("RESERVE") == 1
    assert tx_types.count("DEDUCT") == 1
    assert tx_types.count("REFUND") == 0


# ── Test 9: i18n parity & solvent vs dry paid recap park copy ───────────────

def test_09_i18n_parity_and_honest_solvent_park_copy_no_provider_names():
    locales_root = Path(__file__).resolve().parents[2] / "locales"
    en = json.loads((locales_root / "en" / "messages.json").read_text(encoding="utf-8"))
    my = json.loads((locales_root / "my" / "messages.json").read_text(encoding="utf-8"))

    for lang_name, table in (("en", en), ("my", my)):
        assert "dp_park_prompt_recap_busy" in table, lang_name
        val = table["dp_park_prompt_recap_busy"]
        assert "{done}" in val and "{total}" in val and "{eta}" in val
        low = val.lower()
        for forbidden in ("runpod", "hugging", "quota", "hf"):
            assert forbidden not in low, f"{lang_name} leaked '{forbidden}' in busy copy"

    st = vc_mod.new_choice_state(
        vc_mod.KIND_RECAP, completed_units=0, total_units=4, needed_gpu_s=120.0
    )

    # Solvent ledger -> honest busy copy, never "GPU quota"
    _seed_solvent_ledger(remaining_s=15525.0)
    for lang in ("my", "en"):
        txt = vc_mod.choice_prompt_text(vc_mod.KIND_RECAP, lang, state=st)
        assert "gpu quota" not in txt.lower()
        assert "quota is full" not in txt.lower()
        assert "0/4" in txt

    # Dry ledger -> legacy quota-exhausted copy preserved
    now = time.time()
    hf_ledger.save_pool_state(
        {
            "tokens": {
                hf_ledger.token_digest("hf_dry"): {
                    "status": "ok",
                    "remaining_s": 0.0,
                    "base_s": 300.0,
                    "resets_at": datetime.fromtimestamp(now + 1800, tz=timezone.utc).isoformat(),
                    "cooldown_until": "",
                    "updated_at": "",
                }
            },
            "space_gates": {"awints001/voxcpm2-a": 45},
            "in_flight_gpu_s": 0,
        },
        now_ts=now,
    )
    txt_dry_my = vc_mod.choice_prompt_text(vc_mod.KIND_RECAP, "my", state=st)
    assert "GPU quota ပြည့်နေလို့ပါ" in txt_dry_my


# ── Test 10: E2E replay of 2026-12-03 ValueError storm incident ─────────────

@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")
@pytest.mark.asyncio
async def test_10_e2e_replay_valueerror_storm_healthy_ledger_completes_via_gpu_single_settlement(
    db_env, tmp_path, monkeypatch
):
    """Exact incident shape (`rc_1796289595_130872`): paid Starter user + healthy 15,525s
    ledger + Space-wide AppError: ValueError storm on seg 1 -> real VoxCPMEngine.synthesize
    detects 2-Space burst -> escalates seg 1 to route='gpu', seg 2 runs route='hf',
    checkpoint records route & gpu_s, job completes with single settlement."""
    maker, storage = db_env
    _enable_gpu_env(monkeypatch, balance_usd=5.0, cap_s=7200)
    # 52 tokens x ~300s ~= 15,525s solvent pool ledger
    spaces = ["awints001/voxcpm2-a", "awints001/voxcpm2-b"]
    tokens = ["hf_live_1", "hf_live_2"]
    _seed_solvent_ledger(tokens=tokens, remaining_s=15525.0)

    uid = 5148980170
    job_id = "rc_1796289595_130872"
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
            note="Starter incident replay",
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

    src_mp4 = _make_mp4(storage / "temp" / "recap_uploads" / "src_storm.mp4", duration_s=3.0)
    job_dir = storage / "recap_output" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    plan_data = {
        "segments": [
            {"segment_id": 1, "source_index": 0, "video_start": 0.0, "video_end": 1.5, "narration": "ပထမ မုန်တိုင်း စာကြောင်း။"},
            {"segment_id": 2, "source_index": 1, "video_start": 1.5, "video_end": 3.0, "narration": "ဒုတိယ ပုံမှန် စာကြောင်း။"},
        ]
    }
    (job_dir / "smart_sync_plan.json").write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")

    # Patch REAL VoxCPMEngine Gradio clients + RunPodClient for end-to-end fidelity!
    seg2_hf_ok_wav = _make_wav(tmp_path / "hf_seg2_ok.wav", duration_s=1.4)
    hf_calls: list[tuple[str, str, str]] = []

    def _gradio_storm_for_seg1(sp, tok, kw):
        text = str(kw.get("text_input") or kw.get("text") or kw.get("target_text") or "")
        hf_calls.append((sp, tok, text))
        if "ပထမ" in text:
            raise _make_fake_AppError("The upstream Gradio app has raised an exception: ValueError")
        return SimpleNamespace(
            done=lambda: True,
            status=lambda: None,
            result=lambda: str(seg2_hf_ok_wav),
        )

    monkeypatch.delenv("VOXCPM_SPACE_URL", raising=False)
    monkeypatch.delenv("VOXCPM_API_URL", raising=False)
    for vm in (vox_mod, recap_vox_mod):
        _patch_fake_hf_clients(monkeypatch, vm, spaces, tokens, _gradio_storm_for_seg1)

    # Mock RunPodClient.run_slice + master_voxcpm_audio for deterministic GPU wav (24 kHz matches mastered VoxCPM)
    import base64
    gpu_wav_src = _make_wav(tmp_path / "gpu_out_src.wav", duration_s=1.4, sr=24000)
    gpu_b64 = base64.b64encode(gpu_wav_src.read_bytes()).decode("ascii")
    runpod_calls: list[dict] = []

    class _FakeRunPodClient:
        def run_slice(self, payload, **kw):
            runpod_calls.append(dict(payload))
            return gpu_mod.SliceResult(
                job_id="rp_job_storm_1",
                status="COMPLETED",
                output={
                    "audio_b64": gpu_b64,
                    "sample_rate": 24000,
                    "gpu_seconds_used": 11.2,
                    "cold_start_s": 0.0,
                    "worker_id": "wk_test_1",
                },
                delay_s=0.5,
                execution_s=11.2,
                queue_wait_s=0.5,
            )

        def close(self):
            pass

    monkeypatch.setattr(gpu_mod, "make_client", lambda *a, **kw: _FakeRunPodClient())
    for vm in (vox_mod, recap_vox_mod):
        monkeypatch.setattr(
            vm,
            "master_voxcpm_audio",
            lambda src_w, dst_w, **kw: (shutil.copy2(src_w, dst_w), dst_w)[1],
        )

    monkeypatch.setenv("RECAP_TTS_WORKERS", "1")
    from app.services.downloader import MediaDownloader
    from app.services.recap_engine import recap_planner as rp_mod
    from app.services.recap_engine.recap_pipeline import run_recap_pipeline

    monkeypatch.setattr(rp_mod.RecapPlanBuilder, "build", lambda self_pl, **kw: (job_dir / "smart_sync_plan.json", plan_data))
    if "recap_planner" in sys.modules:
        monkeypatch.setattr(sys.modules["recap_planner"].RecapPlanBuilder, "build", lambda self_pl, **kw: (job_dir / "smart_sync_plan.json", plan_data))

    def _bridge(self_dl, url_or_path, target_dir, **kw):
        assert kw.get("job_id") == job_id
        assert kw.get("user_id") == uid
        assert float(kw.get("needed_gpu_s") or 0.0) > 0.0
        return run_recap_pipeline(
            source_video_path=src_mp4,
            job_dir=target_dir,
            voice=kw.get("voice", "voxcpm_komin"),
            tts_engine="voxcpm",
            paid_tier=kw["paid_tier"],
            voice_choice_mode=kw.get("voice_choice_mode"),
            job_id=kw["job_id"],
            user_id=kw["user_id"],
            is_admin=kw["is_admin"],
            needed_gpu_s=kw["needed_gpu_s"],
            burn_subtitles=False,
            blur_subtitles=False,
            protection_level="off",
        )

    monkeypatch.setattr(MediaDownloader, "generate_recap_video", _bridge)

    api_mod.RECAP_JOBS_REGISTRY[job_id] = {
        "id": job_id,
        "user_id": uid,
        "title": "Incident Replay",
        "status": "QUEUED",
        "credit_deducted": True,
        "credits_charged": 1.0,
        "recap_seconds_held": 60,
        "voice_seconds_held": 60,
        "billing_mode": api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
        "tts_engine": "voxcpm",
    }
    req = api_mod.RecapConfigRequest(url=str(src_mp4), title="Incident Replay", voice_slug="komin", tts_engine="voxcpm")

    await api_mod._execute_recap_background_job(
        job_id, req, user_id=uid, chat_id=uid, is_vip=True,
        credit_deducted=True, phase="render", resume_source=str(src_mp4),
    )

    async with maker() as session:
        fresh = await session.get(Job, job_id)
        snap = await billing_mod.get_wallet_snapshot(session, uid)
        wr = await session.get(WalletReservation, job_id)
        txs = (
            await session.execute(
                select(WalletTransaction).where(WalletTransaction.reference_id == job_id)
            )
        ).scalars().all()

    assert fresh.status == JobStatus.SUCCESS.value
    assert wr is not None and wr.status == "SETTLED"
    assert len(runpod_calls) == 1
    assert snap["reserved_recap_seconds"] == 0
    assert snap["reserved_voice_seconds"] == 0
    tx_types = [tx.tx_type for tx in txs]
    assert tx_types.count("RESERVE") == 1
    assert tx_types.count("DEDUCT") == 1
    assert tx_types.count("REFUND") == 0

    # Checkpoint audit: seg 1 = gpu (>0 s), seg 2 = hf (0 s)
    ckpt_json = json.loads((job_dir / "edge_tts_smart_sync" / "checkpoint.json").read_text(encoding="utf-8"))
    seg_recs = list(ckpt_json["audio"].values())
    assert len(seg_recs) == 2
    assert seg_recs[0]["route"] == "gpu"
    assert seg_recs[0]["gpu_s"] > 0.0
    assert seg_recs[1]["route"] == "hf"
    assert seg_recs[1]["gpu_s"] == 0.0
