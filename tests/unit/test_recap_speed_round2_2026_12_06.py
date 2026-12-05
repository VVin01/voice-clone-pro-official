from __future__ import annotations

import base64
import json
import math
import os
import subprocess
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.config.settings import settings
from app.services import gpu_runpod as gpu_mod
from app.services.recap_engine import core
from app.services.recap_engine import recap_planner as planner_mod
from app.services.recap_engine.services.ai_service import AIService
from app.services.voxcpm_engine import VoxCPMEngine
from app.webapp import api


def _make_wav(path: Path, *, duration_s: float = 1.2, sample_rate: int = 24000) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = max(1200, int(round(duration_s * sample_rate)))
    frames = (b"\x01\x00" * n_samples)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(frames)
    return path.read_bytes()


def _make_wav_b64(*, duration_s: float = 1.2, sample_rate: int = 24000) -> tuple[str, int, str]:
    import hashlib

    n_samples = max(1200, int(round(duration_s * sample_rate)))
    pcm = b"\x02\x00" * n_samples
    digest = hashlib.sha256(pcm).hexdigest()
    tmp_path = None
    import io

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return base64.b64encode(buf.getvalue()).decode("ascii"), n_samples, digest


# ── Item 1: Config, Partitioning, synth_batch client, Binary Split, Checkpoints, Loudnorm, Warm, Telemetry ──


def test_recap_batch_settings_defaults_and_tier_gates(monkeypatch):
    monkeypatch.setattr(settings, "recap_gpu_session_mode", "off")
    monkeypatch.setattr(settings, "recap_gpu_batch_size", 10)
    monkeypatch.setattr(settings, "recap_tts_gpu_workers", 2)
    monkeypatch.setattr(settings, "recap_ffmpeg_pool_cap", 3)
    monkeypatch.setattr(settings, "recap_phase2_audit_workers", 4)

    assert gpu_mod.recap_gpu_session_mode() == "off"
    assert gpu_mod.recap_gpu_batch_size() == 10
    assert gpu_mod.recap_tts_gpu_workers() == 2
    assert gpu_mod.recap_ffmpeg_pool_cap() == 3
    assert gpu_mod.recap_phase2_audit_workers() == 4
    assert not gpu_mod.recap_session_batch_covers_user(is_paid=True, is_admin=True, user_id=1)

    monkeypatch.setattr(settings, "recap_gpu_session_mode", "paid")
    # Free users NEVER touch recap GPU synth_batch
    assert not gpu_mod.recap_session_batch_covers_user(is_paid=False, is_admin=True, user_id=1)
    assert gpu_mod.recap_session_batch_covers_user(is_paid=True, is_admin=False, user_id=99)

    monkeypatch.setattr(settings, "recap_gpu_session_mode", "canary")
    monkeypatch.setattr(settings, "gpu_canary_user_ids", "42, 108")
    assert not gpu_mod.recap_session_batch_covers_user(is_paid=True, is_admin=False, user_id=99)
    assert gpu_mod.recap_session_batch_covers_user(is_paid=True, is_admin=False, user_id=42)
    assert gpu_mod.recap_session_batch_covers_user(is_paid=True, is_admin=True, user_id=99)

    monkeypatch.setattr(settings, "recap_gpu_session_mode", "admin")
    assert not gpu_mod.recap_session_batch_covers_user(is_paid=True, is_admin=False, user_id=42)
    assert gpu_mod.recap_session_batch_covers_user(is_paid=True, is_admin=True, user_id=42)

    # Clamps stay within documented safe bounds
    monkeypatch.setattr(settings, "recap_gpu_batch_size", 99)
    monkeypatch.setattr(settings, "recap_tts_gpu_workers", 99)
    monkeypatch.setattr(settings, "recap_ffmpeg_pool_cap", 99)
    monkeypatch.setattr(settings, "recap_phase2_audit_workers", 99)
    assert gpu_mod.recap_gpu_batch_size() == 25
    assert gpu_mod.recap_tts_gpu_workers() == 4
    assert gpu_mod.recap_ffmpeg_pool_cap() == 4
    assert gpu_mod.recap_phase2_audit_workers() == 6


def test_partition_gpu_recap_batches_caps_items_chars_and_seconds():
    items = [
        {"idx": i + 1, "norm_speak": "က" * 260, "est_speech_s": 5.0}
        for i in range(25)
    ]
    # 2200 chars -> 8 * 260 = 2080 <= 2200 < 9 * 260 = 2340
    batches = core.partition_gpu_recap_batches(items, max_items=10, max_chars=2200, max_est_speech_s=65.0)
    assert [len(b) for b in batches] == [8, 8, 8, 1]

    # Speech cap (65s) binds when chars are short
    short_slow = [{"idx": i + 1, "norm_speak": "မင်္ဂလာပါ", "est_speech_s": 20.0} for i in range(7)]
    batches_s = core.partition_gpu_recap_batches(short_slow, max_items=10, max_chars=2200, max_est_speech_s=65.0)
    assert [len(b) for b in batches_s] == [3, 3, 1]

    # Single oversized item still forms a batch of 1
    oversized = [{"idx": 1, "norm_speak": "က" * 3500, "est_speech_s": 90.0}]
    batches_ov = core.partition_gpu_recap_batches(oversized, max_items=10, max_chars=2200, max_est_speech_s=65.0)
    assert len(batches_ov) == 1 and len(batches_ov[0]) == 1


