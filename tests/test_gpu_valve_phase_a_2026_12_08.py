"""Phase A tests (2026-12-08 GPU routing resilience):
- A1: Abort event + slice-boundary DB terminal checks + early FAILED guard + deferred cleanup grace
- A2: Clone liveness guard in recover_stale_running_jobs + progress-aware deadline + inactivity watchdog
- A3: Cold-start wait accounting split + mid-job /health initializing cold allowance + MIN_QUEUE_LIMIT_S + gpu_job_summary
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import threading
import time
import wave
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.enums import JobStatus, JobType
from app.models.schema import Job, utc_now
from app.services import gpu_runpod as gpu_mod
from app.services import recovery as recovery_mod
from app.services import voxcpm_engine as vx_mod
from app.services.ledger import get_or_create_user
from app import worker as worker_mod


def _write_dummy_wav(path: Path, *, duration_s: float = 0.5, sr: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    nframes = max(1, int(duration_s * sr))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x00\x00" * nframes)
    return path


# ── A1: Abort event & RunPod / HF cancellation ──────────────────────────


def test_a1_runpod_run_slice_aborts_immediately_on_abort_event(monkeypatch):
    """When abort_event is set during IN_QUEUE polling, run_slice calls /cancel and raises cancelled."""
    cancel_calls: list[str] = []
    status_polls = {"n": 0}
    abort_evt = threading.Event()

    acct = gpu_mod.RunPodAccount(name="primary", api_key="k", endpoint_id="ep1")
    client = gpu_mod.RunPodClient(acct)

    monkeypatch.setattr(client, "submit", lambda payload, execution_timeout_s=None: "rp-abort-1")

    def _fake_poll(job_id: str):
        status_polls["n"] += 1
        abort_evt.set()
        return {"id": job_id, "status": "IN_QUEUE"}

    monkeypatch.setattr(client, "poll", _fake_poll)
    monkeypatch.setattr(client, "cancel", lambda jid: (cancel_calls.append(jid), True)[1])
    monkeypatch.setattr(
        client, "health", lambda: {"workers": {"ready": 1, "initializing": 0, "throttled": 0}}
    )
    monkeypatch.setattr(gpu_mod.time, "sleep", lambda _s: None)

    with pytest.raises(gpu_mod.GpuUnavailableError) as ei:
        client.run_slice(
            {"text": "hello"},
            queue_limit_s=90.0,
            abort_event=abort_evt,
        )

    assert ei.value.kind == "cancelled_by_caller"
    assert cancel_calls == ["rp-abort-1"]
    assert status_polls["n"] == 1


def test_a1_hf_synthesize_aborts_immediately_and_is_not_congestion(tmp_path):
    """Pre-set abort_event stops VoxCPMEngine.synthesize before any HF pair and raises VoxCPMAbortedError."""
    ref = _write_dummy_wav(tmp_path / "ref.wav")
    out = tmp_path / "out.wav"
    abort_evt = threading.Event()
    abort_evt.set()

    eng = vx_mod.VoxCPMEngine(hf_tokens=["hf_tok1"], spaces=["org/space1"])
    with pytest.raises(vx_mod.VoxCPMAbortedError) as ei:
        eng.synthesize(
            text="Hello world",
            output_wav=out,
            reference_wav=ref,
            abort_event=abort_evt,
        )

    assert not vx_mod.is_voxcpm_capacity_or_congestion_error(ei.value)
    assert not out.exists()


def test_a1_slice_boundary_terminal_check_stops_and_logs(tmp_path, caplog):
    """DB terminal status (FAILED) between slices stops at the next slice boundary and logs clone_worker_aborted."""
    ref = _write_dummy_wav(tmp_path / "ref.wav")
    out = tmp_path / "final.wav"
    ckpt = tmp_path / "ckpt"

    slices_called: list[int] = []

    class _FakeEngine:
        seed = 42
        pinned_space = None
        hf_tokens = ["hf_tok1"]

        def synthesize(self, *, text, output_wav, **_kw):
            slices_called.append(len(slices_called) + 1)
            _write_dummy_wav(Path(output_wav), duration_s=0.4)
            return Path(output_wav)

    long_text = " ".join(["This is a test sentence for session slicing."] * 75)

    def _term_check():
        return "FAILED" if len(slices_called) >= 1 else None

    with caplog.at_level(logging.WARNING, logger="app.worker"):
        with pytest.raises(worker_mod._CloneJobAbortedError) as ei:
            worker_mod._synthesize_voxcpm_voice_job(
                _FakeEngine(),
                job_id="job-term-1",
                text=long_text,
                output_wav=out,
                reference_wav=ref,
                control_instruction=None,
                preset_voice=None,
                speed=1.0,
                progress_cb=None,
                tier="paid",
                checkpoint_dir=ckpt,
                route="gpu",
                terminal_status_check=_term_check,
            )

    assert ei.value.db_status == "FAILED"
    assert len(slices_called) == 1
    assert not out.exists()
    assert any(
        "clone_worker_aborted" in rec.message
        and "job=job-term-1" in rec.message
        and "db_status=FAILED" in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_a1_complete_synthesized_voice_job_aborts_when_db_failed(
    db_session: AsyncSession, tmp_path, monkeypatch, caplog
):
    """Early FAILED guard in _complete_synthesized_voice_job prevents cloud sync/delivery/billing and cleans staged files."""
    monkeypatch.setattr(settings, "storage_root", tmp_path)

    user, _ = await get_or_create_user(db_session, telegram_id=99000111)
    job_id = "job-fail-guard-a1"
    job = Job(
        id=job_id,
        user_id=user.id,
        job_type=JobType.VOICE_CLONE.value,
        status=JobStatus.FAILED.value,
        error_message="Job timed out while processing (stale worker recovery).",
    )
    db_session.add(job)
    await db_session.commit()

    staged = tmp_path / "dp_refs" / job_id / "completed_output.wav"
    _write_dummy_wav(staged, duration_s=0.6)

    sync_called = {"n": 0}

    async def _fake_sync(_jid, _path):
        sync_called["n"] += 1
        return True

    monkeypatch.setattr(worker_mod, "sync_output_to_cloud", _fake_sync)

    with caplog.at_level(logging.WARNING, logger="app.worker"):
        completed_ok, completion_parked = await worker_mod._complete_synthesized_voice_job(
            session=db_session,
            job=job,
            bot=None,
            job_id=job_id,
            user_id=user.id,
            target_chat_id=None,
            target_msg_id=None,
            meta={
                "duration_seconds": 10,
                "staged_wav_path": str(staged),
                "out_filename": f"{job_id}.wav",
            },
            prior_dp_choice_state=None,
        )

    assert completed_ok is False
    assert completion_parked is False
    assert sync_called["n"] == 0
    assert not staged.exists()
    assert not (tmp_path / "outputs" / f"{job_id}_{job_id}.wav").exists()
    assert any(
        "clone_worker_aborted" in rec.message
        and f"job={job_id}" in rec.message
        and "db_status=FAILED" in rec.message
        for rec in caplog.records
    )


# ── A2: Clone liveness guard & progress-aware deadline ──────────────────


@pytest.mark.asyncio
async def test_a2_recover_stale_running_jobs_respects_clone_liveness(
    db_session: AsyncSession, tmp_path, monkeypatch
):
    """Alive clone job (active lease OR fresh dp_refs manifest) is skipped; truly dead job is recovered."""
    monkeypatch.setattr(settings, "storage_root", tmp_path)

    user, _ = await get_or_create_user(db_session, telegram_id=99000222)
    old_ts = utc_now() - timedelta(seconds=900)
    jid_lease = "clone-alive-lease-a2"
    jid_manifest = "clone-alive-manifest-a2"
    jid_dead = "clone-dead-a2"

    for jid in (jid_lease, jid_manifest, jid_dead):
        db_session.add(
            Job(
                id=jid,
                user_id=user.id,
                job_type=JobType.VOICE_CLONE.value,
                status=JobStatus.RUNNING.value,
                started_at=old_ts,
            )
        )
    await db_session.commit()

    # 1) Lease-alive job
    worker_mod.register_active_clone_job(jid_lease)

    # 2) Manifest-alive job (fresh mtime)
    m_fresh = tmp_path / "dp_refs" / jid_manifest / "manifest.json"
    m_fresh.parent.mkdir(parents=True, exist_ok=True)
    m_fresh.write_text(json.dumps({"completed_slices": 3}), encoding="utf-8")

    # 3) Dead job (stale manifest > 600s, no lease)
    m_stale = tmp_path / "dp_refs" / jid_dead / "manifest.json"
    m_stale.parent.mkdir(parents=True, exist_ok=True)
    m_stale.write_text(json.dumps({"completed_slices": 1}), encoding="utf-8")
    stale_epoch = time.time() - 900.0
    os.utime(m_stale, (stale_epoch, stale_epoch))

    try:
        recovered = await recovery_mod.recover_stale_running_jobs(
            db_session, stale_timeout_seconds=600
        )
        assert jid_dead in recovered
        assert jid_lease not in recovered
        assert jid_manifest not in recovered

        j_lease = await db_session.get(Job, jid_lease)
        j_manifest = await db_session.get(Job, jid_manifest)
        j_dead = await db_session.get(Job, jid_dead)
        assert j_lease.status == JobStatus.RUNNING.value
        assert j_manifest.status == JobStatus.RUNNING.value
        assert j_dead.status == JobStatus.FAILED.value
    finally:
        worker_mod.unregister_active_clone_job(jid_lease)


def test_a2_progress_aware_voice_job_deadline_scaling(monkeypatch):
    """Deadline scales as min(5400, max(1800, planned_slices * 150)) while preserving <1800 test overrides."""
    monkeypatch.setattr(worker_mod, "VOICE_JOB_DEADLINE_SECONDS", 1800)

    short_job = SimpleNamespace(job_type=JobType.VOICE_CLONE.value, input_text="hello world" * 10)
    assert worker_mod._compute_voice_job_deadline_seconds(short_job) == 1800.0

    med_text = " ".join(["Sentence for voice cloning progress test."] * 650)
    med_job = SimpleNamespace(job_type=JobType.VOICE_CLONE.value, input_text=med_text)
    med_deadline = worker_mod._compute_voice_job_deadline_seconds(med_job)
    assert 1800.0 < med_deadline <= 5400.0

    huge_text = " ".join(["Very long script sentence for ceiling check."] * 2500)
    huge_job = SimpleNamespace(job_type=JobType.VOICE_CLONE.value, input_text=huge_text)
    assert worker_mod._compute_voice_job_deadline_seconds(huge_job) == 5400.0

    monkeypatch.setattr(worker_mod, "VOICE_JOB_DEADLINE_SECONDS", 0.3)
    assert worker_mod._compute_voice_job_deadline_seconds(huge_job) == pytest.approx(0.3)


# ── A3: Cold-start accounting split & dynamic /health extension ─────────


def test_a3_cold_start_excluded_from_pure_queue_wait_and_valve_budget(monkeypatch):
    """Incident 0f681be5 worked numbers: delay=110.18, cold=84.94 -> pure=25.24, rem_valve=274.76."""
    monkeypatch.setattr(gpu_mod, "valve_wait_s", lambda: 300.0)
    monkeypatch.setattr(gpu_mod, "later_slice_queue_wait_s", lambda: 120.0)
    monkeypatch.setattr(gpu_mod, "cold_allowance_s", lambda: 300.0)
    monkeypatch.setattr(
        gpu_mod,
        "midjob_route_allowed",
        lambda _ctx: SimpleNamespace(allowed=True, reason="ok"),
    )

    eng = vx_mod.VoxCPMEngine(hf_tokens=["hf_t1"], spaces=["org/s1"])

    # Slice 1: cold worker w1 (delay=110.18, cold=84.94 -> pure=25.24)
    res1 = gpu_mod.SliceResult(
        output={"cold_start_s": 84.94, "worker_id": "w1", "duration_s": 22.0},
        job_id="rp1",
        delay_s=110.18,
        execution_s=18.0,
        queue_wait_s=110.18,
        status="COMPLETED",
    )
    eng._record_gpu_slice_metrics(res1)
    assert eng.gpu_pure_queue_wait_s_total == pytest.approx(25.24, abs=1e-3)
    assert eng.gpu_cold_start_s_total == pytest.approx(84.94, abs=1e-3)
    assert eng.gpu_cold_grants_used == 1

    # Slice 2 prep: valve remaining should be 300 - 25.24 = 274.76, NOT 300 - 110.18 = 189.82
    eng.gpu_slices_completed = 1
    ctx = {"claim_wait_s": 0.0}
    prep2 = eng._prepare_gpu_synthesis_inputs(
        reference_wav=None,
        control_instruction=None,
        preset_voice=None,
        prompt_text=None,
        eff_ref_only=False,
        tier="paid",
        gpu_route_ctx=ctx,
        gpu_slice_ordinal=2,
    )
    assert eng.gpu_last_rem_valve_s == pytest.approx(274.76, abs=0.1)
    assert prep2["queue_limit_s"] == pytest.approx(120.0, abs=1e-2)
    assert prep2["cold_allowance_cap_s"] == pytest.approx(300.0, abs=1e-2)

    # Slice 2 on SAME worker w1 repeating cold_start_s=84.94 -> deduplicated (attributed cold = 0)
    res2 = gpu_mod.SliceResult(
        output={"cold_start_s": 84.94, "worker_id": "w1", "duration_s": 20.0},
        job_id="rp2",
        delay_s=5.0,
        execution_s=15.0,
        queue_wait_s=5.0,
        status="COMPLETED",
    )
    eng._record_gpu_slice_metrics(res2)
    assert eng.gpu_pure_queue_wait_s_total == pytest.approx(30.24, abs=1e-3)
    assert eng.gpu_cold_grants_used == 1

    # Slice 3 on NEW cold worker w2 (midjob_cold_granted=True) -> 2nd cold grant consumed
    res3 = gpu_mod.SliceResult(
        output={"cold_start_s": 60.0, "worker_id": "w2", "duration_s": 20.0},
        job_id="rp3",
        delay_s=65.0,
        execution_s=15.0,
        queue_wait_s=65.0,
        status="COMPLETED",
        midjob_cold_granted=True,
    )
    eng._record_gpu_slice_metrics(res3)
    assert eng.gpu_pure_queue_wait_s_total == pytest.approx(35.24, abs=1e-3)
    assert eng.gpu_cold_grants_used == 2

    # Slice 4 prep: 2 cold grants already used -> cold_allowance_cap_s is None
    eng.gpu_slices_completed = 3
    prep4 = eng._prepare_gpu_synthesis_inputs(
        reference_wav=None,
        control_instruction=None,
        preset_voice=None,
        prompt_text=None,
        eff_ref_only=False,
        tier="paid",
        gpu_route_ctx=ctx,
        gpu_slice_ordinal=4,
    )
    assert prep4["cold_allowance_cap_s"] is None


def test_a3_min_queue_limit_floor_wired(monkeypatch):
    """When remaining valve wait is below MIN_QUEUE_LIMIT_S (15s), queue_limit_s clamps to 15.0."""
    monkeypatch.setattr(gpu_mod, "valve_wait_s", lambda: 300.0)
    monkeypatch.setattr(gpu_mod, "later_slice_queue_wait_s", lambda: 120.0)
    monkeypatch.setattr(
        gpu_mod,
        "midjob_route_allowed",
        lambda _ctx: SimpleNamespace(allowed=True, reason="ok"),
    )

    eng = vx_mod.VoxCPMEngine(hf_tokens=["hf_t1"], spaces=["org/s1"])
    eng.gpu_slices_completed = 1
    eng.gpu_pure_queue_wait_s_total = 297.0

    prep = eng._prepare_gpu_synthesis_inputs(
        reference_wav=None,
        control_instruction=None,
        preset_voice=None,
        prompt_text=None,
        eff_ref_only=False,
        tier="paid",
        gpu_route_ctx={"claim_wait_s": 0.0},
        gpu_slice_ordinal=2,
    )
    assert prep["queue_limit_s"] == pytest.approx(gpu_mod.MIN_QUEUE_LIMIT_S, abs=1e-3)


def test_a3_run_slice_dynamic_cold_extension_on_initializing_worker(tmp_path, monkeypatch):
    """During IN_QUEUE on a later slice, /health reporting initializing>0 extends effective_q_limit to cold_allowance_cap_s."""
    ref = _write_dummy_wav(tmp_path / "ref.wav")
    b64_wav = base64.b64encode(ref.read_bytes()).decode("ascii")

    clock = {"t": 1000.0}
    polls = {"n": 0}

    def _fake_monotonic():
        return clock["t"]

    def _fake_sleep(_s):
        clock["t"] += 40.0

    acct = gpu_mod.RunPodAccount(name="primary", api_key="k", endpoint_id="ep1")
    client = gpu_mod.RunPodClient(acct)
    client._mono = _fake_monotonic
    client._sleep = _fake_sleep
    monkeypatch.setattr(client, "submit", lambda payload, execution_timeout_s=None: "rp-cold-ext")
    monkeypatch.setattr(
        client,
        "health",
        lambda: {"workers": {"ready": 0, "idle": 0, "running": 0, "initializing": 1, "throttled": 0}},
    )

    def _fake_poll(job_id: str):
        polls["n"] += 1
        if polls["n"] <= 3:
            return {"id": job_id, "status": "IN_QUEUE"}
        return {
            "id": job_id,
            "status": "COMPLETED",
            "delayTime": 120000,
            "executionTime": 15000,
            "workerId": "w-cold-2",
            "output": {
                "audio_b64": b64_wav,
                "duration_s": 0.5,
                "cold_start_s": 95.0,
            },
        }

    monkeypatch.setattr(client, "poll", _fake_poll)

    res = client.run_slice(
        {"text": "hello"},
        queue_limit_s=90.0,
        cold_allowance_cap_s=300.0,
    )

    assert res.midjob_cold_granted is True
    assert res.last_health_init == 1
    assert res.queue_limit_s == pytest.approx(300.0)
    assert res.output["cold_start_s"] == pytest.approx(95.0)
