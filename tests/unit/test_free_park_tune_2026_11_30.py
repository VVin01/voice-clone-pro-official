"""Unit tests for the Free-Park Tune round (fix/free-park-tune, 2026-11-30).

Covers §5 of the implementation brief:
 §2.1  Resume cap → expiry with `free_park_resume_cap`; backoff eligibility ladder.
 §2.2  `first_parked_at` never resets + 2 h total-age expiry measured from it.
 §2.3  Space-health gate: all-cooldown skip; pinned-Space-cooldown skip.
 §2.4  Paid-priority yield: free resume does not start while a paid job is QUEUED.
 §2.5  Telemetry: cap vs valve distinct reason_tag in log; legacy migration (no first_parked_at).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job, User
from app.services import hf_pool_ledger as hf_ledger
from app.services import key_rotation as kr_mod
from app.services import queue as queue_mod
from app.services import voice_choice as vc_mod
from app.services import voxcpm_engine as vox_mod


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _seed_pool_capacity(available_s: float = 5000.0, now: float | None = None) -> None:
    """Seed the pool KV with a single solvent token providing `available_s` GPU seconds."""
    t = now or time.time()
    hf_ledger.save_pool_state({
        "tokens": {
            hf_ledger.token_digest("tok_seed"): {
                "status": "ok",
                "remaining_s": available_s,
                "base_s": available_s,
                "resets_at": _iso(t + 3600),
                "cooldown_until": "",
                "updated_at": _iso(t),
            }
        },
        "space_gates": {},
        "in_flight_gpu_s": 0.0,
    })


# ── Shared fixtures ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_kv(monkeypatch):
    kv: dict[str, str] = {}
    monkeypatch.setattr(kr_mod, "botsetting_sync_read", lambda k: kv.get(str(k)))
    monkeypatch.setattr(
        kr_mod, "botsetting_sync_write",
        lambda k, v: (kv.__setitem__(str(k), str(v)) is None) or True,
    )
    monkeypatch.setattr(
        kr_mod, "botsetting_sync_delete",
        lambda k: (kv.pop(str(k), None) is not None) or True,
    )
    monkeypatch.setattr(hf_ledger, "botsetting_sync_read", lambda k: kv.get(str(k)))
    monkeypatch.setattr(
        hf_ledger, "botsetting_sync_write",
        lambda k, v: (kv.__setitem__(str(k), str(v)) is None) or True,
    )
    monkeypatch.setattr(
        hf_ledger, "botsetting_sync_delete",
        lambda k: (kv.pop(str(k), None) is not None) or True,
    )
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()
    vox_mod.VoxCPMEngine._token_cooldowns.clear()
    vox_mod.VoxCPMEngine._token_balances.clear()
    vox_mod.VoxCPMEngine._space_admission_prices.clear()
    vox_mod.VoxCPMEngine._last_admission_price = None
    yield kv
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()


@pytest_asyncio.fixture
async def tune_db(tmp_path, monkeypatch):
    """Lightweight in-memory DB fixture for free-park tune tests."""
    import app.db.session as db_session_mod

    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "bot_token", "123456:TEST_TOKEN")
    monkeypatch.setattr(vox_mod, "TRANSIENT_RETRY_BACKOFF_SECONDS", 0.0)

    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    try:
        yield maker
    finally:
        await eng.dispose()


def _free_park_state(
    *,
    resume_count: int = 0,
    parked_ago_s: float = 300.0,
    first_parked_ago_s: float | None = None,
    pinned_space: str | None = None,
    needed_gpu_s: float = 60.0,
) -> dict:
    """Build a synthetic free-park choice_state dict."""
    now = time.time()
    pa = now - parked_ago_s
    fpa = now - (first_parked_ago_s if first_parked_ago_s is not None else parked_ago_s)
    st: dict = {
        "v": 2,
        "kind": vc_mod.KIND_CLONE,
        "choice": None,
        "parked_at": pa,
        "first_parked_at": fpa,
        "resume_count": resume_count,
        "tier": vc_mod.TIER_FREE,
        "park_reason": vc_mod.PARK_REASON_CONGESTION,
        "prompt_chat_id": 1001,
        "prompt_message_id": 801,
        "completed_units": 0,
        "total_units": 1,
        "needed_gpu_s": needed_gpu_s,
        "next_door_s": 45.0,
        "worker_host": "primary",
    }
    if pinned_space:
        st["pinned_space"] = pinned_space
    return st


# ── §2.1 — Resume cap + backoff ladder ──────────────────────────────

class TestResumeCap:
    """§2.1: Per-job resume cap and escalating backoff."""

    def test_resume_count_zero_on_new_state(self):
        """new_choice_state initialises resume_count implicitly to absent (0)."""
        st = vc_mod.new_choice_state(vc_mod.KIND_CLONE, tier=vc_mod.TIER_FREE,
                                     park_reason=vc_mod.PARK_REASON_CONGESTION)
        assert vc_mod.free_park_resume_count(st) == 0

    def test_free_park_resume_count_reads_state(self):
        assert vc_mod.free_park_resume_count(None) == 0
        assert vc_mod.free_park_resume_count({}) == 0
        assert vc_mod.free_park_resume_count({"resume_count": 4}) == 4

    def test_backoff_ladder_at_cap_boundary(self):
        """Ladder has 6 entries (cap=6); attempt beyond cap uses last entry (3600 s)."""
        assert len(vc_mod.FREE_PARK_BACKOFF_LADDER) == vc_mod.FREE_PARK_RESUME_CAP
        assert vc_mod.FREE_PARK_BACKOFF_LADDER[-1] == 3600

    @pytest.mark.parametrize("resume_count,elapsed,expected_ok", [
        # resume_count=1 → ladder[0]=120s
        (1, 100, False),
        (1, 125, True),
        # resume_count=2 → ladder[1]=300s
        (2, 250, False),
        (2, 310, True),
        # resume_count=3 → ladder[2]=600s
        (3, 599, False),
        (3, 601, True),
        # resume_count=6 (cap) → ladder[5]=3600s
        (6, 3599, False),
        (6, 3601, True),
        # resume_count=10 (beyond ladder) → still uses ladder[-1]=3600s
        (10, 3599, False),
        (10, 3601, True),
    ])
    def test_backoff_eligibility_ladder(self, resume_count, elapsed, expected_ok):
        st = {"parked_at": time.time() - elapsed, "resume_count": resume_count}
        assert vc_mod.free_park_backoff_eligible(st, time.time()) is expected_ok

    def test_backoff_no_parked_at_always_eligible(self):
        """Missing parked_at → don't block indefinitely."""
        st = {"resume_count": 3}
        assert vc_mod.free_park_backoff_eligible(st, time.time()) is True

    def test_cap_expiry_via_sweep(self, tune_db, monkeypatch):
        """§2.1: 7th would-be resume triggers cap-expiry with free_park_resume_cap tag."""
        import asyncio

        async def _run():
            async with tune_db() as s:
                # User + job at cap
                s.add(User(id=5001, account_category=AccountCategory.FREE.value, language_code="my"))
                st = _free_park_state(resume_count=vc_mod.FREE_PARK_RESUME_CAP)
                j = Job(
                    id="j_cap_01", user_id=5001, chat_id=5001,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(st),
                )
                s.add(j)
                await s.commit()

            # Seed pool with plenty of capacity
            hf_ledger.reset_ledger_for_tests(clear_store=True)
            _seed_pool_capacity(5000.0)

            counts = await vc_mod.sweep_parked_jobs(bot=None)
            assert counts["expired"] >= 1, f"Expected cap expiry, got: {counts}"

            async with tune_db() as s:
                j2 = await s.get(Job, "j_cap_01")
                assert j2.status == JobStatus.FAILED.value, f"Expected FAILED, got {j2.status}"

        asyncio.get_event_loop().run_until_complete(_run())