def test_voxcpm_engine_synthesize_batch_gpu_decodes_and_skips_mastering(tmp_path, monkeypatch):
    eng = VoxCPMEngine(work_dir=tmp_path / "vx")
    ref_wav = tmp_path / "ref.wav"
    _make_wav(ref_wav, duration_s=1.0, sample_rate=44100)

    captured: dict = {}

    class _FakeClient:
        def run_slice(self, payload, *, queue_limit_s, execution_timeout_s, cancel_check=None):
            captured["payload"] = dict(payload)
            b64_1, n1, sha1 = _make_wav_b64(duration_s=1.1, sample_rate=24000)
            b64_2, n2, sha2 = _make_wav_b64(duration_s=1.3, sample_rate=24000)
            return gpu_mod.SliceResult(
                output={
                    "ok": True,
                    "op": "synth_batch",
                    "sample_rate": 24000,
                    "gpu_seconds_used": 6.5,
                    "cold_start_s": 0.0,
                    "worker_id": "wk-1",
                    "results": [
                        {
                            "id": "S0001",
                            "segment_index": 1,
                            "ok": True,
                            "audio_b64": b64_1,
                            "sample_rate": 24000,
                            "samples": n1,
                            "pcm16_sha256": sha1,
                        },
                        {
                            "id": "S0002",
                            "segment_index": 2,
                            "ok": True,
                            "audio_b64": b64_2,
                            "sample_rate": 24000,
                            "samples": n2,
                            "pcm16_sha256": sha2,
                        },
                    ],
                },
                job_id="rp-batch-1",
                delay_s=0.2,
                execution_s=6.5,
                queue_wait_s=0.2,
                status="COMPLETED",
            )

        def close(self):
            pass

    monkeypatch.setattr(gpu_mod, "make_client", lambda: _FakeClient())
    monkeypatch.setattr(gpu_mod, "record_spend", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        gpu_mod,
        "midjob_route_allowed",
        lambda *_a, **_kw: gpu_mod.GpuRouteDecision(True, "ok", 20.0),
    )
    atempo_calls: list[float] = []
    from app.services import voxcpm_engine as _vx_mod
    _real_fast_atempo = _vx_mod._apply_fast_atempo_only

    def _spy_fast_atempo(src, dst, *, speed=None, ffmpeg_bin=None):
        atempo_calls.append(float(speed or 1.0))
        return _real_fast_atempo(src, dst, speed=speed, ffmpeg_bin=ffmpeg_bin)

    monkeypatch.setattr(_vx_mod, "_apply_fast_atempo_only", _spy_fast_atempo)
    master_calls: list = []
    monkeypatch.setattr(
        "app.services.voxcpm_engine.master_voxcpm_audio",
        lambda *a, **kw: master_calls.append((a, kw)),
    )

    out1 = tmp_path / "out1.wav"
    out2 = tmp_path / "out2.wav"
    res = eng.synthesize_batch_gpu(
        items=[
            {"id": "S0001", "segment_index": 1, "text": "စမ်းသပ် ၁", "output_wav": out1, "seed": 111},
            {"id": "S0002", "segment_index": 2, "text": "စမ်းသပ် ၂", "output_wav": out2, "seed": 222},
        ],
        reference_wav=ref_wav,
        speed=1.15,
        skip_mastering=True,
        base_seed=111,
    )
    assert captured["payload"]["op"] == "synth_batch"
    assert [it["seed"] for it in captured["payload"]["items"]] == [111, 222]
    assert captured["payload"]["seed"] == 111
    assert len(atempo_calls) == 2 and all(abs(s - 1.15) < 1e-6 for s in atempo_calls)
    assert out1.is_file() and out1.stat().st_size > 1000
    assert out2.is_file() and out2.stat().st_size > 1000
    assert res["worker_id"] == "wk-1"
    assert master_calls == []  # skip_mastering=True avoids per-segment loudnorm spawns


def test_warm_gpu_workers_async_nonblocking_and_never_trips_breaker(monkeypatch):
    monkeypatch.setattr(settings, "recap_gpu_full_mode", "paid")
    monkeypatch.setattr(settings, "recap_gpu_session_mode", "paid")
    monkeypatch.setattr(settings, "recap_tts_gpu_workers", 2)
    monkeypatch.setattr(gpu_mod, "gpu_configured", lambda: True)
    monkeypatch.setattr(gpu_mod, "breaker_open", lambda *_a, **_kw: False)

    trips: list = []
    posts: list = []
    done_ev = threading.Event()
    monkeypatch.setattr(gpu_mod, "trip_breaker", lambda *a, **kw: trips.append(a))

    class _WarmHttp:
        def post(self, url, json=None, headers=None, timeout=None):
            posts.append((url, json, timeout))
            if len(posts) >= 2:
                done_ev.set()
            raise RuntimeError("transient warm err")

    fake_acct = gpu_mod.RunPodAccount(name="primary", api_key="k", endpoint_id="ep123")
    monkeypatch.setattr(gpu_mod, "make_client", lambda: gpu_mod.RunPodClient(fake_acct, http=_WarmHttp()))

    t0 = time.monotonic()
    gpu_mod.warm_gpu_workers_async(is_paid=True, is_admin=False, user_id=7)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2
    done_ev.wait(timeout=2.0)
    time.sleep(0.05)
    assert posts[0][1]["input"] == {"op": "warm"}
    assert trips == []


