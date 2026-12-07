"""Group/Private AI re-teach (2026-12-07): fact-sheet corrections + moderation judgment.

Covers brief sections 1.1-1.12 (teaching text) and 2 (moderator correction precedence,
AI-path wiring, no double action).
"""
from __future__ import annotations

import inspect
import itertools
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from aiogram.enums import ChatType
from aiogram.types import Message, User as TgUser
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.handlers import group_moderation as gm_handlers
from app.handlers.group_admin import handle_group_message
from app.models.schema import Base, BotSetting
from app.services import group_ai_admin as gai
from app.services import payments
from app.services import private_ai as pai
from app.services.curated_voices import CURATED_VOICES

GROUP_ID = gai.COMMUNITY_GROUP_ID
ADMIN_ID = 424242
USER_ID = 880011

_sent_ids = itertools.count(19100)

BANNED_EXPIRY_PHRASES = ("သက်တမ်းမကုန်", "သက်တမ်း မကုန်", "No Expiry", "Grandfathered")
BANNED_INFRA_WORDS = ("RunPod", "Hugging Face", "GPU", "Nara", "Kokoro", "VoxCPM", "Dual-Burn")


# ---------------------------------------------------------------------------
# §1.1 / §1.2 — Private AI prompts
# ---------------------------------------------------------------------------
def test_private_ai_prompts_teach_only_the_1_3_6_month_schedule():
    for text in (pai.PRIVATE_SYSTEM_INSTRUCTIONS, pai.PRIVATE_SYSTEM_INSTRUCTIONS_V2_GUARDRAILS):
        for phrase in BANNED_EXPIRY_PHRASES:
            assert phrase not in text, phrase
    guard = pai.PRIVATE_SYSTEM_INSTRUCTIONS_V2_GUARDRAILS
    assert "၃၀ ရက် (30 Days)" in guard
    assert "၉၀ ရက် (90 Days)" in guard
    assert "၁၈၀ ရက် (180 Days)" in guard
    assert "200 မိနစ် = ၁ လ၊ 500 မိနစ် = ၃ လ၊ 1000 မိနစ် = ၆ လ" in guard
    assert "Credit 30 ခု = ၁ လ၊ 60 ခု = ၃ လ၊ 180 ခု = ၆ လ" in guard
    assert "(FEFO)" in guard
    main = pai.PRIVATE_SYSTEM_INSTRUCTIONS
    assert "Business ၆ လ" in main
    assert "Voice 200/500/1000 = ၁/၃/၆ လ" in main
    assert "Recap 30/60/180 = ၁/၃/၆ လ" in main


def test_private_ai_source_has_zero_expiry_teaching_strings():
    src = inspect.getsource(pai)
    for phrase in BANNED_EXPIRY_PHRASES:
        assert phrase not in src, phrase


# ---------------------------------------------------------------------------
# §1.3 / §1.4 / §1.5 — Group prompt + sheet validity
# ---------------------------------------------------------------------------
def test_group_prompt_and_sheet_have_no_grandfather_or_no_expiry_teaching():
    sheet = gai.build_fact_sheet()
    for phrase in BANNED_EXPIRY_PHRASES:
        assert phrase not in gai.SYSTEM_INSTRUCTIONS, phrase
        assert phrase not in sheet, phrase
    assert "၃၀ ရက် (30 Days)" in gai.SYSTEM_INSTRUCTIONS
    assert "(180 Days)" in gai.SYSTEM_INSTRUCTIONS
    assert "@VoiceCloneProAdmin" in gai.SYSTEM_INSTRUCTIONS


def test_sheet_validity_paragraph_is_rendered_from_the_shared_mapping():
    sheet = gai.build_fact_sheet()
    # The builder carries no independent schedule copy any more.
    assert "sheet_validity_months" not in inspect.getsource(gai.build_fact_sheet)
    assert "official_validity_months" in inspect.getsource(gai.build_fact_sheet)
    for entry in payments.PLAN_CATALOGUE:
        months = payments.OFFICIAL_VALIDITY_MONTHS[entry["code"]]
        assert f"သက်တမ်း {months} လ): {entry['price_mmk']:,} ကျပ်" in sheet
    for days in (30, 90, 180):
        assert f"({days} Days)" in sheet
    assert "(FEFO)" in sheet
    # Only verified benefits remain: 3d/24h reminders + +7d refund grace.
    assert "၃ ရက်အလို/၂၄ နာရီအလို" in sheet
    assert "+7 ရက် Grace" in sheet


def test_official_validity_mapping_covers_every_current_plan():
    assert {e["code"] for e in payments.PLAN_CATALOGUE} == set(payments.OFFICIAL_VALIDITY_MONTHS)
    assert sorted(set(payments.OFFICIAL_VALIDITY_MONTHS.values())) == [1, 3, 6]