# ── §2.2 — first_parked_at valve ────────────────────────────────────

class TestFirstParkedAt:
    """§2.2: first_parked_at set once, never reset; 2 h valve uses total park age."""

    def test_new_choice_state_stamps_first_parked_at_for_free(self):
        st = vc_mod.new_choice_state(
            vc_mod.KIND_CLONE,
            tier=vc_mod.TIER_FREE,
            park_reason=vc_mod.PARK_REASON_CONGESTION,
        )
        assert "first_parked_at" in st
        fpa = st["first_parked_at"]
        assert abs(fpa - time.time()) < 2.0

    def test_new_choice_state_no_first_parked_at_for_paid(self):
        """Paid states must NOT get first_parked_at (byte-identical preservation)."""
        st = vc_mod.new_choice_state(vc_mod.KIND_CLONE, needed_gpu_s=60.0)
        assert "first_parked_at" not in st
        assert "tier" not in st

    def test_first_parked_at_survives_re_park(self):
        """Mutating parked_at (re-park) must NOT change first_parked_at."""
        st = vc_mod.new_choice_state(
            vc_mod.KIND_CLONE,
            tier=vc_mod.TIER_FREE,
            park_reason=vc_mod.PARK_REASON_CONGESTION,
        )
        fpa_original = st["first_parked_at"]
        # Simulate re-park: bump parked_at forward
        st["parked_at"] = time.time() + 60
        st.pop("resumed_at", None)
        # first_parked_at must still be the original value
        assert vc_mod.free_park_first_parked_at(st) == fpa_original

    def test_legacy_fallback_no_first_parked_at(self):
        """Legacy rows without first_parked_at fall back to parked_at."""
        pa = time.time() - 1000
        st = {"parked_at": pa, "tier": vc_mod.TIER_FREE, "kind": vc_mod.KIND_CLONE}
        assert vc_mod.free_park_first_parked_at(st) == pa

    @pytest.mark.asyncio
    async def test_valve_uses_first_parked_at_not_last_park(self, tune_db, caplog):
        """§2.2: 2 h valve fires based on first_parked_at even if parked_at was reset.

        Job first_parked 2 h 10 m ago, re-parked (reset parked_at) only 5 min ago.
        Old code would not expire (5 min < 2 h). New code must expire (2 h 10 m > 2 h).
        """
        async with tune_db() as s:
            s.add(User(id=5101, account_category=AccountCategory.FREE.value, language_code="my"))
            # first_parked_at = 2h 10m ago; parked_at = 5 min ago (re-park stamp)
            st = {
                "v": 2,
                "kind": vc_mod.KIND_CLONE,
                "choice": None,
                "tier": vc_mod.TIER_FREE,
                "park_reason": vc_mod.PARK_REASON_CONGESTION,
                "first_parked_at": time.time() - (vc_mod.FREE_PARK_SAFETY_VALVE_SECONDS + 610),
                "parked_at": time.time() - 300,  # only 5 min ago — old valve would skip
                "resume_count": 2,
                "prompt_chat_id": 5101,
                "prompt_message_id": 802,
                "completed_units": 0,
                "total_units": 1,
                "needed_gpu_s": 60.0,
                "next_door_s": 45.0,
                "worker_host": "primary",
            }
            j = Job(
                id="j_valve_total", user_id=5101, chat_id=5101,
                status=JobStatus.WAITING_CHOICE.value,
                job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                voice_choice_state=vc_mod.dump_choice_state(st),
            )
            s.add(j)
            await s.commit()

        caplog.clear()
        with caplog.at_level(logging.INFO, logger="app.services.voice_choice"):
            counts = await vc_mod.sweep_parked_jobs(bot=None)

        assert counts["expired"] >= 1, f"Expected expiry via first_parked_at valve: {counts}"
        msgs = [r.getMessage() for r in caplog.records]
        assert any(
            "action=expired" in m and f"reason={vc_mod.FREE_PARK_EXPIRED_REASON}" in m
            for m in msgs
        ), f"Expected reason={vc_mod.FREE_PARK_EXPIRED_REASON} in logs: {msgs}"
        async with tune_db() as s:
            j2 = await s.get(Job, "j_valve_total")
            assert j2.status == JobStatus.FAILED.value

    def test_legacy_job_without_first_parked_at_migrates_safely(self, tune_db, monkeypatch):
        """§4: Legacy parked job without first_parked_at should use parked_at as fallback.
        A job parked only 10 min ago (via parked_at) must NOT be expired by the valve."""
        import asyncio

        async def _run():
            async with tune_db() as s:
                s.add(User(id=5102, account_category=AccountCategory.FREE.value, language_code="my"))
                # Legacy state: no first_parked_at, parked_at only 10 min ago → safe
                st = {
                    "v": 2,
                    "kind": vc_mod.KIND_CLONE,
                    "choice": None,
                    "tier": vc_mod.TIER_FREE,
                    "park_reason": vc_mod.PARK_REASON_CONGESTION,
                    "parked_at": time.time() - 600,  # 10 min ago — no first_parked_at key
                    "resume_count": 0,
                    "prompt_chat_id": 5102,
                    "prompt_message_id": 803,
                    "completed_units": 0,
                    "total_units": 1,
                    "needed_gpu_s": 60.0,
                    "next_door_s": 45.0,
                    "worker_host": "primary",
                }
                # Confirm no first_parked_at
                assert "first_parked_at" not in st
                j = Job(
                    id="j_legacy_ok", user_id=5102, chat_id=5102,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(st),
                )
                s.add(j)
                await s.commit()

            # Seed minimal capacity so it could resume if everything else passes
            hf_ledger.reset_ledger_for_tests(clear_store=True)
            _seed_pool_capacity(5000.0)

            counts = await vc_mod.sweep_parked_jobs(bot=None)
            # Must NOT be expired (10 min < 2 h via legacy fallback)
            assert counts["expired"] == 0, f"Legacy job wrongly expired: {counts}"
            async with tune_db() as s:
                j2 = await s.get(Job, "j_legacy_ok")
                assert j2.status != JobStatus.FAILED.value, (
                    f"Legacy job should not be failed: {j2.status}"
                )

        asyncio.get_event_loop().run_until_complete(_run())

    def test_legacy_cycler_over_2h_expires_on_first_sweep(self, tune_db, monkeypatch):
        """§4: Live cycler (18-22 resumes) with parked_at = 8.5 h ago expires immediately."""
        import asyncio

        async def _run():
            async with tune_db() as s:
                s.add(User(id=5103, account_category=AccountCategory.FREE.value, language_code="my"))
                # Simulate a cycler: resume_count=22, parked_at 8.5 h ago (no first_parked_at)
                st = {
                    "v": 2,
                    "kind": vc_mod.KIND_CLONE,
                    "choice": None,
                    "tier": vc_mod.TIER_FREE,
                    "park_reason": vc_mod.PARK_REASON_CONGESTION,
                    "parked_at": time.time() - (8.5 * 3600),
                    "resume_count": 22,
                    "prompt_chat_id": 5103,
                    "prompt_message_id": 804,
                    "completed_units": 0,
                    "total_units": 3,
                    "needed_gpu_s": 60.0,
                    "next_door_s": 45.0,
                    "worker_host": "primary",
                }
                j = Job(
                    id="j_cycler_live", user_id=5103, chat_id=5103,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(st),
                )
                s.add(j)
                await s.commit()

            counts = await vc_mod.sweep_parked_jobs(bot=None)
            # Must expire (resume_count=22 >= cap=6, OR parked_at > 2 h)
            assert counts["expired"] >= 1, f"Cycler should have expired: {counts}"
            async with tune_db() as s:
                j2 = await s.get(Job, "j_cycler_live")
                assert j2.status == JobStatus.FAILED.value


        asyncio.get_event_loop().run_until_complete(_run())


