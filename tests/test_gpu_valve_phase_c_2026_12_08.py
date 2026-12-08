"""Phase C tests (2026-12-08 GPU routing resilience):
- C1: Bounded HF->GPU re-escalation (guards, Trigger 1 runtime quota, Trigger 2 degradation streak,
      Trigger 3 park-time 300s, cum_gpu_calls cap subtraction, D8 sticky-HF intact)
- C2: Cross-engine parity fixes (is_first_slice mid-stream, standalone double-atempo fix vs recap_full_mode,
      seed forwarding fallback to self.seed, prosody pass on engine_switched)
"""

from __future__ import annotations

import base64
import json
import logging
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Job, User
from app.services import clone_prosody as cp_mod
from app.services import gpu_runpod as gpu_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import voice_choice as vc_mod
from app.services import voxcpm_engine as vx_mod
from app import worker as worker_mod


def _write_dummy_wav(path: Path, *, duration_s: float = 0.5, sr: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    nframes = max(1, int(duration_s * sr))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x01\x00" * nframes)
    return path


@pytest.fixture(autouse=True)
def _clean_state():
    gpu_mod.reset_gpu_state_for_tests()
    hf_ledger.reset_ledger_for_tests(clear_store=False)
    yield
    gpu_mod.reset_gpu_state_for_tests()
    hf_ledger.reset_ledger_for_tests(clear_store=False)


# ── C1: can_reescalate_to_gpu guards ────────────────────────────────────


def test_c1_can_reescalate_to_gpu_guards(monkeypatch):
    now = 90000.0
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    acct = gpu_mod.RunPodAccount("primary", "k", "ep1")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.save_state({"balance": {"usd": 5.0, "ts": now, "account": "primary"}})

    # Non-paid blocked
    ok, why = gpu_mod.can_reescalate_to_gpu({}, user_id=1, is_paid=False, now=now)
    assert ok is False and why == "not_paid"

    # MAX_ROUTE_HOPS = 2 blocks ping-pong
    ok, why = gpu_mod.can_reescalate_to_gpu({"hops": 2}, user_id=1, is_paid=True, now=now)
    assert ok is False and why == "max_route_hops"

    # Structural / killswitch prior reroute_reasons blocked
    for bad_reason in (
        "reference_too_large",
        "slice_call_cap",
        "mode_off",
        "not_paid",
        "not_configured",
        "killswitch_mode_off",
    ):
        ok, why = gpu_mod.can_reescalate_to_gpu(
            {"hops": 1, "reroute_reason": bad_reason, "last_hop_ts": now - 500.0},
            user_id=1,
            is_paid=True,
            now=now,
        )
        assert ok is False and why.startswith("non_reescalatable_")

    # Cooldown: 30 s for quota_exhausted, 180 s for degradation_streak
    st_recent = {"hops": 1, "reroute_reason": "queue_wait", "last_hop_ts": now - 20.0}
    ok, why = gpu_mod.can_reescalate_to_gpu(
        st_recent, user_id=1, is_paid=True, trigger="quota_exhausted", now=now
    )
    assert ok is False and why == "hop_cooldown"

    st_45s = {"hops": 1, "reroute_reason": "queue_wait", "last_hop_ts": now - 45.0}
    ok_q, _ = gpu_mod.can_reescalate_to_gpu(
        st_45s, user_id=1, is_paid=True, trigger="quota_exhausted", now=now
    )
    assert ok_q is True
    ok_s, why_s = gpu_mod.can_reescalate_to_gpu(
        st_45s, user_id=1, is_paid=True, trigger="degradation_streak", now=now
    )
    assert ok_s is False and why_s == "hop_cooldown"

    # Live /health throttled_empty blocks; healthy allows
    class _ThrottledCli:
        def health(self):
            return {"workers": {"ready": 0, "idle": 0, "running": 0, "initializing": 0, "throttled": 2}}

    gpu_mod.set_client_factory_for_tests(lambda _a: _ThrottledCli())
    ok_th, why_th = gpu_mod.can_reescalate_to_gpu(
        st_45s,
        user_id=1,
        is_paid=True,
        trigger="quota_exhausted",
        now=now,
        check_live_health=True,
    )
    assert ok_th is False and why_th == "gpu_throttled_empty"


# ── C1 Trigger 1: Runtime Paid HF quota collapse re-escalates to GPU ────


@pytest.mark.asyncio
async def test_c1_trigger1_runtime_quota_collapse_reescalates_to_gpu_and_respects_hop_cap(
    db_session: AsyncSession, tmp_path, monkeypatch, caplog
):
    now = time.time()
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    acct = gpu_mod.RunPodAccount("primary", "k", "ep1")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.save_state({"balance": {"usd": 5.0, "ts": now, "account": "primary"}})

    class _HealthyCli:
        def health(self):
            return {"workers": {"ready": 1, "idle": 1, "running": 0, "initializing": 0, "throttled": 0}}

    gpu_mod.set_client_factory_for_tests(lambda _a: _HealthyCli())

    u = User(id=91001, username="c1_t1", account_category=AccountCategory.PURCHASED.value, language_code="my")
    db_session.add(u)
    await db_session.flush()

    jid = "job_c1_t1_quota"
    ckpt_dir = tmp_path / "dp_refs" / jid
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    (ckpt_dir / "manifest.json").write_text(
        json.dumps({"job_id": jid, "gpu_rerouted": True, "gpu_reroute_reason": "queue_wait"}),
        encoding="utf-8",
    )
    gpu_mod.mark_job_rerouted_to_hf(jid, "queue_wait", slices_on_gpu=1)

    j = Job(
        id=jid,
        user_id=91001,
        chat_id=91001,
        status=JobStatus.RUNNING.value,
        job_type=JobType.VOICE_CLONE.value,
        engine="voxcpm",
        preset_voice="komin",
        input_text="a" * 2000,
        gpu_route_state=gpu_mod.dump_gpu_route_state(
            {
                "route": "hf",
                "reroute_reason": "queue_wait",
                "slices_on_gpu": 1,
                "hops": 1,
                "last_hop_ts": now - 120.0,
                "cum_gpu_calls": 2,
                "cum_gpu_cost_usd": 0.005,
            }
        ),
    )
    db_session.add(j)
    await db_session.commit()

    def _raise_quota(*_a, **_kw):
        raise vx_mod.VoxCPMQuotaExhaustedError("All HF tokens exhausted")

    monkeypatch.setattr(worker_mod, "_synthesize_voxcpm_voice_job", _raise_quota)

    with caplog.at_level(logging.INFO, logger="app.worker"):
        res = await worker_mod.process_single_job(db_session, j, bot=None)

    assert res is False
    j_after = await db_session.get(Job, jid, populate_existing=True)
    assert j_after.status == JobStatus.QUEUED.value
    gr_after = gpu_mod.parse_gpu_route_state(j_after.gpu_route_state)
    assert gr_after["route"] == "gpu"
    assert gr_after["hops"] == 2
    assert "reroute_reason" not in gr_after
    assert gpu_mod.get_job_rerouted_info(jid) is None
    mf_after = json.loads((ckpt_dir / "manifest.json").read_text(encoding="utf-8"))
    assert "gpu_rerouted" not in mf_after
    assert any("reroute_decision=reescalate_gpu" in r.message for r in caplog.records)


# ── C1 Trigger 2: Degradation streak signals inside session loop ────────


def test_c1_trigger2_degradation_streak_signals_fallback_and_refusals(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "clone_session_slices_enabled", True)
    ref = _write_dummy_wav(tmp_path / "ref.wav")
    out = tmp_path / "out.wav"
    long_text = " ".join(["This is a long sentence for session slice degradation testing."] * 90)

    # Case A: 2 consecutive fallback slices with slice 3 remaining -> fallback_streak
    class _FallbackEngine:
        seed = 42
        pinned_space = None
        hf_tokens = ["hf_t1"]
        quota_refusals = 0
        refusal_wall_s = 0.0

        def synthesize(self, *, output_wav, session_mode=False, **_kw):
            if session_mode:
                raise RuntimeError("transient session failure")
            _write_dummy_wav(Path(output_wav), duration_s=0.4)
            return Path(output_wav)

    ckpt_a = tmp_path / "ckpt_a"
    with pytest.raises(worker_mod._CloneEscalateToGpuSignal) as ei_a:
        worker_mod._synthesize_voxcpm_voice_job(
            _FallbackEngine(),
            job_id="job-streak-fb",
            text=long_text,
            output_wav=out,
            reference_wav=ref,
            control_instruction=None,
            preset_voice=None,
            speed=1.0,
            progress_cb=None,
            tier="paid",
            checkpoint_dir=ckpt_a,
            allow_hf_gpu_reescalation=True,
        )
    assert ei_a.value.reason == "fallback_streak"
    assert ei_a.value.completed_slices == 2
    assert (ckpt_a / "manifest.json").is_file()

    # Case B: Single slice with >=8 quota refusals -> quota_refusal_spike
    class _RefusalSpikeEngine:
        seed = 42
        pinned_space = None
        hf_tokens = ["hf_t1"]
        quota_refusals = 0
        refusal_wall_s = 0.0

        def synthesize(self, *, output_wav, **_kw):
            self.quota_refusals += 9
            _write_dummy_wav(Path(output_wav), duration_s=0.4)
            return Path(output_wav)

    ckpt_b = tmp_path / "ckpt_b"
    with pytest.raises(worker_mod._CloneEscalateToGpuSignal) as ei_b:
        worker_mod._synthesize_voxcpm_voice_job(
            _RefusalSpikeEngine(),
            job_id="job-streak-qref",
            text=long_text,
            output_wav=out,
            reference_wav=ref,
            control_instruction=None,
            preset_voice=None,
            speed=1.0,
            progress_cb=None,
            tier="paid",
            checkpoint_dir=ckpt_b,
            allow_hf_gpu_reescalation=True,
        )
    assert ei_b.value.reason == "quota_refusal_spike"
    assert ei_b.value.completed_slices == 1

    # Case C: Single slice with >=45 s refusal wall -> refusal_wall_spike
    class _WallSpikeEngine:
        seed = 42
        pinned_space = None
        hf_tokens = ["hf_t1"]
        quota_refusals = 2
        refusal_wall_s = 0.0

        def synthesize(self, *, output_wav, **_kw):
            self.refusal_wall_s += 50.0
            _write_dummy_wav(Path(output_wav), duration_s=0.4)
            return Path(output_wav)

    ckpt_c = tmp_path / "ckpt_c"
    with pytest.raises(worker_mod._CloneEscalateToGpuSignal) as ei_c:
        worker_mod._synthesize_voxcpm_voice_job(
            _WallSpikeEngine(),
            job_id="job-streak-wall",
            text=long_text,
            output_wav=out,
            reference_wav=ref,
            control_instruction=None,
            preset_voice=None,
            speed=1.0,
            progress_cb=None,
            tier="paid",
            checkpoint_dir=ckpt_c,
            allow_hf_gpu_reescalation=True,
        )
    assert ei_c.value.reason == "refusal_wall_spike"
    assert ei_c.value.completed_slices == 1


# ── C1 Trigger 3: Park-time HF->GPU re-escalation after 300 s ───────────


@pytest.mark.asyncio
async def test_c1_trigger3_park_time_reescalation_after_300s(
    db_session: AsyncSession, tmp_path, monkeypatch
):
    now = time.time()
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    acct = gpu_mod.RunPodAccount("primary", "k", "ep1")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.save_state({"balance": {"usd": 5.0, "ts": now, "account": "primary"}})
    monkeypatch.setattr(vc_mod, "_probe_capacity_compat", lambda _need: False)

    class _HealthyCli:
        def health(self):
            return {"workers": {"ready": 1, "idle": 1, "running": 0, "initializing": 0, "throttled": 0}}

    gpu_mod.set_client_factory_for_tests(lambda _a: _HealthyCli())

    u = User(id=91002, username="c1_t3", account_category=AccountCategory.PURCHASED.value, language_code="my")
    db_session.add(u)
    await db_session.flush()

    jid = "job_c1_park_300s"
    vc_st = vc_mod.new_choice_state(
        vc_mod.KIND_CLONE,
        completed_units=1,
        total_units=3,
        needed_gpu_s=240.0,
    )
    vc_st["parked_at"] = now - 360.0  # > 300 s
    j = Job(
        id=jid,
        user_id=91002,
        chat_id=91002,
        status=JobStatus.WAITING_CHOICE.value,
        job_type=JobType.VOICE_CLONE.value,
        engine="voxcpm",
        input_text="a" * 3000,
        voice_choice_state=vc_mod.dump_choice_state(vc_st),
        gpu_route_state=gpu_mod.dump_gpu_route_state(
            {"route": "hf", "reroute_reason": "queue_wait", "hops": 1, "last_hop_ts": now - 400.0}
        ),
    )
    db_session.add(j)
    await db_session.commit()

    counts = {"resumed": 0, "expired": 0, "still_parked": 0}
    await vc_mod._sweep_one(
        db_session,
        j,
        None,
        counts,
        sweep_ctx={"pool_state": {}, "resumed_paid": 0, "still_parked_paid": 0, "expired_paid": 0},
    )
    j_after = await db_session.get(Job, jid, populate_existing=True)
    assert counts["resumed"] == 1
    assert j_after.status == JobStatus.QUEUED.value
    gr_after = gpu_mod.parse_gpu_route_state(j_after.gpu_route_state)
    assert gr_after["route"] == "gpu"
    assert gr_after["hops"] == 2
    assert "reroute_reason" not in gr_after


# ── C1: cum_gpu_calls subtracted from gpu_slice_call_cap ────────────────


def test_c1_cum_gpu_calls_subtracted_from_slice_call_cap(tmp_path):
    ref = _write_dummy_wav(tmp_path / "ref.wav")
    out = tmp_path / "out.wav"
    long_text = " ".join(["Sentence for cumulative call cap check."] * 45)

    class _CapCheckEngine:
        seed = 42
        pinned_space = None
        hf_tokens = ["hf_t1"]
        gpu_slice_call_cap = None

        def synthesize(self, *, output_wav, **_kw):
            _write_dummy_wav(Path(output_wav), duration_s=0.4)
            return Path(output_wav)

    eng = _CapCheckEngine()
    worker_mod._synthesize_voxcpm_voice_job(
        eng,
        job_id="job-cap-sub",
        text=long_text,
        output_wav=out,
        reference_wav=ref,
        control_instruction=None,
        preset_voice=None,
        speed=1.0,
        progress_cb=None,
        tier="paid",
        route="gpu",
        gpu_route_ctx={"cum_gpu_calls": 4},
    )
    slices = worker_mod.plan_session_slices(long_text)
    expected_cap = max(0, gpu_mod.slice_call_cap(len(slices)) - 4)
    assert eng.gpu_slice_call_cap == expected_cap


# ── C2: Parity fixes ────────────────────────────────────────────────────


def test_c2_is_first_slice_gives_cold_allowance_midstream(monkeypatch):
    """Job resuming on GPU mid-stream (slice_ord=4, gpu_slices_completed=0) gets cold_allowance_s (300s)."""
    monkeypatch.setattr(gpu_mod, "valve_wait_s", lambda: 600.0)
    monkeypatch.setattr(gpu_mod, "cold_allowance_s", lambda: 300.0)
    monkeypatch.setattr(gpu_mod, "later_slice_queue_wait_s", lambda: 90.0)
    monkeypatch.setattr(
        gpu_mod,
        "midjob_route_allowed",
        lambda _ctx: SimpleNamespace(allowed=True, reason="ok"),
    )

    eng = vx_mod.VoxCPMEngine(hf_tokens=["hf_t1"], spaces=["org/s1"])
    eng.gpu_slices_completed = 0
    prep = eng._prepare_gpu_synthesis_inputs(
        reference_wav=None,
        control_instruction=None,
        preset_voice=None,
        prompt_text=None,
        eff_ref_only=False,
        tier="paid",
        gpu_route_ctx={"claim_wait_s": 0.0},
        gpu_slice_ordinal=4,
    )
    assert prep["queue_limit_s"] == pytest.approx(300.0)


def test_c2_double_atempo_skipped_for_standalone_clone_and_seed_forwarded(tmp_path, monkeypatch):
    """Standalone clone skip_mastering=True copies raw wav without _apply_fast_atempo_only,
    recap_full_mode=True keeps _apply_fast_atempo_only, and self.seed forwards when deterministic seed enabled."""
    ref = _write_dummy_wav(tmp_path / "ref.wav", duration_s=0.5, sr=48000)
    b64_wav = base64.b64encode(ref.read_bytes()).decode("ascii")

    captured_payloads: list[dict] = []

    class _FakeClient:
        def run_slice(self, payload, **_kw):
            captured_payloads.append(dict(payload))
            return gpu_mod.SliceResult(
                output={
                    "audio_b64": b64_wav,
                    "sample_rate": 48000,
                    "duration_s": 0.5,
                    "cold_start_s": 0.0,
                    "worker_id": "w1",
                },
                job_id="rp-c2",
                delay_s=1.0,
                execution_s=2.0,
                queue_wait_s=1.0,
                status="COMPLETED",
            )

        def close(self):
            pass

    monkeypatch.setattr(gpu_mod, "make_client", lambda *_a, **_kw: _FakeClient())
    monkeypatch.setattr(
        gpu_mod,
        "midjob_route_allowed",
        lambda _ctx: SimpleNamespace(allowed=True, reason="ok"),
    )
    monkeypatch.setattr(settings, "voxcpm_deterministic_seed_enabled", True)

    atempo_calls: list[float] = []
    real_atempo = vx_mod._apply_fast_atempo_only

    def _spy_atempo(src, dst, *, speed=None, ffmpeg_bin=None):
        atempo_calls.append(float(speed or 1.0))
        return real_atempo(src, dst, speed=speed, ffmpeg_bin=ffmpeg_bin)

    monkeypatch.setattr(vx_mod, "_apply_fast_atempo_only", _spy_atempo)

    eng = vx_mod.VoxCPMEngine(hf_tokens=["hf_t1"], spaces=["org/s1"])
    eng.seed = 98765

    # 1) Standalone clone slice with speed=1.25, skip_mastering=True -> NO atempo, self.seed forwarded!
    out_clone = tmp_path / "clone_slice.wav"
    eng._synthesize_gpu(
        clean_text="hello world",
        out_path=out_clone,
        control_instruction="",
        reference_wav=None,
        prompt_text="",
        cfg_value=2.0,
        preset_voice=None,
        speed=1.25,
        progress_cb=None,
        tier="paid",
        skip_mastering=True,
        eff_ref_only=False,
        is_persona_ref=False,
        cached_file=None,
        gpu_route_ctx={"claim_wait_s": 0.0},
    )
    assert out_clone.is_file()
    assert atempo_calls == []
    assert captured_payloads[-1]["seed"] == 98765

    # 2) Recap full-mode scalar GPU call with speed=1.25, skip_mastering=True -> DOES call atempo!
    out_recap = tmp_path / "recap_slice.wav"
    eng._synthesize_gpu(
        clean_text="hello recap",
        out_path=out_recap,
        control_instruction="",
        reference_wav=None,
        prompt_text="",
        cfg_value=2.0,
        preset_voice=None,
        speed=1.25,
        progress_cb=None,
        tier="paid",
        skip_mastering=True,
        eff_ref_only=False,
        is_persona_ref=False,
        cached_file=None,
        gpu_route_ctx={"claim_wait_s": 0.0, "recap_full_mode": True},
    )
    assert out_recap.is_file()
    assert len(atempo_calls) == 1 and atempo_calls[0] == pytest.approx(1.25)


def test_c2_prosody_pass_runs_when_engine_switched_without_fallback(tmp_path, monkeypatch):
    """When slice 1 came from GPU checkpoint and slice 2 runs on HF (engine_switched=True,
    session_fallback_used=False), run_post_loop_prosody_pass MUST execute."""
    monkeypatch.setattr(settings, "clone_session_slices_enabled", True)
    ref = _write_dummy_wav(tmp_path / "ref.wav", duration_s=1.0)
    out = tmp_path / "final.wav"
    ckpt = tmp_path / "ckpt_sw"
    ckpt.mkdir(parents=True, exist_ok=True)

    text_2 = " ".join(["This is a sentence for testing prosody pass on engine switch."] * 35)
    slices = worker_mod.plan_session_slices(text_2)
    assert len(slices) >= 2

    # Pre-seed slice 1 from GPU checkpoint
    _write_dummy_wav(ckpt / "slice01.wav", duration_s=1.0)
    (ckpt / "manifest.json").write_text(
        json.dumps(
            {
                "job_id": "job-eng-sw",
                "text": text_2,
                "session_mode": True,
                "session_slices": slices,
                "slice_status": [
                    {
                        "index": 1,
                        "completed": True,
                        "fell_back": False,
                        "sub_chunks": [],
                        "engine_origin": "gpu",
                    }
                ],
                "completed_units": 1,
                "total_units": len(slices),
                "session_fallback_used": False,
                "gpu_rerouted": True,
            }
        ),
        encoding="utf-8",
    )

    prosody_called = {"n": 0}

    def _spy_prosody(parts, texts, **kw):
        prosody_called["n"] += 1
        return SimpleNamespace(
            corrected_parts=list(parts),
            pauses_sec=[0.15] * max(0, len(parts) - 1),
            anchor=SimpleNamespace(anchor_source="ref", f0_anchor_hz=150.0),
            post_stats=[],
            boundary_steps=[],
            corrections_applied=0,
            desag_corrections=0,
            tilt_eq_corrections=0,
            envelope_corrections=0,
            edge_fallbacks=0,
            space_family_switched=False,
        )

    monkeypatch.setattr(cp_mod, "run_post_loop_prosody_pass", _spy_prosody)
    monkeypatch.setattr(cp_mod, "analyze_chunk_prosody", lambda *_a, **_kw: SimpleNamespace())
    monkeypatch.setattr(cp_mod, "measure_prosody", lambda *_a, **_kw: SimpleNamespace())
    monkeypatch.setattr(
        vx_mod,
        "master_voxcpm_audio",
        lambda src, dst, **_kw: (Path(dst).write_bytes(Path(src).read_bytes()), Path(dst))[1],
    )
    monkeypatch.setattr(worker_mod, "is_wav_edge_clipped", lambda _p: False)

    class _FakeHfEngine:
        seed = 42
        pinned_space = "org/sp1"
        hf_tokens = ["hf_t1"]

        def synthesize(self, *, output_wav, **_kw):
            _write_dummy_wav(Path(output_wav), duration_s=1.0)
            return Path(output_wav)

    worker_mod._synthesize_voxcpm_voice_job(
        _FakeHfEngine(),
        job_id="job-eng-sw",
        text=text_2,
        output_wav=out,
        reference_wav=ref,
        control_instruction=None,
        preset_voice=None,
        speed=1.0,
        progress_cb=None,
        tier="paid",
        checkpoint_dir=ckpt,
        route=None,  # HF route after GPU reroute
    )

    assert prosody_called["n"] == 1
    assert out.is_file()