# ---------------------------------------------------------------------------
# §1.6 / §1.8 / §1.12 — voice picker, recap voices, no engine labels
# ---------------------------------------------------------------------------
def test_sheet_voice_picker_count_matches_the_rendered_list():
    sheet = gai.build_fact_sheet()
    total = len(CURATED_VOICES)
    assert total == 16
    assert f"Persona အသံ {total} မျိုး" in sheet
    names = [str(v["name_my"]).split(" (")[0] for v in CURATED_VOICES.values()]
    assert "၊ ".join(names) in sheet
    # The 4 local system voices are the first four names and are never described as clones.
    local = [str(v["name_my"]).split(" (")[0] for v in CURATED_VOICES.values() if v.get("engine") == "nara"]
    assert local == names[:4]
    assert "စာရင်းထဲက ပထမ 4 မျိုးက System အသံ" in sheet
    assert "လူတစ်ယောက်ကို Clone လုပ်ထားတာ မဟုတ်" in sheet
    # No contradictory 12-count teaching for the whole picker.
    assert "Persona အသံ ၁၂ မျိုး" not in sheet
    assert "Persona ၁၂ မျိုး" not in sheet


def test_sheet_recap_voices_are_not_blanket_free_and_vip():
    sheet = gai.build_fact_sheet()
    assert "(Free ရော VIP ရော)" not in sheet
    assert "Free က System အသံနဲ့ (Clone/Persona ကို Free နေ့စဉ် ကန့်သတ်ချက်အတွင်းသာ)" in sheet
    assert "Clone အသံ Recap အကန့်အသတ်မရှိ ရတယ်လို့ မပြောပါနှင့်" in sheet


def test_sheet_has_no_engine_names_or_dual_burn_exposition():
    sheet = gai.build_fact_sheet()
    for word in BANNED_INFRA_WORDS:
        assert word not in sheet, word
    assert "Voice မိနစ်လည်း ဘာကြောင့် ရွေ့သွားလဲ" in sheet
    assert "Buy Tab ထဲက စည်းကမ်းချက်" in sheet
    assert "Paid Recap တွေ အရင်ထက် ပိုမြန်မြန် ရပါတယ်" in sheet
    assert "1 Credit = Final Recap Output 1 မိနစ်" in sheet


# ---------------------------------------------------------------------------
# §1.7 — free allowance split rendered from live settings
# ---------------------------------------------------------------------------
def test_sheet_free_allowance_split_comes_from_settings(monkeypatch):
    monkeypatch.setattr(settings, "free_daily_allowance_seconds", 300, raising=False)
    monkeypatch.setattr(settings, "free_daily_voxcpm_cap_seconds", 180, raising=False)
    sheet = gai.build_fact_sheet()
    assert "အများဆုံး 180 စက္ကန့်၊ ကျန် 120 စက္ကန့်က System အသံ" in sheet
    assert "Free အားလုံး ကုန်ပြီလို့ မပြောဘဲ" in sheet

    monkeypatch.setattr(settings, "free_daily_allowance_seconds", 240, raising=False)
    monkeypatch.setattr(settings, "free_daily_voxcpm_cap_seconds", 100, raising=False)
    sheet2 = gai.build_fact_sheet()
    assert "အများဆုံး 100 စက္ကန့်၊ ကျန် 140 စက္ကန့်က System အသံ" in sheet2
    assert "180 စက္ကန့်၊ ကျန် 120" not in sheet2


# ---------------------------------------------------------------------------
# §1.9 — character limits (Clone vs TTS) from the same sources as the gates
# ---------------------------------------------------------------------------
def test_sheet_char_limits_are_split_clone_vs_tts_from_settings(monkeypatch):
    monkeypatch.setattr(settings, "character_limit_free", 5000, raising=False)
    monkeypatch.setattr(settings, "character_limit_purchased", 30000, raising=False)
    monkeypatch.setattr(settings, "infrastructure_safety_character_limit", 15000, raising=False)
    sheet = gai.build_fact_sheet()
    assert "Clone စာလုံး ကန့်သတ်ချက် (Voice Studio တစ်ကြိမ်): Free 5,000 လုံးအထိ · Plan ဝယ်ထားသူ 30,000 လုံးအထိ" in sheet
    assert "TTS စာလုံး ကန့်သတ်ချက် (TTS Tab တစ်ကြိမ်): Free 5,000 လုံးအထိ · Plan ဝယ်ထားသူ 15,000 လုံးအထိ" in sheet
    assert "Voice/TTS တစ်ကြိမ် စာလုံး" not in sheet


# ---------------------------------------------------------------------------
# §1.10 — tabs
# ---------------------------------------------------------------------------
def test_sheet_tab_list_includes_history():
    sheet = gai.build_fact_sheet()
    assert "မှတ်တမ်း (History)" in sheet
    assert "Buy (ဝယ်ရန်)" in sheet