# ── §2.3 — Space-health gate ─────────────────────────────────────────

class TestSpaceHealthGate:
    """§2.3: Resumer skips when all Spaces are cooling or pinned Space is cooling."""

    def _seed_pool_with_cooldown(self, space_name: str, cooldown_s: float = 300.0):
        """Put space_name into an active cooldown in the pool state."""
        hf_ledger.reset_ledger_for_tests(clear_store=True)
        now = time.time()
        hf_ledger.save_pool_state({
            "tokens": {
                hf_ledger.token_digest("tok_seed"): {
                    "status": "ok",
                    "remaining_s": 5000.0,
                    "base_s": 5000.0,
                    "resets_at": _iso(now + 3600),
                    "cooldown_until": "",
                    "updated_at": _iso(now),
                }
            },
            "space_gates": {},
            "in_flight_gpu_s": 0.0,
            "space_cooldowns": {
                space_name: _iso(now + cooldown_s),
            },
        })

    def test_all_cooldown_gate_skips_free_resume(self, tune_db, monkeypatch):
        """§2.3: If every GPU Space is in cooldown, free resumes are skipped (not expired)."""
        import asyncio

        async def _run():
            async with tune_db() as s:
                s.add(User(id=5201, account_category=AccountCategory.FREE.value, language_code="my"))
                # Backoff-eligible (resume_count=0, dwell=600s), well within 2h valve
                st = _free_park_state(resume_count=0, parked_ago_s=600.0, needed_gpu_s=60.0)
                j = Job(
                    id="j_allcool", user_id=5201, chat_id=5201,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(st),
                )
                s.add(j)
                await s.commit()

            # Monkey-patch has_any_non_cooling_space to return False (all cooling)
            monkeypatch.setattr(hf_ledger, "has_any_non_cooling_space", lambda **kw: False)

            # Seed pool with capacity
            _seed_pool_capacity(5000.0)

            counts = await vc_mod.sweep_parked_jobs(bot=None)
            assert counts["resumed"] == 0, "Should not resume when all Spaces are cooling"
            assert counts["expired"] == 0, "Should not expire (valve not triggered)"
            assert counts["still_parked"] >= 1
            async with tune_db() as s:
                j2 = await s.get(Job, "j_allcool")
                assert j2.status == JobStatus.WAITING_CHOICE.value

        asyncio.get_event_loop().run_until_complete(_run())

    def test_pinned_space_cooldown_skips_that_job(self, tune_db, monkeypatch):
        """§2.3: Pinned Space in cooldown → that job is skipped this sweep."""
        import asyncio

        async def _run():
            PINNED = "awints001/voxcpm2-a"
            async with tune_db() as s:
                s.add(User(id=5202, account_category=AccountCategory.FREE.value, language_code="my"))
                st = _free_park_state(
                    resume_count=0, parked_ago_s=600.0,
                    pinned_space=PINNED, needed_gpu_s=60.0,
                )
                j = Job(
                    id="j_pinned_cool", user_id=5202, chat_id=5202,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(st),
                )
                s.add(j)
                await s.commit()

            # Only the pinned space is cooling; other spaces are OK
            def _is_cooling(space_name, *, state=None, now_ts=None):
                return space_name == PINNED

            monkeypatch.setattr(hf_ledger, "is_space_cooling", _is_cooling)
            # has_any_non_cooling_space returns True (fleet not fully cooling)
            monkeypatch.setattr(hf_ledger, "has_any_non_cooling_space", lambda **kw: True)

            _seed_pool_capacity(5000.0)

            counts = await vc_mod.sweep_parked_jobs(bot=None)
            assert counts["resumed"] == 0, "Pinned space cooling → job must not resume"
            assert counts["still_parked"] >= 1

        asyncio.get_event_loop().run_until_complete(_run())

    def test_unaffected_space_allows_resume(self, tune_db, monkeypatch):
        """§2.3: When pinned Space is NOT cooling and fleet has healthy space, job resumes."""
        import asyncio

        async def _run():
            PINNED = "awints001/voxcpm2-b"
            async with tune_db() as s:
                s.add(User(id=5203, account_category=AccountCategory.FREE.value, language_code="my"))
                st = _free_park_state(
                    resume_count=0, parked_ago_s=600.0,
                    pinned_space=PINNED, needed_gpu_s=60.0,
                )
                j = Job(
                    id="j_pinned_ok", user_id=5203, chat_id=5203,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(st),
                )
                s.add(j)
                await s.commit()

            # Pinned space is healthy; fleet has at least one healthy space
            monkeypatch.setattr(hf_ledger, "is_space_cooling", lambda sp, **kw: False)
            monkeypatch.setattr(hf_ledger, "has_any_non_cooling_space", lambda **kw: True)
            monkeypatch.setattr(hf_ledger, "has_solvent_token_at_gate", lambda *a, **kw: True)

            # Probe capacity returning True
            with patch("app.services.voice_choice._probe_capacity_compat", return_value=True):
                _seed_pool_capacity(5000.0)

                counts = await vc_mod.sweep_parked_jobs(bot=None)

            assert counts["resumed"] >= 1, "Should resume when space is healthy"
            async with tune_db() as s:
                j2 = await s.get(Job, "j_pinned_ok")
                assert j2.status == JobStatus.QUEUED.value

        asyncio.get_event_loop().run_until_complete(_run())


