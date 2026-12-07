"""Gate 3 Fix Round tests (2026-12-07): Bare Persona Picker Names + Bot DM Admin Replies.

Fail A:
- All 16 Persona picker labels (Voice Clone tab + Recap Step 3, my + en) are BARE
  names only — zero gender parentheticals like (ကျား)/(မ)/(M)/(F).
- Gender metadata remains intact in the API payload for fallback & pool-lock logic.
- Delivery names & captions stay bare.

Fail B (Decision 2 & Decision 3):
- Private free-text DM from non-admin -> reaches ask_private_ai, sends exactly 1 reply.
- Private free-text DM from admin -> reaches ask_private_ai, sends exactly 1 reply.
- Group AI admin skip remains intact ("admin_author").
- Retired /help in private chat -> stays silent and emits prefilter log ("command").
- Bot / command skips emit private_ai: decision=prefiltered reason=... log lines.
- Single update produces strictly 1 reply (no duplicate replies).
- Admin DM asking the three reteach questions passes the shared fact-sheet facts
  (Business 180 days / 6 months, Free 300s = 180s + 120s, 16 Persona voices) through
  the fixed dispatcher -> handle_private_message -> ask_private_ai path.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Chat, MessageEntity, Update
from aiogram.types import Message as TgMessage
from aiogram.types import User as TgUser

from app.config import settings
from app.handlers import group_admin as ga_mod
from app.handlers import setup_handlers
from app.services import group_ai_admin as gai
from app.services import private_ai as pai
from app.services.curated_voices import CURATED_VOICES, list_curated_voices
from app.services.download_names import voice_filename_label
from app.services.i18n import load_locales
from app.services.voice_display import persona_display_name

ROOT = Path(__file__).resolve().parents[2]
load_locales()

ADMIN_ID = 999001
USER_ID = 888001


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


# ===========================================================================
# Fail A — Bare Persona picker names (mm + en) + gender metadata preserved
# ===========================================================================


def test_curated_payload_bare_names_and_gender_metadata_intact():
    for lang in ("my", "en"):
        voices = list_curated_voices(lang=lang)
        assert len(voices) == 16
        for v in voices:
            assert "(" not in v["name"] and ")" not in v["name"], (lang, v)
            assert v["gender"] in ("male", "female"), (lang, v)

    # Owner-approved names stay exact (never altered).
    assert CURATED_VOICES["kophone"]["name_my"] == "ကိုဘုန်း"
    assert CURATED_VOICES["kophone"]["name_en"] == "Ko Phone"
    assert CURATED_VOICES["mamay"]["name_my"] == "မမေ"
    assert CURATED_VOICES["mamay"]["name_en"] == "Ma May"


def test_delivery_names_and_captions_are_bare():
    for slug in CURATED_VOICES:
        fn_label = voice_filename_label(slug)
        assert fn_label and "(" not in fn_label and ")" not in fn_label, (slug, fn_label)
        for lang in ("my", "en"):
            disp = persona_display_name(slug, lang=lang)
            assert disp and "(" not in disp and ")" not in disp, (slug, lang, disp)


def test_static_html_and_i18n_persona_options_are_bare():
    html = _read("app/webapp/static/index.html")
    i18n_src = _read("app/webapp/static/js/i18n.js")

    for slug in CURATED_VOICES:
        m_html = re.search(
            rf'<option\s+value="{re.escape(slug)}"\s+data-i18n="persona_opt_{re.escape(slug)}">([^<]+)</option>',
            html,
        )
        assert m_html is not None, f"Missing static recap option for {slug}"
        opt_text = m_html.group(1)
        assert "(" not in opt_text and ")" not in opt_text, (slug, opt_text)

        matches = re.findall(rf'persona_opt_{re.escape(slug)}:\s*"([^"]+)"', i18n_src)
        assert len(matches) == 2, f"Expected my + en i18n keys for {slug}, got {matches}"
        for val in matches:
            assert "(" not in val and ")" not in val, (slug, val)


@pytest.mark.skipif(shutil.which("node") is None, reason="node required")
def test_frontend_persona_picker_renders_bare_labels_both_tabs_and_langs():
    node = shutil.which("node")
    my_voices = json.dumps(list_curated_voices(lang="my"), ensure_ascii=False)
    en_voices = json.dumps(list_curated_voices(lang="en"), ensure_ascii=False)

    script = f"""
const fs = require("fs");
const vm = require("vm");
const appSrc = fs.readFileSync({json.dumps(str(ROOT / "app/webapp/static/js/app.js"))}, "utf8");
const i18nSrc = fs.readFileSync({json.dumps(str(ROOT / "app/webapp/static/js/i18n.js"))}, "utf8");

