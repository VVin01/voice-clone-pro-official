"""Gemini Taste Hard Cap (estimate pre-check) + Clone-Minutes Steering (2026-12-01).

Pins:
1. Estimate-aware pool admission in ``gemini_key_service``:
   - PURCHASED used=453 + est=279 (> 600) -> pool denied, taste_blocked=True
   - PURCHASED used=453 + est=100 (<= 600) -> pool allowed
   - PURCHASED used=453 + est=147 (== 600 boundary) -> pool allowed
   - PURCHASED used=0 + est=700 (single job > limit) -> pool denied
   - PURCHASED used=0 + est=0 (no estimate threaded) -> allowed (legacy semantics)
   - PURCHASED used=600 + est=0 (no estimate, at cap) -> denied (legacy strict < preserved)
   - FREE: both taste (used + est <= limit) and global daily request budget apply
   - Admin -> always allowed regardless of estimate; own-key -> taste never blocks
2. Call sites:
   - TTS execute path (``execute_tts_job``) passes ``job.seconds_estimated``
   - Recap path (``_execute_recap_background_job``) passes recap estimated/reserved seconds
   - Display path (``get_tts_quota``) keeps ``taste_remaining_seconds = limit - used``
     and exposes ``clone_balance_seconds`` / ``clone_balance_minutes``
3. Clone-minutes steering hint:
   - PURCHASED + taste_blocked + clone balance > 0 -> hint with minutes + Clone tab
   - PURCHASED + taste_blocked + clone balance == 0 -> hint omitted
   - PURCHASED + non-taste fallback -> hint omitted
   - FREE + taste_blocked (even with daily free balance > 0) -> hint omitted
   - Mini App ``_cgTasteBlocked`` modal appends steering hint only for PURCHASED with balance > 0
4. Module docstring accurately reflects paid taste + estimate pre-check.
"""

from __future__ import annotations

import json
import subprocess
import wave
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config.settings import settings
from app.models.enums import AccountCategory
from app.models.schema import Base, Job, MinuteBalance, User
from app.services import gemini_key_service as gks
from app.services import tts_service
from app.services.i18n import t as i18n_t
from app.services.ledger import get_minute_balance, get_or_create_user
from app.webapp import api as api_mod

ROOT = Path(__file__).resolve().parents[2]
pytestmark_ffmpeg = pytest.mark.skipif(
    not __import__("shutil").which("ffmpeg"), reason="needs ffmpeg"
)


def _write_wav(path: Path, seconds: float = 1.0, rate: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return path


@pytest_asyncio.fixture
async def _isolated_db(monkeypatch, tmp_path):
    from app.db import session as session_mod

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "bot_token", "")
    monkeypatch.setattr(gks, "_utc_day", lambda: date(2026, 12, 1))
    monkeypatch.setattr(settings, "free_gemini_taste_minutes", 2)
    monkeypatch.setattr(settings, "paid_gemini_taste_minutes", 10)
    monkeypatch.setattr(settings, "free_gemini_daily_budget_requests", 100)
    yield maker
    await engine.dispose()


# ── 1. Estimate-aware pool admission ──────────────────────────────────