# ── §2.4 — Paid claim priority ───────────────────────────────────────

class TestPaidPriority:
    """§2.4: Free resume must not start while a paid job is QUEUED."""

    @pytest.mark.asyncio
    async def test_has_queued_paid_job_true(self, tune_db):
        """has_queued_paid_job returns True when a PURCHASED user has a QUEUED job."""
        async with tune_db() as s:
            s.add(User(id=6001, account_category=AccountCategory.PURCHASED.value))
            s.add(Job(
                id="j_paid_q", user_id=6001, chat_id=6001,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
            ))
            await s.commit()
            result = await queue_mod.has_queued_paid_job(s)
        assert result is True

    @pytest.mark.asyncio
    async def test_has_queued_paid_job_false_free_only(self, tune_db):
        """has_queued_paid_job returns False when only FREE users have QUEUED jobs."""
        async with tune_db() as s:
            s.add(User(id=6002, account_category=AccountCategory.FREE.value))
            s.add(Job(
                id="j_free_q", user_id=6002, chat_id=6002,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
            ))
            await s.commit()
            result = await queue_mod.has_queued_paid_job(s)
        assert result is False

    @pytest.mark.asyncio
    async def test_has_queued_paid_job_false_empty(self, tune_db):
        """has_queued_paid_job returns False when no QUEUED jobs exist."""
        async with tune_db() as s:
            result = await queue_mod.has_queued_paid_job(s)
        assert result is False

    @pytest.mark.asyncio
    async def test_has_queued_paid_job_admin(self, tune_db, monkeypatch):
        """Admin user QUEUED job → has_queued_paid_job returns True."""
        monkeypatch.setattr(settings, "admin_ids_raw", "6003")
        async with tune_db() as s:
            s.add(User(id=6003, account_category=AccountCategory.FREE.value))
            s.add(Job(
                id="j_admin_q", user_id=6003, chat_id=6003,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
            ))
            await s.commit()
            result = await queue_mod.has_queued_paid_job(s)
        assert result is True

    def test_free_resume_blocked_while_paid_queued(self, tune_db, monkeypatch):
        """§2.4: Free parked job is NOT resumed when has_queued_paid_job returns True."""
        import asyncio

        async def _run():
            async with tune_db() as s:
                # Free parked user
                s.add(User(id=6101, account_category=AccountCategory.FREE.value, language_code="my"))
                # Paid queued user
                s.add(User(id=6102, account_category=AccountCategory.PURCHASED.value))
                st = _free_park_state(resume_count=0, parked_ago_s=600.0, needed_gpu_s=60.0)
                j_free = Job(
                    id="j_free_blocked", user_id=6101, chat_id=6101,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(st),
                )
                j_paid = Job(
                    id="j_paid_queued", user_id=6102, chat_id=6102,
                    status=JobStatus.QUEUED.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                )
                s.add(j_free)
                s.add(j_paid)
                await s.commit()

            # Seed pool with capacity
            _seed_pool_capacity(5000.0)

            counts = await vc_mod.sweep_parked_jobs(bot=None)

            # Free job must NOT be resumed while paid job is QUEUED
            assert counts["resumed"] == 0, (
                f"Free job resumed despite paid job in QUEUED: {counts}"
            )
            async with tune_db() as s:
                j2 = await s.get(Job, "j_free_blocked")
                assert j2.status == JobStatus.WAITING_CHOICE.value, (
                    f"Free job should remain WAITING_CHOICE, got {j2.status}"
                )
                j_p = await s.get(Job, "j_paid_queued")
                assert j_p.status == JobStatus.QUEUED.value, (
                    "Paid job status must be byte-identical (unchanged by sweep)"
                )

        asyncio.get_event_loop().run_until_complete(_run())

    def test_free_resume_proceeds_no_paid_queued(self, tune_db, monkeypatch):
        """§2.4: When no paid job is QUEUED, free resume proceeds normally."""
        import asyncio

        async def _run():
            async with tune_db() as s:
                s.add(User(id=6103, account_category=AccountCategory.FREE.value, language_code="my"))
                st = _free_park_state(resume_count=0, parked_ago_s=600.0, needed_gpu_s=60.0)
                j = Job(
                    id="j_free_ok", user_id=6103, chat_id=6103,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(st),
                )
                s.add(j)
                await s.commit()

            monkeypatch.setattr(hf_ledger, "has_any_non_cooling_space", lambda **kw: True)
            monkeypatch.setattr(hf_ledger, "is_space_cooling", lambda sp, **kw: False)
            monkeypatch.setattr(hf_ledger, "has_solvent_token_at_gate", lambda *a, **kw: True)

            with patch("app.services.voice_choice._probe_capacity_compat", return_value=True):
                _seed_pool_capacity(5000.0)

                counts = await vc_mod.sweep_parked_jobs(bot=None)

            assert counts["resumed"] >= 1, f"Expected free resume with no paid queue: {counts}"

        asyncio.get_event_loop().run_until_complete(_run())

    def test_paid_job_behaviour_byte_identical(self, tune_db, monkeypatch):
        """§2.4: Paid parking semantics, WAITING_CHOICE, hybrid routing are untouched."""
        # Paid job WAITING_CHOICE with capacity available should resume normally
        # even when has_queued_paid_job would return True for a different job.
        import asyncio

        async def _run():
            async with tune_db() as s:
                # Paid parked user
                s.add(User(id=6201, account_category=AccountCategory.PURCHASED.value, language_code="my"))
                # Another paid queued user (triggers paid_priority_yield=True for free jobs only)
                s.add(User(id=6202, account_category=AccountCategory.PURCHASED.value))
                paid_st = vc_mod.new_choice_state(vc_mod.KIND_CLONE, needed_gpu_s=60.0)
                j_paid_park = Job(
                    id="j_paid_park", user_id=6201, chat_id=6201,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(paid_st),
                )
                j_paid_q = Job(
                    id="j_paid_q2", user_id=6202, chat_id=6202,
                    status=JobStatus.QUEUED.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                )
                s.add(j_paid_park)
                s.add(j_paid_q)
                await s.commit()

            with patch("app.services.voice_choice._probe_capacity_compat", return_value=True):
                _seed_pool_capacity(5000.0)
                counts = await vc_mod.sweep_parked_jobs(bot=None)

            # Paid parked job should be resumed (paid_priority_yield only affects free jobs)
            assert counts["resumed"] >= 1, f"Paid parked job must still resume: {counts}"
            async with tune_db() as s:
                j2 = await s.get(Job, "j_paid_park")
                assert j2.status == JobStatus.QUEUED.value, (
                    f"Paid parked job should be QUEUED after resume, got {j2.status}"
                )

        asyncio.get_event_loop().run_until_complete(_run())


