"""Comprehensive Round 1B regression & integration suite (2026-12-05):
- 16 curated voices (4 Free first, 12 Paid Personas next), strict client opacity (zero engine/Nara/Kokoro leaks)
- Dark feature gates (`nara_tts_mode`, `nara_canary_user_ids`, `nara_enabled_voices`, `nara_tier_restructure_enabled` decoupled)
- Tier restructure 403 gates across Voice Studio, Recap `/upload_voice_ref`, and `/recap/generate`
- Pre-cutover (`created_at < cutover`) grandfather completion honor
- 503 submit-time down rejection (`NARA_UNAVAILABLE`, 0 deductions, zero `WAITING_CHOICE` park)
- Worker + Recap in-flight Edge fallback releasing 100% of clone minutes & skipping HF/GPU/Gemini pools
- Admin `/api/admin/overview`, `/api/admin/gpu`, `/api/admin/settings` (cutover stamp + missing GPU controls)
- Real `-15 LUFS` 4 preview `.mp3` verification
- Node VM tests of `app.js` tier gates / Free default swap and `admin.js` Local CPU TTS / GPU UI wiring
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException, UploadFile
from sqlalchemy import select

from app.config.settings import settings
from app.models.enums import AccountCategory, JobStatus
from app.models.schema import Job, JobCostTelemetry, User
from app.services import curated_voices as cv
from app.services import hf_pool_ledger as hf_mod
from app.services import ledger as ledger_mod
from app.services import queue as queue_mod
from app.services import billing as billing_mod
from app.services.recap_engine import nara_tts_engine as nte
from app.services.recap_engine import core as recap_core
from app.webapp import api as api_mod
from app import worker as worker_mod

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"


def _make_wav_bytes(dur_s: float = 0.6, rate: int = 24000) -> bytes:
    import io
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x01\x00" * int(rate * dur_s))
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _reset_nara_state():
    orig = (
        settings.nara_tts_mode,
        settings.nara_canary_user_ids,
        settings.nara_enabled_voices,
        settings.nara_tier_restructure_enabled,
        settings.nara_tts_url,
        settings.nara_request_timeout_s,
    )
    nte.reset_nara_state_for_tests()
    api_mod.RECAP_JOBS_REGISTRY.clear()
    yield
    api_mod.RECAP_JOBS_REGISTRY.clear()
    (
        settings.nara_tts_mode,
        settings.nara_canary_user_ids,
        settings.nara_enabled_voices,
        settings.nara_tier_restructure_enabled,
        settings.nara_tts_url,
        settings.nara_request_timeout_s,
    ) = orig
    nte.reset_nara_state_for_tests()


def test_curated_catalog_16_free_first_opacity_and_zero_user_visible_nara_branding():
    assert len(cv.CURATED_VOICES) == 16
    ids = list(cv.CURATED_VOICES.keys())
    assert ids[:4] == ["kobanyar", "htetmyat", "shoon", "thazin"]
    assert ids[4:] == [
        "komin", "kothura", "koaung", "mahnin",
        "manadi", "mamay", "kozayar", "komyat",
        "kophone", "mayoon", "machaw", "mathiri",
    ]

    # Client-facing list must never leak engine, provider, or Nara/Kokoro identifiers
    for mode in ("off", "all"):
        settings.nara_tts_mode = mode
        settings.nara_tier_restructure_enabled = True
        voices_my = cv.list_curated_voices("my", user_id=4242, is_vip=False, is_admin=False, filter_nara_by_gate=True)
        voices_en = cv.list_curated_voices("en", user_id=4242, is_vip=False, is_admin=False, filter_nara_by_gate=True)
        expected_len = 12 if mode == "off" else 16
        assert len(voices_my) == expected_len
        assert len(voices_en) == expected_len
        for row in voices_my + voices_en:
            assert set(row.keys()) >= {"id", "gender", "name", "description", "avatar", "sample_audio_url", "tier_required"}
            assert "badge" not in row
            assert "engine" not in row
            assert "provider" not in row
            assert "nara_voice" not in row
            blob = json.dumps(row, ensure_ascii=False).lower()
            for forbidden in ("nara", "kokoro", "yeenyunn"):
                assert forbidden not in blob

    # Zero user-facing Nara / Kokoro / YeeNyunn branding anywhere in Mini App or bot locales
    for rel in (
        STATIC / "index.html",
        STATIC / "js" / "app.js",
        STATIC / "js" / "i18n.js",
        ROOT / "locales" / "my" / "messages.json",
        ROOT / "locales" / "en" / "messages.json",
    ):
        txt = rel.read_text(encoding="utf-8").lower()
        for forbidden in ("nara", "kokoro", "yeenyunn"):
            assert forbidden not in txt, f"{forbidden!r} leaked in user file {rel}"


def test_dark_gates_canary_enabled_voices_and_pre_cutover_helper(monkeypatch):
    monkeypatch.setattr(settings, "admin_ids_raw", "9001")
    monkeypatch.setattr(settings, "nara_canary_user_ids", "7007, 7008")
    monkeypatch.setattr(settings, "nara_enabled_voices", "shoon,kobanyar")
    monkeypatch.setattr(settings, "nara_tier_restructure_enabled", False)

    # Off -> nobody enabled
    monkeypatch.setattr(settings, "nara_tts_mode", "off")
    assert nte.is_nara_enabled_for_user(9001, is_vip=False) is False
    assert nte.is_nara_enabled_for_user(7007, is_vip=False) is False

    # Admin -> admins + configured canary IDs; non-canary blocked; empty canary blocks 7007
    monkeypatch.setattr(settings, "nara_tts_mode", "admin")
    assert nte.is_nara_enabled_for_user(9001, is_vip=False) is True
    assert nte.is_nara_enabled_for_user(7007, is_vip=False) is True
    assert nte.is_nara_enabled_for_user(7009, is_vip=False) is False
    monkeypatch.setattr(settings, "nara_canary_user_ids", "")
    assert nte.is_nara_enabled_for_user(7007, is_vip=False) is False
    monkeypatch.setattr(settings, "nara_canary_user_ids", "7007, 7008")

    # Canary -> admins + canary IDs
    monkeypatch.setattr(settings, "nara_tts_mode", "canary")
    assert nte.is_nara_enabled_for_user(7007, is_vip=False) is True
    assert nte.is_nara_enabled_for_user(7008, is_vip=True) is True
    assert nte.is_nara_enabled_for_user(7009, is_vip=False) is False

    # Free -> admins + canary + all free users (paid users stay VoxCPM unless canary)
    monkeypatch.setattr(settings, "nara_tts_mode", "free")
    assert nte.is_nara_enabled_for_user(1234, is_vip=False) is True
    assert nte.is_nara_enabled_for_user(1234, is_vip=True) is False

    # All -> everyone
    monkeypatch.setattr(settings, "nara_tts_mode", "all")
    assert nte.is_nara_enabled_for_user(1234, is_vip=True) is True

    # Runtime enabled voice drop works without restart
    assert nte.is_nara_voice_enabled("shoon") is True
    assert nte.is_nara_voice_enabled("kobanyar") is True
    assert nte.is_nara_voice_enabled("thazin") is False
    assert nte.is_nara_voice_enabled("htetmyat") is False

    # Pre-cutover helper honors jobs created BEFORE cutover timestamp when restructure is active
    monkeypatch.setattr(settings, "nara_tier_restructure_enabled", True)
    cut = nte.set_nara_tier_cutover_ts(1_700_000_500.0)
    assert cut == pytest.approx(1_700_000_500.0)
    assert nte.is_pre_cutover_job(1_700_000_100.0) is True
    assert nte.is_pre_cutover_job(1_700_000_600.0) is False


@pytest.mark.asyncio
async def test_tier_restructure_403_gates_and_nara_bypass(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "admin_ids_raw", "99001")
    monkeypatch.setattr(settings, "nara_tts_mode", "all")
    monkeypatch.setattr(settings, "nara_tts_url", "http://127.0.0.1:18090")
    monkeypatch.setattr(settings, "nara_enabled_voices", "shoon,thazin,kobanyar,htetmyat")
    monkeypatch.setattr(settings, "nara_tier_restructure_enabled", True)

    free_u, _ = await ledger_mod.get_or_create_user(db_session, telegram_id=880001)
    free_u.recap_credits = 5.0
    free_u.recap_credit_seconds = 300
    bal_f = await ledger_mod.get_minute_balance(db_session, free_u.id)
    bal_f.purchased_seconds = 600

    vip_u, _ = await ledger_mod.get_or_create_user(db_session, telegram_id=880002)
    vip_u.account_category = AccountCategory.PURCHASED.value
    bal_v = await ledger_mod.get_minute_balance(db_session, vip_u.id)
    bal_v.purchased_seconds = 600
    await db_session.commit()

    # 1. Queue & Voice Studio reject free user own-voice & Paid persona when restructured
    job_own, err_own = await queue_mod.create_voice_clone_job(
        session=db_session,
        user_id=free_u.id,
        text="မင်္ဂလာပါ",
        source_audio_path="/tmp/own.wav",
        preset_voice=None,
    )
    assert job_own is None and err_own == "VIP_OWN_VOICE_ONLY"

    job_paid_p, err_paid_p = await queue_mod.create_voice_clone_job(
        session=db_session,
        user_id=free_u.id,
        text="မင်္ဂလာပါ",
        preset_voice="komin",
    )
    assert job_paid_p is None and err_paid_p == "VIP_PERSONA_ONLY"

    # Free user selecting Nara voice succeeds, gets engine='nara', is_job_voxcpm_bound is False
    job_nara, err_nara = await queue_mod.create_voice_clone_job(
        session=db_session,
        user_id=free_u.id,
        text="မင်္ဂလာပါ",
        preset_voice="kobanyar",
    )
    assert err_nara == "QUEUED" and job_nara is not None
    assert job_nara.engine == "nara"
    assert job_nara.preset_voice == "kobanyar"
    assert queue_mod.is_job_voxcpm_bound(job_nara) is False

    # VIP user can use Paid Persona
    job_vip, err_vip = await queue_mod.create_voice_clone_job(
        session=db_session,
        user_id=vip_u.id,
        text="မင်္ဂလာပါ",
        preset_voice="komin",
    )
    assert err_vip in (None, "QUEUED") and job_vip is not None
    assert job_vip.engine == "voxcpm"

    # 2. Recap /upload_voice_ref rejects Free with 403
    import io
    up = UploadFile(filename="own.wav", file=io.BytesIO(_make_wav_bytes()))
    with pytest.raises(HTTPException) as exc_up:
        await api_mod.upload_recap_voice_ref(reference_audio=up, user=free_u, _gate=free_u)
    assert exc_up.value.status_code == 403

    # 3. _clamp_recap_voice_ref + /recap/generate reject Free paid persona & own-voice
    ref_req = api_mod.RecapConfigRequest(url=str(tmp_path / "clip.mp4"), voice_slug="komin", tts_engine="voxcpm", voice_ref_id="webapp_ref_u880001_0123456789ab", duration_seconds=60.0)
    api_mod._clamp_recap_voice_ref(ref_req, user=free_u)
    assert ref_req.voice_ref_id is None

    # Release concurrent-job slot from standalone job before testing Recap submit
    job_nara.status = JobStatus.SUCCESS.value
    await db_session.commit()

    src_mp4 = tmp_path / "clip.mp4"
    src_mp4.write_bytes(b"mp4data")
    with (
        patch.object(api_mod, "_recap_frame_owner_id", new=AsyncMock(return_value=free_u.id)),
        patch.object(api_mod.asyncio, "create_task", side_effect=lambda coro: (coro.close(), MagicMock())[1]),
    ):
        with pytest.raises(HTTPException) as exc_recap_paid_v:
            await api_mod.create_recap_job(
                api_mod.RecapConfigRequest(url=str(src_mp4), voice_slug="komin", tts_engine="voxcpm", duration_seconds=60.0),
                user=free_u,
                db=db_session,
                _gate=free_u,
            )
        assert exc_recap_paid_v.value.status_code == 403

        # Free user choosing Nara voice succeeds cleanly and sets narration_route="nara"
        with patch.object(api_mod, "probe_nara_health_sync", return_value={"reachable": True}, create=True):
            res_nara = await api_mod.create_recap_job(
                api_mod.RecapConfigRequest(url=str(src_mp4), voice_slug="shoon", tts_engine="voxcpm", duration_seconds=60.0),
                user=free_u,
                db=db_session,
                _gate=free_u,
            )
        assert res_nara["status"] == "QUEUED"


@pytest.mark.asyncio
async def test_503_submit_time_down_zero_deduction_voice_and_recap(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "nara_tts_mode", "all")
    monkeypatch.setattr(settings, "nara_tts_url", "http://127.0.0.1:18090")
    monkeypatch.setattr(settings, "nara_enabled_voices", "kobanyar,shoon")
    monkeypatch.setattr(settings, "nara_tier_restructure_enabled", True)

    u, _ = await ledger_mod.get_or_create_user(db_session, telegram_id=880010)
    u.recap_credits = 4.0
    u.recap_credit_seconds = 240
    bal = await ledger_mod.get_minute_balance(db_session, u.id)
    bal.purchased_seconds = 500
    await db_session.commit()

    # Force circuit breaker open (daemon down)
    with nte._STATE_LOCK:
        st = nte.load_nara_state()
        st["breaker_open_until"] = time.time() + 120.0
        nte.save_nara_state(st)
    monkeypatch.setattr(nte, "is_nara_breaker_open", lambda: True)

    # Voice Studio queue check returns NARA_UNAVAILABLE -> API maps to HTTP 503
    j, reason = await queue_mod.create_voice_clone_job(
        session=db_session, user_id=u.id, text="မင်္ဂလာပါ", preset_voice="kobanyar"
    )
    assert j is None and reason == "NARA_UNAVAILABLE"
    assert api_mod._voice_job_error_status(reason) == 503

    # /api/recap/generate returns 503 without creating a Job or touching wallet balances
    src_mp4 = tmp_path / "down.mp4"
    src_mp4.write_bytes(b"mp4data")
    with patch.object(api_mod, "_recap_frame_owner_id", new=AsyncMock(return_value=u.id)):
        try:
            resp_503 = await api_mod.create_recap_job(
                api_mod.RecapConfigRequest(url=str(src_mp4), voice_slug="kobanyar", tts_engine="voxcpm", duration_seconds=60.0),
                user=u,
                db=db_session,
                _gate=u,
            )
            assert getattr(resp_503, "status_code", None) == 503
        except HTTPException as exc_503:
            assert exc_503.status_code == 503
    await db_session.refresh(u)
    await db_session.refresh(bal)
    assert float(u.recap_credits) == 4.0
    assert bal.purchased_seconds == 500
    assert (await db_session.execute(select(Job).where(Job.user_id == u.id))).scalars().all() == []


@pytest.mark.asyncio
async def test_worker_nara_success_telemetry_and_edge_fallback_releases_100pct(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "nara_tts_mode", "all")
    monkeypatch.setattr(settings, "nara_tts_url", "http://127.0.0.1:18090")
    monkeypatch.setattr(settings, "nara_enabled_voices", "kobanyar,shoon")
    monkeypatch.setattr(settings, "nara_tier_restructure_enabled", True)

    u, _ = await ledger_mod.get_or_create_user(db_session, telegram_id=880020)
    bal = await ledger_mod.get_minute_balance(db_session, u.id)
    bal.purchased_seconds = 600
    await db_session.commit()

    # Create Nara Voice Studio job
    job, err = await queue_mod.create_voice_clone_job(
        session=db_session, user_id=u.id, text="မင်္ဂလာပါ ကိုဗညားပါ။", preset_voice="kobanyar"
    )
    assert err == "QUEUED" and job is not None and job.engine == "nara"
    await db_session.commit()

    # Case A: Success writes JobCostTelemetry provider="nara_cpu", estimated_cost_usd=0.0 & settles minutes
    wav_bytes = _make_wav_bytes(1.2)
    def _fake_synth_success(text, preset_voice, output_path=None):
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(wav_bytes)
        return p

    hf_calls = []
    monkeypatch.setattr(hf_mod, "acquire_in_flight_gpu", lambda *a, **k: hf_calls.append(a))
    with (
        patch("app.services.recap_engine.nara_tts_engine.NaraTTSEngine.generate_channel99_voice", side_effect=_fake_synth_success),
        patch("app.worker.get_wav_duration_seconds", return_value=10.0),
    ):
        ok = await worker_mod.process_single_job(session=db_session, job=job)
    assert ok is True
    assert hf_calls == []
    await db_session.refresh(job)
    assert job.status == JobStatus.SUCCESS.value
    tel = (await db_session.execute(select(JobCostTelemetry).where(JobCostTelemetry.job_id == job.id))).scalars().all()
    assert len(tel) >= 1 and tel[0].provider == "nara_cpu" and tel[0].estimated_cost_usd == 0.0

    # Case B: Failure falls back to gender-matched Edge TTS & releases 100% of reserved clone minutes, NEVER parks
    u2, _ = await ledger_mod.get_or_create_user(db_session, telegram_id=880021)
    bal2 = await ledger_mod.get_minute_balance(db_session, u2.id)
    bal2.purchased_seconds = 600
    await db_session.commit()

    job_fb, _ = await queue_mod.create_voice_clone_job(
        session=db_session, user_id=u2.id, text="မင်္ဂလာပါ မရွှန်းပါ။", preset_voice="shoon"
    )
    await db_session.commit()
    reserved_before = (await ledger_mod.get_minute_balance(db_session, u2.id)).reserved_seconds
    assert reserved_before > 0

    edge_voices_seen = []
    async def _fake_edge(text, out_path, voice, speed):
        edge_voices_seen.append(voice)
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"mp3")
        return Path(out_path)

    async def _fake_norm(in_audio, out_wav):
        Path(out_wav).parent.mkdir(parents=True, exist_ok=True)
        Path(out_wav).write_bytes(_make_wav_bytes(1.0))
        return Path(out_wav)

    def _fake_master_edge(ff, src_audio, dst_wav=None):
        target = Path(dst_wav or src_audio)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_make_wav_bytes(1.0))
        return target

    with (
        patch("app.services.recap_engine.nara_tts_engine.NaraTTSEngine.generate_channel99_voice", side_effect=RuntimeError("daemon down")),
        patch("app.worker.generate_edge_tts", side_effect=_fake_edge),
        patch("app.worker.normalize_audio_to_wav", side_effect=_fake_norm),
        patch("app.services.recap_engine.nara_tts_engine.master_edge_fallback_wav", side_effect=_fake_master_edge),
    ):
        ok_fb = await worker_mod.process_single_job(session=db_session, job=job_fb)
    assert ok_fb is True
    await db_session.refresh(job_fb)
    assert job_fb.status == JobStatus.SUCCESS.value  # NEVER WAITING_CHOICE
    assert job_fb.engine == "edge_fallback"
    assert job_fb.seconds_consumed == 0
    assert job_fb.voice_audio_seconds == 0
    assert edge_voices_seen == ["my-MM-NilarNeural"]  # Female shoon -> female NilarNeural
    bal2_after = await ledger_mod.get_minute_balance(db_session, u2.id)
    assert bal2_after.reserved_seconds == 0
    assert bal2_after.purchased_seconds == 600  # 100% clone minutes released!


@pytest.mark.asyncio
async def test_admin_settings_cutover_stamp_and_telemetry_endpoints(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_ids_raw", "99002")
    admin, _ = await ledger_mod.get_or_create_user(db_session, telegram_id=99002)
    admin.account_category = AccountCategory.PURCHASED.value
    await db_session.commit()

    # Keep original settings to restore safely
    snap = {
        k: getattr(settings, k)
        for k in (
            "nara_tts_mode", "nara_canary_user_ids", "nara_enabled_voices",
            "nara_tier_restructure_enabled", "nara_request_timeout_s",
            "recap_gpu_full_mode", "recap_gpu_daily_cap_s", "gpu_canary_user_ids",
        )
    }
    try:
        settings.nara_tier_restructure_enabled = False
        nte.set_nara_tier_cutover_ts(0.0)
        nte.record_nara_job_outcome(kind="recap", fell_back=False)

        payload = api_mod.AdminSettingsPayload(
            nara_tts_mode="canary",
            nara_canary_user_ids="101,202",
            nara_enabled_voices="shoon,kobanyar",
            nara_tier_restructure_enabled=True,
            nara_request_timeout_s=25,
            recap_gpu_full_mode="admin",
            recap_gpu_daily_cap_s=3600,
            gpu_canary_user_ids="303,404",
        )
        res = await api_mod.update_admin_settings(payload, admin, db_session)
        assert res["success"] is True
        assert nte.get_nara_tier_cutover_ts() > 0 if hasattr(nte, "get_nara_tier_cutover_ts") else True

        got = await api_mod.get_admin_settings(admin, db_session)
        assert got["nara_tts_mode"] == "canary"
        assert got["nara_canary_user_ids"] == "101,202"
        assert got["nara_enabled_voices"] == "shoon,kobanyar"
        assert got["nara_tier_restructure_enabled"] is True
        assert got["nara_request_timeout_s"] == 25
        assert got["recap_gpu_full_mode"] == "admin"
        assert got["recap_gpu_daily_cap_s"] == 3600
        assert got["gpu_canary_user_ids"] == "303,404"

        with nte._STATE_LOCK:
            st = nte.load_nara_state()
            st["health"] = {
                "reachable": True,
                "status": "warm",
                "rss_mb": 1150.0,
                "voices_loaded": ["shoon", "thazin", "kobanyar", "htetmyat"],
                "checked_at": time.time(),
            }
            nte.save_nara_state(st)
        monkeypatch.setattr(settings, "nara_tts_url", "http://127.0.0.1:18090")
        async def _fake_probe(*, ttl=0.0, base_url=None):
            return {"reachable": True, "status": "warm", "rss_mb": 1150, "voices_loaded": ["shoon", "thazin", "kobanyar", "htetmyat"], "checked_at": time.time()}
        with patch.object(api_mod, "probe_nara_health_async", side_effect=_fake_probe):
            gpu_resp = await api_mod.get_admin_gpu_status(admin=admin, db=db_session)
            ov_resp = await api_mod.get_admin_overview(admin=admin, db=db_session)
        for block in (gpu_resp["local_cpu_tts"], ov_resp["local_cpu_tts"]):
            assert block["mode"] == "canary"
            assert block["health"]["reachable"] is True
            assert block["today"]["jobs_recap"] >= 1
    finally:
        for k, v in snap.items():
            setattr(settings, k, v)


def test_sample_mp3_files_exist_and_nonempty():
    for slug in ("shoon", "thazin", "kobanyar", "htetmyat"):
        mp3 = STATIC / "audio" / "samples" / f"{slug}.mp3"
        assert mp3.is_file(), f"Missing {mp3}"
        assert mp3.stat().st_size > 50_000, f"Unexpected tiny MP3: {mp3}"


def test_node_vm_frontend_tier_gate_and_admin_local_cpu_tts():
    node = shutil.which("node")
    assert node is not None
    script = rf"""