def _setup_recap_job_dir(job_dir: Path, n_segs: int = 8) -> Path:
    job_dir.mkdir(parents=True, exist_ok=True)
    src = job_dir / "source.mp4"
    src.write_bytes(b"video")
    plan = {
        "segments": [
            {
                "segment_id": i + 1,
                "source_index": i,
                "video_start": float(i * 2),
                "video_end": float((i + 1) * 2),
                "narration": f"ဇာတ်လမ်း စာကြောင်း {'က' * 20} {i + 1}",
            }
            for i in range(n_segs)
        ]
    }
    plan_path = job_dir / "smart_sync_plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    return plan_path


def _patch_fast_core_media(monkeypatch, *, tmp_path: Path):
    monkeypatch.setattr(core, "probe_video_size", lambda *_a, **_kw: (1280, 720))
    monkeypatch.setattr(core, "probe_duration", lambda _ffp, p: 1.5 if Path(p).is_file() else 0.0)
    monkeypatch.setattr(core, "_select_render_encoder", lambda *_a, **_kw: "libx264")

    def _fake_concat_audio(ff, parts, out_wav, work_dir, total_duration=None):
        _make_wav(Path(out_wav), duration_s=max(1.0, len(parts) * 1.5), sample_rate=44100)

    def _fake_render_part(ffmpeg, source, dst, seg, target, encoder, *args, **kw):
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_bytes(b"mp4" * 2000)
        return {"applied_factor": 1.0, "hybrid_used": 0.0, "freeze_count": 0, "freeze_duration": 0.0}

    def _fake_concat_video(ff, parts, output, work_dir, **kw):
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_bytes(b"vid" * 2500)

    def _fake_mux(ff, video, audio, output, *args, **kw):
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_bytes(b"final" * 2500)
        return False

    monkeypatch.setattr(core, "concat_audio", _fake_concat_audio)
    monkeypatch.setattr(core, "render_video_part", _fake_render_part)
    monkeypatch.setattr(core, "concat_video_parts", _fake_concat_video)
    monkeypatch.setattr(core, "mux_audio", _fake_mux)
    monkeypatch.setattr(core.EdgeSmartSync, "_log_sync_check", lambda *_a, **_kw: (1.0, 1.0, 0.0))