@pytest.mark.asyncio
async def test_hardcap_purchased_estimate_admission_cases(_isolated_db):
    maker = _isolated_db
    async with maker() as session:
        user, _ = await get_or_create_user(session, 1880461576)
        user.account_category = AccountCategory.PURCHASED.value
        await session.flush()

        # used=0, estimate=0 (no estimate threaded) -> allowed (legacy semantics)
        ctx_legacy = await gks.resolve_gemini_route(session, user, is_admin=False)
        assert ctx_legacy.estimated_seconds == 0.0
        assert ctx_legacy.pool_allowed is True
        assert ctx_legacy.taste_blocked is False
        assert ctx_legacy.taste_remaining_seconds == pytest.approx(600.0)

        # used=0, estimate=700 (single job over 600s limit) -> pool denied
        ctx_single_over = await gks.resolve_gemini_route(
            session, user, is_admin=False, estimated_seconds=700.0
        )
        assert ctx_single_over.estimated_seconds == pytest.approx(700.0)
        assert ctx_single_over.pool_allowed is False
        assert ctx_single_over.taste_blocked is True
        assert ctx_single_over.taste_remaining_seconds == pytest.approx(600.0)

        # Live incident proof: debit 453s delivered on job 1
        await gks.debit_pool_usage(
            session,
            user.id,
            tier=AccountCategory.PURCHASED.value,
            seconds=453.0,
            requests=20,
        )

        # used=453 + estimate=279 (=732 > 600) -> pool denied, taste_blocked=True
        ctx_incident = await gks.resolve_gemini_route(
            session, user, is_admin=False, estimated_seconds=279.0
        )
        assert ctx_incident.pool_allowed is False
        assert ctx_incident.taste_blocked is True
        assert ctx_incident.taste_remaining_seconds == pytest.approx(147.0)

        # used=453 + estimate=100 (=553 <= 600) -> pool allowed
        ctx_fits = await gks.resolve_gemini_route(
            session, user, is_admin=False, estimated_seconds=100.0
        )
        assert ctx_fits.pool_allowed is True
        assert ctx_fits.taste_blocked is False

        # Exact boundary: used=453 + estimate=147 (=600 <= 600) -> pool allowed
        ctx_exact = await gks.resolve_gemini_route(
            session, user, is_admin=False, estimated_seconds=147.0
        )
        assert ctx_exact.pool_allowed is True
        assert ctx_exact.taste_blocked is False

        # Hit 600s exactly -> no-estimate call (estimated_seconds=0) stays denied
        await gks.debit_pool_usage(
            session,
            user.id,
            tier=AccountCategory.PURCHASED.value,
            seconds=147.0,
            requests=5,
        )
        ctx_at_cap = await gks.resolve_gemini_route(session, user, is_admin=False)
        assert ctx_at_cap.pool_allowed is False
        assert ctx_at_cap.taste_blocked is True


@pytest.mark.asyncio
async def test_hardcap_free_taste_and_global_budget_both_apply(_isolated_db):
    maker = _isolated_db
    async with maker() as session:
        free_u, _ = await get_or_create_user(session, 920001)
        assert free_u.account_category == AccountCategory.FREE.value

        # Fits taste (90 <= 120) and under global budget (0 < 100) -> allowed
        ctx_ok = await gks.resolve_gemini_route(
            session, free_u, is_admin=False, estimated_seconds=90.0
        )
        assert ctx_ok.pool_allowed is True
        assert ctx_ok.taste_blocked is False

        # Single job exceeds FREE 120s taste -> denied even at used=0
        ctx_over_taste = await gks.resolve_gemini_route(
            session, free_u, is_admin=False, estimated_seconds=130.0
        )
        assert ctx_over_taste.pool_allowed is False
        assert ctx_over_taste.taste_blocked is True

        # Partial used (50) + estimate (80) = 130 > 120 -> denied
        await gks.debit_pool_usage(
            session, free_u.id, tier=AccountCategory.FREE.value, seconds=50.0, requests=2
        )
        ctx_sum_over = await gks.resolve_gemini_route(
            session, free_u, is_admin=False, estimated_seconds=80.0
        )
        assert ctx_sum_over.pool_allowed is False
        assert ctx_sum_over.taste_blocked is True

        # Exhaust global FREE daily request budget via another FREE user
        other_u, _ = await get_or_create_user(session, 920002)
        await gks.debit_pool_usage(
            session, other_u.id, tier=AccountCategory.FREE.value, seconds=10.0, requests=98
        )
        # Estimate fits user's personal remaining taste (50 + 30 <= 120),
        # but global budget is 100/100 -> pool denied!
        ctx_budget_full = await gks.resolve_gemini_route(
            session, free_u, is_admin=False, estimated_seconds=30.0
        )
        assert ctx_budget_full.budget_used_requests == 100
        assert ctx_budget_full.pool_allowed is False
        assert ctx_budget_full.taste_blocked is True