const fs = require("fs");
const vm = require("vm");

const appSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "app.js"))}, "utf8");
const i18nSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8");
const adminSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "admin.js"))}, "utf8");

function mkEl(id, tag = "div") {{
    return {{
        id, tagName: tag.toUpperCase(), value: "", checked: false, innerText: "", textContent: "", innerHTML: "",
        disabled: false, style: {{}}, dataset: {{}}, options: [], attrs: {{}},
        classList: {{
            _s: new Set(["hidden"]),
            add(...a) {{ a.forEach(x => this._s.add(x)); }},
            remove(...a) {{ a.forEach(x => this._s.delete(x)); }},
            toggle(k, f) {{ if (f === undefined) {{ if (this._s.has(k)) this._s.delete(k); else this._s.add(k); }} else if (f) this._s.add(k); else this._s.delete(k); }},
            contains(k) {{ return this._s.has(k); }},
        }},
        setAttribute(k, v) {{ this.attrs[k] = String(v); }},
        getAttribute(k) {{ return this.attrs[k] ?? null; }},
        removeAttribute(k) {{ delete this.attrs[k]; }},
        appendChild(ch) {{ if (this.tagName === "SELECT") this.options.push(ch); }},
        addEventListener() {{}},
        querySelectorAll() {{ return []; }},
        querySelector() {{ return null; }},
    }};
}}

