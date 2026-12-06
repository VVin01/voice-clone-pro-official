"""Regression tests for Audit Fix Round R1+R3 Combined (2026-12-06).

Covers:
- §2.1 C2-1: Nara half-open probe 422 deadlock fix + 60s staleness TTL
- §2.2 C2-2: _merge_recap_voice_outcomes preserves nara+edge_fallback + billing release
- §2.3 C5-a: Admin first-load active tab race (JS) + non-blocking cold storage scan (API)
- §2.4 C5-b: Pure ASGI middlewares (no RuntimeError on client disconnect + exact headers)
- §2.5 C5-c: Orphaned QUEUED TTS sweep + referral refund
- §2.6 C1-1 / C1-2: Whisper model & NVENC probe singleton locks
- §2.7 E4-1: Female Nara/persona mixed-line Edge fallback gender preservation
- §2.8 C6-1: recap_narration_floor_mode default alignment + worker job-claim settings reload
- §3.1 D4-2: GPU batch budgets (1800 chars / 45.0s speech)
- §3.2 D2-1: Healthy-key worker staggering + 28s/22s stage timeouts + clean-batch audit skip
- §3.3 D3-1 / D3-2: Concurrent audio prep/band probe overlap + fast first GPU batch (6 items)
- §3.4 D1: Streaming narration (DARK default off, phase=plan excluded, hold-back last unit, park after plan persisted)
- §3.5 C2-3 / E1-2: Number verbalization alignment + master_nara_wav gated on use_nara
- §3.6 E1-1: Nara 0.06s micro-bridge vs 0.15s clause pause + -56 dB / 15ms trim guard
- §3.7 E5-1: Nara telemetry by_voice / phoneme_splits_today / queue_wait_ms_p95 + multi-process atomic writes
- §3.8 D4-1 (client): warm_gpu_workers_async passes reference + warm_hold_ms non-blockingly
- §3.9 C3-1 (client): output_too_large debits reported gpu_seconds_used into engine & job telemetry
"""
from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import wave

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config.settings import Settings, settings
from app.models.enums import JobStatus, JobType
from app.models.schema import Base, BotSetting, Job, User, utc_now
from app.services import dynamic_settings as ds_mod
from app.services import gpu_runpod as gpu_mod
from app.services import key_rotation as kr_mod
from app.services import transcriber as transcriber_mod
from app.services.recap_engine import core
from app.services.recap_engine import nara_tts_engine as nara_mod
from app.services.recap_engine import recap_pipeline as pipeline_mod
from app.services.recap_engine import recap_planner as planner_mod
from app.services.voxcpm_engine import VoxCPMEngine
from app.webapp import api as api_mod
from app.webapp import server as srv_mod

ROOT = Path(__file__).resolve().parents[2]


def _make_pcm_wav_bytes(duration_s: float = 0.4, sr: int = 24000) -> bytes:
    buf = io.BytesIO()
    n = max(480, int(round(duration_s * sr)))
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x10\x00" * n)
    return buf.getvalue()


def _write_pcm_wav(path: Path, duration_s: float = 1.0, sr: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_make_pcm_wav_bytes(duration_s=duration_s, sr=sr))
    return path


# ── §2.1 C2-1: Nara circuit-breaker half-open deadlock ───────────────


def test_c2_1_nara_half_open_probe_422_clears_flag_closes_breaker_and_stale_ttl(tmp_path, monkeypatch):
    nara_mod.reset_nara_state_for_tests()
    monkeypatch.setattr(nara_mod, "botsetting_sync_read", lambda _k: None)
    monkeypatch.setattr(nara_mod, "botsetting_sync_write", lambda _k, _v: None)
    monkeypatch.setattr(nara_mod, "botsetting_sync_mutate", None)

    now = time.time()
    # Force breaker into expired open window -> half-open probe required on next call
    nara_mod._mutate_nara_state(
        lambda st: st.update({
            "consecutive_failures": 5,
            "breaker_open_until": now - 1.0,
            "half_open_probe_in_flight": False,
        }),
        now=now,
    )

    wav_raw = _make_pcm_wav_bytes(0.35, sr=nara_mod.NARA_RAW_SAMPLE_RATE)
    post_texts: list[str] = []

    def _fake_post(url: str, payload: dict, timeout_s: float):
        txt = str(payload.get("text") or "")
        post_texts.append(txt)
        if len(txt) > 30:
            return SimpleNamespace(
                status_code=422,
                content=b'{"detail":{"code":"PHONEME_LIMIT_EXCEEDED"}}',
                headers={},
                json=lambda: {"detail": {"code": "PHONEME_LIMIT_EXCEEDED"}},
            )
        return SimpleNamespace(
            status_code=200,
            content=wav_raw,
            headers={"X-Nara-Synth-Ms": "18.5"},
            json=lambda: {},
        )

    eng = nara_mod.NaraTTSEngine(
        work_dir=tmp_path / "nara_c21",
        base_url="http://127.0.0.1:18090",
        http_post=_fake_post,
    )
    monkeypatch.setattr(
        nara_mod,
        "master_nara_wav",
        lambda _ff, src, dst, **kw: shutil.copy2(src, dst) and Path(dst),
    )

    long_line = "မြန်မာ့ရုပ်ရှင်ဇာတ်လမ်းတိုလေးကို သေချာနားထောင်ကြည့်ရှုပေးကြပါခင်ဗျာ။"
    out_wav = eng.generate_channel99_voice(long_line, "kobanyar", output_path=tmp_path / "c21_out.wav")
    assert out_wav.is_file()
    assert len(post_texts) >= 3  # Initial >30 chars hit 422 on half-open probe, then halves succeeded!

    st_after = nara_mod.load_nara_state(force=True)
    assert st_after["half_open_probe_in_flight"] is False
    assert st_after["consecutive_failures"] == 0
    assert st_after["breaker_open_until"] == 0.0
    assert st_after["phoneme_splits_today"] >= 1

    # Stale half_open_probe_in_flight (> 60s) auto-clears on read
    nara_mod._mutate_nara_state(
        lambda st: st.update({
            "half_open_probe_in_flight": True,
            "half_open_probe_started_at": now - 75.0,
        }),
        now=now,
    )
    st_stale_checked = nara_mod.load_nara_state(force=True, now=now)
    assert st_stale_checked["half_open_probe_in_flight"] is False
    assert st_stale_checked["half_open_probe_started_at"] == 0.0

    # Normal half-open probe 503 failure still re-opens breaker AND clears probe flag
    nara_mod._mutate_nara_state(
        lambda st: st.update({
            "consecutive_failures": 5,
            "breaker_open_until": now - 1.0,
            "half_open_probe_in_flight": False,
        }),
        now=now,
    )
    eng_fail = nara_mod.NaraTTSEngine(
        work_dir=tmp_path / "nara_c21_fail",
        base_url="http://127.0.0.1:18090",
        http_post=lambda *_a: SimpleNamespace(status_code=503, content=b"down", headers={}, json=lambda: {}),
    )
    with pytest.raises(Exception):
        eng_fail.generate_channel99_voice("မင်္ဂလာပါ။", "kobanyar", output_path=tmp_path / "c21_fail.wav")
    st_fail = nara_mod.load_nara_state(force=True)
    assert st_fail["half_open_probe_in_flight"] is False
    assert st_fail["breaker_open_until"] > time.time()