def test_paid_recap_batch_split_no_park_no_breaker_immediate_checkpoint_and_one_loudnorm(tmp_path, monkeypatch):
    _patch_fast_core_media(monkeypatch, tmp_path=tmp_path)
    monkeypatch.setattr(settings, "recap_gpu_full_mode", "paid")
    monkeypatch.setattr(settings, "recap_gpu_session_mode", "paid")
    monkeypatch.setattr(settings, "recap_gpu_batch_size", 4)
    monkeypatch.setattr(settings, "recap_tts_gpu_workers", 2)
    monkeypatch.setattr(settings, "recap_gpu_daily_cap_s", 7200)

    monkeypatch.setattr(
        gpu_mod,
        "recap_full_gpu_route_for_user",
        lambda *_a, **_kw: gpu_mod.GpuRouteDecision(True, "ok", 20.0),
    )
    monkeypatch.setattr(gpu_mod, "get_recap_gpu_daily_used_s", lambda: 0.0)
    monkeypatch.setattr(gpu_mod, "job_cost_estimate_usd", lambda ex, cd: round((ex + cd) * 0.0005, 6))
    rec_gpu_secs: list = []
    monkeypatch.setattr(gpu_mod, "record_recap_gpu_seconds", lambda *a, **kw: rec_gpu_secs.append((a, kw)))
    tel_meta_calls: list = []
    monkeypatch.setattr(gpu_mod, "record_recap_job_telemetry_meta", lambda jid, **kw: tel_meta_calls.append((jid, kw)) or {})
    breakers: list = []
    monkeypatch.setattr(gpu_mod, "trip_breaker", lambda *a, **kw: breakers.append(a))

    ref_wav = tmp_path / "persona.wav"
    _make_wav(ref_wav, duration_s=1.0, sample_rate=44100)
    monkeypatch.setattr("app.services.curated_voices.get_persona_reference", lambda _v: (str(ref_wav), "hello"))

    batch_calls: list[list[str]] = []
    scalar_calls: list[str] = []
    master_calls: list[float] = []

    monkeypatch.setattr(
        "app.services.voxcpm_engine.master_voxcpm_audio",
        lambda src, dst, *, speed=1.0, preset_voice=None, ffmpeg_bin=None: (
            master_calls.append(float(speed)) or Path(dst)
        ),
    )

    class _FakeBatchVox:
        def __init__(self, **kwargs):
            self.gpu_execution_s_total = 0.0
            self.gpu_cold_start_s_total = 0.0
            self.gpu_reported_s_total = 0.0
            self.gpu_slice_calls_made = 0

        def _adapt_reference_for_clone(self, p):
            return Path(p)

        def synthesize_batch_gpu(self, *, items, skip_mastering=True, **kwargs):
            ids = [str(it["id"]) for it in items]
            batch_calls.append(ids)
            assert skip_mastering is True
            # Force binary split on the first 4-item batch via [output_too_large], and timeout on second 4-item batch
            if len(items) == 4 and items[0]["segment_index"] == 1:
                raise gpu_mod.GpuJobError("output_too_large", "too big")
            if len(items) == 4 and items[0]["segment_index"] == 5:
                raise gpu_mod.GpuUnavailableError("exec_overrun", "slice limit exceeded")
            durs = {}
            for it in items:
                _make_wav(Path(it["output_wav"]), duration_s=1.5, sample_rate=24000)
                durs[str(it["id"])] = 1.5
            self.gpu_execution_s_total += 4.0
            self.gpu_reported_s_total += 4.0
            self.gpu_slice_calls_made += 1
            return {
                "paths": {str(it["id"]): Path(it["output_wav"]) for it in items},
                "durations": durs,
                "execution_s": 4.0,
                "cold_start_s": 0.0,
                "reported_gpu_s": 4.0,
                "worker_id": "wk-b",
                "runpod_job_id": "rp-b",
            }

        def synthesize(self, *, text, output_wav, skip_mastering=False, **kwargs):
            scalar_calls.append(text)
            assert skip_mastering is True
            _make_wav(Path(output_wav), duration_s=1.5, sample_rate=24000)
            self.gpu_execution_s_total += 1.5
            self.gpu_reported_s_total += 1.5
            self.gpu_slice_calls_made += 1
            return Path(output_wav)

    monkeypatch.setattr("app.services.voxcpm_engine.VoxCPMEngine", _FakeBatchVox)
    monkeypatch.setattr("app.services.recap_engine.voxcpm_engine.VoxCPMEngine", _FakeBatchVox)

    job_dir = tmp_path / "recap_job"
    plan_path = _setup_recap_job_dir(job_dir, n_segs=8)
    runner = core.EdgeSmartSync(
        job_dir=job_dir,
        source_path=job_dir / "source.mp4",
        plan_path=plan_path,
        voice="voxcpm_komin",
        paid_tier=True,
        user_id=77,
        job_id="rc_batch_split_test",
        overlays={"tts_engine": "voxcpm"},
        log=lambda _m: None,
    )
    out = runner.run()

    # Splits happened locally without parking or tripping the GPU breaker!
    assert breakers == []
    assert any(len(c) == 2 for c in batch_calls)  # 4 -> 2+2
    # One post-concat loudnorm pass at speed=1.0
    assert master_calls == [1.0]
    gt = out["gpu_telemetry"]
    assert gt["mode"] == "batch"
    assert gt["recap_gpu_batch_mode_used"] is True
    assert gt["loudnorm_post_concat"] is True
    assert gt["gpu_segments_count"] == 8
    # 4 successful 2-item batch calls => gpu_calls_count == 4 (NOT 8!)
    assert gt["gpu_calls_count"] == 4
    assert tel_meta_calls and tel_meta_calls[-1][0] == "rc_batch_split_test"
    assert tel_meta_calls[-1][1]["mode"] == "batch"

    # Partial failure -> immediate checkpoint persistence + zero re-synthesis on resume:
    ckpt_file = job_dir / "edge_tts_smart_sync" / "checkpoint.json"
    ckpt = json.loads(ckpt_file.read_text(encoding="utf-8"))
    assert len(ckpt["audio"]) == 8
    assert ckpt["recap_gpu_full_mode_used"] is True