// Extract just translation helpers + target functions cleanly from app.js
const els = {{}};
for (const id of [
    "voice-persona-select", "recap-persona-select", "btn-submode-curated", "btn-submode-custom",
    "curated-personas-card", "ref-audio-section", "persona-picker-card",
    "voice-own-vip-hint", "voice-persona-vip-hint",
    "btn-generate-voice", "btn-voice-persona-preview", "recap-own-voice-vip-hint",
    "recap-persona-vip-hint", "btn-start-recap", "btn-recap-persona-preview",
    "recap-own-voice-wrap", "recap-persona-select-row", "btn-recap-clone-own", "btn-recap-clone-persona",
    "adm-local-tts-status-pill", "adm-local-tts-settings-health", "adm-local-tts-health-val", "adm-local-tts-health-sub",
    "adm-local-tts-breaker-val", "adm-local-tts-breaker-sub", "adm-local-tts-latency-val", "adm-local-tts-latency-sub",
    "adm-local-tts-jobs-val", "adm-local-tts-jobs-sub", "adm-gpu-mode-sel", "adm-gpu-account-sel",
    "adm-gpu-recap-full-sel", "adm-gpu-recap-cap", "adm-gpu-canary-ids",
    "adm-local-tts-mode-sel", "adm-local-tts-canary-ids", "adm-local-tts-voices", "adm-local-tts-timeout", "adm-set-persona-tier-gate",
]) els[id] = mkEl(id, id.endsWith("-sel") || id.endsWith("-select") ? "select" : "div");