# ---------------------------------------------------------------------------
# §2 — moderation judgment
# ---------------------------------------------------------------------------
def test_prompt_orders_moderator_correction_and_precedence_for_disparagement_competitor():
    instr = gai.SYSTEM_INSTRUCTIONS
    assert "disparagement/competitor ဆို NO_REPLY ထုတ်ပါ" not in instr
    assert "NO_REPLY မထုတ်ဘဲ MODERATION အပြင် REPLY: ပါ ထုတ်ပါ" in instr
    assert "Moderation ဦးစားပေး" in instr
    assert "မေးခွန်းကို ဒီစာမှာ မဖြေရ" in instr
    assert "အသုံးပြုနည်း/စျေးနှုန်း မပါရ" in instr
    # honest-comparison guardrail is untouched
    assert "X နဲ့ ဘာကွာလဲ" in instr


def test_parse_decision_keeps_moderation_with_the_correction_reply():
    raw = (
        "MODERATION: category=disparagement confidence=0.91\n"
        "REPLY: ဒီ Group မှာ ဝန်ဆောင်မှုကို ပုပ်ချပြောတာ ခွင့်မပြုပါဘူးရှင်။ ထပ်ခါထပ်ခါဆိုရင် စည်းကမ်းအရ Mute လုပ်ရမှာပါရှင်။"
    )
    decision = gai.parse_ai_decision(raw)
    assert decision[0] == gai.DECISION_REPLY
    assert decision[1] and "ရှင်" in decision[1]
    assert decision.moderation == {"category": "disparagement", "confidence": 0.91}


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as session:
        session.add(BotSetting(key=gai.KILL_SWITCH_KEY, value="true"))
        await session.commit()
        yield session
    await engine.dispose()


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    monkeypatch.setattr(gai, "rate_limiter", gai.GroupReplyRateLimiter())
    monkeypatch.setattr(gai, "context_buffer", gai.GroupContextBuffer())
    monkeypatch.setattr(settings, "admin_ids_raw", str(ADMIN_ID))
    monkeypatch.setattr(gm_handlers, "GROUP_NOTICE_TTL_SECONDS", 0.01)


def _fake_bot():
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(message_id=next(_sent_ids)))
    bot.delete_message = AsyncMock()
    bot.restrict_chat_member = AsyncMock()
    bot.ban_chat_member = AsyncMock()
    return bot


def _fake_message(text: str, *, user_id: int = USER_ID, message_id: int = 601):
    msg = MagicMock(spec=Message)
    msg.message_id = message_id
    msg.text = text
    msg.voice = None
    msg.chat = MagicMock(id=GROUP_ID, type=ChatType.SUPERGROUP)
    msg.from_user = TgUser(id=user_id, is_bot=False, first_name="Mya", username="mya_test")
    msg.sender_chat = None
    msg.reply_to_message = None
    msg.reply = AsyncMock()
    msg.answer = AsyncMock()
    msg.bot = _fake_bot()
    return msg


def _deleted_ids(msg):
    """Message ids passed to delete_message, excluding scheduled notice-TTL cleanups."""
    return [
        c.kwargs.get("message_id")
        for c in msg.bot.delete_message.await_args_list
        if c.kwargs.get("message_id") == msg.message_id
    ]


def _fake_state():
    state = MagicMock()
    state.get_state = AsyncMock(return_value=None)
    return state


CORRECTION = "ဒီ Group မှာ ဒီလို ပြောဆိုတာ ခွင့်မပြုပါဘူးရှင်။ ထပ်ခါထပ်ခါဆိုရင် စည်းကမ်းအရ Mute လုပ်ရမှာပါရှင်။"
# Neutral wording the deterministic keyword layer does not catch (AI path only).
UNDETECTED_PROVOCATION = "ဒီနေရာက ဝန်ဆောင်မှု သိပ်မကောင်းဘူး၊ တခြား နေရာက ပိုကောင်းတယ် ပြောကြတယ်"


def _ai_returns(monkeypatch, decision, reply, category, confidence):
    mock = AsyncMock(
        return_value=gai.DecisionResult(
            decision, reply, {"category": category, "confidence": confidence}
        )
    )
    monkeypatch.setattr(gai, "ask_group_admin_ai", mock)
    return mock