@pytest.mark.asyncio
async def test_hardcap_admin_and_own_key_exempt(_isolated_db):
    maker = _isolated_db
    async with maker() as session:
        admin_u, _ = await get_or_create_user(session, 920010)
        ctx_admin = await gks.resolve_gemini_route(
            session, admin_u, is_admin=True, estimated_seconds=9999.0
        )
        assert ctx_admin.pool_allowed is True
        assert ctx_admin.taste_blocked is False
        assert ctx_admin.taste_remaining_seconds is None

        byok_u, _ = await get_or_create_user(session, 920011)
        byok_u.account_category = AccountCategory.PURCHASED.value
        byok_u.gemini_api_key = "AIzaSyOwnKeyHardCapTest123456"
        byok_u.gemini_key_state = gks.KEY_STATE_OK
        await session.flush()
        await gks.debit_pool_usage(
            session,
            byok_u.id,
            tier=AccountCategory.PURCHASED.value,
            seconds=453.0,
            requests=10,
        )
        ctx_byok = await gks.resolve_gemini_route(
            session, byok_u, is_admin=False, estimated_seconds=279.0
        )
        assert ctx_byok.has_usable_own_key is True
        assert ctx_byok.pool_allowed is False
        assert ctx_byok.taste_blocked is False

        # Invalid own key does NOT exempt from taste_blocked
        byok_u.gemini_key_state = gks.KEY_STATE_INVALID
        await session.flush()
        ctx_bad_key = await gks.resolve_gemini_route(
            session, byok_u, is_admin=False, estimated_seconds=279.0
        )
        assert ctx_bad_key.has_usable_own_key is False
        assert ctx_bad_key.taste_blocked is True


# ── 2. End-to-end call sites (TTS execute, Recap, Quota display) ──────


@pytestmark_ffmpeg
@pytest.mark.asyncio
async def test_hardcap_tts_executor_blocks_overshooting_job_to_edge_taste(
    _isolated_db, monkeypatch
):
    from app.services.recap_engine import core as core_mod
    from app.services.recap_engine import gemini_tts_engine as gte

    maker = _isolated_db
    gemini_calls = []

    class _FakeGem:
        def __init__(self, **kw):
            gemini_calls.append(kw)

        def generate_channel99_voice(self, text, voice):
            return _write_wav(Path(settings.storage_root) / "gem.wav", seconds=1.0)

    class _FakeEdge:
        def __init__(self, *a, **kw):
            pass

        def generate_channel99_voice(self, text, voice):
            return _write_wav(Path(settings.storage_root) / "edge.wav", seconds=1.0)

    monkeypatch.setattr(gte, "GeminiTTSEngine", _FakeGem)
    monkeypatch.setattr(gte, "collect_gemini_keys", lambda: ["POOL_KEY_1"])
    monkeypatch.setattr(core_mod, "EdgeTTSEngine", _FakeEdge)

    async with maker() as session:
        user, _ = await get_or_create_user(session, 920020)
        user.account_category = AccountCategory.PURCHASED.value
        await gks.debit_pool_usage(
            session,
            user.id,
            tier=AccountCategory.PURCHASED.value,
            seconds=453.0,
            requests=10,
        )
        job = Job(
            id="hardcap_tts_overshoot",
            user_id=user.id,
            chat_id=user.id,
            job_type="tts",
            engine="gemini",
            preset_voice="Kore",
            input_text="မင်္ဂလာပါ။",
            speed_preset="+12%",
            seconds_estimated=279,
            status="QUEUED",
        )
        session.add(job)
        await session.commit()

    await tts_service.execute_tts_job("hardcap_tts_overshoot")

    async with maker() as session:
        row = (
            await session.execute(select(Job).where(Job.id == "hardcap_tts_overshoot"))
        ).scalar_one()
        assert row.status == "SUCCESS"
        assert row.tts_route == "edge_taste"
        assert row.tts_fallback_used is True
        assert gemini_calls == []
        # Pool usage untouched — nothing debited for edge_taste job
        assert await gks.taste_used_seconds(session, 920020) == pytest.approx(453.0)

        # Single-job over limit even at used=0 -> edge_taste
        fresh_u, _ = await get_or_create_user(session, 920021)
        fresh_u.account_category = AccountCategory.PURCHASED.value
        big_job = Job(
            id="hardcap_tts_single_over",
            user_id=fresh_u.id,
            chat_id=fresh_u.id,
            job_type="tts",
            engine="gemini",
            preset_voice="Kore",
            input_text="မင်္ဂလာပါ။",
            speed_preset="+12%",
            seconds_estimated=700,
            status="QUEUED",
        )
        # Job that fits remaining taste (453 + 100 <= 600) -> pool admitted
        fit_job = Job(
            id="hardcap_tts_fits",
            user_id=920020,
            chat_id=920020,
            job_type="tts",
            engine="gemini",
            preset_voice="Kore",
            input_text="မင်္ဂလာပါ။",
            speed_preset="+12%",
            seconds_estimated=100,
            status="QUEUED",
        )
        session.add_all([big_job, fit_job])
        await session.commit()

    await tts_service.execute_tts_job("hardcap_tts_single_over")
    await tts_service.execute_tts_job("hardcap_tts_fits")

    async with maker() as session:
        row_big = (
            await session.execute(select(Job).where(Job.id == "hardcap_tts_single_over"))
        ).scalar_one()
        assert row_big.tts_route == "edge_taste"
        assert row_big.tts_fallback_used is True
        assert await gks.taste_used_seconds(session, 920021) == pytest.approx(0.0)

        row_fit = (
            await session.execute(select(Job).where(Job.id == "hardcap_tts_fits"))
        ).scalar_one()
        assert row_fit.tts_route == "pool"
        assert row_fit.tts_fallback_used is False
        assert len(gemini_calls) == 1
        assert await gks.taste_used_seconds(session, 920020) > 453.0