# ── §2.5 — Telemetry alignment ───────────────────────────────────────

class TestTelemetry:
    """§2.5: Distinct reason_tag values in log for all terminal outcomes."""

    def test_reason_tag_constants_distinct(self):
        """free_park_resume_cap and free_park_expired are distinct strings."""
        assert vc_mod.FREE_PARK_RESUME_CAP_REASON != vc_mod.FREE_PARK_EXPIRED_REASON
        assert vc_mod.FREE_PARK_RESUME_CAP_REASON == "free_park_resume_cap"
        assert vc_mod.FREE_PARK_EXPIRED_REASON == "free_park_expired"

    def test_cap_expiry_logs_cap_reason_tag(self, tune_db, monkeypatch, caplog):
        """Cap-triggered expiry logs `free_park_resume_cap` reason_tag."""
        import asyncio

        async def _run():
            async with tune_db() as s:
                s.add(User(id=7001, account_category=AccountCategory.FREE.value, language_code="my"))
                st = _free_park_state(resume_count=vc_mod.FREE_PARK_RESUME_CAP)
                j = Job(
                    id="j_cap_log", user_id=7001, chat_id=7001,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(st),
                )
                s.add(j)
                await s.commit()

            with caplog.at_level(logging.INFO, logger="app.services.voice_choice"):
                counts = await vc_mod.sweep_parked_jobs(bot=None)

            assert counts["expired"] >= 1
            relevant_logs = [r.message for r in caplog.records
                             if "expired" in r.message or "cap_expire" in r.message]
            assert any(vc_mod.FREE_PARK_RESUME_CAP_REASON in msg for msg in relevant_logs), (
                f"free_park_resume_cap not found in: {relevant_logs}"
            )

        asyncio.get_event_loop().run_until_complete(_run())

    def test_valve_expiry_logs_expired_reason_tag(self, tune_db, monkeypatch, caplog):
        """2 h valve expiry logs `free_park_expired` reason_tag."""
        import asyncio

        async def _run():
            async with tune_db() as s:
                s.add(User(id=7002, account_category=AccountCategory.FREE.value, language_code="my"))
                # first_parked_at > 2 h ago; resume_count < cap
                st = _free_park_state(
                    resume_count=1,
                    parked_ago_s=300,
                    first_parked_ago_s=vc_mod.FREE_PARK_SAFETY_VALVE_SECONDS + 120,
                )
                j = Job(
                    id="j_valve_log", user_id=7002, chat_id=7002,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(st),
                )
                s.add(j)
                await s.commit()

            with caplog.at_level(logging.INFO, logger="app.services.voice_choice"):
                counts = await vc_mod.sweep_parked_jobs(bot=None)

            assert counts["expired"] >= 1
            relevant_logs = [r.message for r in caplog.records if "expired" in r.message]
            assert any(vc_mod.FREE_PARK_EXPIRED_REASON in msg for msg in relevant_logs), (
                f"free_park_expired not found in: {relevant_logs}"
            )

        asyncio.get_event_loop().run_until_complete(_run())

    def test_resume_count_incremented_in_state_on_flip(self, tune_db, monkeypatch):
        """§2.1: resume_count in persisted voice_choice_state increments on each _flip_to_queued."""
        import asyncio

        async def _run():
            async with tune_db() as s:
                s.add(User(id=7003, account_category=AccountCategory.FREE.value, language_code="my"))
                st = _free_park_state(resume_count=2, parked_ago_s=600.0)
                j = Job(
                    id="j_rc_incr", user_id=7003, chat_id=7003,
                    status=JobStatus.WAITING_CHOICE.value,
                    job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
                    voice_choice_state=vc_mod.dump_choice_state(st),
                )
                s.add(j)
                await s.commit()

            monkeypatch.setattr(hf_ledger, "has_any_non_cooling_space", lambda **kw: True)
            monkeypatch.setattr(hf_ledger, "is_space_cooling", lambda sp, **kw: False)
            monkeypatch.setattr(hf_ledger, "has_solvent_token_at_gate", lambda *a, **kw: True)

            with patch("app.services.voice_choice._probe_capacity_compat", return_value=True):
                _seed_pool_capacity(5000.0)

                counts = await vc_mod.sweep_parked_jobs(bot=None)

            assert counts["resumed"] >= 1
            async with tune_db() as s:
                j2 = await s.get(Job, "j_rc_incr")
                assert j2.status == JobStatus.QUEUED.value
                new_st = vc_mod.parse_choice_state(j2.voice_choice_state)
                assert new_st is not None
                # resume_count must be 3 (was 2, incremented by _flip_to_queued)
                assert vc_mod.free_park_resume_count(new_st) == 3, (
                    f"Expected resume_count=3, got {vc_mod.free_park_resume_count(new_st)}"
                )

        asyncio.get_event_loop().run_until_complete(_run())


# ── §2.5 — has_queued_paid_job in queue module (additional) ─────────

class TestHasQueuedPaidJobEdge:
    """Additional edge cases for has_queued_paid_job (queue.py)."""

    @pytest.mark.asyncio
    async def test_tts_jobs_excluded(self, tune_db):
        """TTS QUEUED jobs (webapp-runner) must not be counted as paid queued."""
        async with tune_db() as s:
            s.add(User(id=8001, account_category=AccountCategory.PURCHASED.value))
            s.add(Job(
                id="j_tts_q", user_id=8001, chat_id=8001,
                status=JobStatus.QUEUED.value,
                job_type=JobType.TTS.value, engine="edge",
            ))
            await s.commit()
            result = await queue_mod.has_queued_paid_job(s)
        # TTS jobs are excluded from worker claim; should not count
        assert result is False

    @pytest.mark.asyncio
    async def test_running_paid_not_counted(self, tune_db):
        """RUNNING paid job (not QUEUED) must not trigger paid_priority_yield."""
        async with tune_db() as s:
            s.add(User(id=8002, account_category=AccountCategory.PURCHASED.value))
            s.add(Job(
                id="j_paid_run", user_id=8002, chat_id=8002,
                status=JobStatus.RUNNING.value,
                job_type=JobType.VOICE_CLONE.value, engine="voxcpm",
            ))
            await s.commit()
            result = await queue_mod.has_queued_paid_job(s)
        assert result is False


