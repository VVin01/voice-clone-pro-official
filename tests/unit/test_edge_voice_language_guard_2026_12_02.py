"""Unit tests for Edge TTS Voice×Language Guard (2026-12-02).

Covers:
1. Myanmar-dominant text + remy -> submit rejected (HTTP 400,
   code=edge_voice_language_unsupported, exact Burmese copy), NO job row created.
2. Myanmar-dominant text + thiha -> accepted.
3. French/Latin text + remy -> accepted.
4. Mixed text below Myanmar-dominance threshold (>50% alphabetic) + remy -> accepted.
5. Sample preview live-fallback text: remy/vivienne use French, andrew/brian/ava/emma
   use English, thiha/nilar keep the existing Burmese sample.
6. Execute path defense-in-depth: NoAudioReceived + mismatched pair -> exactly 1
   attempt and job FAILED with the language message; NoAudioReceived + matched pair ->
   all 4 attempts preserved.
7. Incident regression: representative 208-char Burmese text + remy -> rejected at submit.
8. Recap submit guard: create_recap_job rejects non-Myanmar edge_voice when
   tts_engine == "edge" before billing/job creation.
9. Mini App toast mapping preserves the localized message (my + en).
"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import types
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job
from app.services.ledger import get_or_create_user
from app.services import tts_service
from app.services.tts_service import (
    EDGE_TTS_VOICES,
    EDGE_VOICE_LANGUAGE_UNSUPPORTED_CODE,
    EDGE_VOICE_LANGUAGE_UNSUPPORTED_REASON,
    MYANMAR_DOMINANCE_THRESHOLD,
    create_tts_job,
    edge_voice_language_unsupported_message,
    edge_voice_supports_myanmar,
    execute_tts_job,
    text_is_myanmar_dominant,
)
from app.webapp import api as api_mod

ROOT = Path(__file__).resolve().parents[2]
APP_JS = (ROOT / "app/webapp/static/js/app.js").read_text(encoding="utf-8")
I18N_JS = (ROOT / "app/webapp/static/js/i18n.js").read_text(encoding="utf-8")

# Representative 208-char Burmese prose fixture (Addendum Q4: synthetic, not real user text).
REPRESENTATIVE_208_CHAR_BURMESE = (
    "မင်္ဂလာပါ။ ဒီနေ့ မြန်မာစာသားကို အသံအဖြစ် ပြောင်းလဲပေးတဲ့ စနစ်ရဲ့ "
    "အလုပ်လုပ်ပုံကို စမ်းသပ်ကြည့်ရှုနေပါတယ်။ ရှင်းလင်းပြတ်သားတဲ့ မြန်မာအသံထွက် "
    "ရရှိဖို့အတွက် သင့်တော်တဲ့ အသံကို ရွေးချယ်အသုံးပြုရမှာ ဖြစ်ပါတယ်ခင်ဗျ။"
)

EXPECTED_REMY_MSG_MY = (
    "ရွေးထားတဲ့ အသံ (ကိုရီမီ) က မြန်မာ စာသားကို မဖတ်နိုင်ပါဘူး။ "
    "မြန်မာ အသံ (ကိုသီဟ / မနီလာ) ကို ရွေးပါ, ဒါမှမဟုတ် Gemini engine ကို သုံးပါ။"
)


class NoAudioReceived(Exception):
    """Stand-in mirroring edge_tts.exceptions.NoAudioReceived."""


# ── Helpers: capability matrix & dominance threshold ──────────────────


def test_edge_voice_supports_myanmar_capability_matrix():
    for my_voice in ("thiha", "nilar", "THIHA", "my-MM-ThihaNeural", "my-MM-NilarNeural"):
        assert edge_voice_supports_myanmar(my_voice) is True, my_voice

    for non_my_voice in (
        "andrew",
        "brian",
        "remy",
        "ava",
        "emma",
        "vivienne",
        "en-US-AndrewMultilingualNeural",
        "en-US-BrianMultilingualNeural",
        "fr-FR-RemyMultilingualNeural",
        "en-US-AvaMultilingualNeural",
        "en-US-EmmaMultilingualNeural",
        "fr-FR-VivienneMultilingualNeural",
        "",
        None,
        "unknown-voice",
    ):
        assert edge_voice_supports_myanmar(non_my_voice) is False, non_my_voice


def test_text_is_myanmar_dominant_threshold_and_edges():
    assert MYANMAR_DOMINANCE_THRESHOLD == 0.5
    assert text_is_myanmar_dominant("မင်္ဂလာပါ ခင်ဗျာ။ နေကောင်းလား။") is True
    assert text_is_myanmar_dominant("Bonjour, ceci est un aperçu de la voix.") is False
    assert text_is_myanmar_dominant("Hello, this is a voice preview.") is False
    # 5 Myanmar letters / 15 total letters = 33.3% (<= 50%) -> False
    assert text_is_myanmar_dominant("Hello world, မင်္ဂလာပါ") is False
    # Exact 50% boundary (5 Myanmar / 10 total) -> False (strictly > 50% required)
    assert text_is_myanmar_dominant("Hello မင်္ဂလာပါ") is False
    # Strictly > 50% (5 Myanmar / 7 total = 71.4%) -> True
    assert text_is_myanmar_dominant("Hi မင်္ဂလာပါ") is True
    # Burmese with embedded English acronyms (75% Myanmar letters) -> True
    assert text_is_myanmar_dominant(
        "AI နှင့် Edge TTS ကို အသုံးပြုပြီး မြန်မာစာသားများကို အသံအဖြစ် ပြောင်းလဲနိုင်ပါသည်။"
    ) is True
    # No alphabetic letters -> False
    assert text_is_myanmar_dominant("") is False
    assert text_is_myanmar_dominant("12345 ၆၇၈၉ !!!") is False


# ── §4 #1: Myanmar-dominant text + remy -> rejected, NO job row ───────


@pytest.mark.asyncio
async def test_1_myanmar_dominant_with_remy_rejected_at_submit_no_job_row(db_session):
    user, _ = await get_or_create_user(db_session, telegram_id=970001)
    uid = user.id
    await db_session.commit()

    payload = api_mod.TTSGenerateRequest(
        text="မင်္ဂလာပါ ခင်ဗျာ။ ဒီစာသားကို စမ်းသပ်နေပါတယ်။",
        engine="edge",
        voice="remy",
        speed="+0%",
    )
    resp = await api_mod.generate_tts(payload, user=user, db=db_session, _gate=user)

    assert isinstance(resp, JSONResponse)
    assert resp.status_code == 400
    body = json.loads(resp.body.decode("utf-8"))
    assert body["code"] == EDGE_VOICE_LANGUAGE_UNSUPPORTED_CODE == "edge_voice_language_unsupported"
    assert body["detail"] == EXPECTED_REMY_MSG_MY

    # Confirm full neural id also rejected cleanly (refresh after generate_tts rollback)
    await db_session.refresh(user)
    payload_full = api_mod.TTSGenerateRequest(
        text="မင်္ဂလာပါ ခင်ဗျာ။",
        engine="edge",
        voice="fr-FR-RemyMultilingualNeural",
        speed="+0%",
    )
    resp_full = await api_mod.generate_tts(payload_full, user=user, db=db_session, _gate=user)
    assert isinstance(resp_full, JSONResponse)
    assert resp_full.status_code == 400
    assert json.loads(resp_full.body.decode("utf-8")) == {
        "code": "edge_voice_language_unsupported",
        "detail": EXPECTED_REMY_MSG_MY,
    }

    # Zero Job rows created in DB
    jobs = (await db_session.execute(select(Job).where(Job.user_id == uid))).scalars().all()
    assert jobs == []


# ── §4 #2: Myanmar-dominant text + thiha -> accepted ──────────────────


@pytest.mark.asyncio
async def test_2_myanmar_dominant_with_thiha_accepted(db_session, monkeypatch):
    user, _ = await get_or_create_user(db_session, telegram_id=970002)
    await db_session.commit()

    spawned: list[str] = []

    async def _noop_exec(job_id: str) -> None:
        spawned.append(job_id)

    monkeypatch.setattr(tts_service, "execute_tts_job", _noop_exec)

    payload = api_mod.TTSGenerateRequest(
        text="မင်္ဂလာပါ ခင်ဗျာ။ ဒီစာသားကို ကိုသီဟ အသံနဲ့ စမ်းသပ်နေပါတယ်။",
        engine="edge",
        voice="thiha",
        speed="+0%",
    )
    resp = await api_mod.generate_tts(payload, user=user, db=db_session, _gate=user)
    await asyncio.sleep(0)

    assert isinstance(resp, dict)
    assert resp["status"] == "success"
    assert resp["engine"] == "edge"
    job = await db_session.get(Job, resp["job_id"])
    assert job is not None
    assert job.status == JobStatus.QUEUED.value
    assert job.edge_voice == "my-MM-ThihaNeural"
    assert spawned == [job.id]


# ── §4 #3: French / Latin text + remy -> accepted ─────────────────────


@pytest.mark.asyncio
async def test_3_french_and_latin_text_with_remy_accepted(db_session, monkeypatch):
    user, _ = await get_or_create_user(db_session, telegram_id=970003)
    await db_session.commit()

    monkeypatch.setattr(tts_service, "execute_tts_job", AsyncMock(return_value=None))

    payload_fr = api_mod.TTSGenerateRequest(
        text="Bonjour, ceci est un essai complet avec la voix Remy.",
        engine="edge",
        voice="remy",
        speed="+0%",
    )
    resp_fr = await api_mod.generate_tts(payload_fr, user=user, db=db_session, _gate=user)
    await asyncio.sleep(0)

    assert isinstance(resp_fr, dict)
    assert resp_fr["status"] == "success"
    job_fr = await db_session.get(Job, resp_fr["job_id"])
    assert job_fr is not None
    assert job_fr.edge_voice == "fr-FR-RemyMultilingualNeural"

    # Reverse direction (English text + thiha) must remain allowed
    job_fr.status = JobStatus.SUCCESS.value
    await db_session.commit()
    job_en_thiha, reason_en = await create_tts_job(
        db_session,
        user.id,
        text="Hello, testing English text with Thiha.",
        engine="edge",
        voice="thiha",
        speed_rate="+0%",
    )
    assert reason_en == "QUEUED" and job_en_thiha is not None
    assert job_en_thiha.edge_voice == "my-MM-ThihaNeural"


# ── §4 #4: Mixed text below threshold + remy -> accepted ──────────────


@pytest.mark.asyncio
async def test_4_mixed_text_below_myanmar_threshold_with_remy_accepted(db_session, monkeypatch):
    user, _ = await get_or_create_user(db_session, telegram_id=970004)
    await db_session.commit()

    monkeypatch.setattr(tts_service, "execute_tts_job", AsyncMock(return_value=None))

    mixed_text = "Hello everyone, welcome to Voice Clone Pro studio, မင်္ဂလာပါ!"
    assert text_is_myanmar_dominant(mixed_text) is False

    payload = api_mod.TTSGenerateRequest(
        text=mixed_text,
        engine="edge",
        voice="remy",
        speed="+0%",
    )
    resp = await api_mod.generate_tts(payload, user=user, db=db_session, _gate=user)
    await asyncio.sleep(0)

    assert isinstance(resp, dict)
    assert resp["status"] == "success"
    job = await db_session.get(Job, resp["job_id"])
    assert job is not None
    assert job.edge_voice == "fr-FR-RemyMultilingualNeural"


# ── §4 #5: Per-voice sample preview fallback text ─────────────────────


@pytest.mark.asyncio
async def test_5_sample_preview_uses_per_voice_supported_language(
    db_session, tmp_path, monkeypatch
):
    user, _ = await get_or_create_user(db_session, telegram_id=970005)
    await db_session.commit()

    # Point root/storage to empty tmp_path so static MP3 is absent and the live fallback runs
    monkeypatch.setattr(api_mod.settings, "root", tmp_path)
    monkeypatch.setattr(api_mod.settings, "storage_root", tmp_path / "storage")

    captured: list[tuple[str, str]] = []

    class _FakeCommunicate:
        def __init__(self, text, voice, rate="+0%"):
            self._text = text
            self._voice = voice
            captured.append((text, voice))

        async def save(self, out_path: str):
            Path(out_path).write_bytes(b"ID3" + bytes(512))

    fake_edge_mod = types.ModuleType("edge_tts")
    fake_edge_mod.Communicate = _FakeCommunicate
    monkeypatch.setitem(sys.modules, "edge_tts", fake_edge_mod)

    expected_calls = [
        ("remy", "Bonjour, ceci est un aperçu de la voix.", "fr-FR-RemyMultilingualNeural"),
        ("vivienne", "Bonjour, ceci est un aperçu de la voix.", "fr-FR-VivienneMultilingualNeural"),
        ("andrew", "Hello, this is a voice preview.", "en-US-AndrewMultilingualNeural"),
        ("brian", "Hello, this is a voice preview.", "en-US-BrianMultilingualNeural"),
        ("ava", "Hello, this is a voice preview.", "en-US-AvaMultilingualNeural"),
        ("emma", "Hello, this is a voice preview.", "en-US-EmmaMultilingualNeural"),
        ("thiha", api_mod._EDGE_VOICE_SAMPLE_TEXT, "my-MM-ThihaNeural"),
        ("nilar", api_mod._EDGE_VOICE_SAMPLE_TEXT, "my-MM-NilarNeural"),
    ]

    for key, expected_text, expected_neural in expected_calls:
        captured.clear()
        resp = await api_mod.get_edge_voice_sample_audio(key, user=user)
        assert resp.media_type == "audio/mpeg"
        assert captured == [(expected_text, expected_neural)], key


# ── §4 #6: Execute path defense-in-depth (1 attempt vs 4 attempts) ────


@pytest.mark.asyncio
async def test_6_execute_path_no_audio_received_fail_fast_vs_matched_4_attempts(
    tmp_path, monkeypatch
):
    from app.db import session as db_session_mod
    from app.services.recap_engine import core as core_mod

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(tts_service.settings, "storage_root", tmp_path)
    monkeypatch.setattr(core_mod.time, "sleep", lambda _s: None)

    # Ensure EdgeTTSEngine.__init__ succeeds even if edge_tts isn't installed in a minimal env
    import importlib.util

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **kw: object() if name == "edge_tts" else real_find_spec(name, *a, **kw),
    )

    attempts: list[tuple[str, str, bool]] = []

    def _always_no_audio(self, text, voice, mp3, *, direct):
        attempts.append((text, voice, direct))
        raise NoAudioReceived("No audio was received. Please verify that your parameters are correct.")

    monkeypatch.setattr(core_mod.EdgeTTSEngine, "_synthesize_once", _always_no_audio)

    async def _seed_edge_job(uid: int, text: str, edge_voice: str) -> str:
        async with maker() as s:
            user, _ = await get_or_create_user(s, telegram_id=uid)
            job = Job(
                id=str(uuid.uuid4()),
                user_id=user.id,
                chat_id=user.id,
                job_type=JobType.TTS.value,
                engine="edge",
                input_text=text,
                preset_voice=edge_voice,
                edge_voice=edge_voice,
                speed_preset="+0%",
                seconds_estimated=10,
                status=JobStatus.QUEUED.value,
            )
            s.add(job)
            await s.commit()
            return job.id

    try:
        # (a) Mismatched pair: Myanmar-dominant text + remy -> EXACTLY 1 attempt, FAILED with language message
        attempts.clear()
        mismatch_id = await _seed_edge_job(
            970061,
            "မင်္ဂလာပါ ခင်ဗျာ။ ဒီစာသားကို စမ်းသပ်နေပါတယ်။",
            EDGE_TTS_VOICES["remy"],
        )
        await execute_tts_job(mismatch_id)

        assert len(attempts) == 1
        async with maker() as s:
            j_mis = await s.get(Job, mismatch_id)
            assert j_mis is not None
            assert j_mis.status == JobStatus.FAILED.value
            assert j_mis.error_message == EXPECTED_REMY_MSG_MY

        # (b) Matched pair #1: Myanmar-dominant text + thiha -> ALL 4 attempts preserved
        attempts.clear()
        matched_my_id = await _seed_edge_job(
            970062,
            "မင်္ဂလာပါ ခင်ဗျာ။ ဒီစာသားကို စမ်းသပ်နေပါတယ်။",
            EDGE_TTS_VOICES["thiha"],
        )
        await execute_tts_job(matched_my_id)

        assert len(attempts) == 4
        async with maker() as s:
            j_ok_my = await s.get(Job, matched_my_id)
            assert j_ok_my is not None
            assert j_ok_my.status == JobStatus.FAILED.value
            assert j_ok_my.error_message != EXPECTED_REMY_MSG_MY
            assert "direct#1" in (j_ok_my.error_message or "")

        # (c) Matched pair #2: French text + remy -> ALL 4 attempts preserved
        attempts.clear()
        matched_fr_id = await _seed_edge_job(
            970063,
            "Bonjour, ceci est un essai avec Remy.",
            EDGE_TTS_VOICES["remy"],
        )
        await execute_tts_job(matched_fr_id)

        assert len(attempts) == 4
        async with maker() as s:
            j_ok_fr = await s.get(Job, matched_fr_id)
            assert j_ok_fr is not None
            assert j_ok_fr.status == JobStatus.FAILED.value
            assert "direct#1" in (j_ok_fr.error_message or "")
    finally:
        await engine.dispose()


# ── §4 #7: Incident regression (representative 208-char Burmese + remy) ─


@pytest.mark.asyncio
async def test_7_incident_regression_208_char_burmese_text_with_remy_rejected(db_session):
    assert len(REPRESENTATIVE_208_CHAR_BURMESE) == 208
    user, _ = await get_or_create_user(db_session, telegram_id=970007)
    uid = user.id
    await db_session.commit()

    # Service layer rejects directly
    job, reason = await create_tts_job(
        db_session,
        uid,
        text=REPRESENTATIVE_208_CHAR_BURMESE,
        engine="edge",
        voice="remy",
        speed_rate="+0%",
    )
    assert job is None
    assert reason == EDGE_VOICE_LANGUAGE_UNSUPPORTED_REASON

    # HTTP submit handler returns HTTP 400 + code + exact Burmese copy and inserts 0 rows
    payload = api_mod.TTSGenerateRequest(
        text=REPRESENTATIVE_208_CHAR_BURMESE,
        engine="edge",
        voice="remy",
        speed="+0%",
    )
    resp = await api_mod.generate_tts(payload, user=user, db=db_session, _gate=user)
    assert isinstance(resp, JSONResponse)
    assert resp.status_code == 400
    body = json.loads(resp.body.decode("utf-8"))
    assert body["code"] == "edge_voice_language_unsupported"
    assert body["detail"] == EXPECTED_REMY_MSG_MY

    jobs = (await db_session.execute(select(Job).where(Job.user_id == uid))).scalars().all()
    assert jobs == []


# ── Q3: Recap submit guard (Recap shares EDGE_TTS_VOICES & narrates my) ─


@pytest.mark.asyncio
async def test_recap_submit_rejects_non_myanmar_edge_voice_before_billing(
    db_session, monkeypatch
):
    from app.services import downloader as dl_mod
    from app.services import url_safety as url_safety_mod

    user, _ = await get_or_create_user(db_session, telegram_id=970008)
    user.account_category = AccountCategory.PURCHASED.value
    user.recap_credits_seconds = 600
    await db_session.commit()

    monkeypatch.setattr(dl_mod, "extract_first_url", lambda u: u)
    monkeypatch.setattr(dl_mod, "unshorten_url", lambda u: u)
    monkeypatch.setattr(url_safety_mod, "validate_public_url", lambda u: u)
    monkeypatch.setattr(
        dl_mod.MediaDownloader,
        "get_info",
        lambda self, url: {
            "title": "Sample Video",
            "duration": 60,
            "formats": [{"format_id": "mp4"}],
        },
    )

    req_remy = api_mod.RecapConfigRequest(
        url="https://example.com/v.mp4",
        tts_engine="edge",
        voice_slug="komin",
        edge_voice="remy",
    )
    resp = await api_mod.create_recap_job(req_remy, user=user, db=db_session, _gate=user)
    assert isinstance(resp, JSONResponse)
    assert resp.status_code == 400
    body = json.loads(resp.body.decode("utf-8"))
    assert body["code"] == "edge_voice_language_unsupported"
    assert body["detail"] == EXPECTED_REMY_MSG_MY

    # Zero Job rows created and credits untouched
    jobs = (await db_session.execute(select(Job).where(Job.user_id == user.id))).scalars().all()
    assert jobs == []
    await db_session.refresh(user)
    assert user.recap_credits_seconds == 600


# ── Mini App i18n / toast pass-through (my + en) ──────────────────────


def test_miniapp_toast_mapper_preserves_language_guard_message_my_and_en(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")

    start = APP_JS.index("function mapErrorToToast")
    end = APP_JS.index("function showStudioInputModal")
    mapper_src = APP_JS[start:end]

    msg_json = json.dumps(edge_voice_language_unsupported_message("remy", lang="my"), ensure_ascii=False)
    driver = f"""
var window = {{}};
var localStorage = {{ getItem: () => null, setItem: () => {{}}, removeItem: () => {{}} }};
{I18N_JS}
{mapper_src}
const msg = {msg_json};
const out = {{}};
for (const lang of ["my", "en"]) {{
  currentLang = lang;
  out[lang] = mapErrorToToast(msg, "voice");
  out[lang + "_generic"] = t("err_voice_failed");
}}
console.log(JSON.stringify(out));
"""
    script = tmp_path / "_edge_lang_guard_toast.js"
    script.write_text(driver, encoding="utf-8")
    proc = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout.strip().splitlines()[-1])

    assert res["my"] == EXPECTED_REMY_MSG_MY
    assert res["my"] != res["my_generic"]
    assert res["en"] != res["en_generic"]
    assert "Gemini engine" in res["en"]
    assert "ကိုရီမီ" in res["en"]