@pytest.mark.asyncio
async def test_hardcap_quota_display_keeps_limit_minus_used_and_exposes_clone_balance(
    _isolated_db,
):
    maker = _isolated_db
    async with maker() as session:
        user, _ = await get_or_create_user(session, 920030)
        user.account_category = AccountCategory.PURCHASED.value
        bal = await get_minute_balance(session, user.id)
        bal.purchased_seconds = 900  # 15.0 min clone balance
        bal.referral_seconds = 300  # legacy TTS-only referral (excluded from clone balance)
        await gks.debit_pool_usage(
            session,
            user.id,
            tier=AccountCategory.PURCHASED.value,
            seconds=453.0,
            requests=10,
        )
        await session.commit()

        out = await api_mod.get_tts_quota(user=user, db=session, _gate=user)
        assert out["tier"] == "PURCHASED"
        assert out["gemini_taste_limit_seconds"] == 600
        assert out["gemini_taste_remaining_seconds"] == 147
        assert out["clone_balance_seconds"] == 900
        assert out["clone_balance_minutes"] == pytest.approx(15.0)


def test_hardcap_recap_call_site_threads_estimated_seconds():
    src = (ROOT / "app/webapp/api.py").read_text(encoding="utf-8")
    start = src.index("Batch CG: resolve the BYOK route context")
    end = src.index("CG route resolution failed", start)
    block = src[start:end]
    assert "_recap_estimated_gemini_seconds(entry, req)" in block
    assert "estimated_seconds=" in block

    # Direct verification of estimate resolution precedence
    req_none = SimpleNamespace(duration_seconds=None)
    assert api_mod._recap_estimated_gemini_seconds(
        {"recap_seconds_held": 279, "source_duration_seconds": 279.0}, req_none
    ) == pytest.approx(279.0)
    # Unknown source duration at submit -> uses 60s submit-time hold
    assert api_mod._recap_estimated_gemini_seconds(
        {"recap_seconds_held": 60, "source_duration_seconds": 0.0}, req_none
    ) == pytest.approx(60.0)
    # Segmented mode probed a longer source after submit -> uses probed duration
    assert api_mod._recap_estimated_gemini_seconds(
        {"recap_seconds_held": 60, "source_duration_seconds": 0.0, "probed_duration_seconds": 720.0},
        req_none,
    ) == pytest.approx(720.0)
    # Restored entry lacking recap_seconds_held -> uses source_duration_seconds
    assert api_mod._recap_estimated_gemini_seconds(
        {"source_duration_seconds": 310.0}, req_none
    ) == pytest.approx(310.0)
    # Bare entry -> falls back to req.duration_seconds, or 0.0
    assert api_mod._recap_estimated_gemini_seconds(
        {}, SimpleNamespace(duration_seconds=180)
    ) == pytest.approx(180.0)
    assert api_mod._recap_estimated_gemini_seconds({}, req_none) == pytest.approx(0.0)


# ── 3. Clone-minutes steering hint (PURCHASED, taste-blocked) ─────────