# ── End-to-end Worker Re-park, Real Space Cooldowns & Claim Priority ─


@pytest.mark.asyncio
async def test_worker_repark_preserves_first_parked_at_and_resume_count_without_prompt_id(
    tune_db, monkeypatch
):
    """§2.1 + §2.2: Re-parking in worker.process_single_job preserves `first_parked_at`
    and `resume_count` even when `prompt_message_id` is None (e.g. bot=None or DM failure),
    and updates `parked_at` without resetting `first_parked_at`."""
    from app import worker as worker_mod
    from app.models.schema import MinuteBalance
    from app.services import billing as billing_mod
    from app.services import ledger as ledger_mod

    monkeypatch.setattr(worker_mod, "AsyncSessionLocal", tune_db)
    _seed_pool_capacity(5000.0)

    async with tune_db() as s:
        s.add(User(id=9101, account_category=AccountCategory.FREE.value, language_code="my"))
        s.add(
            MinuteBalance(
                user_id=9101,
                daily_free_seconds=300,
                last_daily_grant_date=ledger_mod.get_current_daily_period(),
            )
        )
        await s.commit()
        await billing_mod.reserve_for_job(
            s,
            user_id=9101,
            job_id="j_worker_repark",
            job_type=JobType.VOICE_CLONE.value,
            billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY,
            reserve_recap_seconds=0,
            reserve_voice_seconds=60,
        )
        s.add(
            Job(
                id="j_worker_repark",
                user_id=9101,
                chat_id=9101,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                preset_voice="komin",
                input_text="မင်္ဂလာပါ။",
                seconds_estimated=60,
            )
        )
        await s.commit()

    monkeypatch.setattr(
        vox_mod.VoxCPMEngine,
        "synthesize",
        lambda self_e, *a, **kw: (_ for _ in ()).throw(TimeoutError("Space queue timed out")),
    )

    # Park #1 (bot=None -> prompt_message_id stays None!)
    async with tune_db() as s:
        j = await s.get(Job, "j_worker_repark")
        await worker_mod.process_single_job(s, j, bot=None)
        await s.refresh(j)
    st1 = vc_mod.parse_choice_state(j.voice_choice_state)
    assert j.status == JobStatus.WAITING_CHOICE.value
    assert st1 is not None and st1.get("prompt_message_id") is None
    assert st1["resume_count"] == 0
    orig_first_parked = st1["first_parked_at"]
    assert orig_first_parked > 0

    # Backdate parked_at > 120s so sweep resumes it cleanly
    async with tune_db() as s:
        j = await s.get(Job, "j_worker_repark")
        st_edit = vc_mod.parse_choice_state(j.voice_choice_state)
        st_edit["parked_at"] = time.time() - 300.0
        j.voice_choice_state = vc_mod.dump_choice_state(st_edit)
        await s.commit()

    monkeypatch.setattr(hf_ledger, "has_any_non_cooling_space", lambda **kw: True)
    with patch("app.services.voice_choice._probe_capacity_compat", return_value=True):
        c_res = await vc_mod.sweep_parked_jobs(bot=None)
    assert c_res["resumed"] == 1

    async with tune_db() as s:
        j = await s.get(Job, "j_worker_repark")
        assert j.status == JobStatus.QUEUED.value
        st_q = vc_mod.parse_choice_state(j.voice_choice_state)
        assert st_q["resume_count"] == 1
        assert st_q["first_parked_at"] == pytest.approx(orig_first_parked)

    # Attempt #1 hits congestion again -> re-park with bot=None must preserve both!
    async with tune_db() as s:
        j = await s.get(Job, "j_worker_repark")
        await worker_mod.process_single_job(s, j, bot=None)
        await s.refresh(j)
    st2 = vc_mod.parse_choice_state(j.voice_choice_state)
    assert j.status == JobStatus.WAITING_CHOICE.value
    assert st2["resume_count"] == 1
    assert st2["first_parked_at"] == pytest.approx(orig_first_parked)
    assert st2["parked_at"] >= orig_first_parked


@pytest.mark.asyncio
async def test_real_space_cooldowns_all_and_pinned_gates(tune_db, monkeypatch):
    """§2.3: Real `hf_ledger.record_space_timeout` + `get_configured_spaces` gates
    both all-cooling sweeps and pinned-Space skips."""
    sp_a = "awints001/voxcpm2-a"
    sp_b = "awints001/voxcpm2-b"
    monkeypatch.setattr(vox_mod, "get_configured_spaces", lambda: [sp_a, sp_b])

    now = time.time()
    _seed_pool_capacity(5000.0, now=now)

    async with tune_db() as s:
        s.add(User(id=9201, account_category=AccountCategory.FREE.value, language_code="my"))
        s.add(User(id=9202, account_category=AccountCategory.FREE.value, language_code="my"))
        st_a = _free_park_state(resume_count=0, parked_ago_s=300.0, pinned_space=sp_a)
        st_b = _free_park_state(resume_count=0, parked_ago_s=300.0, pinned_space=sp_b)
        s.add(
            Job(
                id="j_real_pin_a",
                user_id=9201,
                chat_id=9201,
                status=JobStatus.WAITING_CHOICE.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                voice_choice_state=vc_mod.dump_choice_state(st_a),
            )
        )
        s.add(
            Job(
                id="j_real_pin_b",
                user_id=9202,
                chat_id=9202,
                status=JobStatus.WAITING_CHOICE.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                voice_choice_state=vc_mod.dump_choice_state(st_b),
            )
        )
        await s.commit()

    # 1. Both Spaces in active `space_cooldowns` -> skip ALL free resumes this sweep
    hf_ledger.record_space_timeout(sp_a, cooldown_seconds=600.0, now_ts=now)
    hf_ledger.record_space_timeout(sp_b, cooldown_seconds=600.0, now_ts=now)
    with patch("app.services.voice_choice._probe_capacity_compat", return_value=True):
        c_all = await vc_mod.sweep_parked_jobs(bot=None)
    assert c_all == {"resumed": 0, "expired": 0, "still_parked": 2}

    # 2. Only Space A in active cooldown (Space B healthy) -> j_real_pin_a skipped, j_real_pin_b resumes!
    _seed_pool_capacity(5000.0, now=now)
    hf_ledger.record_space_timeout(sp_a, cooldown_seconds=600.0, now_ts=now)
    with patch("app.services.voice_choice._probe_capacity_compat", return_value=True):
        c_one = await vc_mod.sweep_parked_jobs(bot=None)
    assert c_one == {"resumed": 1, "expired": 0, "still_parked": 1}
    async with tune_db() as s:
        assert (await s.get(Job, "j_real_pin_a")).status == JobStatus.WAITING_CHOICE.value
        assert (await s.get(Job, "j_real_pin_b")).status == JobStatus.QUEUED.value