@pytest.mark.asyncio
async def test_ai_disparagement_hit_runs_the_ladder_once_with_a_single_public_notice(db_session, monkeypatch):
    assert gai.detect_moderation_violation(UNDETECTED_PROVOCATION)[0] is None
    ai = _ai_returns(monkeypatch, gai.DECISION_REPLY, CORRECTION, "disparagement", 0.92)
    m = _fake_message(UNDETECTED_PROVOCATION)
    await handle_group_message(m, state=_fake_state(), session=db_session, bot=m.bot)

    ai.assert_awaited_once()
    # Ladder (Strike 1): offending message deleted, exactly ONE public notice, no in-place AI reply.
    assert _deleted_ids(m) == [601]  # offending message deleted exactly once (notice TTL delete excluded)
    assert m.bot.send_message.await_count == 1
    m.reply.assert_not_called()
    strikes = await gai.get_user_strikes_in_window(db_session, USER_ID)
    assert [(s.category, s.action) for s in strikes] == [("disparagement", "warn")]


@pytest.mark.asyncio
async def test_mixed_provocation_and_question_gets_correction_only_no_how_to(db_session, monkeypatch):
    # The model (per the precedence rule) answers with the correction only; the handler must
    # act on the moderation verdict and never post a how-to for the mixed message.
    mixed = UNDETECTED_PROVOCATION + " — ဒါနဲ့ Recap ဘယ်လိုလုပ်ရလဲ"
    assert gai.detect_moderation_violation(mixed)[0] is None
    _ai_returns(monkeypatch, gai.DECISION_REPLY, CORRECTION, "competitor", 0.88)
    m = _fake_message(mixed, message_id=602)
    await handle_group_message(m, state=_fake_state(), session=db_session, bot=m.bot)

    posted = [c.kwargs.get("text", "") for c in m.bot.send_message.await_args_list]
    assert len(posted) == 1
    assert "Recap" not in posted[0] and "Buy Tab" not in posted[0]
    m.reply.assert_not_called()
    assert _deleted_ids(m) == [602]
    strikes = await gai.get_user_strikes_in_window(db_session, USER_ID)
    assert len(strikes) == 1 and strikes[0].category == "competitor"


@pytest.mark.asyncio
async def test_honest_comparison_question_is_category_none_with_normal_help(db_session, monkeypatch):
    help_reply = "Voice Clone Pro က မြန်မာဘာသာနဲ့ Recap ပါ တွဲလုပ်နိုင်တာ ကွာပါတယ်ရှင်။"
    _ai_returns(monkeypatch, gai.DECISION_REPLY, help_reply, "none", 0.0)
    m = _fake_message("ElevenLabs နဲ့ ဘာကွာလဲ", message_id=603)
    await handle_group_message(m, state=_fake_state(), session=db_session, bot=m.bot)

    m.reply.assert_awaited_once_with(help_reply)
    m.bot.delete_message.assert_not_awaited()
    assert await gai.get_user_strikes_in_window(db_session, USER_ID) == []


@pytest.mark.asyncio
async def test_deterministic_hit_is_not_double_actioned_by_the_ai_path(db_session, monkeypatch):
    ai = _ai_returns(monkeypatch, gai.DECISION_REPLY, CORRECTION, "disparagement", 0.95)
    text = "everyone leave this group it is total scam"
    assert gai.detect_moderation_violation(text)[0] in gai.MODERATOR_DELETE_NOTICE_CATEGORIES
    m = _fake_message(text, message_id=604)
    await handle_group_message(m, state=_fake_state(), session=db_session, bot=m.bot)

    ai.assert_not_awaited()  # deterministic layer returned first
    assert m.bot.send_message.await_count == 1
    assert _deleted_ids(m) == [604]
    assert len(await gai.get_user_strikes_in_window(db_session, USER_ID)) == 1


@pytest.mark.asyncio
async def test_correction_reply_is_suppressed_when_moderation_is_off(db_session, monkeypatch):
    monkeypatch.setattr(gai, "is_moderation_enabled", AsyncMock(return_value=False))
    _ai_returns(monkeypatch, gai.DECISION_REPLY, CORRECTION, "disparagement", 0.93)
    m = _fake_message(UNDETECTED_PROVOCATION, message_id=605)
    await handle_group_message(m, state=_fake_state(), session=db_session, bot=m.bot)

    m.reply.assert_not_called()
    m.bot.send_message.assert_not_awaited()
    m.bot.delete_message.assert_not_awaited()
    assert await gai.get_user_strikes_in_window(db_session, USER_ID) == []


@pytest.mark.asyncio
async def test_correction_reply_is_suppressed_for_whitelisted_authors(db_session, monkeypatch):
    monkeypatch.setattr(gai, "get_moderation_whitelist", AsyncMock(return_value=[USER_ID]))
    _ai_returns(monkeypatch, gai.DECISION_REPLY, CORRECTION, "competitor", 0.93)
    m = _fake_message(UNDETECTED_PROVOCATION, message_id=606)
    await handle_group_message(m, state=_fake_state(), session=db_session, bot=m.bot)

    m.reply.assert_not_called()
    m.bot.send_message.assert_not_awaited()
    assert await gai.get_user_strikes_in_window(db_session, USER_ID) == []