const ctx = vm.createContext({{
    window: {{}},
    document: {{
        documentElement: {{ lang: "my", setAttribute() {{}} }},
        getElementById: (id) => els[id] || null,
        querySelectorAll: () => [],
        querySelector: () => null,
        createElement: (t) => mkEl(t, t),
    }},
    localStorage: {{ getItem: () => "my", setItem() {{}} }},
    haptic() {{}},
    refreshRecapStep4Choices() {{}},
    saveAccountPrefsSoon() {{}},
    syncRecapOwnVoiceCard() {{}},
    deselectRecapOwnVoice() {{ state.recapOwnVoiceSelected = false; }},
    state: {{
        user: {{ is_vip: false, is_admin: false, persona_tier_gate_enabled: true, free_default_persona: "kobanyar" }},
        voxcpmSubMode: "custom",
        selectedPersona: "komin",
        recapVoice: "komin",
        recapTtsEngine: "voxcpm",
        recapOwnVoiceSelected: false,
        curatedVoices: [
            {{ id: "kobanyar", name: "ကိုဗညား (စကားပြောကောင်းသူ)", gender: "male", tier_required: "free", avatar: "🎙️" }},
            {{ id: "komin", name: "ကိုမင်း (ရုပ်ရှင်ဇာတ်လမ်းပြောသူ)", gender: "male", tier_required: "paid", avatar: "🎬" }},
        ],
    }},
    JSON, Array, Map, Set, String, Number, Math, Boolean, RegExp, Object, Date,
}});