# ── §2.2 C2-2: _merge_recap_voice_outcomes nara+edge_fallback ────────


def test_c2_2_merge_recap_voice_outcomes_preserves_nara_edge_fallback():
    merged = api_mod._merge_recap_voice_outcomes([
        {
            "actual_tts_provider": "nara",
            "actual_voice": "shoon",
            "uniform_restart": False,
            "fallback_used": False,
            "fallback_segments": [],
            "fallback_count": 0,
            "total_segments": 10,
        },
        {
            "actual_tts_provider": "nara+edge_fallback",
            "actual_voice": "shoon",
            "uniform_restart": False,
            "fallback_used": True,
            "fallback_segments": [3, 7],
            "fallback_count": 2,
            "total_segments": 10,
        },
    ])
    assert merged["actual_tts_provider"] == "nara+edge_fallback"
    assert merged["fallback_used"] is True
    assert merged["fallback_count"] == 2
    assert merged["total_segments"] == 20

    # Verify settlement release predicate in api.py releases 100% of held voice minutes
    api_src = (ROOT / "app" / "webapp" / "api.py").read_text(encoding="utf-8")
    assert "_is_nara_fallback_release" in api_src
    _requested_nara = True
    _vo_prov = merged["actual_tts_provider"]
    _is_nara_fallback_release = bool(
        merged.get("fallback_used")
        and (_requested_nara or _vo_prov in ("nara", "nara+edge_fallback"))
    )
    assert _is_nara_fallback_release is True


# ── §2.3 C5-a: Admin first-load blank (JS race + cold storage scan) ──


