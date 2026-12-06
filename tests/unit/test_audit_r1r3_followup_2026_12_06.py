"""Regression tests for Audit Follow-up — R1+R3 Remainder (2026-12-06).

Covers:
- §2 E4-1 remainder: ``uniform_restart=True`` sets ``fallback_used=True`` in
  checkpoint, ``smart_sync_plan_edge_tts.json``, and ``result["voice_outcome"]``.
- §3 C7-1: ``voice_choice.sweep_parked_jobs`` falls back to ``job.created_at``
  for the park safety valve (Paid 24h / Free 2h) when ``voice_choice_state`` is
  unparseable or missing/zero on both ``parked_at`` and ``first_parked_at``,
  never blindly resumes unparseable rows, and leaves well-formed states unchanged.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
import time
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job, User
from app.services import free_gpu_overflow as free_gpu_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import key_rotation as kr_mod
from app.services import voice_choice as vc_mod
from app.services.i18n import t
from app.services.ledger import get_minute_balance, get_or_create_user
from app.webapp import api as api_mod

pytestmark_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg not available"
)


# ── Shared fixtures for C7-1 tests ───────────────────────────────────


@pytest.fixture
def _isolated_kv(monkeypatch):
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
    monkeypatch.setattr(hf_ledger, "botsetting_sync_read", lambda k: kv.get(str(k)))
    monkeypatch.setattr(
        hf_ledger,
        "botsetting_sync_write",
        lambda k, v: (kv.__setitem__(str(k), str(v)) is None) or True,
    )
    monkeypatch.setattr(
        hf_ledger,
        "botsetting_sync_delete",
        lambda k: (kv.pop(str(k), None) is not None) or True,
    )
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    yield kv
    hf_ledger.reset_ledger_for_tests(clear_store=True)


def _seed_solvent_pool(available_s: float = 5000.0) -> None:
    now = time.time()
    hf_ledger.save_pool_state({
        "tokens": {
            hf_ledger.token_digest("tok_followup"): {
                "status": "ok",
                "remaining_s": available_s,
                "base_s": available_s,
                "resets_at": datetime.fromtimestamp(now + 3600, tz=timezone.utc).isoformat(),
                "cooldown_until": "",
                "updated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
            }
        },
        "space_gates": {},
        "in_flight_gpu_s": 0.0,
    })


@pytest_asyncio.fixture
async def park_db(tmp_path, monkeypatch, _isolated_kv):
    import app.db.session as db_session_mod

    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(free_gpu_mod, "free_gpu_overflow_enabled", lambda: False)

    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    try:
        yield maker
    finally:
        await eng.dispose()


async def _create_parked_job(
    session: AsyncSession,
    *,
    user_id: int,
    account_category: str,
    raw_state: str | None,
    created_age_s: float,
    job_type: str = JobType.VOICE_CLONE.value,
    reserve_s: int = 30,
) -> Job:
    user, _ = await get_or_create_user(session, telegram_id=user_id)
    user.account_category = account_category
    bal = await get_minute_balance(session, user.id)
    if account_category == AccountCategory.PURCHASED.value:
        bal.purchased_seconds = 600
    else:
        bal.daily_free_seconds = 600
    await session.commit()

    jid = f"vc_fu_{uuid.uuid4().hex[:10]}"
    created_dt = datetime.now(timezone.utc) - timedelta(seconds=created_age_s)
    job = Job(
        id=jid,
        user_id=user.id,
        chat_id=user.id,
        status=JobStatus.WAITING_CHOICE.value,
        job_type=job_type,
        engine="voxcpm",
        seconds_estimated=reserve_s,
        voice_choice_state=raw_state,
        created_at=created_dt,
    )
    session.add(job)
    await session.commit()
    return job


async def _fetch_job(maker: async_sessionmaker, job_id: str) -> Job:
    async with maker() as s:
        row = await s.get(Job, job_id)
        assert row is not None
        return row


# ── §3 C7-1: Paid & Free park safety-valve created_at fallback ───────


@pytest.mark.asyncio
async def test_c7_1_unparseable_state_paid_and_free_valve_expiry_and_fresh_park(park_db, monkeypatch):
    # Even when GPU pool capacity looks healthy, unparseable state MUST NEVER resume.
    _seed_solvent_pool(5000.0)
    monkeypatch.setattr(vc_mod, "voxcpm_capacity_available", lambda: True)

    async with park_db() as s:
        paid_old = await _create_parked_job(
            s,
            user_id=71001,
            account_category=AccountCategory.PURCHASED.value,
            raw_state="{corrupt-json",
            created_age_s=vc_mod.PARK_SAFETY_VALVE_SECONDS + 180,
        )
        paid_fresh = await _create_parked_job(
            s,
            user_id=71002,
            account_category=AccountCategory.PURCHASED.value,
            raw_state='{"no_kind_key": true}',
            created_age_s=600,
        )
        free_old = await _create_parked_job(
            s,
            user_id=71003,
            account_category=AccountCategory.FREE.value,
            raw_state="not json at all",
            created_age_s=vc_mod.FREE_PARK_SAFETY_VALVE_SECONDS + 180,
        )
        free_fresh = await _create_parked_job(
            s,
            user_id=71004,
            account_category=AccountCategory.FREE.value,
            raw_state=None,
            created_age_s=600,
        )

    counts = await vc_mod.sweep_parked_jobs()
    assert counts["expired"] == 2
    assert counts["still_parked"] == 2
    assert counts["resumed"] == 0

    j_paid_old = await _fetch_job(park_db, paid_old.id)
    j_paid_fresh = await _fetch_job(park_db, paid_fresh.id)
    j_free_old = await _fetch_job(park_db, free_old.id)
    j_free_fresh = await _fetch_job(park_db, free_fresh.id)

    assert j_paid_old.status == JobStatus.FAILED.value
    assert j_paid_old.error_message == t("dp_park_expired_error", "my")
    assert j_paid_fresh.status == JobStatus.WAITING_CHOICE.value

    assert j_free_old.status == JobStatus.FAILED.value
    assert j_free_old.error_message == t("dp_park_expired_error_free", "my")
    assert j_free_fresh.status == JobStatus.WAITING_CHOICE.value


@pytest.mark.asyncio
async def test_c7_1_missing_parked_at_with_valid_first_parked_at_unchanged(park_db, monkeypatch):
    # Pool congested -> never resumes, purely exercises valve boundary.
    monkeypatch.setattr(vc_mod, "voxcpm_capacity_available", lambda: False)
    now = time.time()

    async with park_db() as s:
        # Free: parked_at=0, valid fresh first_parked_at (even with old created_at) -> MUST stay parked
        free_fpa_fresh = await _create_parked_job(
            s,
            user_id=72001,
            account_category=AccountCategory.FREE.value,
            raw_state=json.dumps({
                "v": 2,
                "kind": vc_mod.KIND_CLONE,
                "tier": vc_mod.TIER_FREE,
                "parked_at": 0,
                "first_parked_at": now - 300.0,
            }),
            created_age_s=vc_mod.FREE_PARK_SAFETY_VALVE_SECONDS + 3600,
        )
        # Free: parked_at=0, valid stale first_parked_at (even with fresh created_at) -> MUST expire
        free_fpa_old = await _create_parked_job(
            s,
            user_id=72002,
            account_category=AccountCategory.FREE.value,
            raw_state=json.dumps({
                "v": 2,
                "kind": vc_mod.KIND_CLONE,
                "tier": vc_mod.TIER_FREE,
                "parked_at": 0,
                "first_parked_at": now - (vc_mod.FREE_PARK_SAFETY_VALVE_SECONDS + 180),
            }),
            created_age_s=60.0,
        )
        # Paid: valid fresh parked_at (even with old created_at) -> MUST stay parked
        paid_pa_fresh = await _create_parked_job(
            s,
            user_id=72003,
            account_category=AccountCategory.PURCHASED.value,
            raw_state=json.dumps({
                "v": 2,
                "kind": vc_mod.KIND_CLONE,
                "parked_at": now - 300.0,
            }),
            created_age_s=vc_mod.PARK_SAFETY_VALVE_SECONDS + 3600,
        )
        # Paid: valid stale parked_at (even with fresh created_at) -> MUST expire
        paid_pa_old = await _create_parked_job(
            s,
            user_id=72004,
            account_category=AccountCategory.PURCHASED.value,
            raw_state=json.dumps({
                "v": 2,
                "kind": vc_mod.KIND_CLONE,
                "parked_at": now - (vc_mod.PARK_SAFETY_VALVE_SECONDS + 180),
            }),
            created_age_s=60.0,
        )

    counts = await vc_mod.sweep_parked_jobs()
    assert counts["expired"] == 2
    assert counts["still_parked"] == 2

    assert (await _fetch_job(park_db, free_fpa_fresh.id)).status == JobStatus.WAITING_CHOICE.value
    assert (await _fetch_job(park_db, free_fpa_old.id)).status == JobStatus.FAILED.value
    assert (await _fetch_job(park_db, paid_pa_fresh.id)).status == JobStatus.WAITING_CHOICE.value
    assert (await _fetch_job(park_db, paid_pa_old.id)).status == JobStatus.FAILED.value


@pytest.mark.asyncio
async def test_c7_1_missing_both_timestamps_falls_back_to_created_at_paid_and_free(park_db, monkeypatch):
    monkeypatch.setattr(vc_mod, "voxcpm_capacity_available", lambda: False)

    async with park_db() as s:
        paid_missing_old = await _create_parked_job(
            s,
            user_id=73001,
            account_category=AccountCategory.PURCHASED.value,
            raw_state=json.dumps({
                "v": 2,
                "kind": vc_mod.KIND_CLONE,
                "parked_at": 0,
            }),
            created_age_s=vc_mod.PARK_SAFETY_VALVE_SECONDS + 180,
        )
        paid_missing_fresh = await _create_parked_job(
            s,
            user_id=73002,
            account_category=AccountCategory.PURCHASED.value,
            raw_state=json.dumps({
                "v": 2,
                "kind": vc_mod.KIND_CLONE,
            }),
            created_age_s=300.0,
        )
        free_missing_old = await _create_parked_job(
            s,
            user_id=73003,
            account_category=AccountCategory.FREE.value,
            raw_state=json.dumps({
                "v": 2,
                "kind": vc_mod.KIND_CLONE,
                "tier": vc_mod.TIER_FREE,
                "parked_at": 0,
                "first_parked_at": 0,
            }),
            created_age_s=vc_mod.FREE_PARK_SAFETY_VALVE_SECONDS + 180,
        )
        free_missing_fresh = await _create_parked_job(
            s,
            user_id=73004,
            account_category=AccountCategory.FREE.value,
            raw_state=json.dumps({
                "v": 2,
                "kind": vc_mod.KIND_CLONE,
                "tier": vc_mod.TIER_FREE,
            }),
            created_age_s=300.0,
        )

    counts = await vc_mod.sweep_parked_jobs()
    assert counts["expired"] == 2
    assert counts["still_parked"] == 2

    j_paid_old = await _fetch_job(park_db, paid_missing_old.id)
    j_paid_fresh = await _fetch_job(park_db, paid_missing_fresh.id)
    j_free_old = await _fetch_job(park_db, free_missing_old.id)
    j_free_fresh = await _fetch_job(park_db, free_missing_fresh.id)

    assert j_paid_old.status == JobStatus.FAILED.value
    assert j_paid_old.error_message == t("dp_park_expired_error", "my")
    assert j_paid_fresh.status == JobStatus.WAITING_CHOICE.value

    assert j_free_old.status == JobStatus.FAILED.value
    assert j_free_old.error_message == t("dp_park_expired_error_free", "my")
    assert j_free_fresh.status == JobStatus.WAITING_CHOICE.value


def test_c7_1_naive_created_at_treated_as_utc():
    aware = datetime.now(timezone.utc) - timedelta(hours=3)
    naive = aware.replace(tzinfo=None)
    j_aware = Job(id="tz1", user_id=1, created_at=aware)
    j_naive = Job(id="tz2", user_id=1, created_at=naive)
    assert abs(vc_mod._job_created_at_epoch(j_aware) - vc_mod._job_created_at_epoch(j_naive)) < 0.001


# ── §2 E4-1 remainder: uniform_restart => fallback_used=True ─────────


def _write_wav(path: Path, seconds: float = 0.6, freq: int = 660) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", f"sine=frequency={freq}:duration={seconds}",
            "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(path),
        ],
        check=True,
    )
    return path


@pytestmark_ffmpeg
def test_e4_1_uniform_restart_sets_fallback_used_true_everywhere(tmp_path, monkeypatch):
    import app.services.curated_voices as cv
    import app.services.recap_engine.core as core
    import app.services.recap_engine.gemini_tts_engine as gem_mod

    job = tmp_path / "job_e4_1"
    job.mkdir()
    src = job / "source.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=duration=3:size=320x180:rate=30",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(src),
        ],
        check=True,
    )
    (job / "smart_sync_plan.json").write_text(
        json.dumps({
            "segments": [
                {"video_start": 0.0, "video_end": 1.5, "narration": "ပထမ စာကြောင်း ဖြစ်ပါတယ်"},
                {"video_start": 1.5, "video_end": 3.0, "narration": "ဒုတိယ စာကြောင်း ဖြစ်ပါတယ်"},
            ]
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    class _FakeEdge:
        def __init__(self, **kw):
            self.work_dir = Path(kw.get("work_dir") or ".")

        def generate_channel99_voice(self, text, voice):
            return _write_wav(self.work_dir / f"edge_{abs(hash(text)) % 99999}.wav", freq=440)

    class _FakeGemini:
        calls = 0

        def __init__(self, **kw):
            self.work_dir = Path(kw.get("work_dir") or ".")

        def generate_channel99_voice(self, text, voice):
            _FakeGemini.calls += 1
            if "ဒုတိယ" in text:
                raise RuntimeError("fake gemini exhausted mid-job")
            return _write_wav(self.work_dir / f"gem_{_FakeGemini.calls}.wav", freq=660)

    monkeypatch.setattr(core, "EdgeTTSEngine", _FakeEdge)
    monkeypatch.setattr(gem_mod, "GeminiTTSEngine", _FakeGemini)
    monkeypatch.setattr(gem_mod, "collect_gemini_keys", lambda: ["dummy-key"])
    monkeypatch.setattr(
        cv,
        "synthesize_curated_persona",
        lambda text, persona_id, output_wav, speed=1.1, log_fn=None: _write_wav(Path(output_wav), freq=550),
    )

    sync = core.EdgeSmartSync(
        job_dir=str(job),
        source_path=str(src),
        plan_path=str(job / "smart_sync_plan.json"),
        voice="voxcpm_komin",
        output_ratio="Original",
        mirror_video=False,
        zoom_factor=1.0,
        overlays={"tts_engine": "gemini", "gemini_voice": "Charon", "is_female": False},
        log=lambda _m: None,
    )
    res = sync.run()
    out_plan = json.loads(
        (job / "edge_tts_smart_sync" / "smart_sync_plan_edge_tts.json").read_text(encoding="utf-8")
    )
    ckpt = json.loads(
        (job / "edge_tts_smart_sync" / "checkpoint.json").read_text(encoding="utf-8")
    )

    assert out_plan["tts_provider"] == "edge_tts"
    assert out_plan["uniform_restart"] is True
    assert out_plan["fallback_used"] is True
    assert out_plan["fallback_segments"] == []

    assert ckpt["uniform_restart"] is True
    assert ckpt["fallback_used"] is True

    assert res["voice_outcome"]["uniform_restart"] is True
    assert res["voice_outcome"]["fallback_used"] is True

    merged = api_mod._read_recap_voice_outcome(job)
    assert merged["actual_tts_provider"] == "edge_tts"
    assert merged["uniform_restart"] is True
    assert merged["fallback_used"] is True