def test_steering_caption_purchased_positive_zero_and_free():
    # PURCHASED + taste_blocked + positive clone balance (Burmese)
    cap_my = tts_service.build_tts_completion_caption(
        "my",
        engine_name="Edge TTS",
        voice_name="မနီလာ",
        duration_seconds=90,
        job_id="tts_steer_1",
        retention_hours=24,
        fell_back=True,
        taste_blocked=True,
        is_purchased=True,
        clone_balance_minutes=12.5,
    )
    assert i18n_t("tts_taste_key_hint", "my") in cap_my
    assert "12.5 မိနစ်" in cap_my
    assert "Clone" in cap_my

    # PURCHASED + taste_blocked + positive whole minutes (English)
    cap_en = tts_service.build_tts_completion_caption(
        "en",
        engine_name="Edge TTS",
        voice_name="Nilar",
        duration_seconds=90,
        job_id="tts_steer_2",
        retention_hours=24,
        fell_back=True,
        taste_blocked=True,
        is_purchased=True,
        clone_balance_minutes=15.0,
    )
    assert i18n_t("tts_taste_key_hint", "en") in cap_en
    assert "15 min" in cap_en
    assert "Clone tab" in cap_en

    # PURCHASED + taste_blocked + balance == 0 -> NO steering hint
    cap_zero = tts_service.build_tts_completion_caption(
        "my",
        engine_name="Edge TTS",
        voice_name="မနီလာ",
        duration_seconds=90,
        job_id="tts_steer_3",
        retention_hours=24,
        fell_back=True,
        taste_blocked=True,
        is_purchased=True,
        clone_balance_minutes=0.0,
    )
    assert i18n_t("tts_taste_key_hint", "my") in cap_zero
    assert "Voice Clone လက်ကျန်" not in cap_zero

    # FREE + taste_blocked + positive balance (e.g. daily free) -> NO steering hint
    cap_free = tts_service.build_tts_completion_caption(
        "my",
        engine_name="Edge TTS",
        voice_name="မနီလာ",
        duration_seconds=90,
        job_id="tts_steer_4",
        retention_hours=24,
        fell_back=True,
        taste_blocked=True,
        is_purchased=False,
        clone_balance_minutes=3.0,
    )
    assert i18n_t("tts_taste_key_hint", "my") in cap_free
    assert "Voice Clone လက်ကျန်" not in cap_free

    # PURCHASED + non-taste fallback (edge_exhausted) -> NO steering hint
    cap_exhaust = tts_service.build_tts_completion_caption(
        "my",
        engine_name="Edge TTS",
        voice_name="မနီလာ",
        duration_seconds=90,
        job_id="tts_steer_5",
        retention_hours=24,
        fell_back=True,
        taste_blocked=False,
        is_purchased=True,
        clone_balance_minutes=20.0,
    )
    assert "Voice Clone လက်ကျန်" not in cap_exhaust


@pytest.mark.asyncio
async def test_steering_deliver_tts_to_chat_reads_clone_balance_from_ledger(
    _isolated_db, monkeypatch, tmp_path
):
    import app.services.telegram_bot_factory as tbf

    maker = _isolated_db
    sent_captions: list[str] = []

    class _FakeBot:
        class _Sess:
            async def close(self):
                pass

        session = _Sess()

    async def _fake_send(bot, **kw):
        sent_captions.append(kw["caption"])

    monkeypatch.setattr(settings, "bot_token", "123456:TESTTOKEN")
    monkeypatch.setattr(tbf, "create_telegram_bot", lambda token: _FakeBot())
    monkeypatch.setattr(tbf, "send_cached_telegram_media", _fake_send)

    wav = _write_wav(tmp_path / "steer_delivery.wav", seconds=2.0)

    # Case 1: PURCHASED with 900s (15 min) clone balance -> hint included
    async with maker() as session:
        u_paid_pos, _ = await get_or_create_user(session, 920040)
        u_paid_pos.account_category = AccountCategory.PURCHASED.value
        u_paid_pos.language_code = "my"
        b1 = await get_minute_balance(session, u_paid_pos.id)
        b1.purchased_seconds = 900
        await session.commit()

    job1 = SimpleNamespace(
        id="deliv_paid_pos",
        user_id=920040,
        chat_id=920040,
        engine="gemini",
        preset_voice="Kore",
        edge_voice="my-MM-NilarNeural",
        tts_fallback_used=True,
        tts_route="edge_taste",
        gemini_key_broken=False,
        duration_seconds=60,
        seconds_consumed=60,
    )
    await tts_service._deliver_tts_to_chat(job1, wav)

    # Case 2: PURCHASED with 0 clone balance (only legacy TTS referral) -> hint omitted
    async with maker() as session:
        u_paid_zero, _ = await get_or_create_user(session, 920041)
        u_paid_zero.account_category = AccountCategory.PURCHASED.value
        u_paid_zero.language_code = "my"
        b2 = await get_minute_balance(session, u_paid_zero.id)
        b2.purchased_seconds = 0
        b2.referral_seconds = 600
        await session.commit()

    job2 = SimpleNamespace(**{**job1.__dict__, "id": "deliv_paid_zero", "user_id": 920041, "chat_id": 920041})
    await tts_service._deliver_tts_to_chat(job2, wav)

    # Case 3: FREE with positive daily free seconds -> hint omitted
    async with maker() as session:
        u_free, _ = await get_or_create_user(session, 920042)
        u_free.account_category = AccountCategory.FREE.value
        u_free.language_code = "my"
        b3 = await get_minute_balance(session, u_free.id)
        b3.welcome_seconds = 180
        await session.commit()

    job3 = SimpleNamespace(**{**job1.__dict__, "id": "deliv_free", "user_id": 920042, "chat_id": 920042})
    await tts_service._deliver_tts_to_chat(job3, wav)

    assert len(sent_captions) == 3
    assert "15 မိနစ်" in sent_captions[0] and "Clone" in sent_captions[0]
    assert "Voice Clone လက်ကျန်" not in sent_captions[1]
    assert "Voice Clone လက်ကျန်" not in sent_captions[2]


