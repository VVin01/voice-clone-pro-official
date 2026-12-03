"""Recap-Healthy-No-Fail unit & integration pins (2026-12-03).

Covers §2 & §3.3 invariants (incident `rc_1796270226_766abc`):
1. Seeded solvent pool ledger + Space/account ZeroGPU quota refusal -> segment retries
   on healthy Spaces (`_vox_synthesize_with_retry` does walk 2/2, clearing dead Space pin)
   and completes without failing; unseeded/dry ledger keeps `0 extra walks`.
2. When all segment walks hit Space/account quota refusal while the pool ledger proves
   solvent capacity -> Free recap raises `RecapParkRequested(tier='free', ...)` and
   parks in `WAITING_CHOICE` (0 credits/minutes deducted, checkpoint preserved, dead pin
   cleared, honest busy-server copy — NEVER `FAILED` or "pool is full").
3. Resumed Free recap reuses completed checkpointed segments, completes remaining segments,
   and settles its single submit-time reservation once (zero double-charge).
4. Unseeded or zero-solvent ledger -> legitimate `RecapFreeQuotaExhaustedError` fail-fast
   with 100% refund; global Free park-cap overflow with a healthy ledger uses
   `worker_error_free_park_cap` (never claiming the GPU pool is full).
5. User's own allowance exhaustion (Recap Credits / Voice Clone Minutes) still fails fast
   even when the HF pool ledger is healthy.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import wave

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import worker as worker_mod
from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job, MinuteBalance, User, utc_now
from app.services import billing as billing_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import key_rotation as kr_mod
from app.services import ledger as ledger_mod
from app.services import queue as queue_mod
from app.services import voice_choice as vc_mod
from app.services import voxcpm_engine as vox_mod
from app.services.i18n import t
from app.services.recap_engine import core as pkg_core
from app.services.recap_engine import exceptions as recap_exc
from app.services.recap_engine import voxcpm_engine as recap_vox_mod
from app.webapp import api as api_mod

REPO_ROOT = Path(__file__).resolve().parents[2]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _make_wav(path: Path, duration_s: float = 1.0, sr: int = 44100) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(duration_s * sr))
    samples = bytearray()
    for i in range(n_frames):
        val = int(6000 * math.sin(2.0 * math.pi * 220.0 * (i / sr)))
        samples.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(samples))
    return path


def _seed_healthy_pool_ledger(now: float, *, count: int = 93, total_count: int = 101) -> None:
    """Seed a healthy HF pool ledger (~18,340s across 93/101 solvent tokens)."""
    tokens: dict[str, dict] = {}
    for i in range(total_count):
        solvent = i < count
        tokens[hf_ledger.token_digest(f"hf_recap_pool_{i:03d}")] = {
            "status": "ok",
            "remaining_s": 197.2 if solvent else 10.0,
            "base_s": 300.0,
            "resets_at": _iso(now + 3600),
            "cooldown_until": "",
            "updated_at": _iso(now),
        }
    hf_ledger.save_pool_state(
        {
            "tokens": tokens,
            "space_gates": {
                "awints001/voxcpm2-a": 60.0,
                "oneclick-org/voxcpm2-a": 60.0,
                "oneclick-org/voxcpm2-b": 60.0,
            },
            "in_flight_gpu_s": 0.0,
        },
        now_ts=now,
    )


def _seed_dry_pool_ledger(now: float) -> None:
    """Seed an exhausted HF pool ledger (0 solvent tokens at >=45s gate)."""
    hf_ledger.save_pool_state(
        {
            "tokens": {
                hf_ledger.token_digest(f"hf_dry_{i}"): {
                    "status": "ok",
                    "remaining_s": 12.0,
                    "base_s": 300.0,
                    "resets_at": _iso(now + 1800),
                    "cooldown_until": "",
                    "updated_at": _iso(now),
                }
                for i in range(6)
            },
            "space_gates": {"awints001/voxcpm2-a": 60.0},
            "in_flight_gpu_s": 0.0,
        },
        now_ts=now,
    )


@pytest.fixture(autouse=True)
def _isolated_ledger_kv(monkeypatch):
    kv: dict[str, str] = {}
    for mod in (kr_mod, hf_ledger):
        monkeypatch.setattr(mod, "botsetting_sync_read", lambda k: kv.get(str(k)))
        monkeypatch.setattr(
            mod,
            "botsetting_sync_write",
            lambda k, v: (kv.__setitem__(str(k), str(v)) is None) or True,
        )
        monkeypatch.setattr(
            mod,
            "botsetting_sync_delete",
            lambda k: (kv.pop(str(k), None) is not None) or True,
        )
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()
    for mod in (vox_mod, recap_vox_mod):
        mod.VoxCPMEngine._token_cooldowns.clear()
        mod.VoxCPMEngine._token_bind_rr_counters.clear()
        mod.VoxCPMEngine._token_balances.clear()
        mod.VoxCPMEngine._space_admission_prices.clear()
        mod.VoxCPMEngine._last_admission_price = None
    yield kv
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()


@pytest_asyncio.fixture
async def rh_db_env(tmp_path, monkeypatch):
    import app.db.session as db_session_mod

    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "bot_token", "123456:TEST_TOKEN")
    monkeypatch.setattr(pkg_core, "_VOX_TRANSIENT_BACKOFF_S", 0.0)
    monkeypatch.setattr(vox_mod, "TRANSIENT_RETRY_BACKOFF_SECONDS", 0.0)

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


async def _seed_free_recap_user(
    session: AsyncSession,
    user_id: int,
    *,
    voice_seconds: int = 300,
    recap_credits: int = 3,
    lang: str = "my",
) -> User:
    today = ledger_mod.get_current_daily_period()
    u = User(
        id=user_id,
        username=f"free_u_{user_id}",
        first_name=f"Free{user_id}",
        language_code=lang,
        account_category=AccountCategory.FREE.value,
        recap_credits=float(recap_credits),
        recap_credit_seconds=int(recap_credits) * 60,
    )
    mb = MinuteBalance(
        user_id=user_id,
        daily_free_seconds=voice_seconds,
        welcome_seconds=0,
        last_daily_grant_date=today,
    )
    session.add_all([u, mb])
    await session.commit()
    return u


# ---------------------------------------------------------------------------
# 1. Segment-level retry (`_vox_synthesize_with_retry`) on healthy vs dry ledger
# ---------------------------------------------------------------------------


def test_1_free_recap_segment_retry_walks_healthy_space_when_ledger_solvent_and_skips_when_dry(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(pkg_core, "_VOX_TRANSIENT_BACKOFF_S", 0.0)
    sync = pkg_core.EdgeSmartSync.__new__(pkg_core.EdgeSmartSync)
    sync.paid_tier = False
    logs: list[str] = []
    sync.log = logs.append

    jm = vox_mod.JobQuotaMemory()
    sp_pin = vox_mod.JobSpacePin(initial_space="awints001/voxcpm2-a")
    calls: list[dict] = []

    class _IncidentVox:
        def __init__(self) -> None:
            self.job_memory = jm
            self.space_pin = sp_pin

        @property
        def pinned_space(self):
            return self.space_pin.pinned_space

        @pinned_space.setter
        def pinned_space(self, val):
            self.space_pin.pinned_space = val

        def synthesize(self, *, text, output_wav, **kw):
            calls.append({"pinned": self.pinned_space, **kw})
            if len(calls) == 1:
                # Incident rc_1796270226_766abc: 3 Space quota refusals cut Walk 1
                self.job_memory.record_quota_dead_space("awints001/voxcpm2-a")
                raise vox_mod.VoxCPMQuotaExhaustedError(
                    "VoxCPM 2 quota exhausted on every space/token available to this job: "
                    "You have exceeded your free ZeroGPU quota"
                )
            return _make_wav(Path(output_wav), duration_s=1.2)

    # (a) Seeded healthy ledger (93/101 solvent) -> Walk 2 clears dead pin & succeeds!
    _seed_healthy_pool_ledger(time.time())
    vox_healthy = _IncidentVox()
    budget_53s = pkg_core.vox_failover_budget(11.2, 180, paid=False)
    assert budget_53s == pytest.approx(53.0)

    produced, err = sync._vox_synthesize_with_retry(
        vox_healthy,
        speak="ပထမ စာကြောင်း စမ်းသပ်ချက်။",
        dst=tmp_path / "seg1_ok.wav",
        ctrl_prompt="ctrl",
        persona_ref_wav=None,
        persona_ref_text="",
        preset_v="komin",
        speed_float=1.0,
        budget_seconds=budget_53s,
    )
    assert err is None
    assert produced is not None and Path(produced).is_file()
    assert len(calls) == 2
    assert calls[0]["pinned"] == "awints001/voxcpm2-a"
    assert calls[1]["pinned"] is None  # dead Space pin cleared before Walk 2!
    assert all(c["total_timeout"] == pytest.approx(53.0) for c in calls)

    # (b) Seeded zero-solvent ledger -> 0 extra walks (`len(dry_calls) == 1`)
    _seed_dry_pool_ledger(time.time())
    dry_calls: list[int] = []

    class _DryVox:
        def synthesize(self, **kw):
            dry_calls.append(1)
            raise vox_mod.VoxCPMQuotaExhaustedError("all tokens dry")

    prod_dry, err_dry = sync._vox_synthesize_with_retry(
        _DryVox(),
        speak="စာကြောင်း။",
        dst=tmp_path / "seg_dry.wav",
        ctrl_prompt="ctrl",
        persona_ref_wav=None,
        persona_ref_text="",
        preset_v="komin",
        speed_float=1.0,
        budget_seconds=53.0,
    )
    assert prod_dry is None
    assert isinstance(err_dry, vox_mod.VoxCPMQuotaExhaustedError)
    assert len(dry_calls) == 1


# ---------------------------------------------------------------------------
# 2. Core segment classification (`EdgeSmartSync._produce_segment_audio` / `run`)
# ---------------------------------------------------------------------------


def test_2_free_recap_core_classifies_space_quota_as_park_when_solvent_and_fail_fast_when_dry(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(pkg_core, "_VOX_TRANSIENT_BACKOFF_S", 0.0)

    def _make_runner():
        runner = pkg_core.EdgeSmartSync.__new__(pkg_core.EdgeSmartSync)
        runner.log = lambda _m: None
        runner.progress = lambda _a, _b, _c: None
        runner.overlays = {}
        runner.voice = "voxcpm_komin"
        runner.paid_tier = False
        runner.voice_choice_mode = None
        runner.ffprobe = shutil.which("ffprobe") or "/usr/bin/ffprobe"
        runner.max_video_speed = 1.25
        return runner

    seg = {
        "segment_id": 1,
        "source_index": 0,
        "video_start": 0.0,
        "video_end": 11.2,
        "narration": "ဇာတ်လမ်း အပိုင်း တစ် စာသား ဖြစ်ပါတယ်။",
    }

    edge_calls: list[int] = []

    class _EdgeSpy:
        def generate_channel99_voice(self, *_a, **_kw):
            edge_calls.append(1)
            raise AssertionError("Edge fallback is forbidden on VoxCPM recaps")

    class _AlwaysRefusingVox:
        def __init__(self) -> None:
            self.job_memory = vox_mod.JobQuotaMemory()
            self.space_pin = vox_mod.JobSpacePin(initial_space="awints001/voxcpm2-a")
            self.quota_refusals = 3
            self.space_timeouts: dict[str, int] = {}

        @property
        def pinned_space(self):
            return self.space_pin.pinned_space

        @pinned_space.setter
        def pinned_space(self, val):
            self.space_pin.pinned_space = val

        def synthesize(self, **_kw):
            self.job_memory.record_quota_dead_space("awints001/voxcpm2-a")
            raise vox_mod.VoxCPMQuotaExhaustedError(
                "You have exceeded your free ZeroGPU quota on awints001/voxcpm2-a"
            )

    def _invoke(vox_inst):
        parts = tmp_path / f"parts_{id(vox_inst)}"
        parts.mkdir(parents=True, exist_ok=True)
        return _make_runner()._produce_segment_audio(
            1,
            seg,
            paths=SimpleNamespace(tts_parts=parts),
            checkpoint={"audio": {}},
            fingerprint_voice="voxcpm_komin",
            engine_provider="voxcpm",
            use_gemini=False,
            gem_engine=None,
            gemini_voice_name="",
            use_voxcpm=True,
            vox_engine=vox_inst,
            persona_ref_wav=None,
            persona_ref_text="",
            _global_preset_v="komin",
            voxcpm_speed_float=1.0,
            effective_rate="+0%",
            effective_pitch="+0Hz",
            base_edge_voice="my-MM-ThihaNeural",
            engine=_EdgeSpy(),
            short_pauses=False,
            total_segments=5,
        )

    # (a) Seeded solvent ledger -> RecapParkRequested (NOT RecapFreeQuotaExhaustedError!)
    _seed_healthy_pool_ledger(time.time())
    with pytest.raises(recap_exc.RecapParkRequested) as park_info:
        _invoke(_AlwaysRefusingVox())
    assert park_info.value.tier == "free"
    assert park_info.value.reason_tag == "space_quota_congestion"
    assert park_info.value.pinned_space is None
    assert park_info.value.total_units == 5
    assert edge_calls == []

    # (b) Unseeded ledger -> RecapFreeQuotaExhaustedError fail-fast
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    with pytest.raises(recap_exc.RecapFreeQuotaExhaustedError):
        _invoke(_AlwaysRefusingVox())
    assert edge_calls == []

    # (c) Seeded dry ledger (0 solvent tokens) -> RecapFreeQuotaExhaustedError fail-fast
    _seed_dry_pool_ledger(time.time())
    with pytest.raises(recap_exc.RecapFreeQuotaExhaustedError):
        _invoke(_AlwaysRefusingVox())
    assert edge_calls == []


# ---------------------------------------------------------------------------
# 3. End-to-End Free Recap Park -> Sweep Auto-Resume -> Single Settlement
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")
@pytest.mark.asyncio
async def test_3_e2e_free_recap_healthy_pool_parks_waiting_choice_resumes_and_settles_once(
    rh_db_env, tmp_path, monkeypatch, caplog
):
    maker, storage = rh_db_env
    now = time.time()
    _seed_healthy_pool_ledger(now, count=93, total_count=101)

    uid = 6900323039
    job_id = "rc_1796270226_766abc"

    src_mp4 = storage / "temp" / "recap_uploads" / "free_src3s.mp4"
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

    job_dir = storage / "recap_output" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    plan_data = {
        "segments": [
            {"segment_id": 1, "source_index": 0, "video_start": 0.0, "video_end": 1.0, "narration": "ပထမ စာကြောင်း။"},
            {"segment_id": 2, "source_index": 1, "video_start": 1.0, "video_end": 2.0, "narration": "ဒုတိယ စာကြောင်း။"},
            {"segment_id": 3, "source_index": 2, "video_start": 2.0, "video_end": 3.0, "narration": "တတိယ စာကြောင်း။"},
        ]
    }
    (job_dir / "smart_sync_plan.json").write_text(
        json.dumps(plan_data, ensure_ascii=False), encoding="utf-8"
    )

    req = api_mod.RecapConfigRequest(
        url=str(src_mp4),
        title="Free Recap Healthy Pool Test",
        voice_slug="komin",
        tts_engine="voxcpm",
    )

    async with maker() as session:
        await _seed_free_recap_user(session, uid, voice_seconds=300, recap_credits=3, lang="my")
        await billing_mod.reserve_for_job(
            session,
            user_id=uid,
            job_id=job_id,
            job_type=JobType.RECAP.value,
            billing_mode=billing_mod.BILLING_MODE_CREDIT_PLUS_VOICE,
            reserve_recap_seconds=60,
            reserve_voice_seconds=60,
            note="Free recap reserve",
        )
        db_job = Job(
            id=job_id,
            user_id=uid,
            chat_id=uid,
            status=JobStatus.QUEUED.value,
            job_type=JobType.RECAP.value,
            engine="recap",
            preset_voice="komin",
            input_text="Free Recap Healthy Pool Test",
            source_audio_path=str(src_mp4),
            seconds_estimated=60,
            recap_config=api_mod._persisted_recap_state(
                req,
                credit_deducted=True,
                credits_charged=1.0,
                is_vip=False,
                phase="full",
                estimated_parts=1,
                source_duration_seconds=3.0,
                tiered_pricing=False,
                max_quality_surcharge=0,
                billing_mode=api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
                recap_seconds_held=60,
                voice_seconds_held=60,
            ),
        )
        session.add(db_job)
        await session.commit()

    phase_state = {"congested": True, "seg1_synth_calls": 0, "seg2_synth_calls": 0}

    class _SpaceQuotaThenHealthyVox:
        def __init__(self, **kw):
            self.job_memory = kw.get("job_memory")
            self.space_pin = kw.get("space_pin") or vox_mod.JobSpacePin()
            self.quota_refusals = 0
            self.space_timeouts: dict[str, int] = {}

        @property
        def pinned_space(self):
            return self.space_pin.pinned_space

        @pinned_space.setter
        def pinned_space(self, val):
            self.space_pin.pinned_space = val

        def _adapt_reference_for_clone(self, p):
            return Path(p)

        def synthesize(self, text, output_wav, **kw):
            if "ပထမ" in text:
                phase_state["seg1_synth_calls"] += 1
                self.space_pin.pin_if_unset("awints001/voxcpm2-a")
                return _make_wav(Path(output_wav), duration_s=0.9)
            if "ဒုတိယ" in text:
                phase_state["seg2_synth_calls"] += 1
                if phase_state["congested"]:
                    self.quota_refusals += 3
                    if self.job_memory is not None:
                        self.job_memory.record_quota_dead_space("awints001/voxcpm2-a")
                    raise recap_vox_mod.VoxCPMQuotaExhaustedError(
                        "awints001/voxcpm2-a x2, oneclick-org/voxcpm2-a x1 ZeroGPU quota refused"
                    )
            self.space_pin.pin_if_unset("oneclick-org/voxcpm2-b")
            return _make_wav(Path(output_wav), duration_s=0.9)

    monkeypatch.setattr(recap_vox_mod, "VoxCPMEngine", _SpaceQuotaThenHealthyVox)
    monkeypatch.setenv("RECAP_TTS_WORKERS", "1")

    from app.services.downloader import MediaDownloader
    from app.services.recap_engine import recap_planner as rp_mod
    from app.services.recap_engine.recap_pipeline import run_recap_pipeline

    monkeypatch.setattr(
        rp_mod.RecapPlanBuilder,
        "build",
        lambda self_pl, **kw: (job_dir / "smart_sync_plan.json", plan_data),
    )
    if "recap_planner" in sys.modules:
        monkeypatch.setattr(
            sys.modules["recap_planner"].RecapPlanBuilder,
            "build",
            lambda self_pl, **kw: (job_dir / "smart_sync_plan.json", plan_data),
        )

    def _real_pipeline_bridge(self_dl, url_or_path, target_dir, **kw):
        return run_recap_pipeline(
            source_video_path=src_mp4,
            job_dir=target_dir,
            voice=kw.get("voice", "voxcpm_komin"),
            tts_engine="voxcpm",
            paid_tier=kw.get("paid_tier", False),
            voice_choice_mode=kw.get("voice_choice_mode"),
            burn_subtitles=False,
            blur_subtitles=False,
            protection_level="off",
        )

    monkeypatch.setattr(MediaDownloader, "generate_recap_video", _real_pipeline_bridge)

    sent_messages: list[dict] = []
    failure_dms: list[dict] = []

    class _FakeBot:
        def __init__(self):
            self.session = SimpleNamespace(close=AsyncMock())

        async def send_message(self, **kw):
            sent_messages.append(kw)
            return SimpleNamespace(message_id=881)

        async def edit_message_text(self, **kw):
            sent_messages.append(kw)
            return SimpleNamespace(message_id=kw.get("message_id", 881))

    monkeypatch.setattr(api_mod, "create_telegram_bot", lambda *a, **kw: _FakeBot())
    monkeypatch.setattr(
        api_mod,
        "_send_recap_failure_dm",
        AsyncMock(side_effect=lambda **kw: failure_dms.append(kw)),
    )

    api_mod.RECAP_JOBS_REGISTRY[job_id] = {
        "id": job_id,
        "user_id": uid,
        "title": "Free Recap Healthy Pool Test",
        "status": "QUEUED",
        "credit_deducted": True,
        "credits_charged": 1.0,
        "recap_seconds_held": 60,
        "voice_seconds_held": 60,
        "billing_mode": api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
        "tts_engine": "voxcpm",
    }

    caplog.clear()
    with caplog.at_level(logging.INFO):
        await api_mod._execute_recap_background_job(
            job_id,
            req,
            user_id=uid,
            chat_id=uid,
            is_vip=False,
            credit_deducted=True,
            phase="full",
        )

    # --- Verify Run 1 parked in WAITING_CHOICE (NOT FAILED!) ---
    async with maker() as session:
        parked_job = await session.get(Job, job_id)
        snap_parked = await billing_mod.get_wallet_snapshot(session, uid)

    assert parked_job.status == JobStatus.WAITING_CHOICE.value
    assert api_mod.RECAP_JOBS_REGISTRY[job_id]["status"] == "WAITING_CHOICE"
    assert failure_dms == []
    assert phase_state["seg1_synth_calls"] == 1
    assert phase_state["seg2_synth_calls"] == 2  # Walk 1 + healthy-ledger Walk 2 before parking!

    # 0 credits/minutes settled or lost while parked; reservation held intact
    assert snap_parked["reserved_recap_seconds"] == 60
    assert snap_parked["reserved_voice_seconds"] == 60
    assert snap_parked["available_recap_seconds"] == 120  # 180 granted - 60 held
    assert snap_parked["available_voice_seconds"] == 240  # 300 granted - 60 held

    vc_state = vc_mod.parse_choice_state(parked_job.voice_choice_state)
    assert vc_state["tier"] == "free"
    assert vc_state["park_reason"] == "congestion"
    assert vc_state["completed_units"] == 1
    assert vc_state["total_units"] == 3
    assert vc_state["pinned_space"] is None  # Dead Space pin cleared!

    ckpt_path = job_dir / "edge_tts_smart_sync" / "checkpoint.json"
    ckpt_data = json.loads(ckpt_path.read_text(encoding="utf-8"))
    assert len(ckpt_data["audio"]) == 1
    assert "pinned_space" not in ckpt_data

    # Honest user-facing message: NEVER says GPU pool / GPU quota is full!
    assert len(sent_messages) == 1
    prompt_txt = sent_messages[0]["text"]
    assert "GPU pool ခဏ ပြည့်နေပါတယ်" not in prompt_txt
    assert "GPU quota ပြည့်နေလို့ပါ" not in prompt_txt
    assert "ဆာဗာ အသုံးပြုသူ များနေလို့ပါ" in prompt_txt
    vc_meta = api_mod.RECAP_JOBS_REGISTRY[job_id]["voice_choice"]
    assert "GPU quota ပြည့်နေလို့ပါ" not in vc_meta["prompt_text"]

    assert any(
        "dp_park_event action=parked tier=free kind=recap" in r.getMessage()
        and f"job={job_id}" in r.getMessage()
        and "reason=space_quota_congestion" in r.getMessage()
        for r in caplog.records
    )

    # --- Advance dwell past 120s & run resumer sweep -> flips WAITING_CHOICE -> QUEUED ---
    async with maker() as session:
        pj = await session.get(Job, job_id)
        st_dwell = vc_mod.parse_choice_state(pj.voice_choice_state)
        st_dwell["parked_at"] = time.time() - 130.0
        st_dwell["first_parked_at"] = time.time() - 130.0
        pj.voice_choice_state = vc_mod.dump_choice_state(st_dwell)
        await session.commit()

    sweep_counts = await vc_mod.sweep_parked_jobs(bot=_FakeBot())
    assert sweep_counts["resumed"] == 1

    async with maker() as session:
        resumed_job = await session.get(Job, job_id)
        resumed_user = await session.get(User, uid)
        assert resumed_job.status == JobStatus.QUEUED.value
        st_after_sweep = vc_mod.parse_choice_state(resumed_job.voice_choice_state)
        assert st_after_sweep["resume_count"] == 1
        plan = api_mod._recap_redispatch_plan(resumed_job, resumed_user)

    # --- Run 2: Space congestion clears; resumed job reuses Seg 1 & settles ONCE ---
    phase_state["congested"] = False
    api_mod.RECAP_JOBS_REGISTRY[job_id] = plan["entry"]
    await api_mod._execute_recap_background_job(
        job_id,
        plan["cfg"],
        user_id=uid,
        chat_id=uid,
        is_vip=plan["is_vip"],
        credit_deducted=plan["credit_deducted"],
        phase=plan["phase"],
        voice_choice_mode=plan["voice_choice_mode"],
        dp_resume=plan["dp_resume"],
    )

    async with maker() as session:
        done_job = await session.get(Job, job_id)
        snap_done = await billing_mod.get_wallet_snapshot(session, uid)

    assert done_job.status == JobStatus.SUCCESS.value
    assert phase_state["seg1_synth_calls"] == 1  # Segment 1 reused from checkpoint!
    assert snap_done["reserved_recap_seconds"] == 0
    assert snap_done["reserved_voice_seconds"] == 0
    # Single settlement (3s output -> <=60s settled, zero double-charge!)
    assert snap_done["available_recap_seconds"] >= 120
    assert snap_done["available_voice_seconds"] >= 240


# ---------------------------------------------------------------------------
# 4. Dry ledger fail-fast vs Healthy ledger park-cap overflow copy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_4_driver_free_recap_dry_ledger_fails_fast_vs_park_cap_overflow_never_says_pool_full(
    rh_db_env, tmp_path, monkeypatch, caplog
):
    maker, storage = rh_db_env
    monkeypatch.setattr(api_mod, "_send_recap_failure_dm", AsyncMock())

    # (a) Seeded zero-solvent ledger -> legitimate fail-fast (`worker_error_quota_exhausted`) + 100% refund
    _seed_dry_pool_ledger(time.time())
    uid_dry = 8101
    jid_dry = "rc_dry_pool_01"
    local_src = tmp_path / "dummy_src.mp4"
    local_src.write_bytes(b"fake_mp4_bytes")
    req_dry = api_mod.RecapConfigRequest(
        url=str(local_src),
        title="Dry Pool Recap",
        voice_slug="komin",
        tts_engine="voxcpm",
    )
    async with maker() as session:
        await _seed_free_recap_user(session, uid_dry, voice_seconds=300, recap_credits=2, lang="en")
        await billing_mod.reserve_for_job(
            session,
            user_id=uid_dry,
            job_id=jid_dry,
            job_type=JobType.RECAP.value,
            billing_mode=billing_mod.BILLING_MODE_CREDIT_PLUS_VOICE,
            reserve_recap_seconds=60,
            reserve_voice_seconds=60,
        )
        session.add(
            Job(
                id=jid_dry,
                user_id=uid_dry,
                chat_id=uid_dry,
                status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                preset_voice="komin",
            )
        )
        await session.commit()

    from app.services.downloader import MediaDownloader

    monkeypatch.setattr(
        MediaDownloader,
        "generate_recap_video",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            recap_exc.RecapFreeQuotaExhaustedError("VoxCPM free quota exhausted")
        ),
    )
    monkeypatch.setattr(api_mod, "validate_public_url", lambda _u: None, raising=False)
    import app.services.url_safety as url_safety_mod

    monkeypatch.setattr(url_safety_mod, "validate_public_url", lambda _u: None)

    api_mod.RECAP_JOBS_REGISTRY[jid_dry] = {
        "id": jid_dry,
        "user_id": uid_dry,
        "title": "Dry Pool Recap",
        "status": "QUEUED",
        "credit_deducted": True,
        "credits_charged": 1.0,
        "recap_seconds_held": 60,
        "voice_seconds_held": 60,
        "billing_mode": api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
        "tts_engine": "voxcpm",
    }
    await api_mod._execute_recap_background_job(
        jid_dry, req_dry, user_id=uid_dry, chat_id=uid_dry, is_vip=False, credit_deducted=True
    )

    async with maker() as session:
        j_dry_row = await session.get(Job, jid_dry)
        snap_dry = await billing_mod.get_wallet_snapshot(session, uid_dry)
    assert j_dry_row.status == JobStatus.FAILED.value
    assert "free Clone GPU pool is temporarily full" in (j_dry_row.error_message or "")
    assert snap_dry["reserved_recap_seconds"] == 0
    assert snap_dry["reserved_voice_seconds"] == 0
    assert snap_dry["available_recap_seconds"] == 120
    assert snap_dry["available_voice_seconds"] == 300

    # (b) Healthy ledger + MAX_GLOBAL_FREE_PARKED_JOBS full -> `worker_error_free_park_cap` (NOT pool full!)
    _seed_healthy_pool_ledger(time.time())
    uid_cap = 8102
    jid_cap = "rc_park_cap_21"
    async with maker() as session:
        for i in range(queue_mod.MAX_GLOBAL_FREE_PARKED_JOBS):
            p_uid = 8200 + i
            session.add(
                User(
                    id=p_uid,
                    username=f"pk_{p_uid}",
                    first_name="P",
                    account_category=AccountCategory.FREE.value,
                )
            )
            session.add(
                Job(
                    id=f"rc_existing_park_{i}",
                    user_id=p_uid,
                    chat_id=p_uid,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.RECAP.value if i % 2 == 0 else JobType.VOICE_CLONE.value,
                    engine="recap" if i % 2 == 0 else "voxcpm",
                )
            )
        await _seed_free_recap_user(session, uid_cap, voice_seconds=300, recap_credits=2, lang="en")
        await billing_mod.reserve_for_job(
            session,
            user_id=uid_cap,
            job_id=jid_cap,
            job_type=JobType.RECAP.value,
            billing_mode=billing_mod.BILLING_MODE_CREDIT_PLUS_VOICE,
            reserve_recap_seconds=60,
            reserve_voice_seconds=60,
        )
        session.add(
            Job(
                id=jid_cap,
                user_id=uid_cap,
                chat_id=uid_cap,
                status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                preset_voice="komin",
            )
        )
        await session.commit()
        assert await queue_mod.count_free_parked_jobs(session) == queue_mod.MAX_GLOBAL_FREE_PARKED_JOBS

    monkeypatch.setattr(
        MediaDownloader,
        "generate_recap_video",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            recap_exc.RecapParkRequested(
                "Free congestion at seg 1",
                completed_units=0,
                total_units=4,
                tier="free",
                reason_tag="space_quota_congestion",
                quota_refusals=3,
            )
        ),
    )
    api_mod.RECAP_JOBS_REGISTRY[jid_cap] = {
        "id": jid_cap,
        "user_id": uid_cap,
        "title": "Park Cap Recap",
        "status": "QUEUED",
        "credit_deducted": True,
        "credits_charged": 1.0,
        "recap_seconds_held": 60,
        "voice_seconds_held": 60,
        "billing_mode": api_mod._RECAP_BILLING_CREDIT_PLUS_VOICE,
        "tts_engine": "voxcpm",
    }
    caplog.clear()
    with caplog.at_level(logging.INFO):
        await api_mod._execute_recap_background_job(
            jid_cap, req_dry, user_id=uid_cap, chat_id=uid_cap, is_vip=False, credit_deducted=True
        )

    async with maker() as session:
        j_cap_row = await session.get(Job, jid_cap)
        snap_cap = await billing_mod.get_wallet_snapshot(session, uid_cap)
    assert j_cap_row.status == JobStatus.FAILED.value
    assert "pool is temporarily full" not in (j_cap_row.error_message or "")
    assert "waiting queue is full" in (j_cap_row.error_message or "")
    assert snap_cap["reserved_recap_seconds"] == 0
    assert snap_cap["reserved_voice_seconds"] == 0
    assert snap_cap["available_recap_seconds"] == 120
    assert snap_cap["available_voice_seconds"] == 300
    assert any("reason=free_park_cap" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 5. i18n parity & user's own allowance fail-fast when pool is healthy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_5_i18n_parity_and_user_allowance_exhaustion_still_fails_fast(rh_db_env):
    maker, _storage = rh_db_env
    _seed_healthy_pool_ledger(time.time())

    en_msgs = json.loads((REPO_ROOT / "locales" / "en" / "messages.json").read_text(encoding="utf-8"))
    my_msgs = json.loads((REPO_ROOT / "locales" / "my" / "messages.json").read_text(encoding="utf-8"))
    for d in (en_msgs, my_msgs):
        assert "dp_park_prompt_recap_free" in d
        for ph in ("{done}", "{total}", "{eta}"):
            assert ph in d["dp_park_prompt_recap_free"]
    assert "pool" not in en_msgs["dp_park_prompt_recap_free"].lower()
    assert "quota" not in en_msgs["dp_park_prompt_recap_free"].lower()
    assert "quota" not in my_msgs["dp_park_prompt_recap_free"].lower()

    async with maker() as session:
        # 0 Recap Credits, plenty of Voice Minutes -> InsufficientRecapCreditsError fail-fast
        await _seed_free_recap_user(session, 8501, voice_seconds=300, recap_credits=0)
        with pytest.raises(billing_mod.InsufficientRecapCreditsError):
            await billing_mod.reserve_for_job(
                session,
                user_id=8501,
                job_id="rc_no_credits",
                job_type=JobType.RECAP.value,
                billing_mode=billing_mod.BILLING_MODE_CREDIT_PLUS_VOICE,
                reserve_recap_seconds=60,
                reserve_voice_seconds=60,
            )

        # Plenty of Recap Credits, 0 Voice Minutes -> InsufficientVoiceMinutesError fail-fast
        await _seed_free_recap_user(session, 8502, voice_seconds=0, recap_credits=3)
        with pytest.raises(billing_mod.InsufficientVoiceMinutesError):
            await billing_mod.reserve_for_job(
                session,
                user_id=8502,
                job_id="rc_no_voice",
                job_type=JobType.RECAP.value,
                billing_mode=billing_mod.BILLING_MODE_CREDIT_PLUS_VOICE,
                reserve_recap_seconds=60,
                reserve_voice_seconds=60,
            )