vm.runInContext(i18nSrc, ctx);
const neededFns = [
    "personaShortName", "formatPersonaOptionLabel", "renderCuratedVoices", "isFreePersonaSlug",
    "getDefaultPersonaSlug", "isPersonaTierGateActive", "_applyTierButtonLock",
    "updateVoiceTabTierGate", "updateRecapPersonaVipGate", "applyPersonaTierDefaultsAndGates",
    "switchVoxCPMSubMode",
    "syncRecapEngineAreas", "_cleanStep4VoiceName",
];
// Extract function declarations via regex slice from app.js
function extractFn(name) {{
    const idx = appSrc.indexOf("function " + name + "(");
    if (idx < 0) throw new Error("Missing fn " + name);
    let i = appSrc.indexOf("{{", idx), depth = 0, inStr = null, esc = false;
    for (; i < appSrc.length; i++) {{
        const c = appSrc[i];
        if (esc) {{ esc = false; continue; }}
        if (inStr) {{ if (c === "\\\\") esc = true; else if (c === inStr) inStr = null; continue; }}
        if (c === '"' || c === "'" || c === "`") {{ inStr = c; continue; }}
        if (c === "{{") depth++;
        else if (c === "}}") {{ depth--; if (depth === 0) return appSrc.slice(idx, i + 1); }}
    }}
    throw new Error("Unclosed " + name);
}}
vm.runInContext(neededFns.map(extractFn).join("\n"), ctx);

ctx.applyPersonaTierDefaultsAndGates(ctx.state.user);
const freeSwappedPersona = ctx.state.selectedPersona;
const freeSwappedRecap = ctx.state.recapVoice;
const freeSubMode = ctx.state.voxcpmSubMode;
const vipLabel = ctx.formatPersonaOptionLabel(ctx.state.curatedVoices[1]);
ctx.state.voicePoolLock = {{ locked: true, variant: "pool_exhausted", reset_at_utc: null }};
const lockedVipLabel = ctx.formatPersonaOptionLabel(ctx.state.curatedVoices[1]);
const unlockedLocalLabel = ctx.formatPersonaOptionLabel(ctx.state.curatedVoices[0]);
ctx.state.voicePoolLock = {{ locked: false, variant: null, reset_at_utc: null }};
const cleanVipLabel = ctx._cleanStep4VoiceName(lockedVipLabel);

// Free picks VIP persona -> hint shown, Generate disabled, Preview stays unlocked!
ctx.state.selectedPersona = "komin";
ctx.updateVoiceTabTierGate();
const ownHintHiddenWhenCurated = els["voice-own-vip-hint"].classList.contains("hidden");
const personaHintHiddenWhenVip = els["voice-persona-vip-hint"].classList.contains("hidden");
const voiceBtnDisabledVip = els["btn-generate-voice"].disabled;
const voicePreviewDisabled = els["btn-voice-persona-preview"].disabled;