@pytest.mark.asyncio
async def test_claim_path_paid_priority_over_resumed_free_parks(tune_db, monkeypatch):
    """§2.4: claim_next_queued_job prefers QUEUED paid jobs over resumed free parks
    across GPU route, HF route (even at paid_streak=2 or >=15m wait), held GPU slots,
    and >25 queue depth, while leaving Paid & normal Free behaviour intact."""
    from app.services import gpu_runpod as gpu_mod

    monkeypatch.setattr(gpu_mod, "botsetting_sync_read", lambda k: None)
    monkeypatch.setattr(gpu_mod, "botsetting_sync_write", lambda k, v: True)
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "ep-priority-test")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    monkeypatch.setattr(settings, "gpu_max_concurrent_jobs", 1)
    monkeypatch.setattr(settings, "gpu_hybrid_enabled", False)
    gpu_mod.reset_gpu_state_for_tests()
    gpu_mod.save_state({"balance": {"usd": 5.00, "ts": 1000.0, "account": "primary"}})

    monkeypatch.setattr(
        hf_ledger,
        "evaluate_voxcpm_admission",
        lambda **_kw: hf_ledger.AdmissionDecision(
            admitted=True,
            action="start",
            reason="ok",
            band=hf_ledger.BAND_NORMAL,
            units=1,
            gate_s=60.0,
            needed_gpu_s=60.0,
            available_gpu_s=5000.0,
            solvent_slots=10,
            eta_label="",
        ),
    )

    from datetime import timedelta

    now_dt = datetime.now(timezone.utc)
    now_t = time.time()

    async with tune_db() as s:
        s.add(User(id=9301, account_category=AccountCategory.PURCHASED.value))
        s.add(User(id=9302, account_category=AccountCategory.FREE.value))

        # 1. Older resumed Free park + newer Paid GPU job -> MUST claim Paid GPU job first!
        free_res_st = _free_park_state(resume_count=1, parked_ago_s=400.0)
        free_res_st["resumed_at"] = now_t - 1000.0  # >15m ago too!
        s.add(
            Job(
                id="j_free_resumed_old",
                user_id=9302,
                chat_id=9302,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                input_text="free",
                created_at=now_dt - timedelta(minutes=30),
                voice_choice_state=vc_mod.dump_choice_state(free_res_st),
            )
        )
        s.add(
            Job(
                id="j_paid_gpu_new",
                user_id=9301,
                chat_id=9301,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                input_text="paid gpu",
                created_at=now_dt - timedelta(seconds=2),
            )
        )
        await s.commit()

        c1 = await queue_mod.claim_next_queued_job(s, now_ts=1005.0)
        assert c1 is not None and c1.id == "j_paid_gpu_new"

        # 2. While j_paid_gpu_new is RUNNING (occupying GPU slot=1) and another Paid job is QUEUED
        # waiting for the GPU slot, j_free_resumed_old must NOT be claimed!
        s.add(
            Job(
                id="j_paid_gpu_wait",
                user_id=9301,
                chat_id=9301,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                input_text="paid wait",
                created_at=now_dt - timedelta(seconds=1),
            )
        )
        await s.commit()

        c_hold = await queue_mod.claim_next_queued_job(s, now_ts=1010.0)
        assert c_hold is None, f"Resumed free park claimed while paid job waiting in QUEUED: {c_hold}"
        assert (await s.get(Job, "j_free_resumed_old")).status == JobStatus.QUEUED.value

        # 3. Finish GPU jobs & test HF track with _paid_dispatch_streak=2 (and sticky HF paid job)
        (await s.get(Job, "j_paid_gpu_new")).status = JobStatus.SUCCESS.value
        (await s.get(Job, "j_paid_gpu_wait")).status = JobStatus.SUCCESS.value
        s.add(
            Job(
                id="j_paid_hf",
                user_id=9301,
                chat_id=9301,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                input_text="paid hf",
                gpu_route_state=gpu_mod.dump_gpu_route_state({"route": "hf", "reroute_reason": "breaker_open"}),
                created_at=now_dt,
            )
        )
        await s.commit()
        queue_mod._paid_dispatch_streak = 2
        c_hf_paid = await queue_mod.claim_next_queued_job(s, now_ts=1015.0)
        assert c_hf_paid is not None and c_hf_paid.id == "j_paid_hf"

        # 4. Now no paid jobs remain QUEUED -> j_free_resumed_old finally claims cleanly!
        c_free_now = await queue_mod.claim_next_queued_job(s, now_ts=1020.0)
        assert c_free_now is not None and c_free_now.id == "j_free_resumed_old"

    gpu_mod.reset_gpu_state_for_tests()


@pytest.mark.asyncio
async def test_has_queued_paid_job_no_limit10_blindspot(tune_db):
    """§2.4: has_queued_paid_job finds a QUEUED paid job even behind >10 QUEUED free jobs."""
    async with tune_db() as s:
        s.add(User(id=9400, account_category=AccountCategory.PURCHASED.value))
        for i in range(15):
            uid = 9401 + i
            s.add(User(id=uid, account_category=AccountCategory.FREE.value))
            s.add(
                Job(
                    id=f"j_free_many_{i}",
                    user_id=uid,
                    chat_id=uid,
                    status=JobStatus.QUEUED.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                )
            )
        s.add(
            Job(
                id="j_paid_behind_15",
                user_id=9400,
                chat_id=9400,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
            )
        )
        await s.commit()
        assert await queue_mod.has_queued_paid_job(s) is True


@pytest.mark.asyncio
async def test_paid_flip_to_queued_stays_byte_identical_no_resume_count(tune_db):
    """§2.4: _flip_to_queued does not add Free-only `resume_count` to Paid choice_state JSON."""
    async with tune_db() as s:
        s.add(User(id=9501, account_category=AccountCategory.PURCHASED.value))
        paid_st = vc_mod.new_choice_state(vc_mod.KIND_CLONE, needed_gpu_s=60.0)
        j = Job(
            id="j_paid_flip",
            user_id=9501,
            chat_id=9501,
            status=JobStatus.WAITING_CHOICE.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            voice_choice_state=vc_mod.dump_choice_state(paid_st),
        )
        s.add(j)
        await s.commit()

        ok = await vc_mod._flip_to_queued(s, j, paid_st)
        assert ok is True
        j2 = await s.get(Job, "j_paid_flip")
        after_st = vc_mod.parse_choice_state(j2.voice_choice_state)
        assert after_st is not None
        assert "resume_count" not in after_st
        assert "first_parked_at" not in after_st
        assert "tier" not in after_st