function makeSelect(id) {{
    const el = {{
        id, value: "", dataset: {{}}, options: [], children: [],
        get innerHTML() {{ return ""; }},
        set innerHTML(_v) {{ this.options = []; this.children = []; }},
        appendChild(child) {{ this.children.push(child); if (child.tagName === "OPTION") this.options.push(child); }},
        addEventListener() {{}},
        classList: {{ add(){{}}, remove(){{}}, toggle(){{}}, contains(){{ return false; }} }},
    }};
    return el;
}}

const els = {{
    "voice-persona-select": makeSelect("voice-persona-select"),
    "recap-persona-select": makeSelect("recap-persona-select"),
}};

const ctx = vm.createContext({{
    window: {{}},
    localStorage: {{ getItem: () => null, setItem: () => {{}} }},
    document: {{
        getElementById: (id) => els[id] || null,
        createElement: (tag) => ({{ tagName: tag.toUpperCase(), value: "", textContent: "", dataset: {{}} }}),
    }},
    state: {{
        lang: "my",
        user: {{ is_vip: true, is_admin: false }},
        curatedVoices: [],
        selectedPersona: "kobanyar",
        recapVoice: "kobanyar",
        voicePoolLock: {{ locked: false, variant: null, reset_at_utc: null }},
    }},
    haptic: () => {{}},
    JSON, Array, Map, Set, String, Number, Math, Boolean, RegExp, Object, Date,
}});
vm.runInContext(i18nSrc, ctx);

function extractFn(name) {{
    const idx = appSrc.indexOf("function " + name + "(");
    if (idx < 0) throw new Error("Missing fn " + name);
    let i = appSrc.indexOf("{{", idx), d = 0, inStr = null, esc = false;
    for (; i < appSrc.length; i++) {{
        const c = appSrc[i];
        if (esc) {{ esc = false; continue; }}
        if (inStr) {{ if (c === String.fromCharCode(92)) esc = true; else if (c === inStr) inStr = null; continue; }}
        if (c === '"' || c === "'" || c === "`") {{ inStr = c; continue; }}
        if (c === "{{") d++;
        else if (c === "}}") {{ d--; if (d === 0) return appSrc.slice(idx, i + 1); }}
    }}
    throw new Error("Unclosed " + name);
}}

const fns = [
    "personaShortName", "formatPersonaOptionLabel", "renderCuratedVoices",
    "getDefaultPersonaSlug", "getFirstUnlockedPersonaSlug",
];
vm.runInContext(fns.map(extractFn).join(String.fromCharCode(10)), ctx);

function runFor(lang, voicesJson) {{
    ctx.state.lang = lang;
    ctx.state.user = {{ is_vip: true, is_admin: false }};
    ctx.state.voicePoolLock = {{ locked: false, variant: null, reset_at_utc: null }};
    ctx.state.curatedVoices = JSON.parse(voicesJson);
    ctx.renderCuratedVoices();
    const voiceLabels = els["voice-persona-select"].options.map(o => o.textContent);
    const recapLabels = els["recap-persona-select"].options.map(o => o.textContent);

    // Locked free user: lock prefix present on paid personas, still NO parenthetical
    ctx.state.user = {{ is_vip: false, is_admin: false }};
    ctx.state.voicePoolLock = {{ locked: true, variant: "pool_exhausted", reset_at_utc: null }};
    ctx.renderCuratedVoices();
    const lockedVoiceLabels = els["voice-persona-select"].options.map(o => o.textContent);

    const maleFallback = ctx.getFirstUnlockedPersonaSlug("male");
    const femaleFallback = ctx.getFirstUnlockedPersonaSlug("female");
    return {{ voiceLabels, recapLabels, lockedVoiceLabels, maleFallback, femaleFallback }};
}}

const res = {{
    my: runFor("my", {json.dumps(my_voices)}),
    en: runFor("en", {json.dumps(en_voices)}),
}};
console.log(JSON.stringify(res));
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    for lang in ("my", "en"):
        block = out[lang]
        assert len(block["voiceLabels"]) == 16
        assert len(block["recapLabels"]) == 16
        assert block["voiceLabels"] == block["recapLabels"]
        for lbl in block["voiceLabels"] + block["lockedVoiceLabels"]:
            assert "(" not in lbl and ")" not in lbl, (lang, lbl)
        # Gender fallback logic still resolves male -> kobanyar/htetmyat, female -> shoon/thazin.
        assert block["maleFallback"] in ("kobanyar", "htetmyat")
        assert block["femaleFallback"] in ("shoon", "thazin")

    assert out["my"]["voiceLabels"][0] == "ကိုဗညား"
    assert out["en"]["voiceLabels"][0] == "Ko Banyar"


# ===========================================================================
# Fail B — Bot DM replies (non-admin + admin), /help silence, prefilter logs
# ===========================================================================


