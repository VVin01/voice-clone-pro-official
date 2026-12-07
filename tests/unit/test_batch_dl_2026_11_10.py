"""Batch DL pins (2026-11-10): own-voice recap fact in the AI sheet.

Group AI and Private AI share ONE knowledge sheet —
``group_ai_admin.build_fact_sheet()`` — which both prompt builders
embed verbatim. Ulfa approved adding one fact to the sheet's Recap
section: plan holders can have a recap narrated with their own cloned
voice at no extra voice cost (Recap Credit only), while Free accounts
get Gemini / Edge narration only. Before DL the sheet listed the Recap
engines (Persona + Gemini) but never stated this, so the AIs had to
escalate such questions to admins.

These tests pin the approved line's presence, its exact wording, its
position right after the Recap engine line, and that BOTH prompt
paths (group + private) carry it because they share the one builder.
"""

from app.services import group_ai_admin as gai
from app.services import private_ai as pai

# Group/Private AI re-teach (2026-12-07): split-aware Recap narrator voices (Free uses system voices;
# clone/persona only within free daily cap; unrestricted own-voice/persona is a plan feature).
APPROVED_LINE = (
    "• Recap ပြောပြသူ အသံ: Free က System အသံနဲ့ (Clone/Persona ကို Free နေ့စဉ် ကန့်သတ်ချက်အတွင်းသာ)၊ "
    "ကိုယ်ပိုင်အသံနဲ့ Persona အသံ အကန့်အသတ်မရှိ သုံးခွင့်က Plan ဝယ်ထားသူအတွက် — "
    "Free ကို Clone အသံ Recap အကန့်အသတ်မရှိ ရတယ်လို့ မပြောပါနှင့်။"
)

FRAGMENTS = (
    "Recap ပြောပြသူ အသံ",
    "Free နေ့စဉ် ကန့်သတ်ချက်အတွင်းသာ",
    "Plan ဝယ်ထားသူအတွက်",
)


def test_sheet_contains_own_voice_recap_fragments():
    sheet = gai.build_fact_sheet()
    for fragment in FRAGMENTS:
        assert fragment in sheet


def test_sheet_carries_the_approved_line_verbatim_once():
    sheet = gai.build_fact_sheet()
    assert sheet.count(APPROVED_LINE) == 1
    assert APPROVED_LINE in sheet.splitlines()


def test_approved_line_sits_right_after_the_recap_engine_line():
    lines = gai.build_fact_sheet().splitlines()
    engine_idx = next(
        i for i, line in enumerate(lines) if line.startswith("• အသံ Engine ")
    )
    assert lines[engine_idx + 1] == APPROVED_LINE


def test_group_ai_prompt_carries_the_fact():
    prompt = gai.build_prompt(
        author_name="Member",
        text="Recap ကို ကိုယ့်အသံနဲ့ ပြောခိုင်းလို့ ရလား",
        bot_mentioned=True,
        is_reply_to_bot=False,
    )
    for fragment in FRAGMENTS:
        assert fragment in prompt


def test_private_ai_prompt_carries_the_fact():
    prompt = pai.build_private_prompt(
        text="Recap ကို ကိုယ့်အသံနဲ့ ပြောခိုင်းလို့ ရလား",
        author_name="Aung",
    )
    for fragment in FRAGMENTS:
        assert fragment in prompt