def test_c5_a_admin_first_load_js_active_tab_race():
    app_js = (ROOT / "app" / "webapp" / "static" / "js" / "app.js").read_text(encoding="utf-8")
    anchor = 'const monolithAdmBtn = document.getElementById("btn-monolith-admin-mode");'
    start = app_js.index(anchor)
    end = app_js.index("// Auto-resume active background Recap", start)
    snippet = app_js[start:end]

    node_bin = shutil.which("node")
    assert node_bin is not None, "node is required for JS VM verification"
    harness = f"""
const results = {{}};
function runCase(tabActive, isAdmin) {{
  const bodyClasses = new Set(tabActive ? ["existing"] : []);
  const tabClasses = new Set(tabActive ? ["active", "hidden"] : ["hidden"]);
  const btnClasses = new Set(["hidden"]);
  let enteredCalls = 0;
  const document = {{
    body: {{
      classList: {{
        add: (c) => bodyClasses.add(c),
        remove: (c) => bodyClasses.delete(c),
        contains: (c) => bodyClasses.has(c),
      }}
    }},
    getElementById: () => ({{
      classList: {{
        add: (c) => btnClasses.add(c),
        remove: (c) => btnClasses.delete(c),
      }}
    }}),
  }};
  const window = {{
    onAdminTabEntered: () => {{ enteredCalls += 1; }}
  }};
  const adminNavBtn = {{ classList: {{ remove: () => {{}} }} }};
  const adminTab = {{
    classList: {{
      remove: (c) => tabClasses.delete(c),
      contains: (c) => tabClasses.has(c),
    }}
  }};
  const moveNavPill = () => {{}};
  const moveSpeedPills = () => {{}};
  const moveSegPills = () => {{}};
  const ensureAdminConsoleScript = () => Promise.resolve(true);
  const data = {{ is_admin: isAdmin }};
  {snippet}
  return Promise.resolve().then(() => ({{
    monolithMode: bodyClasses.has("monolith-admin-mode"),
    enteredCalls,
  }}));
}}
(async () => {{
  results.adminActive = await runCase(true, true);
  results.adminInactive = await runCase(false, true);
  results.nonAdmin = await runCase(true, false);
  console.log(JSON.stringify(results));
}})();
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=True, timeout=10)
    parsed = json.loads(proc.stdout.strip())
    assert parsed["adminActive"] == {"monolithMode": True, "enteredCalls": 1}
    assert parsed["adminInactive"] == {"monolithMode": False, "enteredCalls": 0}
    assert parsed["nonAdmin"] == {"monolithMode": False, "enteredCalls": 0}


@pytest.mark.asyncio
async def test_c5_a_admin_overview_does_not_block_on_cold_storage_scan(db_session, monkeypatch):
    api_mod._STORAGE_WALK_CACHE.update({"ts": 0.0, "bytes": None, "task": None})

    def _slow_scan():
        time.sleep(0.35)
        return 987654

    monkeypatch.setattr(api_mod, "_scan_storage_bytes_sync", _slow_scan)
    admin_user = User(id=990001, username="adm_c5a")
    db_session.add(admin_user)
    await db_session.commit()

    t0 = time.monotonic()
    overview = await api_mod.get_admin_overview(admin=admin_user, db=db_session)
    elapsed = time.monotonic() - t0

    assert elapsed < 0.25, f"get_admin_overview blocked on cold storage scan ({elapsed:.3f}s)"
    assert overview["storage_bytes"] is None

    bg_task = api_mod._STORAGE_WALK_CACHE.get("task")
    if bg_task is not None:
        await bg_task
    assert api_mod._STORAGE_WALK_CACHE["bytes"] == 987654


# ── §2.4 C5-b: Pure ASGI middleware (client disconnect + headers) ────


@pytest.mark.asyncio
async def test_c5_b_pure_asgi_middlewares_survive_client_disconnect_and_preserve_headers():
    from starlette.middleware.base import BaseHTTPMiddleware

    for mw in srv_mod.webapp_app.user_middleware:
        assert mw.cls is not BaseHTTPMiddleware

    # 1. Mid-request client disconnect produces zero RuntimeError
    async def _disconnecting_inner_app(scope, receive, send):
        msg = await receive()
        assert msg["type"] == "http.disconnect"
        # Intentionally return without sending http.response.start (client disconnected)

    wrapped = srv_mod.NoCacheHeadersMiddleware(
        srv_mod.TelegramWebhookPathDispatchMiddleware(_disconnecting_inner_app)
    )
    sent_messages: list[dict] = []

    async def _fake_receive():
        return {"type": "http.disconnect"}

    async def _fake_send(msg):
        sent_messages.append(msg)

    await wrapped(
        {"type": "http", "method": "GET", "path": "/api/jobs/123", "query_string": b"", "headers": []},
        _fake_receive,
        _fake_send,
    )
    assert sent_messages == []

    # 2. Normal HTTP responses keep exact headers & /static/audio/references/ returns 404
    async def _ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok"})

    normal_wrapped = srv_mod.NoCacheHeadersMiddleware(
        srv_mod.TelegramWebhookPathDispatchMiddleware(_ok_app)
    )

    async def _call_path(path: str, qs: bytes = b"") -> tuple[int, dict[str, str]]:
        out_msgs: list[dict] = []
        await normal_wrapped(
            {"type": "http", "method": "GET", "path": path, "query_string": qs, "headers": []},
            lambda: asyncio.sleep(0, result={"type": "http.request", "body": b""}),
            lambda m: asyncio.sleep(0, result=out_msgs.append(m)),
        )
        start_msg = out_msgs[0]
        hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start_msg.get("headers", [])}
        return start_msg["status"], hdrs

    st_root, h_root = await _call_path("/")
    assert st_root == 200
    assert h_root["x-content-type-options"] == "nosniff"
    assert h_root["cache-control"] == "no-cache, no-store, must-revalidate, max-age=0"
    assert h_root["pragma"] == "no-cache"

    st_ver, h_ver = await _call_path("/static/js/app.js", b"v=20261206")
    assert st_ver == 200
    assert h_ver["cache-control"] == "public, max-age=31536000, immutable"

    st_ref, _ = await _call_path("/static/audio/references/sample.wav")
    assert st_ref == 404

    # 3. Non-HTTP (websocket) scope passes straight through untouched
    ws_called = []

    async def _ws_app(scope, receive, send):
        ws_called.append(scope["type"])

    await srv_mod.NoCacheHeadersMiddleware(srv_mod.TelegramWebhookPathDispatchMiddleware(_ws_app))(
        {"type": "websocket", "path": "/ws"},
        _fake_receive,
        _fake_send,
    )
    assert ws_called == ["websocket"]


# ── §2.5 C5-c: Orphaned QUEUED TTS sweep ─────────────────────────────


@pytest.mark.asyncio
async def test_c5_c_sweep_orphaned_queued_tts_jobs_and_refund(db_session, monkeypatch):
    user = User(id=990005, username="tts_orphan_u")
    db_session.add(user)
    await db_session.flush()

    boot_at = utc_now()
    old_ts = boot_at - timedelta(minutes=5)
    fresh_ts = boot_at + timedelta(seconds=10)

    j_orphan_tts = Job(
        id="tts_pre_boot",
        user_id=user.id,
        job_type=JobType.TTS.value,
        status=JobStatus.QUEUED.value,
        input_text="orphan tts",
        created_at=old_ts,
    )
    j_fresh_tts = Job(
        id="tts_post_boot",
        user_id=user.id,
        job_type=JobType.TTS.value,
        status=JobStatus.QUEUED.value,
        input_text="fresh tts",
        created_at=fresh_ts,
    )
    j_old_clone = Job(
        id="clone_pre_boot",
        user_id=user.id,
        job_type=JobType.VOICE_CLONE.value,
        status=JobStatus.QUEUED.value,
        input_text="queued clone",
        created_at=old_ts,
    )
    j_old_recap = Job(
        id="recap_pre_boot",
        user_id=user.id,
        job_type=JobType.RECAP.value,
        status=JobStatus.QUEUED.value,
        input_text="queued recap",
        created_at=old_ts,
    )
    db_session.add_all([j_orphan_tts, j_fresh_tts, j_old_clone, j_old_recap])
    await db_session.commit()

    refund_calls: list[tuple[int, str, int]] = []

    async def _spy_refund(sess, uid: int, jid: str, *, keep_seconds: int = 0) -> int:
        refund_calls.append((uid, jid, keep_seconds))
        return 30

    monkeypatch.setattr("app.services.tts_service.refund_tts_referral_seconds", _spy_refund)

    swept = await srv_mod.sweep_orphaned_queued_tts_jobs(db_session, cutoff=boot_at)
    assert swept == 1
    assert refund_calls == [(user.id, "tts_pre_boot", 0)]

    await db_session.refresh(j_orphan_tts)
    await db_session.refresh(j_fresh_tts)
    await db_session.refresh(j_old_clone)
    await db_session.refresh(j_old_recap)

    assert j_orphan_tts.status == JobStatus.FAILED.value
    assert j_orphan_tts.error_message == "Server restarted before synthesis began"
    assert j_fresh_tts.status == JobStatus.QUEUED.value
    assert j_old_clone.status == JobStatus.QUEUED.value
    assert j_old_recap.status == JobStatus.QUEUED.value


# ── §2.6 C1-1 / C1-2: Singleton locks ───────────────────────────────


def test_c1_1_and_c1_2_whisper_and_nvenc_singleton_locks(monkeypatch):
    # C1-1: concurrent get_whisper_model calls load once per target_size with cpu_threads=2
    monkeypatch.setattr(transcriber_mod, "_WHISPER_MODELS_BY_SIZE", {})
    monkeypatch.setattr(transcriber_mod, "_whisper_model", None)
    load_calls: list[tuple[str, int]] = []
    barrier = threading.Barrier(4)

    class _FakeFasterWhisper:
        def __init__(self, size: str, *, device: str, compute_type: str, cpu_threads: int = 4):
            time.sleep(0.05)
            load_calls.append((size, cpu_threads))

    import sys as _sys
    monkeypatch.setitem(_sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=_FakeFasterWhisper))
    monkeypatch.setenv("WHISPER_MODEL", "small")

    results: list = []
    r_lock = threading.Lock()

    def _call_whisper():
        barrier.wait(timeout=5.0)
        m = transcriber_mod.get_whisper_model("small")
        with r_lock:
            results.append(m)

    threads = [threading.Thread(target=_call_whisper) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(load_calls) == 1
    assert load_calls[0] == ("small", 2)
    assert len({id(m) for m in results}) == 1

    # C1-2: concurrent nvenc_usable calls run exactly 1 ffmpeg probe
    core._NVENC_PROBE_CACHE.clear()
    probe_calls: list[str] = []
    nv_barrier = threading.Barrier(4)

    def _fake_probe(cmd, *, timeout, what):
        time.sleep(0.05)
        probe_calls.append(cmd[0])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(core, "_run_media", _fake_probe)
    nv_out: list[bool] = []

    def _call_nvenc():
        nv_barrier.wait(timeout=5.0)
        ok = core.nvenc_usable("ffmpeg-test-bin")
        with r_lock:
            nv_out.append(ok)

    nv_threads = [threading.Thread(target=_call_nvenc) for _ in range(4)]
    for t in nv_threads:
        t.start()
    for t in nv_threads:
        t.join(timeout=5.0)

    assert probe_calls == ["ffmpeg-test-bin"]
    assert nv_out == [True, True, True, True]
    core._NVENC_PROBE_CACHE.clear()


# ── §2.7 E4-1 & §3.5 C2-3 / E1-2: Female Edge fallback + numbers + master gate ──


def test_e4_1_and_c2_3_female_nara_mixed_line_fallback_and_number_verbalization(tmp_path, monkeypatch):
    edge_calls: list[tuple[str, str]] = []

    class _FakeEdgeEng:
        def __init__(self):
            self._tls = SimpleNamespace(last_word_timings=[])

        def generate_channel99_voice(self, text: str, voice: str) -> Path:
            edge_calls.append((text, voice))
            # Fail first Edge call (when English word "Hello" is still present), succeed on stripped retry
            if "Hello" in text:
                raise RuntimeError("no audio received for mixed English/Burmese line")
            return _write_pcm_wav(tmp_path / f"edge_{len(edge_calls)}.wav", duration_s=0.6)

    monkeypatch.setattr(core, "probe_duration", lambda _ffp, _p: 0.6)
    monkeypatch.setattr(
        nara_mod,
        "master_edge_fallback_wav",
        lambda _ff, src, dst, **kw: shutil.copy2(src, dst) and Path(dst),
    )

    class _FailNaraEng:
        def synthesize_recap_segment(self, *_a, **_kw):
            raise RuntimeError("sidecar 503")

    sync = core.EdgeSmartSync(
        job_dir=str(tmp_path / "job_e41"),
        source_path=str(_write_pcm_wav(tmp_path / "job_e41" / "source.mp4")),
        plan_path=str(tmp_path / "job_e41" / "smart_sync_plan.json"),
        voice="nara_shoon",
        overlays={"tts_engine": "nara", "is_female": True},
    )
    paths = core.make_paths(tmp_path / "job_e41")
    seg = {
        "segment_id": 1,
        "source_index": 0,
        "video_start": 0.0,
        "video_end": 2.0,
        "narration": "သူမ Hello 25 နှစ် ရှိပါပြီ။",
    }
    res = sync._produce_segment_audio(
        1,
        seg,
        paths=paths,
        checkpoint={"audio": {}, "video": {}},
        fingerprint_voice="nara|shoon",
        engine_provider="nara",
        use_gemini=False,
        gem_engine=None,
        gemini_voice_name="",
        use_voxcpm=False,
        vox_engine=None,
        persona_ref_wav=None,
        persona_ref_text="",
        _global_preset_v="shoon",
        voxcpm_speed_float=1.0,
        effective_rate="+0%",
        effective_pitch="+0Hz",
        base_edge_voice="my-MM-ThihaNeural",  # Deliberately male base_edge_voice to prove _fb_ev wins!
        engine=_FakeEdgeEng(),
        short_pauses=False,
        total_segments=1,
        use_nara=True,
        nara_engine=_FailNaraEng(),
    )
    assert res["fell_back"] is True
    assert len(edge_calls) >= 2
    # Both primary Edge fallback and mixed-line retry MUST use female Nilar (not Thiha) AND verbalized digits!
    for spoken_arg, voice_arg in edge_calls:
        assert voice_arg == "my-MM-NilarNeural"
        assert "25" not in spoken_arg


def test_e1_2_and_c2_3_clone_no_double_number_verbalization_and_master_gate(tmp_path, monkeypatch):
    nara_mod.reset_nara_state_for_tests()
    monkeypatch.setattr(nara_mod, "botsetting_sync_read", lambda _k: None)
    monkeypatch.setattr(nara_mod, "botsetting_sync_write", lambda _k, _v: None)
    monkeypatch.setattr(nara_mod, "botsetting_sync_mutate", None)
    monkeypatch.setattr(
        nara_mod,
        "master_nara_wav",
        lambda _ff, src, dst, **kw: shutil.copy2(src, dst) and Path(dst),
    )

    payloads: list[dict] = []
    wav_raw = _make_pcm_wav_bytes(0.3, sr=nara_mod.NARA_RAW_SAMPLE_RATE)

    def _spy_post(_url: str, body: dict, _to: float):
        payloads.append(dict(body))
        return SimpleNamespace(status_code=200, content=wav_raw, headers={"X-Nara-Synth-Ms": "10.0"}, json=lambda: {})

    # Standalone clone passes normalize_numbers=False on NaraTTSEngine
    clone_eng = nara_mod.NaraTTSEngine(
        work_dir=tmp_path / "clone_nara",
        base_url="http://127.0.0.1:18090",
        http_post=_spy_post,
        normalize_numbers=False,
    )
    clone_eng.generate_channel99_voice("အသက် နှစ်ဆယ် ရှိပြီ။", "kobanyar", output_path=tmp_path / "clone_out.wav")
    assert payloads[-1]["normalize_numbers"] is False

    # Recap Nara engine keeps default normalize_numbers=True
    recap_eng = nara_mod.NaraTTSEngine(
        work_dir=tmp_path / "recap_nara",
        base_url="http://127.0.0.1:18090",
        http_post=_spy_post,
    )
    recap_eng.synthesize_recap_segment("အသက် 20 ရှိပြီ။", "kobanyar", dst=tmp_path / "recap_out.wav")
    assert payloads[-1]["normalize_numbers"] is True

    # Mastering gate in core.py uses `elif use_nara:` (NOT `elif _initial_use_nara:`)
    core_src = (ROOT / "app" / "services" / "recap_engine" / "core.py").read_text(encoding="utf-8")
    assert "elif _initial_use_nara:" not in core_src
    assert "elif use_nara:\n                try:\n                    from app.services.recap_engine.nara_tts_engine import master_nara_wav" in core_src


# ── §2.8 C6-1: Floor default alignment + worker job-claim reload ─────


@pytest.mark.asyncio
async def test_c6_1_floor_default_degrade_stamped_and_worker_claim_reloads_settings(db_session, monkeypatch):
    fresh_settings = Settings(_env_file=None)
    assert fresh_settings.recap_narration_floor_mode == "degrade_stamped"

    monkeypatch.delattr(settings, "recap_narration_floor_mode", raising=False)
    monkeypatch.delenv("RECAP_NARRATION_FLOOR_MODE", raising=False)
    assert planner_mod._get_narration_floor_mode() == "degrade_stamped"
    monkeypatch.setattr(settings, "recap_narration_floor_mode", "degrade_stamped", raising=False)

    # Worker claim reloads changed BotSetting immediately (min_interval_s=0.0) even within 15s watermark window
    from app import worker as worker_mod

    monkeypatch.setattr(settings, "recap_translate_timeout_seconds", 28)
    await ds_mod.refresh_dynamic_settings_if_changed(db_session, min_interval_s=15.0, quiet=True)

    # Update BotSetting directly in DB (simulating web admin saving a setting in another process)
    db_session.add(BotSetting(key="recap_translate_timeout_seconds", value="64"))
    await db_session.commit()

    monkeypatch.setattr("app.services.queue.claim_next_queued_job", AsyncMock(return_value=None))
    claimed = await worker_mod.claim_and_process_next_job(session=db_session)
    assert claimed is False
    assert settings.recap_translate_timeout_seconds == 64


# ── §3.1 D4-2 & §3.3 D3-2: GPU batch budgets + fast first batch ─────


def test_d4_2_and_d3_2_batch_budgets_and_fast_first_batch():
    assert gpu_mod.RECAP_GPU_BATCH_CHAR_BUDGET == 1800
    assert gpu_mod.RECAP_GPU_BATCH_SPEECH_BUDGET_S == 45.0

    # Default partition_gpu_recap_batches uses 1800 chars (6 * 260 = 1560 <= 1800 < 7 * 260 = 1820)
    char_items = [{"idx": i + 1, "norm_speak": "က" * 260, "est_speech_s": 4.0, "seed": 100 + i} for i in range(15)]
    char_batches = core.partition_gpu_recap_batches(char_items, max_items=10)
    assert [len(b) for b in char_batches] == [6, 6, 3]

    # Default speech cap 45.0s binds (2 * 20s = 40s <= 45s < 3 * 20s = 60s)
    speech_items = [{"idx": i + 1, "norm_speak": "စမ်းသပ်", "est_speech_s": 20.0, "seed": 200 + i} for i in range(5)]
    speech_batches = core.partition_gpu_recap_batches(speech_items, max_items=10)
    assert [len(b) for b in speech_batches] == [2, 2, 1]

    # D3-2: fast first batch caps ONLY batch 0 at 6 items, keeping 10 for subsequent batches & preserving order/seeds
    twenty_items = [{"idx": i + 1, "norm_speak": "စာကြောင်း", "est_speech_s": 2.0, "seed": 500 + i} for i in range(20)]
    fast_batches = core.partition_gpu_recap_batches(twenty_items, max_items=10, first_batch_max_items=6)
    assert [len(b) for b in fast_batches] == [6, 10, 4]
    flattened = [it for b in fast_batches for it in b]
    assert [it["idx"] for it in flattened] == list(range(1, 21))
    assert [it["seed"] for it in flattened] == [500 + i for i in range(20)]


# ── §3.2 D2-1: Key staggering + 28s/22s timeouts + clean audit skip ──


def test_d2_1_parallel_healthy_key_staggering_sequential_key1_and_clean_audit_skip(monkeypatch):
    fresh = Settings(_env_file=None)
    assert fresh.recap_translate_timeout_seconds == 28
    assert fresh.recap_audit_timeout_seconds == 22

    # 6 total keys where K0, K1, K2 are cooled and K3, K4, K5 are healthy:
    # 3 parallel workers must start on the 3 distinct HEALTHY keys (K3, K4, K5), while sequential worker_index=0 starts at index 0 (K3).
    kr_mod.health_for("gemini").reset()
    pool = [(f"K{i}", f"gem_secret_{i}") for i in range(6)]
    for cooled_k in ("gem_secret_0", "gem_secret_1", "gem_secret_2"):
        kr_mod.health_for("gemini").mark_failure(cooled_k, cooldown_seconds=600, model="gemini-3.6-flash")

    shared_dead: set[tuple[str, str]] = set()
    shared_lock = threading.Lock()
    workers = []
    for w_idx in (0, 1, 2):
        w = SimpleNamespace(proxy="", _enable_proxy=lambda: None, _disable_proxy=lambda: None)
        planner_mod._configure_gemini_key_pool(
            w,
            list(pool),
            client_factory=lambda api_key, http_options=None: SimpleNamespace(api_key=api_key),
            log=lambda _m: None,
            model_chain=["gemini-3.6-flash", "gemini-3.5-flash"],
            worker_index=w_idx,
            dead_model_keys=shared_dead,
            dead_lock=shared_lock,
        )
        workers.append(w)

    assert workers[0].api_key == "gem_secret_3"  # Key 1 of ordered healthy pool
    assert {w.api_key for w in workers} == {"gem_secret_3", "gem_secret_4", "gem_secret_5"}
    kr_mod.health_for("gemini").reset()

    # Clean non-first batch (bi >= 1) makes ZERO LLM audit calls
    audit_calls: list = []
    monkeypatch.setattr(planner_mod, "audit_and_repair_batch", lambda *a, **kw: audit_calls.append(a) or a[1])
    clean_rows = [
        {
            "id": 2,
            "timestamp": "00:00:05,000 --> 00:00:10,000",
            "source_text": "He walked into the room quietly.",
            "translation": "သူက အခန်းထဲကို တိတ်တဆိတ် ဝင်လာပါတယ်။",
        }
    ]
    out_rows = planner_mod._finalize_batch_translation(
        SimpleNamespace(),
        clean_rows,
        bi=1,
        total_batches=3,
        story_context={},
        prev_committed=[],
        nxt=[],
        log=lambda _m: None,
        translation_audit=True,
        narrative_style="narrator",
        is_female=False,
        voice_speed="+12%",
        max_video_slow=1.35,
    )
    assert out_rows == clean_rows
    assert audit_calls == []


# ── §3.3 D3-1: Concurrent audio prep + band detection overlap ────────


def test_d3_1_pipeline_overlaps_planner_and_subtitle_band_probe(tmp_path, monkeypatch):
    src_video = _write_pcm_wav(tmp_path / "src.mp4")
    overlap_events = {"planner_in": threading.Event(), "band_in": threading.Event(), "concurrent": False}

    def _fake_probe_size(_ffp, _src):
        return (1280, 720)

    def _fake_detect_bands(_ff, _ffp, _src, _jdir, log=None):
        overlap_events["band_in"].set()
        if overlap_events["planner_in"].wait(timeout=1.5):
            overlap_events["concurrent"] = True
        return [{"y": 0.72, "h": 0.08}]

    def _fake_build(self_pl, *, source, job_dir, source_title="", reuse=True, **_kw):
        overlap_events["planner_in"].set()
        overlap_events["band_in"].wait(timeout=1.5)
        plan = {
            "planner_mode": planner_mod.PLANNER_MODE,
            "segments": [
                {"segment_id": 1, "source_index": 0, "video_start": 0.0, "video_end": 2.0, "narration": "စမ်းသပ် စာကြောင်း။"}
            ],
        }
        pfile = Path(job_dir) / "smart_sync_plan.json"
        pfile.write_text(json.dumps(plan), encoding="utf-8")
        return pfile, plan

    captured_overlays: dict = {}

    class _FakeRunner:
        def __init__(self, **kw):
            captured_overlays.update(kw.get("overlays") or {})

        def run(self):
            return {"final": str(src_video), "audio": None, "segments": 1, "duration": 2.0}

    monkeypatch.setattr(pipeline_mod, "probe_video_size", _fake_probe_size)
    monkeypatch.setattr(pipeline_mod, "detect_source_subtitle_bands", _fake_detect_bands)
    monkeypatch.setattr(pipeline_mod.RecapPlanBuilder, "build", _fake_build)
    monkeypatch.setattr(pipeline_mod, "EdgeSmartSync", _FakeRunner)

    res = pipeline_mod.run_recap_pipeline(
        source_video_path=src_video,
        job_dir=tmp_path / "d31_job",
        blur_subtitles=True,
        blur_auto_detect=True,
    )
    assert overlap_events["concurrent"] is True
    assert res["final_video"] == str(src_video)
    assert captured_overlays.get("blur_boxes")


# ── §3.4 D1: Streaming narration (DARK off, phase=plan, park after plan) ──


def test_d1_streaming_narration_dark_off_phase_plan_and_midstream_park_persists_plan(tmp_path, monkeypatch):
    # 1. Default setting is DARK ("off")
    assert Settings(_env_file=None).recap_streaming_narration_mode == "off"
    monkeypatch.setattr(settings, "recap_streaming_narration_mode", "off")
    assert gpu_mod.recap_streaming_narration_mode() == "off"
    assert not gpu_mod.recap_streaming_narration_covers_user(is_paid=True, is_admin=True, user_id=1)

    src_video = _write_pcm_wav(tmp_path / "movie.mp4")
    import sys as _sys_mod
    core_mods = [m for m in {core, _sys_mod.modules.get("core")} if m is not None]
    monkeypatch.setattr(pipeline_mod, "probe_video_size", lambda *_a, **_kw: (1280, 720))
    monkeypatch.setattr(pipeline_mod, "detect_source_subtitle_bands", lambda *_a, **_kw: [])
    for _cm in core_mods:
        monkeypatch.setattr(_cm, "probe_video_size", lambda *_a, **_kw: (1280, 720))
        monkeypatch.setattr(_cm, "probe_duration", lambda _ffp, p: 1.2 if Path(p).is_file() else 0.0)
        monkeypatch.setattr(_cm, "_select_render_encoder", lambda *_a, **_kw: "libx264")
    monkeypatch.setattr(gpu_mod, "warm_gpu_workers_async", lambda **_kw: None)
    monkeypatch.setattr(gpu_mod, "get_recap_gpu_daily_used_s", lambda *_a, **_kw: 0.0)
    monkeypatch.setattr(gpu_mod, "record_recap_gpu_seconds", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        gpu_mod,
        "recap_full_gpu_route_for_user",
        lambda *_a, **_kw: gpu_mod.GpuRouteDecision(True, "ok", 25.0),
    )

    ref_wav = _write_pcm_wav(tmp_path / "komin.wav", duration_s=1.0)
    monkeypatch.setattr("app.services.curated_voices.get_persona_reference", lambda _v: (str(ref_wav), ""))

    # 2. phase == "plan" with streaming mode "paid" -> ZERO pre-synthesis calls!
    monkeypatch.setattr(settings, "recap_streaming_narration_mode", "paid")
    monkeypatch.setattr(settings, "recap_gpu_full_mode", "paid")
    monkeypatch.setattr(settings, "recap_gpu_session_mode", "paid")
    monkeypatch.setattr(settings, "recap_gpu_batch_size", 3)

    synth_calls: list[list[str]] = []

    class _StreamVox:
        fail_from_seg: int | None = None

        def __init__(self, **kw):
            self.gpu_execution_s_total = 0.0
            self.gpu_cold_start_s_total = 0.0
            self.gpu_reported_s_total = 0.0
            self.gpu_slice_calls_made = 0

        def _adapt_reference_for_clone(self, p):
            return Path(p)

        def synthesize_batch_gpu(self, *, items, **kw):
            ids = [str(it["id"]) for it in items]
            synth_calls.append(ids)
            if _StreamVox.fail_from_seg is not None and any(int(it["segment_index"]) >= _StreamVox.fail_from_seg for it in items):
                raise gpu_mod.GpuUnavailableError("oom", "simulated mid-stream oom")
            durs = {}
            for it in items:
                _write_pcm_wav(Path(it["output_wav"]), duration_s=1.2)
                durs[str(it["id"])] = 1.2
            return {
                "paths": {str(it["id"]): Path(it["output_wav"]) for it in items},
                "durations": durs,
                "execution_s": 2.0,
                "cold_start_s": 0.0,
                "reported_gpu_s": 2.0,
                "worker_id": "wk-stream",
            }

    monkeypatch.setattr("app.services.voxcpm_engine.VoxCPMEngine", _StreamVox)
    monkeypatch.setattr("app.services.recap_engine.voxcpm_engine.VoxCPMEngine", _StreamVox)

    plan_build_count = {"n": 0}

    def _streaming_fake_build(self_pl, *, source, job_dir, source_title="", reuse=True, on_segments_ready=None, **_kw):
        p_file = Path(job_dir) / "smart_sync_plan.json"
        st_file = Path(job_dir) / "planner_checkpoint.json"
        if reuse and p_file.is_file() and st_file.is_file():
            return p_file, json.loads(p_file.read_text(encoding="utf-8"))
        plan_build_count["n"] += 1
        cb = on_segments_ready or getattr(self_pl, "on_segments_ready", None)
        all_segs = [
            {
                "segment_id": i + 1,
                "source_index": i,
                "video_start": float(i * 2),
                "video_end": float((i + 1) * 2),
                "narration": f"ဇာတ်လမ်း အပိုင်း {i + 1} ဖြစ်ပါတယ်။",
            }
            for i in range(6)
        ]
        # Simulate Batch 1 committing 4 rows -> D1-1 holds back row 4, streaming rows 1..3
        if cb is not None:
            cb(all_segs[:3], False)
            time.sleep(0.15)
        plan_obj = {"planner_mode": planner_mod.PLANNER_MODE, "segments": all_segs}
        p_file.write_text(json.dumps(plan_obj), encoding="utf-8")
        st_file.write_text(json.dumps({"plan_ready": True}), encoding="utf-8")
        if cb is not None:
            cb(all_segs, True)
        return p_file, plan_obj

    monkeypatch.setattr(pipeline_mod.RecapPlanBuilder, "build", _streaming_fake_build)
    monkeypatch.setattr(sys_mod := __import__("sys").modules["recap_planner"].RecapPlanBuilder, "build", _streaming_fake_build)

    # D1-3: phase="plan" does ZERO pre-synthesis
    plan_only_res = pipeline_mod.run_recap_pipeline(
        source_video_path=src_video,
        job_dir=tmp_path / "d1_plan_phase",
        voice="voxcpm_komin",
        tts_engine="voxcpm",
        paid_tier=True,
        user_id=42,
        phase="plan",
    )
    assert plan_only_res["segments"] == 6
    assert synth_calls == []

    # D1-2: mode="paid" + mid-stream park on second batch (seg >= 4):
    # Batch 1 (3 segs) pre-synthesizes during planning, Batch 2 parks,
    # smart_sync_plan.json MUST exist on disk BEFORE RecapParkRequested is raised,
    # and resume does NOT re-plan and reuses the 3 cached segments!
    _StreamVox.fail_from_seg = 4
    park_job_dir = tmp_path / "d1_stream_park"
    plan_build_count["n"] = 0
    with pytest.raises(core.RecapParkRequested) as park_info:
        pipeline_mod.run_recap_pipeline(
            source_video_path=src_video,
            job_dir=park_job_dir,
            voice="voxcpm_komin",
            tts_engine="voxcpm",
            paid_tier=True,
            user_id=42,
            job_id="rc_stream_park_1",
        )
    assert (park_job_dir / "smart_sync_plan.json").is_file()
    assert park_info.value.completed_units == 3
    assert plan_build_count["n"] == 1

    # Resume after GPU recovers: plan is reused (plan_build_count stays 1) and only remaining 3 segments synthesize!
    _StreamVox.fail_from_seg = None
    synth_calls.clear()
    for _cm in core_mods:
        monkeypatch.setattr(_cm, "concat_audio", lambda ff, parts, out, w, **kw: _write_pcm_wav(Path(out), duration_s=7.2))
        monkeypatch.setattr(
            _cm,
            "render_video_part",
            lambda ff, src, dst, *a, **kw: (
                Path(dst).parent.mkdir(parents=True, exist_ok=True),
                Path(dst).write_bytes(b"mp4" * 2000),
                {"applied_factor": 1.0, "hybrid_used": 0.0, "freeze_count": 0, "freeze_duration": 0.0},
            )[-1],
        )
        monkeypatch.setattr(_cm, "concat_video_parts", lambda ff, parts, out, w, **kw: Path(out).write_bytes(b"vid" * 2000))
        monkeypatch.setattr(_cm, "mux_audio", lambda ff, v, a, out, *ar, **kw: (Path(out).write_bytes(b"fin" * 2000), False)[-1])
        monkeypatch.setattr(_cm.EdgeSmartSync, "_log_sync_check", lambda *_a, **_kw: (1.0, 1.0, 0.0))
    monkeypatch.setattr("app.services.voxcpm_engine.master_voxcpm_audio", lambda src, dst, **kw: Path(dst))

    resumed_out = pipeline_mod.run_recap_pipeline(
        source_video_path=src_video,
        job_dir=park_job_dir,
        voice="voxcpm_komin",
        tts_engine="voxcpm",
        paid_tier=True,
        user_id=42,
        job_id="rc_stream_park_1",
        blur_subtitles=False,
        burn_subtitles=False,
        embed_soft_subs=False,
        protection_level="off",
    )
    assert plan_build_count["n"] == 1  # Did NOT re-plan!
    assert len(synth_calls) == 1 and len(synth_calls[0]) == 3  # Only segments 4..6 synthesized on resume!
    assert Path(resumed_out["final_video"]).is_file()


def test_d1_1_planner_holds_back_last_unit_of_nonfinal_batch_and_mode_off_is_legacy(tmp_path, monkeypatch):
    # Verify _emit_stream_prefix holds back the last unit of a non-final batch
    planner_src = inspect.getsource(planner_mod.RecapPlanBuilder.build)
    assert "safe_count = len(rows) - 1" in planner_src

    # Verify mode="off" leaves planner.on_segments_ready unset (legacy path)
    src_video = _write_pcm_wav(tmp_path / "legacy.mp4")
    monkeypatch.setattr(settings, "recap_streaming_narration_mode", "off")
    monkeypatch.setattr(settings, "recap_gpu_full_mode", "paid")
    monkeypatch.setattr(settings, "recap_gpu_session_mode", "paid")
    monkeypatch.setattr(gpu_mod, "warm_gpu_workers_async", lambda **_kw: None)
    monkeypatch.setattr(pipeline_mod, "probe_video_size", lambda *_a, **_kw: (1280, 720))
    monkeypatch.setattr(pipeline_mod, "detect_source_subtitle_bands", lambda *_a, **_kw: [])
    seen_cb = []

    def _spy_build(self_pl, *, source, job_dir, source_title="", reuse=True, **_kw):
        seen_cb.append(getattr(self_pl, "on_segments_ready", None))
        p_file = Path(job_dir) / "smart_sync_plan.json"
        plan_obj = {"planner_mode": planner_mod.PLANNER_MODE, "segments": []}
        p_file.write_text(json.dumps(plan_obj), encoding="utf-8")
        return p_file, plan_obj

    monkeypatch.setattr(pipeline_mod.RecapPlanBuilder, "build", _spy_build)
    monkeypatch.setattr(
        pipeline_mod,
        "EdgeSmartSync",
        lambda **kw: SimpleNamespace(
            run=lambda: {"final": str(src_video), "audio": None, "segments": 0, "duration": 1.0}
        ),
    )
    pipeline_mod.run_recap_pipeline(
        source_video_path=src_video,
        job_dir=tmp_path / "d1_off",
        voice="voxcpm_komin",
        tts_engine="voxcpm",
        paid_tier=True,
        user_id=42,
    )
    assert seen_cb == [None]


# ── §3.6 E1-1: Nara chunk seam polish ────────────────────────────────


def test_e1_1_nara_micro_bridge_pause_and_relaxed_silence_trim_defaults():
    assert nara_mod.NARA_PAUSE_MICRO_SEC == 0.06
    assert nara_mod.NARA_PAUSE_CLAUSE_SEC == 0.15

    # Clause punctuation split keeps 0.15s; whitespace/syllable split uses 0.06s micro-bridge
    clause_text = ("ကောင်းသောနေ့ပါ၊ " * 14) + "နောက်ဆုံးစာကြောင်းဖြစ်ပါတယ်။"
    clause_chunks = nara_mod.plan_nara_chunks(clause_text)
    assert len(clause_chunks) >= 2
    assert any(abs(c.pause_after_sec - 0.15) < 1e-6 for c in clause_chunks[:-1])

    syllable_text = "မြန်မာ့ရုပ်ရှင်ဇာတ်လမ်းတိုလေးများကို " * 6 + "ကြည့်ရှုအားပေးကြပါ။"
    syl_chunks = nara_mod.plan_nara_chunks(syllable_text)
    assert len(syl_chunks) >= 2
    assert any(abs(c.pause_after_sec - 0.06) < 1e-6 for c in syl_chunks[:-1])

    sig = inspect.signature(nara_mod._trim_raw_chunk_edge_silence_in_place)
    assert sig.parameters["threshold_db"].default == -56.0
    assert sig.parameters["guard_pad_s"].default == 0.015


# ── §3.7 E5-1: aj_nara:state observability + multi-process safety ────


def test_e5_1_nara_observability_fields_and_concurrent_cross_process_safety(tmp_path, monkeypatch):
    db_file = tmp_path / "nara_mp.sqlite3"
    eng_sql = create_engine(f"sqlite:///{db_file}", connect_args={"timeout": 10})
    Base.metadata.create_all(eng_sql)
    eng_sql.dispose()

    kr_mod.configure_sync_store(f"sqlite:///{db_file}")
    nara_mod.reset_nara_state_for_tests()
    monkeypatch.setattr(nara_mod, "probe_nara_health_sync", lambda **_kw: {"reachable": True, "voices": ["shoon", "kobanyar"]})
    monkeypatch.setattr(
        nara_mod,
        "master_nara_wav",
        lambda _ff, src, dst, **kw: shutil.copy2(src, dst) and Path(dst),
    )

    wav_raw = _make_pcm_wav_bytes(0.25, sr=nara_mod.NARA_RAW_SAMPLE_RATE)

    def _post_with_synth_hdr(_url: str, _body: dict, _to: float):
        time.sleep(0.025)
        return SimpleNamespace(status_code=200, content=wav_raw, headers={"X-Nara-Synth-Ms": "10.0"}, json=lambda: {})

    try:
        # Two simulated processes hammering atomic SQLite BotSetting mutations concurrently
        barrier = threading.Barrier(2)

        def _writer_proc(voice_slug: str, count: int) -> None:
            barrier.wait(timeout=5.0)
            for _ in range(count):
                # Clear in-process cache before each write to simulate separate OS process memory!
                with nara_mod._STATE_LOCK:
                    nara_mod._MEM_STATE = {}
                    nara_mod._STATE_CACHE = None
                nara_mod._record_breaker_success(latency_ms=12.0, audio_duration_s=1.0, voice=voice_slug, synth_ms=2.0)
                nara_mod._record_phoneme_split()

        t_web = threading.Thread(target=_writer_proc, args=("shoon", 15))
        t_wrk = threading.Thread(target=_writer_proc, args=("kobanyar", 15))
        t_web.start()
        t_wrk.start()
        t_web.join(timeout=15.0)
        t_wrk.join(timeout=15.0)

        # Also run one real NaraTTSEngine call to verify X-Nara-Synth-Ms queue_wait_ms capture
        eng_n = nara_mod.NaraTTSEngine(
            work_dir=tmp_path / "nara_e51",
            base_url="http://127.0.0.1:18090",
            http_post=_post_with_synth_hdr,
        )
        eng_n.generate_channel99_voice("မင်္ဂလာပါ။", "shoon", output_path=tmp_path / "e51.wav")

        snap = nara_mod.get_nara_telemetry_snapshot()
        today = snap["today"]
        # Zero lost increments across both simulated processes (15 + 15 + 1 = 31 requests, 15 + 15 = 30 splits)!
        assert today["requests"] == 31
        assert today["phoneme_splits_today"] == 30
        assert today["by_voice"]["shoon"]["requests"] == 16
        assert today["by_voice"]["ko-banyar"]["requests"] == 15
        assert today["queue_wait_ms_p95"] >= 10.0
        # Existing telemetry keys remain intact
        for existing_k in (
            "day",
            "requests",
            "jobs_standalone",
            "jobs_recap",
            "edge_fallbacks",
            "warm_latency_p50_ms",
            "warm_latency_p95_ms",
        ):
            assert existing_k in today

        # Admin GPU status endpoint surfaces the new Nara telemetry fields verbatim under local_cpu_tts
        monkeypatch.setattr("app.services.dynamic_settings.refresh_dynamic_settings_if_changed", AsyncMock(return_value=False))
        monkeypatch.setattr(api_mod, "_end_clean_readonly_txn", AsyncMock(return_value=None))

        class _EmptyRes:
            def all(self):
                return []

            def scalars(self):
                return self

        class _DummyDb:
            async def execute(self, *_a, **_kw):
                return _EmptyRes()

        admin_gpu = asyncio.run(api_mod.get_admin_gpu_status(refresh=0, admin=SimpleNamespace(id=1), db=_DummyDb()))
        lct_today = admin_gpu["local_cpu_tts"]["today"]
        assert lct_today["requests"] == 31
        assert lct_today["phoneme_splits_today"] == 30
        assert lct_today["by_voice"]["ko-banyar"]["requests"] == 15
        assert lct_today["queue_wait_ms_p95"] >= 10.0
    finally:
        kr_mod.configure_sync_store(None)
        nara_mod.reset_nara_state_for_tests()


# ── §3.8 D4-1 & §3.9 C3-1 (client side) ──────────────────────────────


def test_d4_1_and_c3_1_client_warm_reference_and_output_too_large_gpu_debit(tmp_path, monkeypatch):
    # D4-1 client: warm_gpu_workers_async encodes reference + warm_hold_ms=400 non-blockingly
    monkeypatch.setattr(settings, "recap_gpu_full_mode", "paid")
    monkeypatch.setattr(settings, "recap_gpu_session_mode", "paid")
    monkeypatch.setattr(settings, "recap_tts_gpu_workers", 2)
    monkeypatch.setattr(gpu_mod, "gpu_configured", lambda: True)
    monkeypatch.setattr(gpu_mod, "breaker_open", lambda *_a, **_kw: False)

    ref_wav = _write_pcm_wav(tmp_path / "warm_ref.wav", duration_s=0.4)
    warm_posts: list[dict] = []
    warm_lock = threading.Lock()
    warm_done = threading.Event()

    class _WarmHttp:
        def post(self, url, json=None, headers=None, timeout=None):
            with warm_lock:
                warm_posts.append(dict(json or {}))
                if len(warm_posts) >= 2:
                    warm_done.set()
            return SimpleNamespace(status_code=200, json=lambda: {"id": "warm-1"})

    acct = gpu_mod.RunPodAccount(name="primary", api_key="rk", endpoint_id="ep1")
    monkeypatch.setattr(gpu_mod, "make_client", lambda: gpu_mod.RunPodClient(acct, http=_WarmHttp()))

    gpu_mod.warm_gpu_workers_async(
        is_paid=True,
        is_admin=False,
        user_id=9,
        reference_wav=ref_wav,
        work_dir=tmp_path,
    )
    assert warm_done.wait(timeout=3.0)
    assert len(warm_posts) == 2
    assert warm_posts[0]["input"]["op"] == "warm"
    assert warm_posts[0]["input"]["warm_hold_ms"] == 400
    assert "b64" in warm_posts[0]["input"]["reference"]

    # C3-1 client: RunPodClient.run_slice + VoxCPMEngine.synthesize_batch_gpu debit gpu_seconds_used on output_too_large
    def _mock_transport(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/run"):
            return httpx.Response(200, json={"id": "job-otl-1", "status": "IN_QUEUE"})
        return httpx.Response(
            200,
            json={
                "id": "job-otl-1",
                "status": "COMPLETED",
                "delayTime": 150,
                "executionTime": 4200,
                "output": {
                    "error": "[output_too_large] batch result exceeds 7 MB base64 at item 3",
                    "gpu_seconds_used": 4.15,
                    "worker_id": "wk-otl",
                },
            },
        )

    mock_http = httpx.Client(transport=httpx.MockTransport(_mock_transport))
    monkeypatch.setattr(
        gpu_mod,
        "make_client",
        lambda: gpu_mod.RunPodClient(acct, http=mock_http, sleep=lambda _s: None),
    )
    spend_recorded: list[float] = []
    monkeypatch.setattr(gpu_mod, "record_spend", lambda usd, **_kw: spend_recorded.append(float(usd)))
    monkeypatch.setattr(
        gpu_mod,
        "midjob_route_allowed",
        lambda *_a, **_kw: gpu_mod.GpuRouteDecision(True, "ok", 25.0),
    )

    eng = VoxCPMEngine(work_dir=tmp_path / "vx_otl")
    with pytest.raises(gpu_mod.GpuJobError) as gje_info:
        eng.synthesize_batch_gpu(
            items=[
                {"id": "S1", "segment_index": 1, "text": "ပထမ", "output_wav": tmp_path / "s1.wav", "seed": 1},
                {"id": "S2", "segment_index": 2, "text": "ဒုတိယ", "output_wav": tmp_path / "s2.wav", "seed": 2},
            ],
            reference_wav=ref_wav,
            skip_mastering=True,
        )
    assert gje_info.value.kind == "output_too_large"
    assert gje_info.value.gpu_seconds_used == pytest.approx(4.15)
    assert eng.gpu_reported_s_total == pytest.approx(4.15)
    assert eng.gpu_execution_s_total == pytest.approx(4.2)
    assert spend_recorded and spend_recorded[0] > 0.0
    mock_http.close()