def _mock_session_maker(session):
    sm = MagicMock()
    sm.return_value.__aenter__ = AsyncMock(return_value=session)
    sm.return_value.__aexit__ = AsyncMock(return_value=None)
    return sm


def _make_dm_update(
    user_id: int,
    text: str,
    update_id: int,
    *,
    is_bot: bool = False,
    command: bool = False,
) -> Update:
    chat = Chat(id=user_id, type="private")
    user = TgUser(id=user_id, is_bot=is_bot, first_name="Tester")
    entities = None
    if command:
        entities = [MessageEntity(type="bot_command", offset=0, length=len(text.split()[0]))]
    msg = TgMessage(
        message_id=update_id,
        date=datetime.now(timezone.utc),
        chat=chat,
        from_user=user,
        text=text,
        entities=entities,
    )
    return Update(update_id=update_id, message=msg)


def _sent_messages(bot) -> list[str]:
    return [
        c[0][0].text
        for c in bot.call_args_list
        if c[0] and type(c[0][0]).__name__ == "SendMessage"
    ]


@pytest.fixture()
def routed_dm(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_ids_raw", str(ADMIN_ID))
    sm = _mock_session_maker(db_session)
    monkeypatch.setattr("app.handlers.group_admin.AsyncSessionLocal", sm)
    monkeypatch.setattr("app.handlers.start.AsyncSessionLocal", sm)
    monkeypatch.setattr("app.handlers.payment.AsyncSessionLocal", sm)
    monkeypatch.setattr(pai, "private_rate_limiter", gai.GroupReplyRateLimiter())

    ai = AsyncMock(return_value=(gai.DECISION_REPLY, "DM_REPLY_OK"))
    monkeypatch.setattr(pai, "ask_private_ai", ai)

    dp = Dispatcher(storage=MemoryStorage())
    setup_handlers(dp, session_factory=sm)
    bot = AsyncMock(spec=Bot)
    bot.id = 999888
    return dp, bot, ai


@pytest.mark.asyncio
async def test_non_admin_private_text_gets_exactly_one_reply(routed_dm, caplog):
    dp, bot, ai = routed_dm
    with caplog.at_level(logging.INFO, logger="app.handlers.group_admin"):
        await dp.feed_update(bot, _make_dm_update(USER_ID, "Business package က ဘယ်နှစ်လ သက်တမ်းရှိလဲ", 101))
    ai.assert_awaited_once()
    sent = _sent_messages(bot)
    assert sent == ["DM_REPLY_OK"]
    assert "private_ai: decision=reply reason=ai" in caplog.text


@pytest.mark.asyncio
async def test_admin_private_text_gets_exactly_one_reply(routed_dm, caplog):
    dp, bot, ai = routed_dm
    assert settings.is_admin(ADMIN_ID) is True
    with caplog.at_level(logging.INFO, logger="app.handlers.group_admin"):
        await dp.feed_update(bot, _make_dm_update(ADMIN_ID, "Persona အသံ ဘယ်နှစ်မျိုး ရှိလဲ", 102))
    ai.assert_awaited_once()
    sent = _sent_messages(bot)
    assert sent == ["DM_REPLY_OK"]
    assert "private_ai: decision=reply reason=ai" in caplog.text


def test_group_ai_admin_skip_remains_untouched(monkeypatch):
    monkeypatch.setattr(settings, "admin_ids_raw", str(ADMIN_ID))
    monkeypatch.setattr(settings, "required_group_id", "-1003795677289")
    # Private chat allows admin now:
    assert (
        pai.prefilter_private_reason(
            chat_type="private",
            text="Business သက်တမ်း ဘယ်လောက်လဲ",
            from_user_id=ADMIN_ID,
            from_user_is_bot=False,
            sender_chat_id=None,
        )
        is None
    )
    # Group chat STILL skips admin by design:
    assert (
        gai.prefilter_reason(
            chat_id=-1003795677289,
            chat_type="supergroup",
            text="Business သက်တမ်း ဘယ်လောက်လဲ",
            from_user_id=ADMIN_ID,
            from_user_is_bot=False,
            sender_chat_id=None,
        )
        == "admin_author"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sender_id", [ADMIN_ID, USER_ID])
async def test_help_command_stays_silent_and_logs_prefiltered_command(routed_dm, caplog, sender_id):
    dp, bot, ai = routed_dm
    with caplog.at_level(logging.INFO, logger="app.handlers.group_admin"):
        await dp.feed_update(bot, _make_dm_update(sender_id, "/help", 103, command=True))
    ai.assert_not_awaited()
    assert _sent_messages(bot) == []
    assert "private_ai: decision=prefiltered reason=command" in caplog.text


@pytest.mark.asyncio
async def test_bot_sender_is_silent_and_logs_prefiltered(routed_dm, caplog):
    dp, bot, ai = routed_dm
    with caplog.at_level(logging.INFO, logger="app.handlers.group_admin"):
        await dp.feed_update(bot, _make_dm_update(USER_ID, "Hello from bot", 104, is_bot=True))
    ai.assert_not_awaited()
    assert _sent_messages(bot) == []
    assert "private_ai: decision=prefiltered reason=bot_or_anonymous_author" in caplog.text


@pytest.mark.asyncio
async def test_single_admin_dm_update_never_double_answers(routed_dm):
    dp, bot, ai = routed_dm
    await dp.feed_update(bot, _make_dm_update(ADMIN_ID, "How many Persona voices are there?", 105))
    assert ai.await_count == 1
    assert len(_sent_messages(bot)) == 1


@pytest.mark.asyncio
async def test_admin_dm_three_reteach_questions_use_shared_fact_sheet(db_session, monkeypatch):
    """Feed the three audit questions from an ADMIN ID through the real dispatcher
    into the real pai.ask_private_ai -> pai.build_private_prompt path (mocking only
    the outbound LLM transport) and verify each prompt carries the exact fact-sheet
    values and delivers exactly one DM reply."""
    admin_ids = [ADMIN_ID, ADMIN_ID + 1, ADMIN_ID + 2]
    monkeypatch.setattr(settings, "admin_ids_raw", ",".join(str(x) for x in admin_ids))
    sm = _mock_session_maker(db_session)
    monkeypatch.setattr("app.handlers.group_admin.AsyncSessionLocal", sm)
    monkeypatch.setattr("app.handlers.start.AsyncSessionLocal", sm)
    monkeypatch.setattr("app.handlers.payment.AsyncSessionLocal", sm)
    # Match live production Free allowance split (300s = 180s VoxCPM + 120s system)
    # and zero cooldown so all 3 questions can be verified back-to-back in one test.
    monkeypatch.setattr(settings, "free_daily_allowance_seconds", 300)
    monkeypatch.setattr(settings, "free_daily_voxcpm_cap_seconds", 180)
    monkeypatch.setattr(settings, "private_ai_user_cooldown_seconds", 0)
    monkeypatch.setattr(pai, "private_rate_limiter", gai.GroupReplyRateLimiter())

    captured_prompts: list[str] = []
    canned_replies = [
        "REPLY: Business Package သည် ဝယ်ယူအတည်ပြုသည့်နေ့မှစ၍ သက်တမ်း ၁၈၀ ရက် (180 Days / ၆ လ) ဖြစ်ပါတယ်ရှင့်။",
        "REPLY: Free အကောင့်သည် နေ့စဉ် 300 စက္ကန့် (5 မိနစ်) ရရှိပြီး ကိုယ်ပိုင်အသံ/Persona အများဆုံး 180 စက္ကန့်နှင့် ကျန် 120 စက္ကန့်ကို System အသံဖြင့် သုံးနိုင်ပါတယ်ရှင့်။",
        "REPLY: Voice Studio တွင် Persona အသံ စုစုပေါင်း 16 မျိုး ရှိပါတယ်ရှင့်။",
    ]

    def _fake_ask_sync(prompt: str, **_kw):
        idx = len(captured_prompts)
        captured_prompts.append(prompt)
        return canned_replies[idx]

    monkeypatch.setattr(gai, "_ask_ai_sync", _fake_ask_sync)

    dp = Dispatcher(storage=MemoryStorage())
    setup_handlers(dp, session_factory=sm)
    bot = AsyncMock(spec=Bot)
    bot.id = 999888

    questions = [
        "Business package က သက်တမ်း ဘယ်နှစ်လ ရှိလဲ",
        "Free အကောင့် တစ်နေ့ အခမဲ့ စက္ကန့် ဘယ်လောက် ရလဲ",
        "Persona အသံ စုစုပေါင်း ဘယ်နှစ်မျိုး ရှိလဲ",
    ]
    for idx, q in enumerate(questions):
        await dp.feed_update(bot, _make_dm_update(admin_ids[idx], q, 201 + idx))

    assert len(captured_prompts) == 3
    sent = _sent_messages(bot)
    assert len(sent) == 3
    # Each topic prompt built for the admin DM carries its exact shared fact-sheet facts:
    assert "180 Days" in captured_prompts[0] and "6 လ" in captured_prompts[0]
    assert (
        "300 စက္ကန့်" in captured_prompts[1]
        and "180 စက္ကန့်" in captured_prompts[1]
        and "120 စက္ကန့်" in captured_prompts[1]
    )
    assert "Persona အသံ 16 မျိုး" in captured_prompts[2]
    assert "180" in sent[0] and "၆ လ" in sent[0]
    assert "300" in sent[1] and "180" in sent[1] and "120" in sent[1]
    assert "16" in sent[2]
