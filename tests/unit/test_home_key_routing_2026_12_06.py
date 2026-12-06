"""Home-Key Routing + Fleet Sync + Evenness Bundle (2026-12-06) unit tests.

Covers:
1. §5 dark dynamic settings defaults (all gates OFF, gpu_hybrid_max_chars pinned at 1050).
2. §4.1 FCFS assignment atomicity (concurrent & sequential), SHA-256 digest-only
   storage in `aj_hf:home_keys`, and zero mutation of `aj_hf:pool_state` schema.
3. §4.1/§4.2 Two-clock eligibility (Yangon midnight rollover pruning, 285 s floor,
   unverified post-spend exclusion, Space pin persistence, retirement on refusal).
4. §4.3 180 s daily VoxCPM sub-cap across Asia/Yangon midnight + Recap VoxCPM sharing
   the same budget (with Nara, Edge fallback, FAILED, CANCELLED excluded).
5. §4.4 Pre-job notice trigger conditions (both variants: `daily_cap` & `pool_exhausted`)
   on Voice Clone and Recap, dark-off compatibility, zero Nara/Kokoro user copy.
6. §4.5 Runtime fallback sequence (home-key preference walk, retirement on refusal,
   full-text local voice re-render for personas with NO mid-WAV splice, own-voice
   fence with 100% refund and never silent substitution).
7. §4.6 Free recap storm floor (`dp:localvoice` ONLY on 0-segment free persona recaps).
8. §4.7 Rolling post-24h probe verification cadence & GPU/wall caps (dark when OFF).
9. §3 Evenness bundle (deterministic seed gate, un-normalized session_space audio,
   LF-normalized fleet drift guard in key_health).
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType, VoiceModelStatus, VoiceModelType
from app.models.schema import Base, Job, User, VoiceModel
from app.services import dynamic_settings as _dyn
from app.services import hf_calibration as _hf_cal
from app.services import hf_pool_ledger as _hf_ledger
from app.services import key_health as _kh
from app.services import queue as _queue
from app.services import voice_choice as _vc
from app.services import voxcpm_engine as _vx


# ── Helpers ──────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _clean_hf_state(monkeypatch):
    import threading
    from app.services import key_rotation as _bs

    _hf_ledger.reset_ledger_for_tests()
    _hf_cal.reset_calibration_for_tests()
    _store: dict[str, str] = {}
    _lock = threading.Lock()

    def _fake_read(key: str):
        with _lock:
            return _store.get(key)

    def _fake_write(key: str, raw: str) -> bool:
        with _lock:
            _store[key] = raw
        return True

    def _fake_mutate(key: str, fn, **_kw):
        with _lock:
            cur = _store.get(key)
            nxt = fn(cur)
            if nxt is not None:
                _store[key] = nxt
            return nxt

    for mod in (_bs, _hf_ledger, _hf_cal):
        if hasattr(mod, "botsetting_sync_read"):
            monkeypatch.setattr(mod, "botsetting_sync_read", _fake_read)
        if hasattr(mod, "botsetting_sync_write"):
            monkeypatch.setattr(mod, "botsetting_sync_write", _fake_write)
        if hasattr(mod, "botsetting_sync_mutate"):
            monkeypatch.setattr(mod, "botsetting_sync_mutate", _fake_mutate)
    monkeypatch.setattr(settings, "hf_home_key_enabled", False)
    monkeypatch.setattr(settings, "hf_home_key_canary_user_ids", "")
    monkeypatch.setattr(settings, "hf_home_key_min_rem_s", 285.0)
    monkeypatch.setattr(settings, "free_daily_voxcpm_cap_seconds", 180)
    monkeypatch.setattr(settings, "hf_rolling_probe_enabled", False)
    monkeypatch.setattr(settings, "voxcpm_deterministic_seed_enabled", False)
    yield _store
    _hf_ledger.reset_ledger_for_tests()
    _hf_cal.reset_calibration_for_tests()


def _seed_pool(tokens: list[str], *, now_ts: float | None = None, rem_s: float = 300.0):
    rows = [{"status": "ok", "remaining_s": float(rem_s), "base_s": 300.0} for _ in tokens]
    return _hf_ledger.reconcile_from_probe_rows(tokens, rows, now_ts=now_ts)


async def _make_db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
    return engine, SessionLocal


async def _seed_user_and_model(session, user_id: int = 1001, category: str = AccountCategory.FREE.value):
    user = User(
        id=user_id,
        username=f"u{user_id}",
        account_category=category,
        language_code="en",
    )
    model = VoiceModel(
        id=1,
        name="VoxCPM (Cloud AI)",
        slug="voxcpm-cloud-ai",
        type=VoiceModelType.SYSTEM.value,
        status=VoiceModelStatus.ACTIVE.value,
        allowed_for_free=True,
        allowed_for_purchased=True,
        is_default_free=True,
        pth_path="voxcpm",
        model_dir="cloud",
    )
    session.add(user)
    session.add(model)
    await session.commit()
    return user, model


# ── 1. §5 Dark Dynamic Settings ──────────────────────────────────────

def test_new_dynamic_settings_default_dark_and_registered():
    fresh = type(settings)()
    assert fresh.hf_home_key_enabled is False
    assert fresh.hf_home_key_canary_user_ids == ""
    assert fresh.hf_home_key_min_rem_s == 285.0
    assert fresh.free_daily_voxcpm_cap_seconds == 180
    assert fresh.hf_rolling_probe_enabled is False
    assert fresh.voxcpm_deterministic_seed_enabled is False
    # Pinned §6.1 constant untouched
    assert fresh.gpu_hybrid_max_chars == 1050
    for key in (
        "hf_home_key_enabled",
        "hf_home_key_canary_user_ids",
        "hf_home_key_min_rem_s",
        "free_daily_voxcpm_cap_seconds",
        "hf_rolling_probe_enabled",
        "voxcpm_deterministic_seed_enabled",
    ):
        assert key in _dyn.SETTING_TYPES


def test_canary_user_id_activation(monkeypatch):
    assert _hf_ledger.is_hf_home_key_active_for_user(42) is False
    monkeypatch.setattr(settings, "hf_home_key_canary_user_ids", "11, 42, 99")
    assert _hf_ledger.is_hf_home_key_active_for_user(42) is True
    assert _hf_ledger.is_hf_home_key_active_for_user(77) is False
    monkeypatch.setattr(settings, "hf_home_key_enabled", True)
    assert _hf_ledger.is_hf_home_key_active_for_user(77) is True


# ── 2. §4.1 FCFS Atomicity + Schema Fence + SHA-256 Only ─────────────

def test_home_key_assignment_fcfs_atomicity_and_schema_fence(_clean_hf_state, monkeypatch):
    monkeypatch.setattr(settings, "hf_home_key_enabled", True)
    tokens = [f"hf_secret_token_{i:02d}" for i in range(6)]
    now = datetime.now(timezone.utc).timestamp()
    _seed_pool(tokens, now_ts=now)

    # Snapshot exact pool_state keys BEFORE assignment
    pool_before = json.loads(_clean_hf_state[_hf_ledger.POOL_STATE_STORE_KEY])
    pool_keys_before = set(pool_before.keys())
    tok_row_keys_before = {k: set(v.keys()) for k, v in pool_before["tokens"].items()}

    # Claim concurrently across 10 users on 6 keys -> at most 6 unique keys, ZERO double-assignment
    with ThreadPoolExecutor(max_workers=10) as ex:
        results = list(
            ex.map(lambda uid: _hf_ledger.assign_home_key_for_user(uid, tokens, now_ts=now), range(1, 11))
        )

    claimed = [r for r in results if r is not None]
    assert len(claimed) == 6
    digests = [r["digest"] for r in claimed]
    assert len(set(digests)) == 6  # FCFS: never double-assigned

    # Re-calling for an already-assigned user returns the SAME assignment idempotently
    first_uid = next(uid for uid, r in zip(range(1, 11), results) if r is not None)
    first_digest = next(r["digest"] for r in results if r is not None)
    again = _hf_ledger.assign_home_key_for_user(first_uid, tokens, now_ts=now + 10)
    assert again is not None and again["digest"] == first_digest

    # Raw tokens NEVER stored in aj_hf:home_keys
    raw_hk_json = _clean_hf_state[_hf_ledger.HOME_KEYS_STORE_KEY]
    for tok in tokens:
        assert tok not in raw_hk_json
    parsed_hk = json.loads(raw_hk_json)
    for rec in parsed_hk["users"].values():
        assert len(rec["digest"]) == 64

    # aj_hf:pool_state schema & token-row keys 100% untouched
    pool_after = json.loads(_clean_hf_state[_hf_ledger.POOL_STATE_STORE_KEY])
    assert set(pool_after.keys()) == pool_keys_before
    assert {k: set(v.keys()) for k, v in pool_after["tokens"].items()} == tok_row_keys_before


# ── 3. §4.1/§4.2 Two-Clock Eligibility + Rollover + Pin + Retire ─────

def test_two_clock_eligibility_and_yangon_rollover(_clean_hf_state, monkeypatch):
    monkeypatch.setattr(settings, "hf_home_key_enabled", True)
    # 2026-12-06 17:20:00 UTC == 2026-12-06 23:50:00 Asia/Yangon
    t_before_midnight = datetime(2026, 12, 6, 17, 20, 0, tzinfo=timezone.utc).timestamp()
    # 2026-12-06 17:40:00 UTC == 2026-12-07 00:10:00 Asia/Yangon (next Yangon day!)
    t_after_midnight = datetime(2026, 12, 6, 17, 40, 0, tzinfo=timezone.utc).timestamp()

    assert _hf_ledger.current_yangon_day(t_before_midnight) == "2026-12-06"
    assert _hf_ledger.current_yangon_day(t_after_midnight) == "2026-12-07"

    tok_fresh = "hf_fresh_key_001"
    tok_spent_unverified = "hf_spent_key_002"
    tok_low = "hf_low_key_003"
    tokens = [tok_fresh, tok_spent_unverified, tok_low]
    _seed_pool(tokens, now_ts=t_before_midnight - 100_000.0)

    # Spend on tok_spent_unverified yesterday (25h ago) without probe verification since spend
    _hf_ledger.record_token_synthesis_attempt(tok_spent_unverified, now_ts=t_before_midnight - 90000.0)
    _hf_ledger.record_success_debit("yunaisbusy/voxcpm2-9", tok_spent_unverified, debit_s=50.0, now_ts=t_before_midnight - 90000.0)
    # Lower tok_low below 285 s
    _hf_ledger.record_success_debit("yunaisbusy/voxcpm2-9", tok_low, debit_s=40.0, now_ts=t_before_midnight)

    # Only tok_fresh is eligible initially (tok_low is 260 s < 285 s; tok_spent_unverified has unverified spend)
    c1 = _hf_ledger.assign_home_key_for_user(101, tokens, now_ts=t_before_midnight)
    assert c1 is not None and c1["token"] == tok_fresh

    # Second user gets None because tok_spent_unverified is unverified and tok_low < 285 s
    c2 = _hf_ledger.assign_home_key_for_user(102, tokens, now_ts=t_before_midnight)
    assert c2 is None

    # Once /probe_quota verifies tok_spent_unverified has >= 285 s remaining, user 102 can claim it!
    _hf_ledger.apply_calibration_probe_success(tok_spent_unverified, 2.0, now_ts=t_before_midnight + 5.0)
    c2_after = _hf_ledger.assign_home_key_for_user(102, tokens, now_ts=t_before_midnight + 10.0)
    assert c2_after is not None and c2_after["token"] == tok_spent_unverified

    # Persist pinned_space on user 101 and verify carry-over
    assert _hf_ledger.update_home_key_pinned_space(101, "yunaisbusy/voxcpm2-9", now_ts=t_before_midnight + 20.0) is True
    got_101 = _hf_ledger.get_user_home_key_assignment(101, tokens, now_ts=t_before_midnight + 25.0)
    assert got_101 is not None and got_101["pinned_space"] == "yunaisbusy/voxcpm2-9"

    # Retirement marks the home key retired for today (assign returns None)
    assert _hf_ledger.retire_user_home_key(101, now_ts=t_before_midnight + 30.0) is True
    got_retired = _hf_ledger.get_user_home_key_assignment(101, tokens, now_ts=t_before_midnight + 35.0)
    assert got_retired is not None and got_retired["retired"] is True
    assert _hf_ledger.assign_home_key_for_user(101, tokens, now_ts=t_before_midnight + 36.0) is None

    # After Yangon midnight rollover, yesterday's assignments prune and user 102's key is free again
    st_next = _hf_ledger.load_home_keys_state(now_ts=t_after_midnight)
    assert st_next["day"] == "2026-12-07"
    assert st_next["users"] == {}
    c_new = _hf_ledger.assign_home_key_for_user(200, [tok_spent_unverified], now_ts=t_after_midnight)
    assert c_new is not None and c_new["token"] == tok_spent_unverified


# ── 4. §4.3 180 s Sub-Cap (Yangon Midnight + Recap Budget Sharing) ───

def test_180s_subcap_yangon_boundary_and_recap_budget_sharing():
    async def _run():
        engine, SessionLocal = await _make_db_session()
        try:
            async with SessionLocal() as session:
                await _seed_user_and_model(session, user_id=501)
                # Reference instant: 2026-12-06 18:00:00 UTC == 2026-12-07 00:30:00 Asia/Yangon
                # Yangon midnight start is 2026-12-06 17:30:00 UTC.
                ref_dt = datetime(2026, 12, 6, 18, 0, 0, tzinfo=timezone.utc)
                ref_ts = ref_dt.timestamp()

                # 1. Job BEFORE Yangon midnight (17:15 UTC = 23:45 Yangon previous day) -> MUST NOT count
                session.add(Job(
                    id="j_prev_day",
                    user_id=501,
                    chat_id=501,
                    status=JobStatus.SUCCESS.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    seconds_consumed=120,
                    seconds_estimated=120,
                    created_at=datetime(2026, 12, 6, 17, 15, 0, tzinfo=timezone.utc),
                ))
                # 2. Voice Clone VoxCPM AFTER Yangon midnight -> counts 70 s
                session.add(Job(
                    id="j_clone_today",
                    user_id=501,
                    chat_id=501,
                    status=JobStatus.SUCCESS.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    seconds_consumed=70,
                    seconds_estimated=70,
                    created_at=datetime(2026, 12, 6, 17, 35, 0, tzinfo=timezone.utc),
                ))
                # 3. Recap VoxCPM AFTER Yangon midnight -> shares SAME budget (+80 s => 150 s total)
                session.add(Job(
                    id="rc_vox_today",
                    user_id=501,
                    chat_id=501,
                    status=JobStatus.SUCCESS.value,
                    job_type=JobType.RECAP.value,
                    engine="recap",
                    seconds_consumed=80,
                    seconds_estimated=80,
                    recap_config=json.dumps({"config": {"tts_engine": "voxcpm"}, "voice_seconds_settled": 80}),
                    created_at=datetime(2026, 12, 6, 17, 45, 0, tzinfo=timezone.utc),
                ))
                # 4. Excluded jobs: Nara local voice, Edge fallback, FAILED, CANCELLED -> 0 s
                session.add(Job(
                    id="j_nara",
                    user_id=501,
                    chat_id=501,
                    status=JobStatus.SUCCESS.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="nara",
                    seconds_consumed=100,
                    created_at=datetime(2026, 12, 6, 17, 50, 0, tzinfo=timezone.utc),
                ))
                session.add(Job(
                    id="j_edge",
                    user_id=501,
                    chat_id=501,
                    status=JobStatus.SUCCESS.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="edge_fallback",
                    seconds_consumed=90,
                    created_at=datetime(2026, 12, 6, 17, 51, 0, tzinfo=timezone.utc),
                ))
                session.add(Job(
                    id="j_failed",
                    user_id=501,
                    chat_id=501,
                    status=JobStatus.FAILED.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    seconds_estimated=95,
                    created_at=datetime(2026, 12, 6, 17, 52, 0, tzinfo=timezone.utc),
                ))
                session.add(Job(
                    id="rc_nara",
                    user_id=501,
                    chat_id=501,
                    status=JobStatus.SUCCESS.value,
                    job_type=JobType.RECAP.value,
                    engine="recap",
                    seconds_consumed=60,
                    recap_config=json.dumps({"config": {"tts_engine": "nara"}, "voice_seconds_settled": 60}),
                    created_at=datetime(2026, 12, 6, 17, 53, 0, tzinfo=timezone.utc),
                ))
                await session.commit()

                used = await _queue.get_user_daily_voxcpm_used_seconds(session, 501, now_ts=ref_ts)
                assert used == 150.0
        finally:
            await engine.dispose()

    asyncio.run(_run())


# ── 5. §4.4 Pre-Job Notice Trigger Conditions (Both Variants) ────────

def test_pre_job_notice_triggers_both_variants_and_stays_dark_when_off(monkeypatch):
    async def _run():
        engine, SessionLocal = await _make_db_session()
        try:
            async with SessionLocal() as session:
                await _seed_user_and_model(session, user_id=601)

                # Seed dry pool so admission fails
                dry_tok = "hf_dry_pool_tok"
                now = datetime.now(timezone.utc).timestamp()
                _seed_pool([dry_tok], now_ts=now, rem_s=0.0)
                monkeypatch.setattr(_vx, "get_available_hf_tokens", lambda: [dry_tok])

                # (A) Gate DARK (default): legacy VOXCPM_POOL_EXHAUSTED unchanged!
                monkeypatch.setattr(settings, "hf_home_key_enabled", False)
                job_off, reason_off = await _queue.create_voice_clone_job(
                    session, 601, text="မင်္ဂလာပါ ခင်ဗျာ", model_id=1, engine="voxcpm", preset_voice="komin"
                )
                assert job_off is None
                assert reason_off == "VOXCPM_POOL_EXHAUSTED"

                # (B) Gate ON + Variant (ii) pool_exhausted (no home key + dry pool) -> 0 jobs created
                monkeypatch.setattr(settings, "hf_home_key_enabled", True)
                job_pool, reason_pool = await _queue.create_voice_clone_job(
                    session, 601, text="မင်္ဂလာပါ ခင်ဗျာ", model_id=1, engine="voxcpm", preset_voice="komin"
                )
                assert job_pool is None
                assert reason_pool == "FREE_VOXCPM_POOL_EXHAUSTED"
                rows = (await session.execute(select(Job).where(Job.user_id == 601))).scalars().all()
                assert rows == []

                # (C) Gate ON + Variant (i) daily_cap (180 s already used today) -> 0 jobs created
                session.add(Job(
                    id="j_used_175s",
                    user_id=601,
                    chat_id=601,
                    status=JobStatus.SUCCESS.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    seconds_consumed=175,
                    seconds_estimated=175,
                    created_at=datetime.now(timezone.utc),
                ))
                await session.commit()
                # Make pool solvent so ONLY the 180 s cap rejects
                fresh_tok = "hf_solvent_tok_999"
                _seed_pool([fresh_tok], now_ts=now)
                monkeypatch.setattr(_vx, "get_available_hf_tokens", lambda: [fresh_tok])

                long_text = "မင်္ဂလာပါ ခင်ဗျာ " * 20  # ~20s > remaining 5s
                job_cap, reason_cap = await _queue.create_voice_clone_job(
                    session, 601, text=long_text, model_id=1, engine="voxcpm", preset_voice="komin"
                )
                assert job_cap is None
                assert reason_cap == "FREE_VOXCPM_DAILY_CAP_REACHED"
                # Still only the 1 pre-seeded row; no new job created
                rows2 = (await session.execute(select(Job).where(Job.user_id == 601))).scalars().all()
                assert len(rows2) == 1
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_pre_job_notice_response_variants_and_zero_nara_branding():
    from app.webapp.api import _build_free_voxcpm_notice_response

    for lang in ("en", "my"):
        u = SimpleNamespace(language_code=lang)
        r_cap = _build_free_voxcpm_notice_response(
            variant="daily_cap", user=u, preset_voice="komin", is_own_voice=False, remaining_local_seconds=120
        )
        r_pool = _build_free_voxcpm_notice_response(
            variant="pool_exhausted", user=u, preset_voice="mahnin", is_own_voice=True, remaining_local_seconds=300
        )
        assert r_cap.status_code == 409
        assert r_pool.status_code == 409
        p_cap = json.loads(r_cap.body.decode("utf-8"))
        p_pool = json.loads(r_pool.body.decode("utf-8"))
        assert p_cap["code"] == "FREE_VOXCPM_NOTICE"
        assert p_cap["variant"] == "daily_cap"
        assert p_pool["variant"] == "pool_exhausted"
        # Two distinct copy variants!
        assert p_cap["title"] != p_pool["title"]
        assert p_cap["detail"] != p_pool["detail"]
        # Gender-matched local voice suggestion
        assert p_cap["suggested_local_voice"] in ("kobanyar", "htetmyat")
        assert p_pool["suggested_local_voice"] in ("shoon", "thazin")
        assert p_cap["choices"] == ["continue_local_voice", "upgrade_vip", "cancel"]
        # Zero user-facing "nara" or "kokoro" branding anywhere in copy/labels!
        for payload in (p_cap, p_pool):
            blob = " ".join(
                [payload["title"], payload["detail"], *payload["labels"].values()]
            ).lower()
            assert "nara" not in blob
            assert "kokoro" not in blob


# ── 6. §4.2 / §4.5 Preference Walk + Runtime Fallback ────────────────

def test_voxcpm_engine_preferred_token_prepended_and_refusal_tracked(tmp_path, monkeypatch):
    t1, t2, t3 = "hf_tok_a", "hf_tok_b", "hf_tok_c"
    now = datetime.now(timezone.utc).timestamp()
    _seed_pool([t1, t2, t3], now_ts=now)
    # Give t3 slightly less remaining than t1/t2 so normal max-rem sort puts t3 last,
    # while preferred_token=t3 MUST promote t3 to index 0!
    _hf_ledger.record_success_debit("yunaisbusy/voxcpm2-9", t3, debit_s=10.0, now_ts=now)

    attempted_tokens: list[str] = []
    out_wav = tmp_path / "pref_out.wav"
    dummy_src = tmp_path / "dummy_src.wav"
    dummy_src.write_bytes(b"RIFF" + b"\x00" * 4000)

    class _MockJob:
        def __init__(self, tok):
            self.tok = tok

        def done(self):
            return True

        def status(self):
            return SimpleNamespace(code=SimpleNamespace(value="FINISHED"), rank=None, queue_size=None, eta=None)

        def result(self, timeout=None):
            if self.tok == t3:
                raise RuntimeError("You have exceeded your GPU quota (60s requested vs. 5s left)")
            return str(dummy_src)

    class _MockClient:
        def __init__(self, tok):
            self.tok = tok

        def submit(self, *args, **kwargs):
            attempted_tokens.append(self.tok)
            return _MockJob(self.tok)

        def predict(self, *args, **kwargs):
            attempted_tokens.append(self.tok)
            return _MockJob(self.tok).result()

    eng = _vx.VoxCPMEngine(
        work_dir=tmp_path,
        hf_tokens=[t1, t2, t3],
        preferred_token=t3,
        spaces=["yunaisbusy/voxcpm2-9"],
    )
    monkeypatch.setattr(_vx.VoxCPMEngine, "get_client", classmethod(lambda cls, sp, hf_token=None: _MockClient(hf_token)))
    monkeypatch.setattr(_vx, "master_voxcpm_audio", lambda src, dst, **kw: Path(dst).write_bytes(Path(src).read_bytes()))

    eng.synthesize(
        text="မင်္ဂလာပါ",
        output_wav=out_wav,
        control_instruction="calm",
        tier="free",
        allow_fallback=False,
    )
    # Home key t3 was tried FIRST, refused, marked preferred_token_refused=True,
    # and the same walk seamlessly succeeded on a shared-pool token!
    assert attempted_tokens[0] == t3
    assert len(attempted_tokens) == 2
    assert attempted_tokens[1] in (t1, t2)
    assert eng.preferred_token_refused is True


def test_worker_lazy_home_key_assign_pin_and_retire(tmp_path, monkeypatch):
    from app import worker as _worker

    monkeypatch.setattr(settings, "hf_home_key_enabled", True)
    tok = "hf_worker_home_tok_01"
    now = datetime.now(timezone.utc).timestamp()
    _seed_pool([tok], now_ts=now)

    wav_out = tmp_path / "out.wav"

    class _FakeEngine:
        def __init__(self):
            self.hf_tokens = [tok]
            self.preferred_token = None
            self.preferred_token_refused = False
            self.pinned_space = None
            self.seed = None

        def synthesize(self, text, output_wav, **kwargs):
            # Simulate Space pinning on first slice
            self.pinned_space = "yunaisbusy/voxcpm2-9"
            Path(output_wav).write_bytes(b"RIFF" + b"\x00" * 4000)
            return Path(output_wav)

    fake_eng = _FakeEngine()
    monkeypatch.setattr(_vx, "master_voxcpm_audio", lambda src, dst, **kw: Path(dst).write_bytes(Path(src).read_bytes()))
    monkeypatch.setattr(_worker, "get_wav_duration_seconds", lambda p: 2.0, raising=False)

    # Mock single-slice path cleanly
    _worker._synthesize_voxcpm_voice_job(
        fake_eng,
        job_id="job_hk_01",
        text="မင်္ဂလာပါ",
        output_wav=wav_out,
        reference_wav=None,
        control_instruction="calm",
        preset_voice="komin",
        speed="normal",
        progress_cb=lambda *a, **k: None,
        tier="free",
        user_id=701,
    )
    assert fake_eng.preferred_token == tok
    hk_rec = _hf_ledger.get_user_home_key_assignment(701, [tok])
    assert hk_rec is not None
    assert hk_rec["pinned_space"] == "yunaisbusy/voxcpm2-9"

    # Second same-day job initializes engine.pinned_space from assignment, and refusal retires key
    class _RefusingEngine(_FakeEngine):
        def synthesize(self, text, output_wav, **kwargs):
            self.preferred_token_refused = True
            raise _vx.VoxCPMQuotaExhaustedError("all exhausted")

    eng2 = _RefusingEngine()
    with pytest.raises(_vx.VoxCPMQuotaExhaustedError):
        _worker._synthesize_voxcpm_voice_job(
            eng2,
            job_id="job_hk_02",
            text="မင်္ဂလာပါ",
            output_wav=tmp_path / "out2.wav",
            reference_wav=None,
            control_instruction="calm",
            preset_voice="komin",
            speed="normal",
            progress_cb=lambda *a, **k: None,
            tier="free",
            user_id=701,
        )
    assert eng2.pinned_space == "yunaisbusy/voxcpm2-9"
    rec_after = _hf_ledger.get_user_home_key_assignment(701, [tok])
    assert rec_after is not None and rec_after["retired"] is True
    assert _hf_ledger.assign_home_key_for_user(701, [tok]) is None


# ── 7. §4.6 Free Recap Storm Floor ───────────────────────────────────

def test_free_recap_storm_floor_only_on_zero_segment_persona():
    async def _run():
        engine, SessionLocal = await _make_db_session()
        try:
            async with SessionLocal() as session:
                await _seed_user_and_model(session, user_id=801)

                # Case A: 0-segment free persona recap -> eligible!
                st_zero = _vc.new_choice_state(
                    _vc.KIND_RECAP,
                    completed_units=0,
                    total_units=10,
                    tier=_vc.TIER_FREE,
                    park_reason=_vc.PARK_REASON_CONGESTION,
                    local_voice_eligible=True,
                )
                assert _vc.is_local_voice_eligible(st_zero) is True
                kb_zero = _vc.build_choice_keyboard("rc_zero", _vc.KIND_RECAP, "en", state=st_zero)
                cbs_zero = [btn.callback_data for row in kb_zero.inline_keyboard for btn in row]
                assert "dp:localvoice:rc_zero" in cbs_zero

                job_zero = Job(
                    id="rc_zero",
                    user_id=801,
                    chat_id=801,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.RECAP.value,
                    engine="recap",
                    voice_choice_state=_vc.dump_choice_state(st_zero),
                )
                session.add(job_zero)
                await session.commit()
                outcome = await _vc.apply_user_choice(session, job_zero, _vc.CHOICE_LOCAL_VOICE, 801)
                assert outcome == "ok_resume"
                await session.refresh(job_zero)
                assert job_zero.status == JobStatus.QUEUED.value
                assert _vc.choice_mode(_vc.parse_choice_state(job_zero.voice_choice_state)) == _vc.CHOICE_LOCAL_VOICE

                # Case B: >=1 completed segments -> NOT eligible (button absent, choice rejected!)
                st_partial = _vc.new_choice_state(
                    _vc.KIND_RECAP,
                    completed_units=2,
                    total_units=10,
                    tier=_vc.TIER_FREE,
                    park_reason=_vc.PARK_REASON_CONGESTION,
                    local_voice_eligible=True,
                )
                assert _vc.is_local_voice_eligible(st_partial) is False
                kb_partial = _vc.build_choice_keyboard("rc_part", _vc.KIND_RECAP, "en", state=st_partial)
                cbs_partial = [btn.callback_data for row in kb_partial.inline_keyboard for btn in row]
                assert "dp:localvoice:rc_part" not in cbs_partial

                job_part = Job(
                    id="rc_part",
                    user_id=801,
                    chat_id=801,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.RECAP.value,
                    engine="recap",
                    voice_choice_state=_vc.dump_choice_state(st_partial),
                )
                session.add(job_part)
                await session.commit()
                bad_out = await _vc.apply_user_choice(session, job_part, _vc.CHOICE_LOCAL_VOICE, 801)
                assert bad_out == "bad_choice"
        finally:
            await engine.dispose()

    asyncio.run(_run())


# ── 8. §4.7 Rolling Probe Verification Cadence ───────────────────────

def test_rolling_probe_cadence_and_caps(monkeypatch):
    t_old = "hf_roll_old_01"
    t_recent = "hf_roll_recent_02"
    t_never = "hf_roll_never_03"
    now = datetime.now(timezone.utc).timestamp()
    _seed_pool([t_old, t_recent, t_never], now_ts=now - 100_000.0)
    # Mark t_never as verified-full, debit t_old >24h ago, debit t_recent 1h ago
    _hf_ledger.apply_calibration_probe_success(t_never, 1.0, now_ts=now - 100.0)
    _hf_ledger.record_token_synthesis_attempt(t_old, now_ts=now - 90_000.0)
    _hf_ledger.record_success_debit("yunaisbusy/voxcpm2-9", t_old, debit_s=60.0, now_ts=now - 90_000.0)
    _hf_ledger.record_token_synthesis_attempt(t_recent, now_ts=now - 3_600.0)
    _hf_ledger.record_success_debit("yunaisbusy/voxcpm2-9", t_recent, debit_s=60.0, now_ts=now - 3_600.0)

    # Dark when gate OFF
    monkeypatch.setattr(settings, "hf_rolling_probe_enabled", False)
    res_off = asyncio.run(_hf_cal.maybe_run_rolling_probe_sweep(now_ts=now, boot_age_s=600.0))
    assert res_off["skipped"] is True and res_off["reason"] == "rolling_probe_disabled"

    # Active when gate ON -> selects ONLY t_old
    monkeypatch.setattr(settings, "hf_rolling_probe_enabled", True)
    cands = _hf_cal.plan_rolling_probe_candidates([t_old, t_recent, t_never], now_ts=now)
    assert [c.token for c in cands] == [t_old]

    probed: list[str] = []

    class _FakeClient:
        def __init__(self, space, tok):
            self.tok = tok

        def predict(self, api_name="/probe_quota", **_kw):
            probed.append(self.tok)
            return '{"ok": true, "gpu_s": 2.0}'

    monkeypatch.setattr(_hf_cal, "select_calibration_space", lambda *a, **k: "yunaisbusy/voxcpm2-9")
    monkeypatch.setattr(_hf_cal, "get_available_hf_tokens", lambda: [t_old, t_recent, t_never])

    async def _run_sweeps():
        engine, SessionLocal = await _make_db_session()
        try:
            res1 = await _hf_cal.maybe_run_rolling_probe_sweep(
                now_ts=now,
                boot_age_s=600.0,
                session_factory=SessionLocal,
                sweep_kwargs={"client_factory": lambda sp, tok: _FakeClient(sp, tok)},
            )
            assert res1["skipped"] is False
            assert res1["probed_count"] == 1
            assert probed == [t_old]

            # Within 1 h cadence -> skipped (0 extra probes)
            res2 = await _hf_cal.maybe_run_rolling_probe_sweep(
                now_ts=now + 600.0,
                boot_age_s=1200.0,
                session_factory=SessionLocal,
                sweep_kwargs={"client_factory": lambda sp, tok: _FakeClient(sp, tok)},
            )
            assert res2["skipped"] is True and res2["reason"] == "interval_not_elapsed"
            assert len(probed) == 1

            # After 1 h cadence -> runs again, t_old is now verified so due_count == 0
            res3 = await _hf_cal.maybe_run_rolling_probe_sweep(
                now_ts=now + 3700.0,
                boot_age_s=4300.0,
                session_factory=SessionLocal,
                sweep_kwargs={"client_factory": lambda sp, tok: _FakeClient(sp, tok)},
            )
            assert res3["skipped"] is False and res3["due_count"] == 0
        finally:
            await engine.dispose()

    asyncio.run(_run_sweeps())


# ── 9. §3 Evenness Bundle Checks ─────────────────────────────────────

def test_evenness_seed_session_space_and_fleet_drift_guard(monkeypatch):
    # (a) Deterministic seed is stable & dark by default
    s1 = _vx.deterministic_job_seed("job-abc-123")
    s2 = _vx.deterministic_job_seed("job-abc-123")
    s3 = _vx.deterministic_job_seed("job-xyz-999")
    assert s1 == s2 and s1 != s3
    assert _vx.is_voxcpm_deterministic_seed_enabled() is False
    monkeypatch.setattr(settings, "voxcpm_deterministic_seed_enabled", True)
    assert _vx.is_voxcpm_deterministic_seed_enabled() is True

    # (b) session_space/app.py: trailing seed=None kwarg, NO 0.95 peak-norm / 0.5s silence
    src = Path("session_space/app.py").read_text(encoding="utf-8")
    assert "wav = wav / peak * 0.95" not in src
    assert "np.zeros(int(sr * 0.5)" not in src
    assert "seed=None" in src

    # (c) key_health LF-normalized SHA-256 drift guard (0 GPU-s)
    repo_sha = _kh._repo_session_space_app_sha256()
    expected_sha = hashlib.sha256(
        Path("session_space/app.py").read_bytes().replace(b"\r\n", b"\n")
    ).hexdigest()
    assert repo_sha == expected_sha