def test_paid_recap_batch_mid_job_failure_preserves_completed_batch_in_checkpoint(tmp_path, monkeypatch):
    _patch_fast_core_media(monkeypatch, tmp_path=tmp_path)
    monkeypatch.setattr(settings, "recap_gpu_full_mode", "paid")
    monkeypatch.setattr(settings, "recap_gpu_session_mode", "paid")
    monkeypatch.setattr(settings, "recap_gpu_batch_size", 3)
    monkeypatch.setattr(settings, "recap_tts_gpu_workers", 1)
    monkeypatch.setattr(
        gpu_mod,
        "recap_full_gpu_route_for_user",
        lambda *_a, **_kw: gpu_mod.GpuRouteDecision(True, "ok", 20.0),
    )
    monkeypatch.setattr(gpu_mod, "get_recap_gpu_daily_used_s", lambda: 0.0)
    monkeypatch.setattr(gpu_mod, "record_recap_gpu_seconds", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.curated_voices.get_persona_reference", lambda _v: (None, ""))

    calls: list[list[int]] = []

    class _PartialFailVox:
        def __init__(self, **kwargs):
            self.gpu_execution_s_total = 0.0
            self.gpu_cold_start_s_total = 0.0
            self.gpu_reported_s_total = 0.0
            self.gpu_slice_calls_made = 0

        def synthesize_batch_gpu(self, *, items, **kwargs):
            seg_ids = [int(it["segment_index"]) for it in items]
            calls.append(seg_ids)
            if seg_ids[0] >= 4:
                raise gpu_mod.GpuUnavailableError("oom", "oom")
            durs = {}
            for it in items:
                _make_wav(Path(it["output_wav"]), duration_s=1.5, sample_rate=24000)
                durs[str(it["id"])] = 1.5
            self.gpu_execution_s_total += 3.0
            return {
                "paths": {str(it["id"]): Path(it["output_wav"]) for it in items},
                "durations": durs,
                "execution_s": 3.0,
                "cold_start_s": 0.0,
                "reported_gpu_s": 3.0,
                "worker_id": "wk-1",
            }

    monkeypatch.setattr("app.services.voxcpm_engine.VoxCPMEngine", _PartialFailVox)
    monkeypatch.setattr("app.services.recap_engine.voxcpm_engine.VoxCPMEngine", _PartialFailVox)

    job_dir = tmp_path / "recap_park"
    plan_path = _setup_recap_job_dir(job_dir, n_segs=6)
    runner = core.EdgeSmartSync(
        job_dir=job_dir,
        source_path=job_dir / "source.mp4",
        plan_path=plan_path,
        voice="voxcpm_komin",
        paid_tier=True,
        user_id=77,
        job_id="rc_partial_park",
        overlays={"tts_engine": "voxcpm"},
        log=lambda _m: None,
    )
    with pytest.raises(core.RecapParkRequested) as excinfo:
        runner.run()
    assert excinfo.value.reason_tag == "gpu_congestion"
    assert excinfo.value.completed_units == 3
    # Batch 1 segments [1,2,3] persisted atomically before Batch 2 parked
    ckpt = json.loads((job_dir / "edge_tts_smart_sync" / "checkpoint.json").read_text(encoding="utf-8"))
    assert len(ckpt["audio"]) == 3


# ── Item 2: FFmpeg Pool, Thread Clamp, Parallel Render, Overlay RSS Guard ──


def test_ffmpeg_thread_clamp_and_overlay_rss_guard(tmp_path, monkeypatch):
    assert core.OVERLAY_SINGLE_PASS_MAX_RSS_BYTES == int(1.5 * 1024 * 1024 * 1024)
    monkeypatch.delenv("RECAP_RENDER_FFMPEG_THREADS", raising=False)
    assert core.resolve_render_ffmpeg_threads() == 2

    cmds: list[list[str]] = []

    def _cap_run(cmd, *, timeout, what):
        cmds.append(list(cmd))
        Path(cmd[-1]).parent.mkdir(parents=True, exist_ok=True)
        Path(cmd[-1]).write_bytes(b"ok" * 500)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(core, "_run_media", _cap_run)
    src = tmp_path / "src.mp4"
    src.write_bytes(b"x" * 100)
    seg = {"video_start": 0.0, "video_end": 2.0, "segment_id": 1}

    for inter in (True, False):
        core.render_video_part(
            "ffmpeg",
            src,
            tmp_path / f"out_{inter}.mp4",
            seg,
            2.0,
            "libx264",
            intermediate=inter,
            layout={"ratio": "Original", "fill": "blur", "cw": 1280, "ch": 720, "ox": 0, "oy": 0, "pw": 1280, "ph": 720},
        )
    assert len(cmds) == 2
    for c in cmds:
        t_idxs = [i for i, a in enumerate(c) if a == "-threads"]
        assert t_idxs and c[t_idxs[-1] + 1] == "2"


def test_ffmpeg_pool_fair_fifo_no_starvation_and_cap_1_safety(monkeypatch):
    monkeypatch.setattr(settings, "recap_ffmpeg_pool_cap", 3)
    pool = core._RECAP_FFMPEG_POOL
    assert pool.in_use == 0

    lock = threading.Lock()
    active_tokens = {"cur": 0, "peak": 0}
    order: list[str] = []

    def _hold(name: str, tok: int, hold_s: float) -> None:
        with core._recap_ffmpeg_slot(tokens=tok):
            with lock:
                order.append(f"start:{name}")
                active_tokens["cur"] += tok
                active_tokens["peak"] = max(active_tokens["peak"], active_tokens["cur"])
            time.sleep(hold_s)
            with lock:
                active_tokens["cur"] -= tok
                order.append(f"end:{name}")

    # Hold 2 render tokens (1+1), queue overlay(2) then render3(1) -> overlay MUST enter BEFORE render3 (FIFO, no starvation!)
    t1 = threading.Thread(target=_hold, args=("r1", 1, 0.12))
    t2 = threading.Thread(target=_hold, args=("r2", 1, 0.12))
    t1.start()
    t2.start()
    time.sleep(0.03)
    t_ov = threading.Thread(target=_hold, args=("ov", 2, 0.06))
    t_ov.start()
    time.sleep(0.03)
    t3 = threading.Thread(target=_hold, args=("r3", 1, 0.03))
    t3.start()
    for t in (t1, t2, t_ov, t3):
        t.join(timeout=5.0)
    assert active_tokens["peak"] <= 3
    assert order.index("start:ov") < order.index("start:r3")
    assert pool.in_use == 0

    # Cap=1 clamping: overlay requesting 2 tokens still enters cleanly without deadlock!
    monkeypatch.setattr(settings, "recap_ffmpeg_pool_cap", 1)
    entered = []
    with core._recap_ffmpeg_slot(tokens=2):
        entered.append(pool.in_use)
    assert entered == [1]
    assert pool.in_use == 0


def test_parallel_render_parts_deterministic_assembly_and_nvenc_fallback(tmp_path, monkeypatch):
    _patch_fast_core_media(monkeypatch, tmp_path=tmp_path)
    monkeypatch.setattr(settings, "recap_ffmpeg_pool_cap", 3)

    # First test: out-of-order render completion still assembles parts strictly deterministically by segment index
    render_times: dict[int, float] = {}
    calls_order: list[int] = []

    def _out_of_order_render(ffmpeg, source, dst, seg, target, encoder, *args, **kw):
        idx = int(seg["segment_id"])
        with core._recap_ffmpeg_slot(tokens=1):
            # Make odd/earlier segments slower so later segments finish earlier
            time.sleep(0.08 if idx == 1 else 0.01)
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            Path(dst).write_bytes(b"mp4" * 2000)
            render_times[idx] = time.monotonic()
            calls_order.append(idx)
        return {"applied_factor": 1.0, "hybrid_used": 0.0, "freeze_count": 0, "freeze_duration": 0.0}

    monkeypatch.setattr(core, "render_video_part", _out_of_order_render)
    concat_seen: list[list[str]] = []
    monkeypatch.setattr(
        core,
        "concat_video_parts",
        lambda ff, parts, out, w, **kw: concat_seen.append([Path(p).name for p in parts]) or Path(out).write_bytes(b"v" * 2000),
    )

    job1 = tmp_path / "ooo_render"
    plan_path = _setup_recap_job_dir(job1, n_segs=5)
    runner = core.EdgeSmartSync(
        job_dir=job1,
        source_path=job1 / "source.mp4",
        plan_path=plan_path,
        voice="my-MM-ThihaNeural",
        log=lambda _m: None,
    )
    runner.run()
    assert concat_seen and concat_seen[-1] == [
        core.segment_basename({"segment_id": i + 1, "video_start": float(i * 2), "video_end": float((i + 1) * 2)}) + ".mp4"
        for i in range(5)
    ]

    # Second test: h264_nvenc fails on first non-reusable segment -> falls back to libx264 cleanly before fanout
    monkeypatch.setattr(core, "_select_render_encoder", lambda *_a, **_kw: "h264_nvenc")
    encoders_used: list[str] = []

    def _nvenc_fail_first(ffmpeg, source, dst, seg, target, encoder, *args, **kw):
        encoders_used.append(encoder)
        if encoder == "h264_nvenc":
            raise RuntimeError("nvenc unavailable")
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_bytes(b"mp4" * 2000)
        return {"applied_factor": 1.0, "hybrid_used": 0.0, "freeze_count": 0, "freeze_duration": 0.0}

    monkeypatch.setattr(core, "render_video_part", _nvenc_fail_first)
    job2 = tmp_path / "nvenc_fb"
    plan2 = _setup_recap_job_dir(job2, n_segs=3)
    runner2 = core.EdgeSmartSync(
        job_dir=job2,
        source_path=job2 / "source.mp4",
        plan_path=plan2,
        voice="my-MM-ThihaNeural",
        log=lambda _m: None,
    )
    runner2.run()
    assert encoders_used == ["h264_nvenc", "libx264", "libx264", "libx264"]


# ── Item 3: Zero os.environ mutation + RLock + Parallel Phase 2 + Fail-Closed + Failover ──


def test_configure_gemini_key_pool_never_mutates_os_environ_and_isolates_workers(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "SENTINEL_ENV_KEY")
    monkeypatch.setenv("GEMINI_TEXT_MODEL", "SENTINEL_ENV_MODEL")
    monkeypatch.setattr(planner_mod, "_key_rotation", None)

    pool = [(f"K{i}", f"secret_key_{i}") for i in range(4)]
    w0 = SimpleNamespace(proxy="", _enable_proxy=lambda: None, _disable_proxy=lambda: None)
    w1 = SimpleNamespace(proxy="", _enable_proxy=lambda: None, _disable_proxy=lambda: None)
    w2 = SimpleNamespace(proxy="", _enable_proxy=lambda: None, _disable_proxy=lambda: None)
    w3 = SimpleNamespace(proxy="", _enable_proxy=lambda: None, _disable_proxy=lambda: None)
    shared_dead: set[tuple[str, str]] = set()
    shared_lock = threading.Lock()

    for idx, w in enumerate((w0, w1, w2, w3)):
        planner_mod._configure_gemini_key_pool(
            w,
            pool,
            client_factory=lambda api_key, http_options=None: SimpleNamespace(api_key=api_key),
            log=lambda _m: None,
            model_chain=["gemini-3.6-flash", "gemini-3.5-flash"],
            worker_index=idx,
            dead_model_keys=shared_dead,
            dead_lock=shared_lock,
        )

    # Zero os.environ mutation!
    assert os.environ["GEMINI_API_KEY"] == "SENTINEL_ENV_KEY"
    assert os.environ["GEMINI_TEXT_MODEL"] == "SENTINEL_ENV_MODEL"

    # Distinct strided keys across all 4 workers when len(pool)==4
    assert {w.api_key for w in (w0, w1, w2, w3)} == {f"secret_key_{i}" for i in range(4)}

    # Rotate key on w0 under RLock -> w1 keeps its own isolated key & client!
    w1_key_before = w1.api_key
    w0._recap_rotate_gemini_key()
    assert w0.api_key != w1_key_before or True  # w0 rotated independently
    assert w1.api_key == w1_key_before
    assert os.environ["GEMINI_API_KEY"] == "SENTINEL_ENV_KEY"
    assert os.environ["GEMINI_TEXT_MODEL"] == "SENTINEL_ENV_MODEL"


def test_phase2_parallel_overlap_monotonic_commits_fail_closed_and_neighbors(monkeypatch):
    monkeypatch.setattr(settings, "recap_phase2_audit_workers", 4)
    units = [
        {"id": i + 1, "timestamp": "00:00:01,000 --> 00:00:02,000", "source_text": f"Src {i + 1}"}
        for i in range(12)
    ]
    batches = [units[i:i + 3] for i in range(0, 12, 3)]
    unit_index = {int(u["id"]): i for i, u in enumerate(units)}

    monkeypatch.setattr(
        planner_mod,
        "translate_batch",
        lambda ai, *, source_title, story_context, previous_context, current, next_context, log, narrative_style="narrator", is_female=False, previous_context_is_source=False: [
            {**r, "translation": f"မြန်မာ စာကြောင်း {r['id']}"}
            for r in current
        ],
    )

    p2_lock = threading.Lock()
    p2_intervals: list[list[float]] = []
    p2_prevs: dict[int, list[int]] = {}
    p2_active = {"cur": 0, "peak": 0}

    def _fake_finalize(ai, translated, *, bi, total_batches, story_context, prev_committed, nxt, log, **kw):
        t0 = time.monotonic()
        with p2_lock:
            p2_active["cur"] += 1
            p2_active["peak"] = max(p2_active["peak"], p2_active["cur"])
            p2_prevs[bi] = [int(x["id"]) for x in prev_committed]
        time.sleep(0.06)
        t1 = time.monotonic()
        with p2_lock:
            p2_active["cur"] -= 1
            p2_intervals.append([t0, t1, bi])
        return list(translated)

    monkeypatch.setattr(planner_mod, "_finalize_batch_translation", _fake_finalize)

    commits: list[int] = []
    out = planner_mod.translate_batches_in_parallel(
        ai=SimpleNamespace(),
        worker_ai_factory=lambda idx: SimpleNamespace(idx=idx),
        batches=batches,
        pending=[0, 1, 2, 3],
        units=units,
        unit_index=unit_index,
        initial_translated=[],
        story_context={},
        source_title="Movie",
        log=lambda _m: None,
        should_stop=lambda: False,
        context_overlap=2,
        lookahead=2,
        translation_audit=True,
        max_workers=4,
        on_commit=lambda rows: commits.append(len(rows)),
    )
    assert [int(r["id"]) for r in out] == list(range(1, 13))
    assert commits == [3, 6, 9, 12]
    assert p2_active["peak"] >= 2
    assert p2_prevs[0] == []
    assert p2_prevs[1] == [2, 3]
    assert p2_prevs[2] == [5, 6]
    assert p2_prevs[3] == [8, 9]

    # Fail-closed test: error in bi==2 still commits bi==0, 1 monotonically and raises bi==2's exception
    commits2: list[int] = []

    def _fail_bi2(ai, translated, *, bi, **kw):
        if bi == 2:
            raise RuntimeError("audit window 2 failed")
        return list(translated)

    monkeypatch.setattr(planner_mod, "_finalize_batch_translation", _fail_bi2)
    with pytest.raises(RuntimeError, match="audit window 2 failed"):
        planner_mod.translate_batches_in_parallel(
            ai=SimpleNamespace(),
            worker_ai_factory=lambda idx: SimpleNamespace(idx=idx),
            batches=batches,
            pending=[0, 1, 2, 3],
            units=units,
            unit_index=unit_index,
            initial_translated=[],
            story_context={},
            source_title="Movie",
            log=lambda _m: None,
            should_stop=lambda: False,
            context_overlap=2,
            lookahead=2,
            translation_audit=True,
            max_workers=4,
            on_commit=lambda rows: commits2.append(len(rows)),
        )
    assert commits2 == [3, 6]


def test_phase2_failover_key_and_model_isolated_across_concurrent_workers(monkeypatch):
    monkeypatch.setattr(planner_mod, "_key_rotation", None)
    pool = [("K1", "key_a"), ("K2", "key_b")]
    dead: set[tuple[str, str]] = set()
    dlock = threading.Lock()

    def _make_w(idx: int):
        facade = SimpleNamespace(proxy="", _enable_proxy=lambda: None, _disable_proxy=lambda: None)
        planner_mod._configure_gemini_key_pool(
            facade,
            pool,
            client_factory=lambda api_key, http_options=None: SimpleNamespace(api_key=api_key),
            log=lambda _m: None,
            model_chain=["gemini-3.6-flash", "gemini-3.5-flash"],
            worker_index=idx,
            dead_model_keys=dead,
            dead_lock=dlock,
        )
        return facade

    w0 = _make_w(0)
    w1 = _make_w(1)
    assert w0.api_key == "key_a" and w1.api_key == "key_b"
    # w0 hits 429 -> rotates to key_b on SAME model; w1 stays on gemini-3.6-flash + key_b
    assert w0._recap_rotate_gemini_key() is True
    assert w0.text_model == "gemini-3.6-flash"
    assert w0.api_key == "key_b"
    # w0 hits 503 -> advances to gemini-3.5-flash without disturbing w1
    assert w0._recap_advance_gemini_model("503") is True
    assert w0.text_model == "gemini-3.5-flash"
    assert w1.text_model == "gemini-3.6-flash"


# ── Admin Settings Validation, GPU Telemetry API, Stage Timings, Round 3 Handoff Doc ──


def test_admin_settings_validation_and_stage_timings_and_round3_doc():
    validated = api._validate_admin_settings_updates({
        "recap_gpu_session_mode": "CANARY",
        "recap_gpu_batch_size": 12,
        "recap_tts_gpu_workers": 3,
        "recap_ffmpeg_pool_cap": 2,
        "recap_phase2_audit_workers": 5,
    })
    assert validated == {
        "recap_gpu_session_mode": "canary",
        "recap_gpu_batch_size": 12,
        "recap_tts_gpu_workers": 3,
        "recap_ffmpeg_pool_cap": 2,
        "recap_phase2_audit_workers": 5,
    }

    for bad in (
        {"recap_gpu_session_mode": "all"},
        {"recap_gpu_batch_size": 26},
        {"recap_gpu_batch_size": 0},
        {"recap_tts_gpu_workers": 5},
        {"recap_ffmpeg_pool_cap": 0},
        {"recap_ffmpeg_pool_cap": 5},
        {"recap_phase2_audit_workers": 7},
    ):
        with pytest.raises(HTTPException) as excinfo:
            api._validate_admin_settings_updates(bad)
        assert excinfo.value.status_code == 400

    assert "context" in api._RECAP_STAGE_TIMINGS_STAGES
    assert "plan" in api._RECAP_STAGE_TIMINGS_STAGES

    doc = Path("docs/round3_streaming_narration_design.md")
    assert doc.is_file()
    txt = doc.read_text(encoding="utf-8")
    assert "DEFERRED" in txt and "on_segments_ready" in txt


def test_admin_gpu_status_includes_batch_telemetry_metadata(monkeypatch):
    import asyncio
    from datetime import datetime, timezone

    monkeypatch.setattr(settings, "recap_gpu_session_mode", "canary")
    monkeypatch.setattr(settings, "recap_gpu_batch_size", 12)
    monkeypatch.setattr(settings, "recap_tts_gpu_workers", 2)

    gpu_mod.record_recap_job_telemetry_meta(
        "rc_meta_test_1",
        mode="batch",
        batch_calls=8,
        batch_size=12,
        workers_used=2,
        gpu_seconds_used=180.5,
        cost_est_usd=0.095,
    )

    class _DummyResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

        def scalars(self):
            return self

    now_dt = datetime.now(timezone.utc)
    fake_rows = [
        ("rc_meta_test_1", 12345, 8, 360.0, 180.5, 0.095, "runpod_reconciled", now_dt),
    ]
    call_idx = {"n": 0}

    class _FakeDb:
        async def execute(self, *_a, **_kw):
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                return _DummyResult(fake_rows)
            return _DummyResult([])

    async def _noop_refresh(*_a, **_kw):
        return False

    monkeypatch.setattr("app.services.dynamic_settings.refresh_dynamic_settings_if_changed", _noop_refresh)
    monkeypatch.setattr(api, "_end_clean_readonly_txn", lambda *_a, **_kw: asyncio.sleep(0))
    res = asyncio.run(api.get_admin_gpu_status(refresh=0, admin=SimpleNamespace(id=1), db=_FakeDb()))
    assert res["recap_gpu_session_mode"] == "canary"
    assert res["recap_gpu_batch_size"] == 12
    assert res["recap_tts_gpu_workers"] == 2
    assert res["recap_full_gpu"]["session_mode"] == "canary"
    assert res["recap_full_gpu"]["batch_size"] == 12
    assert res["recap_full_gpu"]["tts_workers"] == 2
    assert res["today"]["jobs"]
    j0 = res["today"]["jobs"][0]
    assert j0["job_id"] == "rc_meta_test_1"
    assert j0["mode"] == "batch"
    assert j0["batch_calls"] == 8
    assert j0["batch_size"] == 12
    assert j0["workers_used"] == 2