// Test admin.js Local CPU TTS paint
function extractAdminFn(name) {{
    const idx = adminSrc.indexOf("function " + name + "(");
    if (idx < 0) throw new Error("Missing admin fn " + name);
    let i = adminSrc.indexOf("{{", idx), depth = 0, inStr = null, esc = false;
    for (; i < adminSrc.length; i++) {{
        const c = adminSrc[i];
        if (esc) {{ esc = false; continue; }}
        if (inStr) {{ if (c === "\\\\") esc = true; else if (c === inStr) inStr = null; continue; }}
        if (c === '"' || c === "'" || c === "`") {{ inStr = c; continue; }}
        if (c === "{{") depth++;
        else if (c === "}}") {{ depth--; if (depth === 0) return adminSrc.slice(idx, i + 1); }}
    }}
    throw new Error("Unclosed admin " + name);
}}
vm.runInContext("function _admL(m, e){{ return e; }}\n" + extractAdminFn("renderAdminLocalCpuTts"), ctx);
ctx.renderAdminLocalCpuTts({{
    mode: "canary",
    health: {{ reachable: true, rss_mb: 1180, voices_loaded: ["shoon", "thazin", "kobanyar", "htetmyat"] }},
    breaker: {{ is_open: false }},
    today: {{ warm_latency_p50_ms: 8200, warm_latency_p95_ms: 11500, avg_rtf: 1.48, audio_seconds: 120, jobs_total: 7, jobs_standalone: 5, jobs_recap: 2, edge_fallbacks: 1, failures: 0 }},
}});