@pytest.mark.asyncio
async def test_full_6_resume_lifecycle_then_7th_expires_with_cap_tag(
    tune_db, monkeypatch, caplog
):
    """§2.1 + §2.5: Job resumes up to 6 times (backoff gated), then on the 7th would-be
    resume it expires FAILED with the standard free congestion-expired message, 0s net
    debit, and `dp_park_event action=expired ... reason=free_park_resume_cap`."""
    from app.models.schema import MinuteBalance
    from app.services import billing as billing_mod
    from app.services import i18n as i18n_mod
    from app.services import ledger as ledger_mod

    monkeypatch.setattr(hf_ledger, "has_any_non_cooling_space", lambda **kw: True)
    monkeypatch.setattr(hf_ledger, "is_space_cooling", lambda sp, **kw: False)
    monkeypatch.setattr(hf_ledger, "has_solvent_token_at_gate", lambda *a, **kw: True)
    _seed_pool_capacity(5000.0)

    async with tune_db() as s:
        s.add(User(id=9601, account_category=AccountCategory.FREE.value, language_code="my"))
        s.add(
            MinuteBalance(
                user_id=9601,
                daily_free_seconds=300,
                last_daily_grant_date=ledger_mod.get_current_daily_period(),
            )
        )
        await s.commit()
        await billing_mod.reserve_for_job(
            s,
            user_id=9601,
            job_id="j_life_6",
            job_type=JobType.VOICE_CLONE.value,
            billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY,
            reserve_recap_seconds=0,
            reserve_voice_seconds=60,
        )
        init_st = vc_mod.new_choice_state(
            vc_mod.KIND_CLONE,
            needed_gpu_s=60.0,
            tier=vc_mod.TIER_FREE,
            park_reason=vc_mod.PARK_REASON_CONGESTION,
        )
        init_st["parked_at"] = time.time() - 300.0
        # Keep first_parked_at inside 2 h so only the 6-resume cap fires on attempt 7!
        init_st["first_parked_at"] = time.time() - 600.0
        s.add(
            Job(
                id="j_life_6",
                user_id=9601,
                chat_id=9601,
                status=JobStatus.WAITING_CHOICE.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                voice_choice_state=vc_mod.dump_choice_state(init_st),
            )
        )
        await s.commit()

    # Cycles 1..6: each sweep resumes (incrementing resume_count 1..6), then simulate re-park
    # with elapsed backoff >= ladder[attempt-1] while keeping first_parked_at < 2 h.
    with patch("app.services.voice_choice._probe_capacity_compat", return_value=True):
        for expected_rc in range(1, vc_mod.FREE_PARK_RESUME_CAP + 1):
            c_step = await vc_mod.sweep_parked_jobs(bot=None)
            assert c_step["resumed"] == 1, f"Expected resume #{expected_rc}, got {c_step}"
            async with tune_db() as s:
                j = await s.get(Job, "j_life_6")
                assert j.status == JobStatus.QUEUED.value
                st = vc_mod.parse_choice_state(j.voice_choice_state)
                assert st["resume_count"] == expected_rc
                # Simulate re-park with required backoff elapsed
                backoff_s = vc_mod.FREE_PARK_BACKOFF_LADDER[
                    min(expected_rc - 1, len(vc_mod.FREE_PARK_BACKOFF_LADDER) - 1)
                ]
                j.status = JobStatus.WAITING_CHOICE.value
                st["parked_at"] = time.time() - (backoff_s + 5.0)
                st.pop("resumed_at", None)
                j.voice_choice_state = vc_mod.dump_choice_state(st)
                await s.commit()

    # 7th would-be resume -> expires through normal park-expiry path with free_park_resume_cap!
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.services.voice_choice"):
        with patch("app.services.voice_choice._probe_capacity_compat", return_value=True):
            c_cap = await vc_mod.sweep_parked_jobs(bot=None)
    assert c_cap["expired"] == 1 and c_cap["resumed"] == 0

    async with tune_db() as s:
        j_final = await s.get(Job, "j_life_6")
        snap_final = await billing_mod.get_wallet_snapshot(s, 9601)
    assert j_final.status == JobStatus.FAILED.value
    assert j_final.error_message == i18n_mod.t("dp_park_expired_error_free", "my")
    assert snap_final["reserved_voice_seconds"] == 0
    assert snap_final["available_voice_seconds"] == 300
    assert any(
        "dp_park_event action=expired tier=free" in r.getMessage()
        and f"reason={vc_mod.FREE_PARK_RESUME_CAP_REASON}" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_claim_path_paid_priority_beyond_limit25_overflow(tune_db, monkeypatch):
    """§2.4: Even if 26 older QUEUED free jobs fill `limit(25)`, a resumed free park
    still yields when a paid job is QUEUED at index 27."""
    from datetime import timedelta

    monkeypatch.setattr(settings, "gpu_tier_mode", "off")
    monkeypatch.setattr(
        hf_ledger,
        "evaluate_voxcpm_admission",
        lambda **_kw: hf_ledger.AdmissionDecision(
            admitted=True,
            action="start",
            reason="ok",
            band=hf_ledger.BAND_NORMAL,
            units=1,
            gate_s=60.0,
            needed_gpu_s=60.0,
            available_gpu_s=5000.0,
            solvent_slots=10,
            eta_label="",
        ),
    )

    now_dt = datetime.now(timezone.utc)
    async with tune_db() as s:
        s.add(User(id=9700, account_category=AccountCategory.PURCHASED.value))
        s.add(User(id=9701, account_category=AccountCategory.FREE.value))
        res_st = _free_park_state(resume_count=1, parked_ago_s=400.0)
        res_st["resumed_at"] = time.time() - 10.0
        # 1st queued (oldest): a resumed free parked job
        s.add(
            Job(
                id="j_res_free_first",
                user_id=9701,
                chat_id=9701,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                input_text="free resumed",
                created_at=now_dt - timedelta(minutes=60),
                voice_choice_state=vc_mod.dump_choice_state(res_st),
            )
        )
        # Next 25 queued: normal free jobs (filling the 25-row candidate slice)
        for i in range(25):
            uid = 9710 + i
            s.add(User(id=uid, account_category=AccountCategory.FREE.value))
            s.add(
                Job(
                    id=f"j_free_pad_{i}",
                    user_id=uid,
                    chat_id=uid,
                    status=JobStatus.QUEUED.value,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    input_text="pad",
                    created_at=now_dt - timedelta(minutes=50 - i),
                )
            )
        # 27th queued (beyond limit(25)!): a paid job
        s.add(
            Job(
                id="j_paid_27th",
                user_id=9700,
                chat_id=9700,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                input_text="paid",
                created_at=now_dt,
            )
        )
        await s.commit()

        claimed = await queue_mod.claim_next_queued_job(s)
        # The resumed free parked job must NOT be claimed while j_paid_27th is QUEUED!
        assert claimed is not None and claimed.id != "j_res_free_first"
        assert (await s.get(Job, "j_res_free_first")).status == JobStatus.QUEUED.value



