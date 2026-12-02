"""Pool-Healthy-No-Fail unit pins (2026-12-03).

Covers §2 & §3.4 invariants:
  (a) Pinned Space quota-dead + another Space solvent -> disjoint mid-session re-pin
      (even when `repin_used` was already True) and job completes without `quota_exhausted`.
  (b) All reachable Spaces congestion/quota-refusing while ledger proves solvent capacity ->
      `WAITING_CHOICE` (normal park copy, 0s deducted, dead pin cleared), NEVER `FAILED`
      with `quota_exhausted`. "Pool full, retry later" (`worker_error_quota_exhausted`) is
      reserved strictly for zero-solvent ledger capacity.
  (c) User's own allowance exhaustion (`INSUFFICIENT_BALANCE` / `DAILY_MINUTE_LIMIT_EXCEEDED`)
      still fails fast even when the HF pool ledger is healthy.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
from pathlib import Path
import struct
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import wave

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import worker as worker_mod
from app.config import settings
from app.handlers import clone as clone_mod
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job, MinuteBalance, User
from app.services import billing as billing_mod
from app.services import free_gpu_overflow as free_gpu_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import key_rotation as kr_mod
from app.services import ledger as ledger_mod
from app.services import queue as queue_mod
from app.services import voice_choice as vc_mod
from app.services import voxcpm_engine as vox_mod
from app.services.i18n import t


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _make_wav(path: Path, duration_s: float = 2.5, sr: int = 44100) -> Path:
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


class _FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edited_text: list[dict] = []
        self.edited_markup: list[dict] = []
        self._next_mid = 900
        self.session = SimpleNamespace(close=AsyncMock())

    async def send_message(self, chat_id: int, text: str, reply_markup=None, **kw):
        self._next_mid += 1
        mid = self._next_mid
        self.sent.append(
            {"chat_id": chat_id, "message_id": mid, "text": text, "reply_markup": reply_markup}
        )
        return SimpleNamespace(message_id=mid)

    async def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup=None, **kw):
        self.edited_text.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup}
        )
        return SimpleNamespace(message_id=message_id)

    async def edit_message_reply_markup(self, chat_id: int, message_id: int, reply_markup=None, **kw):
        self.edited_markup.append(
            {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup}
        )
        return True

    async def send_audio(self, chat_id: int, audio=None, **kw):
        self._next_mid += 1
        return SimpleNamespace(message_id=self._next_mid)

    async def send_document(self, chat_id: int, document=None, **kw):
        self._next_mid += 1
        return SimpleNamespace(message_id=self._next_mid)

    async def delete_message(self, chat_id: int, message_id: int, **kw):
        return True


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
    vox_mod.VoxCPMEngine._token_cooldowns.clear()
    vox_mod.VoxCPMEngine._token_bind_rr_counters.clear()
    vox_mod.VoxCPMEngine._token_balances.clear()
    vox_mod.VoxCPMEngine._space_admission_prices.clear()
    vox_mod.VoxCPMEngine._last_admission_price = None
    yield kv
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()


@pytest_asyncio.fixture
async def ph_db_env(tmp_path, monkeypatch):
    import app.db.session as db_session_mod

    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "bot_token", "123456:TEST_TOKEN")
    monkeypatch.setattr(vox_mod, "TRANSIENT_RETRY_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(vox_mod.time, "sleep", lambda _s: None)

    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(worker_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(clone_mod, "AsyncSessionLocal", maker)
    try:
        yield maker, storage
    finally:
        await eng.dispose()


# ---------------------------------------------------------------------------
# §3.4(a) — Pinned Space quota-dead + another Space solvent -> disjoint re-pin & complete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a1_pinned_space_owner_quota_dead_repins_disjoint_mid_session_and_completes_free_job(
    ph_db_env, tmp_path, monkeypatch
):
    import gradio_client

    maker, _storage = ph_db_env
    monkeypatch.setattr(gradio_client, "handle_file", lambda p: p)
    monkeypatch.setattr(settings, "clone_session_slices_enabled", True)
    monkeypatch.setattr(worker_mod, "is_wav_edge_clipped", lambda _p: False)
    monkeypatch.setattr(worker_mod, "_implausible_audio_reason", lambda *a, **kw: None)
    monkeypatch.setattr(
        vox_mod,
        "master_voxcpm_audio",
        lambda raw, out, **kw: (Path(out).write_bytes(Path(raw).read_bytes()), Path(out))[1],
    )

    gen_wav = _make_wav(tmp_path / "gen_ok.wav", duration_s=3.0)
    tokens = [f"hf_pool_solv_{i:02d}" for i in range(10)]
    spaces = [
        "oneclick-org/voxcpm2-b",
        "oneclick-org/voxcpm2-a",
        "awints001/voxcpm2-a",
    ]
    now = time.time()
    hf_ledger.save_pool_state(
        {
            "tokens": {
                hf_ledger.token_digest(tok): {
                    "status": "ok",
                    "remaining_s": 260.0,
                    "base_s": 300.0,
                    "resets_at": "",
                    "cooldown_until": "",
                    "updated_at": _iso(now),
                }
                for tok in tokens
            },
            "space_gates": {sp: 60.0 for sp in spaces},
            "in_flight_gpu_s": 0.0,
        },
        now_ts=now,
    )
    monkeypatch.setattr(vox_mod, "get_available_hf_tokens", lambda: list(tokens))
    monkeypatch.setattr(vox_mod, "get_configured_spaces", lambda: list(spaces))

    s1_txt = ("က" * 520) + "။"
    s2_txt = ("ခ" * 540) + "။"
    full_text = f"{s1_txt} {s2_txt}"
    monkeypatch.setattr(worker_mod, "plan_session_slices", lambda _t: [s1_txt, s2_txt])

    seen_calls: list[tuple[str, str | None, str]] = []
    slice1_done = {"ok": False}

    class _IncidentClient:
        def __init__(self, sp: str, tok: str | None):
            self.sp = sp
            self.tok = tok

        def submit(self, *a, **kw):
            seen_calls.append((self.sp, self.tok, kw.get("api_name", "")))
            # Slice 1 succeeds on `oneclick-org/voxcpm2-b`, pinning it.
            if not slice1_done["ok"] and self.sp == "oneclick-org/voxcpm2-b":
                slice1_done["ok"] = True
                return SimpleNamespace(done=lambda: True, status=lambda: None, result=lambda: str(gen_wav))
            # Slice 2: `oneclick-org` account daily ZeroGPU quota is now dead across BOTH oneclick-org Spaces!
            if self.sp.startswith("oneclick-org/"):
                raise RuntimeError(
                    "You have exceeded your free ZeroGPU quota (82s requested vs. 82s left). "
                    "Try again in 22:17:10."
                )
            return SimpleNamespace(done=lambda: True, status=lambda: None, result=lambda: str(gen_wav))

    monkeypatch.setattr(
        vox_mod.VoxCPMEngine,
        "get_client",
        classmethod(lambda cls, sp, hf_token=None: _IncidentClient(sp, hf_token)),
    )

    uid = 7101
    jid = "b0eb52be-repin-success"
    bot = _FakeBot()
    async with maker() as s:
        s.add(User(id=uid, username="u7101", first_name="Free", language_code="my", account_category=AccountCategory.FREE.value))
        s.add(MinuteBalance(user_id=uid, daily_free_seconds=180, last_daily_grant_date=ledger_mod.get_current_daily_period()))
        await s.commit()
        await billing_mod.reserve_for_job(
            s,
            user_id=uid,
            job_id=jid,
            job_type=JobType.VOICE_CLONE.value,
            billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY,
            reserve_voice_seconds=87,
        )
        s.add(
            Job(
                id=jid,
                user_id=uid,
                chat_id=uid,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                preset_voice="komin",
                input_text=full_text,
                seconds_estimated=87,
            )
        )
        await s.commit()

    async with maker() as s:
        job = await s.get(Job, jid)
        ok = await worker_mod.process_single_job(s, job, bot=bot)
        await s.refresh(job)

    assert ok is True
    assert job.status == JobStatus.SUCCESS.value
    # Slice 2 calls: `oneclick-org/voxcpm2-b` refused once with 82s vs 82s, rotated to disjoint tokens,
    # tried `oneclick-org/voxcpm2-a` once, then succeeded on `awints001/voxcpm2-a`!
    s2_calls = seen_calls[1:]
    s2_pin_toks = {tok for sp, tok, _api in s2_calls if sp == "oneclick-org/voxcpm2-b"}
    s2_win_toks = {tok for sp, tok, _api in s2_calls if sp == "awints001/voxcpm2-a"}
    assert s2_win_toks
    assert s2_pin_toks.isdisjoint(s2_win_toks)
    # Caller token refused with `82s requested vs. 82s left` was NOT poisoned down to 82.0s in ledger
    for tok in s2_pin_toks:
        assert tok is not None
        rem_tok = hf_ledger.get_token_remaining_s(tok)
        assert rem_tok is not None and rem_tok > 150.0


def test_a2_mid_session_second_disjoint_repin_allowed_even_after_repin_used_when_quota_dead(
    tmp_path, monkeypatch
):
    import gradio_client

    monkeypatch.setattr(gradio_client, "handle_file", lambda p: p)
    monkeypatch.setattr(vox_mod.time, "sleep", lambda _s: None)
    gen_wav = _make_wav(tmp_path / "gen_a2.wav", duration_s=2.0)

    tokens = [f"hf_repin2_{i:02d}" for i in range(10)]
    spaces = ["sp1/voxcpm2", "sp2/voxcpm2", "sp3/voxcpm2"]
    now = time.time()
    hf_ledger.save_pool_state(
        {
            "tokens": {
                hf_ledger.token_digest(tok): {
                    "status": "ok",
                    "remaining_s": 280.0,
                    "base_s": 300.0,
                    "resets_at": "",
                    "cooldown_until": "",
                    "updated_at": _iso(now),
                }
                for tok in tokens
            },
            "space_gates": {sp: 60.0 for sp in spaces},
            "in_flight_gpu_s": 0.0,
        },
        now_ts=now,
    )

    eng = vox_mod.VoxCPMEngine(
        work_dir=tmp_path / "w_a2",
        spaces=spaces,
        hf_tokens=tokens,
    )
    # Simulate job that ALREADY pinned to `sp2/voxcpm2` after consuming its one-time non-quota re-pin!
    eng.pinned_space = "sp2/voxcpm2"
    eng.space_pin.repin_used = True

    calls: list[tuple[str, str | None]] = []

    class _QuotaDeadSp2Client:
        def __init__(self, sp: str, tok: str | None):
            self.sp = sp
            self.tok = tok

        def submit(self, *a, **kw):
            calls.append((self.sp, self.tok))
            if self.sp in ("sp1/voxcpm2", "sp2/voxcpm2"):
                raise RuntimeError("Exceeded ZeroGPU runs limit for today")
            return SimpleNamespace(done=lambda: True, status=lambda: None, result=lambda: str(gen_wav))

    monkeypatch.setattr(
        vox_mod.VoxCPMEngine,
        "get_client",
        classmethod(lambda cls, sp, hf_token=None: _QuotaDeadSp2Client(sp, hf_token)),
    )

    out = eng.synthesize(
        "က" * 120,
        tmp_path / "s3_out.wav",
        skip_mastering=True,
        allow_fallback=False,
        tier="free",
        session_mode=True,
    )
    assert out.is_file()
    assert eng.pinned_space == "sp3/voxcpm2"
    sp2_toks = {t for sp, t in calls if sp == "sp2/voxcpm2"}
    sp3_toks = {t for sp, t in calls if sp == "sp3/voxcpm2"}
    assert len(sp2_toks) == vox_mod.MAX_PINNED_QUOTA_REFUSALS == 3
    assert sp3_toks and sp2_toks.isdisjoint(sp3_toks)

    # Conversely, non-quota 5xx when `repin_used == True` still honors the single-repin guard
    eng_5xx = vox_mod.VoxCPMEngine(
        work_dir=tmp_path / "w_a2_5xx",
        spaces=["sp2/voxcpm2", "sp3/voxcpm2"],
        hf_tokens=tokens,
    )
    eng_5xx.pinned_space = "sp2/voxcpm2"
    eng_5xx.space_pin.repin_used = True
    seen_5xx: list[str] = []
    monkeypatch.setattr(
        vox_mod.VoxCPMEngine,
        "get_client",
        classmethod(
            lambda cls, sp, hf_token=None: SimpleNamespace(
                submit=lambda *a, **kw: (seen_5xx.append(sp), (_ for _ in ()).throw(RuntimeError("HTTP 502 Bad Gateway")))
            )
        ),
    )
    with pytest.raises(RuntimeError):
        eng_5xx.synthesize(
            "စမ်းသပ်။",
            tmp_path / "fail_5xx.wav",
            skip_mastering=True,
            allow_fallback=False,
            tier="free",
            session_mode=True,
        )
    assert all(sp == "sp2/voxcpm2" for sp in seen_5xx)


# ---------------------------------------------------------------------------
# §3.4(b) — All Spaces congestion-refusing + ledger solvent -> WAITING_CHOICE, not FAILED
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b1_all_spaces_congestion_refusing_with_solvent_ledger_parks_waiting_choice_and_clears_dead_pin(
    ph_db_env, tmp_path, monkeypatch, caplog
):
    import gradio_client

    maker, _storage = ph_db_env
    monkeypatch.setattr(gradio_client, "handle_file", lambda p: p)
    monkeypatch.setattr(settings, "clone_session_slices_enabled", True)
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", True)

    tokens = [f"hf_healthy_{i:02d}" for i in range(12)]
    spaces = ["oneclick-org/voxcpm2-b", "oneclick-org/voxcpm2-a"]
    now = time.time()
    hf_ledger.save_pool_state(
        {
            "tokens": {
                hf_ledger.token_digest(tok): {
                    "status": "ok",
                    "remaining_s": 250.0,
                    "base_s": 300.0,
                    "resets_at": "",
                    "cooldown_until": "",
                    "updated_at": _iso(now),
                }
                for tok in tokens
            },
            "space_gates": {sp: 60.0 for sp in spaces},
            "in_flight_gpu_s": 0.0,
        },
        now_ts=now,
    )
    monkeypatch.setattr(vox_mod, "get_available_hf_tokens", lambda: list(tokens))
    monkeypatch.setattr(vox_mod, "get_configured_spaces", lambda: list(spaces))

    s1_txt = ("က" * 480) + "။"
    s2_txt = ("ခ" * 480) + "။"
    monkeypatch.setattr(worker_mod, "plan_session_slices", lambda _t: [s1_txt, s2_txt])

    gen_wav = _make_wav(tmp_path / "s1_ok.wav", duration_s=3.0)
    s1_completed = {"done": False}

    class _AllCongestedAfterSlice1Client:
        def __init__(self, sp: str, tok: str | None):
            self.sp = sp
            self.tok = tok

        def submit(self, *a, **kw):
            if not s1_completed["done"] and kw.get("api_name") == "/generate_session":
                s1_completed["done"] = True
                return SimpleNamespace(done=lambda: True, status=lambda: None, result=lambda: str(gen_wav))
            # Slice 2 session AND legacy /generate chunks hit Space-account ZeroGPU quota on every Space!
            raise RuntimeError(
                "You have exceeded your free ZeroGPU quota (82s requested vs. 82s left). "
                "Try again in 22:17:10."
            )

    monkeypatch.setattr(
        vox_mod.VoxCPMEngine,
        "get_client",
        classmethod(lambda cls, sp, hf_token=None: _AllCongestedAfterSlice1Client(sp, hf_token)),
    )

    uid = 7201
    jid = "b0eb52be-park-not-fail"
    bot = _FakeBot()
    async with maker() as s:
        s.add(User(id=uid, username="u7201", first_name="Free", language_code="my", account_category=AccountCategory.FREE.value))
        s.add(MinuteBalance(user_id=uid, daily_free_seconds=180, last_daily_grant_date=ledger_mod.get_current_daily_period()))
        await s.commit()
        await billing_mod.reserve_for_job(
            s,
            user_id=uid,
            job_id=jid,
            job_type=JobType.VOICE_CLONE.value,
            billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY,
            reserve_voice_seconds=87,
        )
        s.add(
            Job(
                id=jid,
                user_id=uid,
                chat_id=uid,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                preset_voice="komin",
                input_text=f"{s1_txt} {s2_txt}",
                seconds_estimated=87,
            )
        )
        await s.commit()

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.worker"):
        async with maker() as s:
            job = await s.get(Job, jid)
            ok = await worker_mod.process_single_job(s, job, bot=bot)
            await s.refresh(job)
            snap = await billing_mod.get_wallet_snapshot(s, uid)

    assert ok is False
    assert job.status == JobStatus.WAITING_CHOICE.value
    assert job.error_message is None
    assert snap["reserved_voice_seconds"] == 87
    st = vc_mod.parse_choice_state(job.voice_choice_state)
    assert st is not None
    assert st["tier"] == "free"
    assert st["park_reason"] == "congestion"
    assert st["completed_units"] == 1
    assert st["total_units"] == 2
    assert st["pinned_space"] is None  # Dead pin cleared so resume walks healthy Spaces
    assert free_gpu_mod.is_free_gpu_queued(st) is False
    # Normal park messaging sent — NEVER "GPU pool ခဏ ပြည့်နေပါတယ်"
    assert len(bot.sent) == 1
    assert "အခမဲ့ မိနစ် လုံးဝ မဖြတ်ထားပါဘူး" in bot.sent[0]["text"]
    assert "GPU pool ခဏ ပြည့်နေပါတယ်" not in bot.sent[0]["text"]
    assert not any("reason=quota_exhausted" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_b2_pool_full_message_only_when_ledger_has_no_solvent_capacity_and_park_cap_uses_busy_copy(
    ph_db_env, monkeypatch, caplog
):
    maker, _storage = ph_db_env
    monkeypatch.setattr(settings, "free_gpu_overflow_enabled", False)
    now = time.time()

    # 1. Seeded ledger with ZERO solvent capacity -> fail-fast + `worker_error_quota_exhausted` ("GPU pool full")
    hf_ledger.save_pool_state(
        {
            "tokens": {
                hf_ledger.token_digest("hf_dry_1"): {
                    "status": "ok",
                    "remaining_s": 12.0,
                    "base_s": 300.0,
                    "resets_at": "",
                    "cooldown_until": "",
                    "updated_at": _iso(now),
                },
            },
            "space_gates": {"awints001/voxcpm2-a": 60.0},
            "in_flight_gpu_s": 0.0,
        },
        now_ts=now,
    )
    monkeypatch.setattr(
        vox_mod.VoxCPMEngine,
        "synthesize",
        lambda self_e, *a, **kw: (_ for _ in ()).throw(
            vox_mod.VoxCPMQuotaExhaustedError("all pool tokens below gate")
        ),
    )

    async with maker() as s:
        s.add(User(id=7301, username="u7301", first_name="F", language_code="my", account_category=AccountCategory.FREE.value))
        s.add(MinuteBalance(user_id=7301, daily_free_seconds=180, last_daily_grant_date=ledger_mod.get_current_daily_period()))
        await s.commit()
        await billing_mod.reserve_for_job(
            s, user_id=7301, job_id="j_dry_fail", job_type=JobType.VOICE_CLONE.value,
            billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY, reserve_voice_seconds=45,
        )
        s.add(Job(id="j_dry_fail", user_id=7301, chat_id=7301, status=JobStatus.QUEUED.value, job_type=JobType.VOICE_CLONE.value, engine="voxcpm", preset_voice="komin", input_text="မင်္ဂလာပါ", seconds_estimated=45))
        await s.commit()

    async with maker() as s:
        j_dry = await s.get(Job, "j_dry_fail")
        await worker_mod.process_single_job(s, j_dry, bot=None)
        await s.refresh(j_dry)
        snap_dry = await billing_mod.get_wallet_snapshot(s, 7301)

    assert j_dry.status == JobStatus.FAILED.value
    assert snap_dry["reserved_voice_seconds"] == 0
    assert "GPU pool ခဏ ပြည့်နေပါတယ်" in (j_dry.error_message or "")

    # 2. Seeded SOLVENT ledger + 20 global free parked jobs (`free_park_cap`) -> busy queue message, NEVER "GPU pool full"
    hf_ledger.save_pool_state(
        {
            "tokens": {
                hf_ledger.token_digest("hf_solv_1"): {
                    "status": "ok",
                    "remaining_s": 280.0,
                    "base_s": 300.0,
                    "resets_at": "",
                    "cooldown_until": "",
                    "updated_at": _iso(now),
                },
            },
            "space_gates": {"awints001/voxcpm2-a": 60.0},
            "in_flight_gpu_s": 0.0,
        },
        now_ts=now,
    )
    async with maker() as s:
        for i in range(queue_mod.MAX_GLOBAL_FREE_PARKED_JOBS):
            uid_p = 7400 + i
            s.add(User(id=uid_p, username=f"p{uid_p}", first_name="P", account_category=AccountCategory.FREE.value))
            s.add(Job(id=f"j_park_{i}", user_id=uid_p, chat_id=uid_p, status=JobStatus.WAITING_CHOICE.value, job_type=JobType.VOICE_CLONE.value, engine="voxcpm", input_text="x"))
        s.add(User(id=7499, username="u7499", first_name="F", language_code="my", account_category=AccountCategory.FREE.value))
        s.add(MinuteBalance(user_id=7499, daily_free_seconds=180, last_daily_grant_date=ledger_mod.get_current_daily_period()))
        await s.commit()
        await billing_mod.reserve_for_job(
            s, user_id=7499, job_id="j_cap_21", job_type=JobType.VOICE_CLONE.value,
            billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY, reserve_voice_seconds=45,
        )
        s.add(Job(id="j_cap_21", user_id=7499, chat_id=7499, status=JobStatus.QUEUED.value, job_type=JobType.VOICE_CLONE.value, engine="voxcpm", preset_voice="komin", input_text="မင်္ဂလာပါ", seconds_estimated=45))
        await s.commit()

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.worker"):
        async with maker() as s:
            j_cap = await s.get(Job, "j_cap_21")
            await worker_mod.process_single_job(s, j_cap, bot=None)
            await s.refresh(j_cap)
            snap_cap = await billing_mod.get_wallet_snapshot(s, 7499)

    assert j_cap.status == JobStatus.FAILED.value
    assert snap_cap["reserved_voice_seconds"] == 0
    assert "GPU pool ခဏ ပြည့်နေပါတယ်" not in (j_cap.error_message or "")
    assert t("worker_error_free_park_cap", "my", bal="3m") == j_cap.error_message
    assert any("reason=free_park_cap" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# §3.4(c) — User's own allowance exhaustion -> still fail-fast
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c_user_allowance_exhaustion_still_fails_fast_even_when_pool_ledger_is_healthy(
    ph_db_env, monkeypatch
):
    maker, _storage = ph_db_env
    now = time.time()
    hf_ledger.save_pool_state(
        {
            "tokens": {
                hf_ledger.token_digest(f"hf_rich_{i}"): {
                    "status": "ok",
                    "remaining_s": 300.0,
                    "base_s": 300.0,
                    "resets_at": "",
                    "cooldown_until": "",
                    "updated_at": _iso(now),
                }
                for i in range(10)
            },
            "space_gates": {"awints001/voxcpm2-a": 60.0},
            "in_flight_gpu_s": 0.0,
        },
        now_ts=now,
    )

    monkeypatch.setattr(settings, "voice_daily_limit_minutes_free", 3)
    today = ledger_mod.get_current_daily_period()
    async with maker() as s:
        # User 7501: 0s free allowance remaining today -> INSUFFICIENT_BALANCE fail-fast
        s.add(User(id=7501, username="u7501", first_name="ZeroBal", account_category=AccountCategory.FREE.value))
        s.add(MinuteBalance(user_id=7501, daily_free_seconds=0, welcome_seconds=0, last_daily_grant_date=today))

        # User 7502: already consumed full daily free limit today via prior completed job -> DAILY_MINUTE_LIMIT_EXCEEDED
        s.add(User(id=7502, username="u7502", first_name="CapHit", account_category=AccountCategory.FREE.value))
        s.add(MinuteBalance(user_id=7502, daily_free_seconds=0, welcome_seconds=300, last_daily_grant_date=today))
        cap_secs = int(settings.voice_daily_limit_minutes_free * 60)
        s.add(
            Job(
                id="j_prior_used",
                user_id=7502,
                chat_id=7502,
                status=JobStatus.SUCCESS.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                input_text="prior",
                seconds_estimated=cap_secs,
                seconds_consumed=cap_secs,
            )
        )
        await s.commit()

        job_insuff, status_insuff = await queue_mod.create_voice_clone_job(
            s,
            user_id=7501,
            text="မင်္ဂလာပါ ခင်ဗျာ။",
            preset_voice="komin",
            chat_id=7501,
        )
        assert job_insuff is None
        assert status_insuff == "INSUFFICIENT_BALANCE"

        job_daily, status_daily = await queue_mod.create_voice_clone_job(
            s,
            user_id=7502,
            text="မင်္ဂလာပါ ခင်ဗျာ။",
            preset_voice="komin",
            chat_id=7502,
        )
        assert job_daily is None
        assert status_daily == "DAILY_MINUTE_LIMIT_EXCEEDED"