def test_steering_miniapp_taste_blocked_modal_via_node():
    app_js = (ROOT / "app/webapp/static/js/app.js").read_text(encoding="utf-8")
    i18n_path = json.dumps(str(ROOT / "app/webapp/static/js/i18n.js"))
    start = app_js.index("async function _cgTasteBlocked()")
    end = app_js.index("function _cgPromptAddKey()", start)
    fn_src = app_js[start:end]

    script = f"""
const fs = require('fs');
const vm = require('vm');
const i18nSrc = fs.readFileSync({i18n_path}, 'utf8');

async function runCase(quotaObj, lang) {{
  const h3 = {{ textContent: '' }};
  const p = {{ textContent: '' }};
  const modal = {{
    querySelector(sel) {{ return sel === 'h3' ? h3 : sel === 'p.modal-desc' ? p : null; }}
  }};
  const ctx = {{
    window: {{}},
    document: {{
      getElementById(id) {{ return id === 'tts-key-prompt-modal' ? modal : null; }}
    }},
    localStorage: {{ getItem: () => lang, setItem: () => {{}} }},
    getAuthHeaders: () => ({{}}),
    fetchWithTimeout: async () => ({{ ok: true, json: async () => quotaObj }}),
    paintTtsGeminiKeyState: () => {{}},
    paintTtsTasteNote: () => {{}},
    _cgQuotaCache: null,
  }};
  vm.runInNewContext(i18nSrc + '; currentLang = ' + JSON.stringify(lang) + '; ' + {json.dumps(fn_src)} + '; globalThis.__run = _cgTasteBlocked;', ctx);
  const blocked = await ctx.__run();
  return {{ blocked, h3: h3.textContent, body: p.textContent }};
}}

(async () => {{
  const paidPos = await runCase({{
    tier: 'PURCHASED', is_admin: false, has_own_key: false,
    gemini_taste_remaining_seconds: 0, clone_balance_seconds: 900, clone_balance_minutes: 15.0
  }}, 'my');
  const paidZero = await runCase({{
    tier: 'PURCHASED', is_admin: false, has_own_key: false,
    gemini_taste_remaining_seconds: 0, clone_balance_seconds: 0, clone_balance_minutes: 0.0
  }}, 'my');
  const freePos = await runCase({{
    tier: 'FREE', is_admin: false, has_own_key: false,
    gemini_taste_remaining_seconds: 0, clone_balance_seconds: 180, clone_balance_minutes: 3.0
  }}, 'my');
  console.log(JSON.stringify({{ paidPos, paidZero, freePos }}));
}})();
"""
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    out = json.loads(proc.stdout.strip())
    assert out["paidPos"]["blocked"] is True
    assert "15 မိနစ်" in out["paidPos"]["body"] and "Clone" in out["paidPos"]["body"]
    assert out["paidZero"]["blocked"] is True
    assert "Voice Clone လက်ကျန်" not in out["paidZero"]["body"]
    assert out["freePos"]["blocked"] is True
    assert "Voice Clone လက်ကျန်" not in out["freePos"]["body"]


# ── 4. Module docstring updated (§2.3) ────────────────────────────────


def test_gemini_key_service_docstring_reflects_paid_taste_and_estimate_check():
    doc = gks.__doc__ or ""
    assert "not taste-governed" not in doc
    assert "paid_gemini_taste_minutes" in doc
    assert "estimated_seconds" in doc