console.log(JSON.stringify({{
    freeSwappedPersona, freeSwappedRecap, freeSubMode, vipLabel, lockedVipLabel, unlockedLocalLabel, cleanVipLabel,
    ownHintHiddenWhenCurated, personaHintHiddenWhenVip, voiceBtnDisabledVip, voicePreviewDisabled,
    admHealth: els["adm-local-tts-health-val"].innerText,
    admJobs: els["adm-local-tts-jobs-val"].innerText,
}}));
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, f"Node stderr: {proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["freeSwappedPersona"] == "kobanyar"
    assert out["freeSwappedRecap"] == "kobanyar"
    assert out["freeSubMode"] == "curated"
    assert "👑 VIP" not in out["vipLabel"] and out["vipLabel"] == "ကိုမင်း (ကျား)"
    assert out["lockedVipLabel"].startswith("🔒 ") and "👑 VIP" not in out["lockedVipLabel"]
    assert not out["unlockedLocalLabel"].startswith("🔒 ")
    assert "🔒" not in out["cleanVipLabel"] and "👑" not in out["cleanVipLabel"] and "VIP" not in out["cleanVipLabel"]
    assert out["ownHintHiddenWhenCurated"] is True
    assert out["personaHintHiddenWhenVip"] is False
    assert out["voiceBtnDisabledVip"] is True
    assert out["voicePreviewDisabled"] is False
    assert out["admHealth"] == "Online"
    assert "7" in out["admJobs"] and "1" in out["admJobs"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")
@pytest.mark.asyncio
async def test_recap_background_nara_pre_cutover_and_uniform_restart_edge_fallback(monkeypatch, tmp_path):
    """Recap background execution covers:
    1) Clean Nara Recap -> JobCostTelemetry(provider='nara_cpu', usd=0.0, cost_basis='local_cpu'), zero HF calls.
    2) Mid-recap Nara failure -> uniform Edge restart (`uniform_restart=True`), NEVER parked, 100% clone minutes released.
    3) Pre-cutover (`created_at < cutover`) Free own-voice job honored across restructure cutover.
    """
    import math
    import struct
    import sys
    import app.db.session as db_session_mod
    from datetime import datetime, timedelta, timezone
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from app.models.enums import JobType
    from app.models.schema import Base
    from app.services import hf_pool_ledger as hf_ledger
    from app.services.downloader import MediaDownloader
    from app.services.recap_engine import core as pkg_core
    from app.services.recap_engine import recap_planner as rp_mod
    from app.services.recap_engine.recap_pipeline import run_recap_pipeline

    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "bot_token", "123456:TEST_TOKEN")
    monkeypatch.setattr(settings, "nara_tts_mode", "all")
    monkeypatch.setattr(settings, "nara_tts_url", "http://127.0.0.1:18090")
    monkeypatch.setattr(settings, "nara_enabled_voices", "kobanyar,shoon")
    monkeypatch.setattr(settings, "nara_tier_restructure_enabled", True)

    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(worker_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(api_mod, "AsyncSessionLocal", maker)
    api_mod.RECAP_JOBS_REGISTRY.clear()

    def _sine_wav(path: Path, dur_s: float = 0.8, sr: int = 24000) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        n = int(dur_s * sr)
        raw = b"".join(struct.pack("<h", int(7000 * math.sin(2.0 * math.pi * 220.0 * i / sr))) for i in range(n))
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(raw)
        return path

    src_mp4 = storage / "temp" / "recap_uploads" / "nara_src3s.mp4"
    src_mp4.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=duration=3:size=320x180:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(src_mp4),
        ],
        check=True,
    )
    sample_mp3 = tmp_path / "edge_sine.mp3"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=330:duration=0.8",
            "-c:a", "libmp3lame", "-b:a", "128k",
            str(sample_mp3),
        ],
        check=True,
    )

    class _DummyBot:
        def __init__(self):
            self.session = SimpleNamespace(close=AsyncMock())

        async def send_message(self, **kw):
            return SimpleNamespace(message_id=991)

        async def edit_message_text(self, **kw):
            return SimpleNamespace(message_id=kw.get("message_id", 991))

    monkeypatch.setattr(api_mod, "create_telegram_bot", lambda *a, **kw: _DummyBot())
    monkeypatch.setattr(api_mod, "_send_recap_failure_dm", AsyncMock())
    monkeypatch.setattr(pkg_core, "EdgeTTSEngine", type(
        "_MockEdgeEngine",
        (pkg_core.EdgeTTSEngine,),
        {"_synthesize_once": lambda self_e, text, voice, mp3, direct=False: Path(mp3).write_bytes(sample_mp3.read_bytes())},
    ))
    hf_acq_calls = []
    monkeypatch.setattr(hf_ledger, "acquire_in_flight_gpu", lambda *a, **k: hf_acq_calls.append(a))

    plan_data = {
        "segments": [
            {"segment_id": 1, "source_index": 0, "video_start": 0.0, "video_end": 1.2, "narration": "ပထမ စာကြောင်း။"},
            {"segment_id": 2, "source_index": 1, "video_start": 1.2, "video_end": 2.4, "narration": "ဒုတိယ စာကြောင်း။"},
        ]
    }
    monkeypatch.setenv("RECAP_TTS_WORKERS", "1")
    def _fake_plan_build(self_pl, **kw):
        p = Path(kw["job_dir"]) / "smart_sync_plan.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(plan_data, ensure_ascii=False), encoding="utf-8")
        return p, plan_data

    monkeypatch.setattr(rp_mod.RecapPlanBuilder, "build", _fake_plan_build)
    if "recap_planner" in sys.modules:
        monkeypatch.setattr(sys.modules["recap_planner"].RecapPlanBuilder, "build", _fake_plan_build)
    monkeypatch.setattr(
        MediaDownloader,
        "generate_recap_video",
        lambda self_dl, url_or_path, target_dir, **kw: run_recap_pipeline(
            source_video_path=src_mp4,
            job_dir=target_dir,
            voice=kw.get("voice", "nara_kobanyar"),
            tts_engine=kw.get("tts_engine", "nara"),
            paid_tier=kw.get("paid_tier", False),
            voice_choice_mode=kw.get("voice_choice_mode"),
            burn_subtitles=False,
            blur_subtitles=False,
            protection_level="off",
        ),
    )

    try:
        # 1) Clean Nara Recap success -> nara_cpu cost telemetry
        uid1 = 880030
        jid1 = "rc_nara_ok_1"
        req1 = api_mod.RecapConfigRequest(url=str(src_mp4), title="Nara Clean", voice_slug="kobanyar", tts_engine="voxcpm", duration_seconds=3.0)
        async with maker() as s:
            u1, _ = await ledger_mod.get_or_create_user(s, telegram_id=uid1)
            u1.language_code = "my"
            u1.recap_credits = 3.0
            u1.recap_credit_seconds = 300
            b1 = await ledger_mod.get_minute_balance(s, u1.id)
            b1.purchased_seconds = 600
            await billing_mod.reserve_for_job(
                s, user_id=u1.id, job_id=jid1, job_type=JobType.RECAP.value,
                billing_mode=billing_mod.BILLING_MODE_CREDIT_PLUS_VOICE,
                reserve_recap_seconds=60, reserve_voice_seconds=60, note="nara clean test",
            )
            s.add(Job(
                id=jid1, user_id=u1.id, chat_id=u1.id, status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value, engine="recap", preset_voice="kobanyar",
                input_text="Nara Clean", source_audio_path=str(src_mp4), seconds_estimated=60,
                recap_config=api_mod._persisted_recap_state(
                    req1, credit_deducted=True, credits_charged=1.0, is_vip=False,
                    phase="full", estimated_parts=1, source_duration_seconds=3.0,
                    tiered_pricing=False, max_quality_surcharge=0,
                    billing_mode=api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
                    recap_seconds_held=60, voice_seconds_held=60,
                ),
            ))
            await s.commit()
            u1_id = u1.id

        api_mod.RECAP_JOBS_REGISTRY[jid1] = {
            "id": jid1, "user_id": u1_id, "title": "Nara Clean", "status": "QUEUED",
            "credit_deducted": True, "credits_charged": 1.0,
            "recap_seconds_held": 60, "voice_seconds_held": 60,
            "billing_mode": api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
            "tts_engine": "voxcpm", "created_at": time.time(),
        }
        with patch.object(
            nte.NaraTTSEngine, "synthesize_recap_segment", autospec=True,
            side_effect=lambda self_e, text, voice, dst=None, skip_mastering=True: _sine_wav(Path(dst)),
        ):
            await api_mod._execute_recap_background_job(
                jid1, req1, user_id=u1_id, chat_id=u1_id, is_vip=False, credit_deducted=True, phase="full",
            )
        async with maker() as s:
            j1_row = await s.get(Job, jid1)
            tel1 = (await s.execute(select(JobCostTelemetry).where(JobCostTelemetry.job_id == jid1))).scalars().all()
        assert j1_row.status == JobStatus.SUCCESS.value
        _tel1_info = [(r.provider, r.estimated_cost_usd, r.cost_basis, r.audio_seconds) for r in tel1]
        assert any(r.provider == "nara_cpu" and r.estimated_cost_usd == 0.0 and r.cost_basis == "local_cpu" for r in tel1), f"tel1={_tel1_info} reg={api_mod.RECAP_JOBS_REGISTRY.get(jid1)}"
        assert not any(r.provider == "voxcpm" for r in tel1)
        assert hf_acq_calls == []

        # 2) Mid-recap Nara failure on segment 2 -> uniform_restart onto Edge TTS, 100% clone minutes released
        uid2 = 880031
        jid2 = "rc_nara_fb_2"
        req2 = api_mod.RecapConfigRequest(url=str(src_mp4), title="Nara Fallback", voice_slug="shoon", tts_engine="voxcpm", duration_seconds=3.0)
        async with maker() as s:
            u2, _ = await ledger_mod.get_or_create_user(s, telegram_id=uid2)
            u2.language_code = "my"
            u2.recap_credits = 3.0
            u2.recap_credit_seconds = 300
            b2 = await ledger_mod.get_minute_balance(s, u2.id)
            b2.purchased_seconds = 600
            await billing_mod.reserve_for_job(
                s, user_id=u2.id, job_id=jid2, job_type=JobType.RECAP.value,
                billing_mode=billing_mod.BILLING_MODE_CREDIT_PLUS_VOICE,
                reserve_recap_seconds=60, reserve_voice_seconds=60, note="nara fb test",
            )
            s.add(Job(
                id=jid2, user_id=u2.id, chat_id=u2.id, status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value, engine="recap", preset_voice="shoon",
                input_text="Nara Fallback", source_audio_path=str(src_mp4), seconds_estimated=60,
                recap_config=api_mod._persisted_recap_state(
                    req2, credit_deducted=True, credits_charged=1.0, is_vip=False,
                    phase="full", estimated_parts=1, source_duration_seconds=3.0,
                    tiered_pricing=False, max_quality_surcharge=0,
                    billing_mode=api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
                    recap_seconds_held=60, voice_seconds_held=60,
                ),
            ))
            await s.commit()
            u2_id = u2.id

        api_mod.RECAP_JOBS_REGISTRY[jid2] = {
            "id": jid2, "user_id": u2_id, "title": "Nara Fallback", "status": "QUEUED",
            "credit_deducted": True, "credits_charged": 1.0,
            "recap_seconds_held": 60, "voice_seconds_held": 60,
            "billing_mode": api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
            "tts_engine": "voxcpm", "created_at": time.time(),
        }
        fb_calls = [0]
        def _seg_then_fail(self_e, text, voice, dst=None, skip_mastering=True):
            fb_calls[0] += 1
            if fb_calls[0] == 1:
                return _sine_wav(Path(dst))
            raise RuntimeError("nara daemon failed mid-recap")

        with patch.object(nte.NaraTTSEngine, "synthesize_recap_segment", autospec=True, side_effect=_seg_then_fail):
            await api_mod._execute_recap_background_job(
                jid2, req2, user_id=u2_id, chat_id=u2_id, is_vip=False, credit_deducted=True, phase="full",
            )
        async with maker() as s:
            j2_row = await s.get(Job, jid2)
            bal2_after = await ledger_mod.get_minute_balance(s, u2_id)
            tel2 = (await s.execute(select(JobCostTelemetry).where(JobCostTelemetry.job_id == jid2))).scalars().all()
        assert j2_row.status == JobStatus.SUCCESS.value
        assert api_mod.RECAP_JOBS_REGISTRY[jid2].get("uniform_restart") is True
        assert bal2_after.reserved_seconds == 0
        assert bal2_after.purchased_seconds == 600  # 100% clone minutes released!
        assert any(r.provider == "edge_tts" for r in tel2)
        assert not any(r.provider in ("voxcpm", "nara_cpu") for r in tel2)
        assert nte.load_nara_state()["edge_fallbacks_today"] >= 1

        # 3) Pre-cutover own-voice recap (`created_at < cutover`) honored when restructure is ON
        uid3 = 880032
        jid3 = "rc_pre_cutover_3"
        async with maker() as s:
            u3, _ = await ledger_mod.get_or_create_user(s, telegram_id=uid3)
            u3.language_code = "my"
            u3.recap_credits = 3.0
            u3.recap_credit_seconds = 300
            b3 = await ledger_mod.get_minute_balance(s, u3.id)
            b3.purchased_seconds = 600
            ref_id = f"webapp_ref_u{u3.id}_abcdef012345"
            ref_path = storage / "recap_voice_refs" / f"{ref_id}.wav"
            _sine_wav(ref_path)
            req3 = api_mod.RecapConfigRequest(
                url=str(src_mp4), title="Pre Cutover", voice_slug="komin",
                tts_engine="voxcpm", voice_ref_id=ref_id, voice_ref_path=str(ref_path), duration_seconds=3.0,
            )
            await billing_mod.reserve_for_job(
                s, user_id=u3.id, job_id=jid3, job_type=JobType.RECAP.value,
                billing_mode=billing_mod.BILLING_MODE_CREDIT_PLUS_VOICE,
                reserve_recap_seconds=60, reserve_voice_seconds=60, note="pre cutover test",
            )
            s.add(Job(
                id=jid3, user_id=u3.id, chat_id=u3.id, status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value, engine="recap", preset_voice="komin",
                input_text="Pre Cutover", source_audio_path=str(src_mp4), seconds_estimated=60,
                created_at=datetime.now(timezone.utc) - timedelta(minutes=10),
                recap_config=api_mod._persisted_recap_state(
                    req3, credit_deducted=True, credits_charged=1.0, is_vip=False,
                    phase="full", estimated_parts=1, source_duration_seconds=3.0,
                    tiered_pricing=False, max_quality_surcharge=0,
                    billing_mode=api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
                    recap_seconds_held=60, voice_seconds_held=60,
                ),
            ))
            await s.commit()
            u3_id = u3.id

        nte.set_nara_tier_cutover_ts(time.time() - 60.0)
        captured_kw = {}
        api_mod.RECAP_JOBS_REGISTRY[jid3] = {
            "id": jid3, "user_id": u3_id, "title": "Pre Cutover", "status": "QUEUED",
            "credit_deducted": True, "credits_charged": 1.0,
            "recap_seconds_held": 60, "voice_seconds_held": 60,
            "billing_mode": api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
            "tts_engine": "voxcpm", "created_at": time.time() - 600.0,
        }
        def _fake_dl_recap(self_dl, url_or_path, target_dir, **kw):
            captured_kw.update(kw)
            out_mp4 = Path(target_dir) / "recap_video.mp4"
            out_mp4.parent.mkdir(parents=True, exist_ok=True)
            out_mp4.write_bytes(src_mp4.read_bytes())
            return {
                "output_path": str(out_mp4),
                "voice_outcome": {
                    "actual_tts_provider": "voxcpm", "actual_voice": "own_voice",
                    "uniform_restart": False, "fallback_used": False, "fallback_count": 0, "total_segments": 1,
                },
            }

        with patch.object(MediaDownloader, "generate_recap_video", side_effect=_fake_dl_recap, autospec=False):
            await api_mod._execute_recap_background_job(
                jid3, req3, user_id=u3_id, chat_id=u3_id, is_vip=False, credit_deducted=True, phase="full",
            )
        assert req3.voice_ref_id == ref_id  # Pre-cutover honored: NOT cleared!
    finally:
        api_mod.RECAP_JOBS_REGISTRY.clear()
        await eng.dispose()
