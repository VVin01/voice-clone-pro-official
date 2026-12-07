"""Unit tests for Group/Private AI Prompt Budget Fix (2026-12-07).

Covers §5 + Owner Decisions (2026-12-07):
1. Multi-topic "Free + voice clone" question retains BOTH `【Voice Studio — အသံ】`
   and `【စျေးနှုန်း နဲ့ Free】` on both Private AI and Group AI.
2. 3-turn DM conversation with accumulating history keywords still retains the
   sections relevant to the current question while gracefully shedding history-only
   sections and logging a WARNING.
3. All 3 reteach questions (Business validity 180d, Free 300s = 180 + 120 split,
   16 Persona voices) retain their fact-bearing sections on Private & Group AI.
4. Pathological over-budget cases shed lowest-relevance sections one at a time,
   never drop a strongly-matched current-question section while a weakly-matched
   history-pulled section survives, and emit a WARNING log naming surface,
   dropped items, and before/after token estimates.
5. Worst-case assembled prompt across the battery stays `<= gai.PROMPT_TOKEN_BUDGET`
   (8,500 est. tokens), and minimal-tier emergency prompts stay
   `<= gai.MINIMAL_PROMPT_TOKEN_BUDGET` (4,800 est. tokens, fitting Groq free-tier
   8K TPM / 7K ITPM even at 1.4x Myanmar BPE).
6. Approved 413 routing in `_ask_ai_sync()`:
   - Groq 413 on a prompt carrying matched fact sections -> Gemini lite-first with
     the FULL fitted prompt (sections preserved), logging `provider=gemini_fallback`.
   - When Gemini is unavailable/failing -> last-resort minimal-tier Groq retry,
     logging `groq_413_self_heal` and `provider=groq_minimal_retry`.
"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services import group_ai_admin as gai
from app.services import key_rotation as kr
from app.services import private_ai as pai

HDR_OVERVIEW = "【ထုတ်ကုန် အကြောင်း】"
HDR_VOICE_STUDIO = "【Voice Studio — အသံ】"
HDR_TTS = "【TTS Tab — စာသားမှ အသံပြောင်း】"
HDR_RECAP = "【Recap — ဗီဒီယို ပြန်ပြောပြချက်】"
HDR_DOWNLOADER = "【Downloader】"
HDR_PRICING = "【စျေးနှုန်း နဲ့ Free】"
HDR_FAQ = "【မကြာခဏ ဖြစ်တတ်တာတွေ】"


class _FakeHttpResp:
    def __init__(self, status_code: int, body: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._body = body or {}
        self.text = text or json.dumps(self._body)

    def json(self):
        return self._body


@pytest.fixture(autouse=True)
def _reset_env_and_pools(monkeypatch):
    kr.health_for(kr.GROQ_TEXT_PROVIDER).reset()
    kr.health_for("gemini").reset()
    monkeypatch.setattr(settings, "ai_prompt_profile", "v2")
    monkeypatch.setattr(settings, "group_ai_knowledge_sheet", "")
    monkeypatch.setattr(settings, "free_daily_allowance_seconds", 300)
    monkeypatch.setattr(settings, "free_daily_voxcpm_cap_seconds", 180)
    yield
    kr.health_for(kr.GROQ_TEXT_PROVIDER).reset()
    kr.health_for("gemini").reset()


def test_1_multi_topic_free_plus_voice_clone_retains_both_sections():
    """§5.1: Multi-topic 'Free + voice clone' retains BOTH Voice Studio and Pricing/Free."""
    question = "Free နဲ့ voice clone ဘယ်လောက် သုံးလို့ ရလဲ?"

    priv_prompt = pai.build_private_prompt(text=question, author_name="User")
    grp_prompt = gai.build_prompt(
        author_name="Member",
        text=question,
        bot_mentioned=True,
        is_reply_to_bot=False,
    )

    for surface, prompt in (("private", priv_prompt), ("group", grp_prompt)):
        assert HDR_VOICE_STUDIO in prompt, f"{surface} dropped Voice Studio"
        assert HDR_PRICING in prompt, f"{surface} dropped Pricing/Free"
        assert "300 စက္ကန့်" in prompt and "180 စက္ကန့်" in prompt and "120 စက္ကန့်" in prompt
        assert "Persona အသံ 16 မျိုး" in prompt
        assert kr.estimate_prompt_tokens(prompt) <= gai.PROMPT_TOKEN_BUDGET


def test_2_three_turn_dm_history_accumulation_retains_current_sections(caplog):
    """§5.2: 3-turn DM with accumulating history keywords retains current-question sections."""
    history_recap_tts = [
        ("user", "Recap ဗီဒီယို လုပ်ချင်တာ TikTok လင့်ခ် ထည့်မရလို့ error တက်နေတယ်"),
        (
            "assistant",
            "TikTok လင့်ခ် ဆွဲမရရင် ဗီဒီယိုဖိုင်ကို ကိုယ်တိုင် Download ဆွဲပြီး Video Upload ကနေ တိုက်ရိုက် တင်ပေးပါရှင့်။",
        ),
        ("user", "TTS Tab မှာ Edge Nilar အသံနဲ့ စာသားမှ အသံပြောင်းတာ တစ်နေ့ ဘယ်နှစ်မိနစ် ရလဲ?"),
        ("assistant", "TTS Tab မှာ Free အတွက် တစ်နေ့ ၁၅ မိနစ် ရပါတယ်ရှင့်။"),
        ("user", "Recap မှာ ကိုယ်ပိုင်အသံနဲ့ ဗီဒီယို လုပ်ရင် watermark ပါလား?"),
        ("assistant", "Free Recap ဗီဒီယိုမှာ Watermark ပါပါတယ်၊ Plan ဝယ်ထားသူတွေရဲ့ ဗီဒီယိုမှာ မပါပါဘူးရှင့်။"),
    ]

    with caplog.at_level(logging.WARNING):
        prompt_multi = pai.build_private_prompt(
            text="Free နဲ့ voice clone ဘယ်လောက် ရလဲ?",
            author_name="Su",
            history=history_recap_tts,
        )

    assert HDR_VOICE_STUDIO in prompt_multi
    assert HDR_PRICING in prompt_multi
    assert HDR_RECAP not in prompt_multi  # history-only section shed first
    assert kr.estimate_prompt_tokens(prompt_multi) <= gai.PROMPT_TOKEN_BUDGET
    assert "prompt_budget_shed" in caplog.text
    assert "surface=private" in caplog.text

    caplog.clear()
    history_pricing_recap_err = [
        ("user", "Starter Plan စျေးနှုန်း ဘယ်လောက်လဲ?"),
        ("assistant", "Starter Plan က ၁ လ သက်တမ်း ဖြစ်ပါတယ်ရှင့်။"),
        ("user", "Recap ဗီဒီယို လုပ်တာ error တက်ပြီး ကြာနေတယ်"),
        ("assistant", "တန်းစီရှိနေလို့ ဖြစ်နိုင်ပါတယ်ရှင့်၊ အလုပ်ပျက်ရင် Credit အလိုအလျောက် ပြန်ဝင်ပါတယ်။"),
        ("user", "Recap မှာ TikTok လင့်ခ် ထည့်လို့ မရရင် ဘယ်လို လုပ်ရမလဲ?"),
        ("assistant", "ဗီဒီယိုဖိုင်ကို Download ဆွဲပြီး Video Upload ကနေ တိုက်ရိုက် တင်ပေးပါရှင့်။"),
    ]
    with caplog.at_level(logging.WARNING):
        prompt_persona = pai.build_private_prompt(
            text="Persona အသံ ဘယ်နှစ်မျိုး ရှိလဲ?",
            author_name="Su",
            history=history_pricing_recap_err,
        )

    assert HDR_VOICE_STUDIO in prompt_persona
    assert "Persona အသံ 16 မျိုး" in prompt_persona
    assert kr.estimate_prompt_tokens(prompt_persona) <= gai.PROMPT_TOKEN_BUDGET
    assert "prompt_budget_shed" in caplog.text
    assert "surface=private" in caplog.text


def test_3_three_reteach_questions_retain_fact_bearing_sections():
    """§5.3: All 3 reteach questions retain their fact-bearing sections on Private & Group AI."""
    cases = [
        (
            "Business Plan က သက်တမ်း ဘယ်နှစ်ရက်လဲ?",
            HDR_PRICING,
            ("180 Days", "6 လ"),
        ),
        (
            "Free အကောင့်က တစ်နေ့ ဘယ်နှစ်စက္ကန့် ရလဲ? ကိုယ်ပိုင်အသံနဲ့ System အသံ ဘယ်လို ခွဲထားလဲ?",
            HDR_PRICING,
            ("300 စက္ကန့်", "180 စက္ကန့်", "120 စက္ကန့်"),
        ),
        (
            "Voice Studio မှာ Persona အသံ ဘယ်နှစ်မျိုး ရှိလဲ?",
            HDR_VOICE_STUDIO,
            ("Persona အသံ 16 မျိုး",),
        ),
    ]

    for question, expected_hdr, must_contain in cases:
        priv = pai.build_private_prompt(text=question, author_name="User")
        grp = gai.build_prompt(
            author_name="Member",
            text=question,
            bot_mentioned=True,
            is_reply_to_bot=False,
        )
        for surface, prompt in (("private", priv), ("group", grp)):
            assert expected_hdr in prompt, f"{surface} dropped {expected_hdr} for {question!r}"
            for needle in must_contain:
                assert needle in prompt, f"{surface} missing {needle!r} for {question!r}"
            assert kr.estimate_prompt_tokens(prompt) <= gai.PROMPT_TOKEN_BUDGET


def test_4_pathological_over_budget_sheds_lowest_relevance_first_and_logs_warning(caplog):
    """§5.4: Pathological over-budget case sheds lowest-relevance first, keeps strongly-matched
    current section, never lets weakly-matched history outlive a current match, and emits WARNING."""
    # History weakly pulls Recap + Pricing + FAQ; current question strongly matches Voice Studio
    # (3 cues: clone, studio, persona) AND weakly matches Recap (1 cue: recap), while total exceeds budget.
    history = [
        ("user", "Starter Plan စျေးနှုန်း ဘယ်လောက်လဲ? Free credit ဘယ်လောက် ရလဲ?"),
        ("assistant", "Buy Tab မှာ ကြည့်နိုင်ပါတယ်ရှင့်။"),
        ("user", "TikTok လင့်ခ် error တက်ပြီး ကြာနေတယ် ဘယ်လို လုပ်ရမလဲ?"),
        ("assistant", "Video Upload နဲ့ တင်ပေးပါရှင့်။"),
    ]
    # Tight budget (6,000) forces shedding even after history-only sections drop,
    # so only the strongest current-matched section (Voice Studio) should survive over weaker Recap!
    sheet = gai.build_fact_sheet()

    def _assemble(s_str: str, hist_items: list[str], reply_q: str | None, msg_str: str) -> str:
        parts = [
            pai.PRIVATE_SYSTEM_INSTRUCTIONS,
            pai.PRIVATE_SYSTEM_INSTRUCTIONS_V2_GUARDRAILS,
            "",
            "═══ KNOWLEDGE SHEET ═══",
            s_str,
        ]
        if hist_items:
            parts.extend(["", "<conversation_history>", *hist_items, "</conversation_history>"])
        if reply_q:
            parts.extend(["", "<replied_to_message>", reply_q, "</replied_to_message>"])
        parts.extend(["", "<user_message>", f"မေးခွန်း: {msg_str}", "</user_message>"])
        return "\n".join(parts)

    hist_lines = [f"- {'User' if r == 'user' else 'Assistant'}: {b}" for r, b in history]
    with caplog.at_level(logging.WARNING):
        fitted = gai.fit_prompt_to_budget(
            sheet=sheet,
            history_lines=hist_lines,
            replied_to_text=None,
            message_text="Voice Studio မှာ persona clone အသံဖိုင် upload နဲ့ recap ဘယ်လိုလဲ?",
            assemble_fn=_assemble,
            budget_tokens=6000,
            surface="private",
        )

    assert kr.estimate_prompt_tokens(fitted) <= 6000
    # Strongly matched current section survives; history-only Pricing/FAQ and weaker current Recap shed!
    assert HDR_VOICE_STUDIO in fitted
    assert HDR_PRICING not in fitted
    assert HDR_FAQ not in fitted
    assert HDR_RECAP not in fitted

    shed_records = [r for r in caplog.records if r.levelno == logging.WARNING and "prompt_budget_shed" in r.getMessage()]
    assert len(shed_records) == 1
    msg = shed_records[0].getMessage()
    assert "surface=private" in msg
    assert "dropped=" in msg and HDR_PRICING in msg and HDR_RECAP in msg
    assert "tokens_before=" in msg and "tokens_after=" in msg


def test_5_worst_case_battery_within_derived_budget_and_minimal_groq_floor():
    """§5.5: Worst-case assembled prompt across the full battery is <= PROMPT_TOKEN_BUDGET,
    and minimal-tier fallback stays <= MINIMAL_PROMPT_TOKEN_BUDGET (safe for Groq 8K TPM)."""
    history_3turn = [
        ("user", "Recap ဗီဒီယို လုပ်ချင်တာ TikTok လင့်ခ် ထည့်မရလို့ error တက်နေတယ်"),
        ("assistant", "Video Upload ကနေ တိုက်ရိုက် တင်ပေးပါရှင့်။"),
        ("user", "TTS Tab မှာ Edge Nilar အသံနဲ့ စာသားမှ အသံပြောင်းတာ တစ်နေ့ ဘယ်နှစ်မိနစ် ရလဲ?"),
        ("assistant", "TTS Tab မှာ Free အတွက် တစ်နေ့ ၁၅ မိနစ် ရပါတယ်ရှင့်။"),
        ("user", "Starter Plan စျေးနှုန်း နဲ့ Downloader လင့်ခ် ဆွဲယူနည်း ပြောပြပါ"),
        ("assistant", "Buy Tab နဲ့ Downloader Tab မှာ သုံးနိုင်ပါတယ်ရှင့်။"),
    ]
    questions = [
        ("Business Plan က သက်တမ်း ဘယ်နှစ်ရက်လဲ?", None),
        ("Free အကောင့်က တစ်နေ့ ဘယ်နှစ်စက္ကန့် ရလဲ? ကိုယ်ပိုင်အသံနဲ့ System အသံ ဘယ်လို ခွဲထားလဲ?", None),
        ("Voice Studio မှာ Persona အသံ ဘယ်နှစ်မျိုး ရှိလဲ?", None),
        ("Free နဲ့ voice clone ဘယ်လောက် သုံးလို့ ရလဲ?", None),
        ("Plan တွေ စျေးနှုန်း ဘယ်လောက်လဲ?", None),
        ("Free နဲ့ voice clone ဘယ်လောက် ရလဲ?", history_3turn),
        ("Recap, Voice Studio clone, TTS Tab, Downloader, Starter Plan စျေးနှုန်း error အကုန် ပြောပြပါ", history_3turn),
    ]

    worst_est = 0
    for q, hist in questions:
        p_priv = pai.build_private_prompt(text=q, author_name="User", history=hist)
        ctx = [f"{r}: {b}" for r, b in hist] if hist else None
        p_grp = gai.build_prompt(
            author_name="Member",
            text=q,
            bot_mentioned=True,
            is_reply_to_bot=False,
            context_lines=ctx,
        )
        for p in (p_priv, p_grp):
            tok = kr.estimate_prompt_tokens(p)
            worst_est = max(worst_est, tok)
            assert tok <= gai.PROMPT_TOKEN_BUDGET

    assert gai.PROMPT_TOKEN_BUDGET == 8500
    assert worst_est <= gai.PROMPT_TOKEN_BUDGET

    # Minimal-tier emergency floor fits Groq free-tier 8K TPM even at 1.4x Myanmar BPE
    min_priv = pai.build_private_prompt(
        text="Free နဲ့ voice clone ဘယ်လောက် ရလဲ?",
        author_name="User",
        minimal_tier=True,
    )
    min_grp = gai.build_prompt(
        author_name="Member",
        text="Free နဲ့ voice clone ဘယ်လောက် ရလဲ?",
        bot_mentioned=True,
        is_reply_to_bot=False,
        minimal_tier=True,
    )
    for mp in (min_priv, min_grp):
        assert kr.estimate_prompt_tokens(mp) <= gai.MINIMAL_PROMPT_TOKEN_BUDGET
        ascii_c = sum(1 for ch in mp if ord(ch) < 128)
        non_ascii_c = len(mp) - ascii_c
        assert int(ascii_c / 4.0 + 1.4 * non_ascii_c) + gai.GROQ_AI_MAX_OUTPUT_TOKENS <= 8000


@pytest.mark.asyncio
async def test_6_groq_413_with_matched_sections_prefers_gemini_with_full_prompt(monkeypatch, caplog):
    """Owner Decision #2: Groq 413 on a prompt with matched fact sections falls back to
    Gemini lite-first with the FULL fitted prompt (preserving sections), NOT minimal Groq."""
    monkeypatch.setenv("GROQ_API_KEYS", "gsk_413_test_1")
    monkeypatch.setattr(gai, "collect_gemini_key_pool", lambda env=None: [("G1", "gem_healthy_1")])
    monkeypatch.setattr(
        gai,
        "gemini_model_chain",
        lambda: ["gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-flash-lite-latest"],
    )

    groq_calls: list[int] = []
    gemini_calls: list[tuple[str, str]] = []

    def _groq_413(url, headers=None, json=None, timeout=None):
        ptok = kr.estimate_prompt_tokens(json["messages"][0]["content"])
        groq_calls.append(ptok)
        return _FakeHttpResp(
            413,
            text=f"Error: Request too large for model qwen/qwen3.8-27b on TPM: Limit 8000, Requested {ptok}",
        )

    class _HealthyGemini:
        def generate_content(self, *, model=None, contents=None, config=None):
            gemini_calls.append((str(model), str(contents)))
            return SimpleNamespace(
                text="REPLY: Free အကောင့်က တစ်နေ့ 300 စက္ကန့် (ကိုယ်ပိုင်အသံ 180 စက္ကန့် + System 120 စက္ကန့်) ရပါတယ်ရှင့်။"
            )

    with caplog.at_level(logging.INFO):
        decision, reply = await pai.ask_private_ai(
            text="Free နဲ့ voice clone ဘယ်လောက် သုံးလို့ ရလဲ?",
            author_name="Su",
            groq_requester=_groq_413,
            client_factory=lambda _k: SimpleNamespace(models=_HealthyGemini()),
        )

    assert decision == gai.DECISION_REPLY
    assert reply is not None and "300" in reply and "180" in reply
    # Groq was called ONCE (got 413) and NOT retried with stripped minimal-tier prompt!
    assert len(groq_calls) == 1
    assert len(gemini_calls) == 1
    gem_model, gem_prompt = gemini_calls[0]
    assert gem_model == "gemini-3.5-flash-lite"  # existing lite-first fallback order preserved
    assert HDR_VOICE_STUDIO in gem_prompt and HDR_PRICING in gem_prompt
    assert "groq_413_resolved provider=gemini_fallback" in caplog.text
    assert "groq_413_self_heal" not in caplog.text


@pytest.mark.asyncio
async def test_7_groq_413_falls_back_to_minimal_groq_only_when_gemini_unavailable(monkeypatch, caplog):
    """Owner Decision #2: Minimal-tier Groq retry remains the last resort when Gemini is unavailable."""
    monkeypatch.setenv("GROQ_API_KEYS", "gsk_413_test_2")
    monkeypatch.setattr(gai, "collect_gemini_key_pool", lambda env=None: [])

    groq_calls: list[int] = []

    def _strict_groq(url, headers=None, json=None, timeout=None):
        ptok = kr.estimate_prompt_tokens(json["messages"][0]["content"])
        groq_calls.append(ptok)
        if ptok > 6000:
            return _FakeHttpResp(
                413,
                text=f"Error: Request too large for model qwen/qwen3.8-27b on TPM: Limit 8000, Requested {ptok}",
            )
        return _FakeHttpResp(
            200,
            {
                "choices": [{"message": {"content": "REPLY: Minimal fallback အဖြေပါရှင့်။"}}],
                "usage": {"prompt_tokens": ptok, "completion_tokens": 16},
            },
        )

    with caplog.at_level(logging.INFO):
        decision, reply = await pai.ask_private_ai(
            text="Free နဲ့ voice clone ဘယ်လောက် သုံးလို့ ရလဲ?",
            author_name="Su",
            groq_requester=_strict_groq,
            client_factory=None,
        )

    assert decision == gai.DECISION_REPLY
    assert reply == "Minimal fallback အဖြေပါရှင့်။"
    assert len(groq_calls) == 2
    assert groq_calls[0] > 6000
    assert groq_calls[1] <= gai.MINIMAL_PROMPT_TOKEN_BUDGET
    assert "groq_413_gemini_unavailable" in caplog.text
    assert "groq_413_self_heal" in caplog.text
    assert "groq_413_resolved provider=groq_minimal_retry" in caplog.text
