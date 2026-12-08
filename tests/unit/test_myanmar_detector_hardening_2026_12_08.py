"""Phase 1: P0 Zawgyi detector hardening + log-only corrupted-Unicode detector (2026-12-08).

Covers the 2026-12-08 production incident (user 9200144963, 28,748-char proper
Unicode novel self-corrupted at intake because ``is_probably_zawgyi()`` fired
on an isolated glitch before consulting ``has_true_unicode_proof``):

1. P0 regression (single-glitch torture): proper Unicode documents (the clean
   1,951-char ``ကဝေသင်္ချိုင်း`` passage + ``R0_CLEAN_UNICODE``) with 1-3
   injected glitches (``စိတ်\\u1031မာ``, ``တစ်\\u1031ယာက်``, stray ``\\u1094``,
   ``်ာ`` typo) must NEVER trigger Zawgyi conversion; every ``U+103A`` survives.
2. Zawgyi conversion unchanged: all 17 ``VECTORS`` + short fragments + real
   Zawgyi prose with a spurious Unicode-proof cluster still detect and convert.
3. Log-only ``1x zg2uni(unicode)`` detector negatives: all 579+ locale strings,
   ``TRICKY_UNICODE``, ``IDENTITY_WORDS``, ``TRAP_WORDS``, Pali/kinzi stacks,
   valid ``ယျ``/``စျ``/``သျှ`` prose, Unicode with 1-3 typos, short fragments,
   and all 17 Zawgyi vectors produce ZERO detections and pass byte-identical.
4. Log-only detector positives: the 2026-12-08 incident sample at 200 / 500 /
   1,951 chars and synthetic ``1x zg2uni(unicode)`` over 6 diverse Burmese
   texts all trigger with expected anomaly counts.
   Explicit 2x/3x decision: ``R2_DB_STORED`` (2x) and ``R3_SAMPLE_TEXT`` (3x)
   are deliberately NOT flagged because ``U+103B`` has shifted out
   (``ya_count < 4``); keeping the ``ya_count >= 4`` asat-starvation lock
   scopes telemetry strictly to ``1x zg2uni(unicode)`` external corruption
   with maximum precision and zero regression on existing drift tests.
5. Log-mode purity & wiring: ``myanmar_corrupt_unicode_mode`` defaults to
   ``log``, round-trips through dynamic settings (``log`` / ``off``), never
   mutates text, is strictly idempotent, and appends count-only fields
   (``corrupt_detected=... corrupt_anomalies=...``) to ``myanmar_intake_repair``
   across all 4 intake entry points without ever logging user text.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from app.config import settings
from app.models.enums import VoiceModelStatus, VoiceModelType
from app.models.schema import Job, VoiceModel
from app.services import dynamic_settings as ds_mod
from app.services.ledger import get_minute_balance, get_or_create_user
from app.services.myanmar_text import (
    MYANMAR_CORRUPT_UNICODE_MODES,
    CorruptUnicodeStats,
    MyanmarIntakeResult,
    _convert,
    convert_zawgyi_to_unicode,
    detect_double_converted_myanmar,
    is_probably_zawgyi,
    normalize_myanmar_intake_text,
    repair_burmese_mark_order,
    repair_burmese_syllable_drift,
)
from app.services.queue import create_voice_clone_job
from app.services.tts_service import create_tts_job
from app.webapp import api as api_mod
from tests.unit.test_burmese_mark_order_2026_11_03 import IDENTITY_WORDS
from tests.unit.test_myanmar_drift_repair_2026_11_29 import (
    R0_CLEAN_UNICODE,
    R2_DB_STORED,
    R3_SAMPLE_TEXT,
    TRAP_WORDS,
)
from tests.unit.test_myanmar_text_zawgyi_2026_10_31 import TRICKY_UNICODE, VECTORS, U

REPO_ROOT = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------------------
# Forensic ground-truth pair from 2026-12-08 incident (1,951 chars)
# ---------------------------------------------------------------------------

KAWAY_CLEAN_UNICODE = (
    "ကဝေသင်္ချိုင်း\n"
    "ရေးသားသူ – တာတေ\n\n"
    "ရွှေတောင်ဦးဘုရားပွဲရက်ဗျ။ တာတေတို့ရွာမှာ လွှတ်စည်တဲ့ရက်တွေပေါ့ဗျာ။ "
    "အနီးအနားရွာတွေကလည်း လှည်းတန်းကြီးတွေနဲ့ ရောက်လာကြတာဗျ။ "
    "ဘုရားဘေးပါတ်လည်မှာ လှည်းဝိုင်းကြီးတွေချပြီး ချက်ပြုတ်စားသောက်ကြနဲ့ လွှတ်ပျော်ဖို့ကောင်းတာပေါ့ဗျာ။ "
    "ဟိုရွာဒီရွာက ငယ်ပေါင်းကြီးဖော်တွေ အသက်ကြီးမှ ပြန်ပြီးဆုံကြတွေ့ကြ ထန်းရည်အတူတူသောက်ကြ ရယ်စရာ မောစရာတွေ ပြောကြနဲ့ပေါ့ဗျာ။ "
    "တချို့ကလည်း ဘင်ဂျိုတွေ၊ မယ်ဒလင်တွေ ယူလာကြပြီး တီးကြမှုတ်ကြ သီချင်းတွေဆိုကြနဲ့ဗျ။ "
    "တစ်နှစ်လုံး ယာထဲမှာ နွားနဲ့အတူတူ ရုန်းကြကန်ကြရတဲ့ ကျုပ်တို့အညာသားတွေ ရွှေတောင်ဦးဘုရားပွဲမှာ ပျော်ကြပါးကြ ဝယ်ကြခြမ်းကြနဲ့ လွှတ်ပျော်နေကြတာဗျ။\n\n"
    "ဆယ့်နှစ်ပွဲစျေးသည်တွေ အကုန်မလာပေမယ့် တချို့လည်း ရောက်အောင်လာကြတယ်။ "
    "ဒီတော့ ရွှေတောင်ဦးဘုရားပွဲက ပွဲစျေးတန်းကြီးနဲ့ ဇာတ်ပွဲတွေနဲ့ ဆိုင်းပြိုင်ပွဲနဲ့ အနီးအနားရွာတွေက လူငယ်တွေရဲ့ပြဇာတ်တွေ ဒိုးပတ်ပြိုင်ပွဲတွေ ဗမာ့လက်ဝှေ့ပြိုင်ပွဲတွေနဲ့ ဆိုတော့ ကြက်ပျံမကျ စည်ကားတော့တာပေါ့ဗျာ။ "
    "အဘတို့ အမေတို့က ဆွမ်းတော်ကြီးကပ်တဲ့အဖွဲ့မှာပါကြတယ်ဗျ။ ကျုပ်ကတော့ ကာလသားအဖွဲ့မှာပေါ့ဗျာ။ "
    "ဘုရားမှာ ပန်းကပ်ပန်းစွန့် လိုအပ်တာတွေလုပ်တဲ့အခါ လုပ်ရတယ်။ သူကြီးတို့အဖွဲ့ကို ကူတဲ့အခါ ကူရတယ်။ "
    "ပွဲစျေးတန်းမှာ လျှပ်စစ်မီးသွယ်တဲ့နေရာမှာ သွားပြီးကူတဲ့အခါလည်း ကူရတယ်ဗျ။ လိုတဲ့နေရာမှာ လိုက်ဖြည့်ရတာပေါ့ဗျာ။\n\n"
    "အမှန်အတိုင်းပြောရရင်တော့ ဒီလိုရွှေတောင်ဦးဘုရားပွဲရက်ဆိုတော့ ဘိန်းစားကြီးစိန်ကို ကျုပ်အမြဲသတိရတယ်ဗျ။ "
    "ခင်ဗျားမှတ်မိသေးလား။ ကျုပ်ပထမဆုံးရေးတဲ့ ‘ကိုယ်တွေ့မဖဲဝါ’စာအုပ်ထဲက ‘ဂူဖောက်သူ’ဝတ္ထုက ကိုကြီးဘစိန်လေဗျာ။ "
    "ဘန့်ဘွေးကုန်းက တရုတ်ကြီးရဲ့ဂူကို သွားဖောက်တာလေဗျာ။ ဒီလိုရွှေတောင်ဦးဘုရားပွဲရက်ကြီးလေဗျာ။ "
    "ကျုပ်ကလည်း စပ်စပ်စုစုကောင်ဆိုတော့ ကိုကြီးဘစိန်နဲ့ အဖော်လိုက်သွားတာလေ ကံကောင်းလို့ပေါ့ဗျာ။ "
    "သေဘေးကသီသီလေး လွတ်လာခဲ့တာဗျို့။ ကိုကြီးဘစိန်ကတော့ ဂူထဲကပြန်အထွက်မှာ ဇက်ကြိုးပြီး သေသွားတာလေ မဖဲဝါပေါ့ဗျာ။ "
    "မဖဲဝါရောက်လာပြီး ဘိန်းစားဘစိန်ကို ဂုတ်ချိုးသတ်လိုက်တာလေ။ "
    "ကျုပ်ပြေးတဲ့နောက်ကို လိုက်လာလို့ တရုတ်ကြီးရဲ့ ကျောက်စိမ်းလက်စွပ်ကို ပစ်ပေးခဲ့ရပါရောလား။ "
    "မဖဲဝါက တရုတ်ကြီးရဲ့လက်စွပ်ကို ပြန်ပေးလိုက်တော့ ကျုပ်နောက်ကို ဆက်မလိုက်တော့ဘူးဗျ။ "
    "ကျုပ်ကတော့ ရွှေတောင်ဦးဘုရားပွဲစျေးတန်းကို ရောက်အောင်သုတ်ချေတင်ခဲ့ရတော့တာပေါ့ဗျာ။"
)

KAWAY_BROKEN_INCIDENT = (
    "ကဝသေငျ်ခြိုငျး\n"
    "ရေးသားသူ – တာတေ\n\n"
    "ရှှေတောငျဦးဘုရားပှဲရကျဗြ။ တာတေတို့ရှာမှာ လှှတျစညျတဲ့ရကျတှေပေါ့ဗြာ။ "
    "အနီးအနားရှာတှကေလညျး လှညျးတနျးကွီးတှေနဲ့ ရောကျလာကွတာဗြ။ "
    "ဘုရားဘေးပါတျလညျမှာ လှညျးဝိုငျးကွီးတှခေပြွီး ခကျြပွုတျစားသောကျကွနဲ့ လှှတျပျြောဖို့ကောငျးတာပေါ့ဗြာ။ "
    "ဟိုရှာဒီရှာက ငယျပေါငျးကွီးဖျောတှေ အသကျကွီးမှ ပွနျပွီးဆုံကွတှေ့ကွ ထနျးရညျအတူတူသောကျကွ ရယျစရာ မောစရာတှေ ပွောကွနဲ့ပေါ့ဗြာ။ "
    "တခြို့ကလညျး ဘငျဂြိုတှေ၊ မယျဒလငျတှေ ယူလာကွပွီး တီးကွမှုတျကွ သီခငျြးတှေဆိုကွနဲ့ဗြ။ "
    "တစျနှစျလုံး ယာထဲမှာ နှားနဲ့အတူတူ ရုနျးကွကနျကွရတဲ့ ကြုပျတို့အညာသားတှေ ရှှေတောငျဦးဘုရားပှဲမှာ ပျြောကွပါးကွ ဝယျကွခွမျးကွနဲ့ လှှတျပျြောနကွေတာဗြ။\n\n"
    "ဆယျ့နှစျပှဲစြေးသညျတှေ အကုနျမလာပမေယျ့ တခြို့လညျး ရောကျအောငျလာကွတယျ။ "
    "ဒီတော့ ရှှေတောငျဦးဘုရားပှဲက ပှဲစြေးတနျးကွီးနဲ့ ဇာတျပှဲတှေနဲ့ ဆိုငျးပွိုငျပှဲနဲ့ အနီးအနားရှာတှကေ လူငယျတှေရဲ့ပွဇာတျတှေ ဒိုးပတျပွိုငျပှဲတှေ ဗမာ့လကျဝှေ့ပွိုငျပှဲတှေနဲ့ ဆိုတော့ ကွကျပြံမကြ စညျကားတော့တာပေါ့ဗြာ။ "
    "အဘတို့ အမေတို့က ဆှမျးတျောကွီးကပျတဲ့အဖှဲ့မှာပါကွတယျဗြ။ ကြုပျကတော့ ကာလသားအဖှဲ့မှာပေါ့ဗြာ။ "
    "ဘုရားမှာ ပနျးကပျပနျးစှနျ့ လိုအပျတာတှေလုပျတဲ့အခါ လုပျရတယျ။ သူကွီးတို့အဖှဲ့ကို ကူတဲ့အခါ ကူရတယျ။ "
    "ပှဲစြေးတနျးမှာ လြှပျစစျမီးသှယျတဲ့နရောမှာ သှားပွီးကူတဲ့အခါလညျး ကူရတယျဗြ။ လိုတဲ့နရောမှာ လိုကျဖွညျ့ရတာပေါ့ဗြာ။\n\n"
    "အမှနျအတိုငျးပွောရရငျတော့ ဒီလိုရှှေတောငျဦးဘုရားပှဲရကျဆိုတော့ ဘိနျးစားကွီးစိနျကို ကြုပျအမွဲသတိရတယျဗြ။ "
    "ခငျဗြားမှတျမိသေးလား။ ကြုပျပထမဆုံးရေးတဲ့ ‘ကိုယျတှေ့မဖဲဝါ’စာအုပျထဲက ‘ဂူဖောကျသူ’ဝတ်ထုက ကိုကွီးဘစိနျလဗြော။ "
    "ဘနျ့ဘှေးကုနျးက တရုတျကွီးရဲ့ဂူကို သှားဖောကျတာလဗြော။ ဒီလိုရှှေတောငျဦးဘုရားပှဲရကျကွီးလဗြော။ "
    "ကြုပျကလညျး စပျစပျစုစုကောငျဆိုတော့ ကိုကွီးဘစိနျနဲ့ အဖျောလိုကျသှားတာလေ ကံကောငျးလို့ပေါ့ဗြာ။ "
    "သေဘေးကသီသီလေး လှတျလာခဲ့တာဗြို့။ ကိုကွီးဘစိနျကတော့ ဂူထဲကပွနျအထှကျမှာ ဇကျကွိုးပွီး သသှေားတာလေ မဖဲဝါပေါ့ဗြာ။ "
    "မဖဲဝါရောကျလာပွီး ဘိနျးစားဘစိနျကို ဂုတျခြိုးသတျလိုကျတာလေ။ "
    "ကြုပျပွေးတဲ့နောကျကို လိုကျလာလို့ တရုတျကွီးရဲ့ ကြောကျစိမျးလကျစှပျကို ပစျပေးခဲ့ရပါရောလား။ "
    "မဖဲဝါက တရုတျကွီးရဲ့လကျစှပျကို ပွနျပေးလိုကျတော့ ကြုပျနောကျကို ဆကျမလိုကျတော့ဘူးဗြ။ "
    "ကြုပျကတော့ ရှှေတောငျဦးဘုရားပှဲစြေးတနျးကို ရောကျအောငျသုတျခြတေငျခဲ့ရတော့တာပေါ့ဗြာ။"
)

DIVERSE_CLEAN_SAMPLES: list[tuple[str, str]] = [
    (
        "news-report",
        "ရန်ကုန်မြို့တွင် ယနေ့မနက်ပိုင်းမှစတင်၍ မိုးသည်းထန်စွာရွာသွန်းနေသောကြောင့် "
        "လမ်းမကြီးများပေါ်တွင် ယာဉ်ကြောပိတ်ဆို့မှုများ ဖြစ်ပွားနေကြောင်း သတင်းရရှိပါသည်။ "
        "ခရီးသွားပြည်သူများအနေဖြင့် ကြိုတင်သတိထားသွားလာကြရန် မေတ္တာရပ်ခံအပ်ပါသည်။",
    ),
    (
        "dialogue",
        "မင်းဒီနေ့ အလုပ်ပြီးရင် ငါ့ဆီခဏလာခဲ့ဦးနော်။ ပြောစရာကိစ္စတွေအများကြီးရှိနေလို့ပါ။ "
        "ဟုတ်ကဲ့ အစ်ကိုကြီး၊ ညနေငါးနာရီလောက်ဆိုရင်တော့ ကျွန်တော်အရောက်လာခဲ့ပါ့မယ်။ "
        "လမ်းမှာလည်း လက်ဖက်ရည်ဝယ်ခဲ့ပေးမယ်နော်။",
    ),
    (
        "pali-heavy-prose",
        "မြတ်စွာဘုရားရှင်၏ တရားတော်များကို နေ့စဉ်မှန်မှန်နာကြားပြီး သဒ္ဓါတရားပြည့်ဝစွာဖြင့် "
        "ဝိပဿနာကမ္မဋ္ဌာန်းကို အားထုတ်ကြသော ယောဂီသူတော်စင်အပေါင်းတို့သည် မဂ်ဉာဏ်ဖိုလ်ဉာဏ်နှင့် "
        "နိဗ္ဗာန်ချမ်းသာကို မျက်မှောက်ပြုနိုင်ကြပါစေသတည်း။",
    ),
    (
        "product-tech-copy",
        "အသံပြန်ပွားစနစ်အသစ်တွင် ကိုယ်ပိုင်အသံနမူနာကို ဆယ်စက္ကန့်မှ သုံးဆယ်စက္ကန့်အတွင်း "
        "တင်သွင်းရုံဖြင့် သဘာဝကျသော မြန်မာစကားပြောအသံဖိုင်များကို လျင်မြန်စွာ ထုတ်ယူနိုင်ပါပြီ။ "
        "စာသားများကို ယူနီကုဒ်စနစ်ဖြင့် မှန်ကန်စွာရိုက်ထည့်ပေးပါ။",
    ),
    (
        "literary-novel",
        "ဆောင်းတွင်းနံနက်ခင်း၏ နှင်းမှုန်များကြားထဲမှ ရွှေရောင်နေခြည်နုနုလေးများ ဖြာကျလာချိန်တွင် "
        "ကျေးငှက်သာရကာတို့၏ တေးသီသံများက ရွာဦးကျောင်းတိုက်ကြီးတစ်ခုလုံးကို လွှမ်းခြုံသွားလေသည်။ "
        "ရွာသူရွာသားများသည် ယာခင်းများသို့ ထွက်ခွာရန် ပြင်ဆင်နေကြပြီဖြစ်သည်။",
    ),
    (
        "r0-clean-eaint",
        R0_CLEAN_UNICODE,
    ),
]


def _locale_strings() -> list[str]:
    data = json.loads(
        (REPO_ROOT / "locales" / "my" / "messages.json").read_text(encoding="utf-8")
    )
    out: list[str] = []

    def walk(v):
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for item in v.values():
                walk(item)
        elif isinstance(v, list):
            for item in v:
                walk(item)

    walk(data)
    return out


def _simulate_1x_zg2uni_intake(clean_unicode: str) -> str:
    """Reproduce the exact 1x zg2uni(unicode) -> mark_order -> drift pipeline."""
    return repair_burmese_syllable_drift(
        repair_burmese_mark_order(_convert(clean_unicode))
    )


# ---------------------------------------------------------------------------
# 1. P0 Regression — Single-Glitch Torture on Proper Unicode
# ---------------------------------------------------------------------------


def test_forensic_chain_reproduces_incident_byte_for_byte():
    """Confirm the 1,951-char incident sample is byte-for-byte 1x _convert + mark_order + drift."""
    assert len(KAWAY_BROKEN_INCIDENT) == 1951
    assert _simulate_1x_zg2uni_intake(KAWAY_CLEAN_UNICODE) == KAWAY_BROKEN_INCIDENT


@pytest.mark.parametrize(
    "label,glitches",
    [
        ("single-coda-preposed-e-seikmaw", ["စိတ်\u1031မာ"]),
        ("single-coda-preposed-e-tityauk", ["တစ်\u1031ယာက်"]),
        ("single-stray-zg-aukmyit-1094", ["မ\u1094"]),
        ("single-asat-before-aa-typo", ["တ\u1031\u103A\u102C"]),
        ("two-glitches-mixed", ["စိတ်\u1031မာ", "မ\u1094"]),
        ("three-glitches-mixed", ["စိတ်\u1031မာ", "တစ်\u1031ယာက်", "မ\u1094"]),
        ("three-hard-glitches", ["မ\u1094", "တ\u1031\u103A\u102C", "က\u1095"]),
    ],
)
@pytest.mark.parametrize(
    "doc_name,base_doc",
    [
        ("kaway_1951", KAWAY_CLEAN_UNICODE),
        ("r0_eaint_778", R0_CLEAN_UNICODE),
    ],
)
def test_p0_isolated_glitches_in_proper_unicode_never_trigger_zawgyi(
    doc_name, base_doc, label, glitches
):
    """1-3 isolated glitches inside proper Unicode must NEVER trigger _convert();
    every original U+103A asat survives, and coda+preposed-e glitches are
    repaired losslessly by repair_burmese_mark_order.
    """
    mutated = base_doc + " " + " ".join(glitches)
    expected_asats = mutated.count("\u103A")

    assert is_probably_zawgyi(mutated) is False, f"{doc_name}/{label}"
    assert convert_zawgyi_to_unicode(mutated) == mutated, f"{doc_name}/{label}"

    # Simulate Mini App double-intake: api.py -> queue.py
    pass1 = normalize_myanmar_intake_text(mutated, mode="repair", corrupt_mode="log")
    assert pass1.zawgyi_converted is False, f"{doc_name}/{label}"
    assert pass1.corrupt_unicode_detected is False, f"{doc_name}/{label}"
    assert pass1.text.count("\u103A") == expected_asats, f"{doc_name}/{label}"

    if "စိတ်\u1031မာ" in glitches:
        assert "စိတ်မော" in pass1.text
    if "တစ်\u1031ယာက်" in glitches:
        assert "တစ်ယောက်" in pass1.text

    pass2 = normalize_myanmar_intake_text(pass1.text, mode="repair", corrupt_mode="log")
    assert pass2.text == pass1.text
    assert pass2.zawgyi_converted is False
    assert pass2.corrupt_unicode_detected is False


def test_standalone_coda_plus_preposed_e_is_not_zawgyi_and_repairs_cleanly():
    """Standalone 'စိတ်ေမာ' (U+103A + U+1031) must be repaired by mark-order,
    never misclassified as Zawgyi by _YA_POSITION_RE.
    """
    raw = "\u1005\u102D\u1010\u103A\u1031\u1019\u102C"
    assert is_probably_zawgyi(raw) is False
    res = normalize_myanmar_intake_text(raw, mode="repair", corrupt_mode="log")
    assert res.zawgyi_converted is False
    assert res.mark_reordered is True
    assert res.corrupt_unicode_detected is False
    assert res.text == "စိတ်မော"


# ---------------------------------------------------------------------------
# 2. Zawgyi Conversion Still Works Identically
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("label,uni_cps,zg_cps", VECTORS, ids=[v[0] for v in VECTORS])
def test_all_17_zawgyi_vectors_still_detect_and_convert(label, uni_cps, zg_cps):
    uni, zg = U(*uni_cps), U(*zg_cps)
    assert is_probably_zawgyi(zg) is True, label
    assert convert_zawgyi_to_unicode(zg) == uni, label

    res = normalize_myanmar_intake_text(zg, mode="repair", corrupt_mode="log")
    assert res.zawgyi_converted is True, label
    assert res.text == repair_burmese_mark_order(uni), label
    # Zawgyi text must route to the Zawgyi converter, never flagged as corrupt Unicode.
    assert res.corrupt_unicode_detected is False, label
    assert res.corrupt_unicode_anomalies == 0, label


@pytest.mark.parametrize(
    "zg_frag,expected_uni",
    [
        (U(0x1014, 0x1039), U(0x1014, 0x103A)),
        (U(0x1000, 0x1064), U(0x1004, 0x103A, 0x1039, 0x1000)),
        (U(0x1000, 0x1060), U(0x1000, 0x1039, 0x1000)),
        (U(0x1031, 0x1000), U(0x1000, 0x1031)),
        (U(0x1000, 0x103A, 0x1033, 0x1015, 0x1039), U(0x1000, 0x103B, 0x102F, 0x1015, 0x103A)),
    ],
)
def test_short_zawgyi_fragments_still_convert(zg_frag, expected_uni):
    assert is_probably_zawgyi(zg_frag) is True
    assert convert_zawgyi_to_unicode(zg_frag) == expected_uni


def test_real_zawgyi_document_with_spurious_unicode_proof_still_detects():
    """Even if a genuine Zawgyi document contains a stray Unicode-proof cluster,
    overwhelming Zawgyi signals still clear the count/ratio gate and convert.
    """
    zg_body = " ".join(U(*zg) for _, _, zg in VECTORS)
    mixed_zg = zg_body + " နေ"  # 1 spurious post-posed e among heavy Zawgyi
    assert is_probably_zawgyi(mixed_zg) is True


# ---------------------------------------------------------------------------
# 3. Corrupted-Unicode Detector Negatives (Zero False Positives)
# ---------------------------------------------------------------------------


def test_detector_zero_false_positives_on_all_locale_strings():
    strings = _locale_strings()
    assert len(strings) > 300
    for s in strings:
        stats = detect_double_converted_myanmar(s)
        assert isinstance(stats, CorruptUnicodeStats)
        assert stats.detected is False, f"False corrupt detection on locale string: {s!r}"
        res = normalize_myanmar_intake_text(s, mode="repair", corrupt_mode="log")
        assert res.corrupt_unicode_detected is False, s
        if repair_burmese_mark_order(s) == s:
            assert res.text == s


def test_detector_zero_false_positives_on_tricky_pali_kinzi_and_exclusions():
    """Valid ယျ (ဇေယျာ/ဥယျာဉ်), စျ (ဈေး), သျှ (သျှမ်း), Pali stacks, kinzi,
    TRICKY_UNICODE, IDENTITY_WORDS, TRAP_WORDS, and long proper-Unicode prose
    must all return detected=False and pass byte-identical.
    """
    exclusions_prose = (
        "ကိုဇေယျာသည် ဥယျာဉ်ထဲရှိ စျေးဆိုင်တွင် ဈေးဝယ်နေစဉ် သျှမ်းပြည်နယ်မှ "
        "မိတ်ဆွေများနှင့် ဆုံတွေ့ကြပြီး မင်္ဂလာပါဟု နှုတ်ဆက်ကြသည်။ "
        "သင်္ချိုင်းနှင့် သင်္ကြန်ပွဲတော်အကြောင်း၊ ပဋိပက္ခနှင့် အဋ္ဌကထာကျမ်းစာများအကြောင်း "
        "မေတ္တာစိတ်ဖြင့် ဗုဒ္ဓဘာသာတရားတော်များကို ဆွေးနွေးကြသည်။"
    )
    corpora = [
        KAWAY_CLEAN_UNICODE,
        R0_CLEAN_UNICODE,
        exclusions_prose,
        " ".join(TRICKY_UNICODE),
        " ".join(IDENTITY_WORDS),
        " ".join(TRAP_WORDS),
        *(text for _, text in DIVERSE_CLEAN_SAMPLES),
        "",
        "Hello world 12345!",
        "၁၂၃၄၅၆၇၈၉၀",
    ]
    for sample in corpora:
        stats = detect_double_converted_myanmar(sample)
        assert stats.detected is False, f"False positive on {sample[:60]!r}: {stats}"
        res = normalize_myanmar_intake_text(sample, mode="repair", corrupt_mode="log")
        assert res.corrupt_unicode_detected is False
        assert res.text == repair_burmese_mark_order(sample)
        if repair_burmese_mark_order(sample) == sample:
            assert res.text == sample


def test_detector_ignores_proper_unicode_with_ordinary_typos():
    """Proper Unicode prose with 1-3 random impossible-HA/YA typos stays far
    below both anomaly density and asat-starvation gates.
    """
    noisy = KAWAY_CLEAN_UNICODE + " က\u103E တ\u103E င\u103B"
    stats = detect_double_converted_myanmar(noisy)
    assert stats.detected is False
    assert stats.hard_anomalies == 3
    assert stats.asat_ratio > 0.5


def test_detector_never_flags_raw_zawgyi_vectors():
    """Standalone detect_double_converted_myanmar must return detected=False
    on genuine Zawgyi (even long Zawgyi strings with M >= 40).
    """
    long_zg = " ".join(U(*zg) for _, _, zg in VECTORS)
    assert len(long_zg) > 80
    stats = detect_double_converted_myanmar(long_zg)
    assert stats.detected is False
    for label, _, zg_cps in VECTORS:
        assert detect_double_converted_myanmar(U(*zg_cps)).detected is False, label


def test_detector_requires_minimum_myanmar_length():
    """Short corrupted fragments (<40 Myanmar chars) stay below threshold."""
    short_broken = KAWAY_BROKEN_INCIDENT[:35]
    stats = detect_double_converted_myanmar(short_broken)
    assert stats.myanmar_chars < 40
    assert stats.detected is False


# ---------------------------------------------------------------------------
# 4. Corrupted-Unicode Detector Positives & Explicit 2x/3x Decision
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slice_len,min_anomalies", [(200, 10), (500, 30), (1951, 140)])
def test_detector_flags_incident_sample_at_200_500_and_1951_chars(
    slice_len, min_anomalies
):
    sample = KAWAY_BROKEN_INCIDENT[:slice_len]
    stats = detect_double_converted_myanmar(sample)
    assert stats.detected is True
    assert stats.hard_anomalies >= min_anomalies
    assert stats.ya_count >= 4
    assert stats.asat_ratio < 0.15

    res = normalize_myanmar_intake_text(sample, mode="repair", corrupt_mode="log")
    assert res.zawgyi_converted is False
    assert res.corrupt_unicode_detected is True
    assert res.corrupt_unicode_anomalies == stats.hard_anomalies
    assert res.text == sample  # log-only purity: never mutates text


@pytest.mark.parametrize("name,clean_text", DIVERSE_CLEAN_SAMPLES, ids=[n for n, _ in DIVERSE_CLEAN_SAMPLES])
def test_detector_flags_synthetic_1x_zg2uni_across_diverse_burmese_texts(name, clean_text):
    corrupted = _simulate_1x_zg2uni_intake(clean_text)
    assert corrupted != clean_text
    assert is_probably_zawgyi(corrupted) is False, name

    stats = detect_double_converted_myanmar(corrupted)
    assert stats.detected is True, f"{name}: {stats}"
    assert stats.hard_anomalies >= 5, f"{name}: {stats}"
    assert stats.ya_count >= 4, f"{name}: {stats}"
    assert stats.asat_ratio < 0.15, f"{name}: {stats}"

    # Verify intake returns corrupted text byte-identical in log mode and is idempotent.
    res1 = normalize_myanmar_intake_text(corrupted, mode="repair", corrupt_mode="log")
    assert res1.text == corrupted
    assert res1.corrupt_unicode_detected is True
    assert res1.corrupt_unicode_anomalies == stats.hard_anomalies

    res2 = normalize_myanmar_intake_text(res1.text, mode="repair", corrupt_mode="log")
    assert res2 == res1


def test_explicit_decision_2x_and_3x_converted_text_not_flagged():
    """Explicit scope decision (consult §4.4 / §6):
    2x-converted (R2_DB_STORED) and 3x-converted (R3_SAMPLE_TEXT) text have
    shifted U+103B out as well (ya_count <= 1 < 4), so they deliberately do NOT
    trigger ``detect_double_converted_myanmar``. Scoping the detector strictly
    to 1x zg2uni(unicode) via ``ya_count >= 4`` keeps the triple-lock
    false-positive guard intact for external web corruption telemetry and
    preserves existing drift-mode='off' assertions on R3_SAMPLE_TEXT.
    """
    stats_r2 = detect_double_converted_myanmar(R2_DB_STORED)
    assert stats_r2.impossible_ha >= 20
    assert stats_r2.ya_count < 4
    assert stats_r2.detected is False

    stats_r3 = detect_double_converted_myanmar(R3_SAMPLE_TEXT)
    assert stats_r3.impossible_ha >= 20
    assert stats_r3.ya_count == 0
    assert stats_r3.detected is False


# ---------------------------------------------------------------------------
# 5. Log-Mode Purity, Dynamic Setting & Count-Only Intake Logging
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_corrupt_unicode_mode_dynamic_setting_and_off_switch(db_session, monkeypatch):
    assert settings.myanmar_corrupt_unicode_mode == "log"
    assert MYANMAR_CORRUPT_UNICODE_MODES == ("log", "off")
    assert ds_mod.SETTING_TYPES.get("myanmar_corrupt_unicode_mode") is str
    assert "myanmar_corrupt_unicode_mode" in ds_mod.DYNAMIC_SETTING_KEYS
    assert "myanmar_corrupt_unicode_mode" in ds_mod.CONFIG_SETTING_KEYS

    orig_mode = settings.myanmar_corrupt_unicode_mode
    try:
        # 1) Default "log" detects and counts, never alters text
        res_log = normalize_myanmar_intake_text(KAWAY_BROKEN_INCIDENT)
        assert res_log.corrupt_unicode_mode == "log"
        assert res_log.corrupt_unicode_detected is True
        assert res_log.corrupt_unicode_anomalies >= 140
        assert res_log.fired is True
        assert res_log.text == KAWAY_BROKEN_INCIDENT

        # 2) DB round-trip to "off" disables detection completely
        await ds_mod.set_dynamic_setting(db_session, "myanmar_corrupt_unicode_mode", "off")
        await ds_mod.load_dynamic_settings(db_session, quiet=True)
        assert settings.myanmar_corrupt_unicode_mode == "off"

        res_off = normalize_myanmar_intake_text(KAWAY_BROKEN_INCIDENT)
        assert res_off.corrupt_unicode_mode == "off"
        assert res_off.corrupt_unicode_detected is False
        assert res_off.corrupt_unicode_anomalies == 0
        assert res_off.fired is False
        assert res_off.text == KAWAY_BROKEN_INCIDENT

        # 3) DB round-trip back to "log" re-enables detection
        await ds_mod.set_dynamic_setting(db_session, "myanmar_corrupt_unicode_mode", "log")
        await ds_mod.load_dynamic_settings(db_session, quiet=True)
        assert settings.myanmar_corrupt_unicode_mode == "log"

        res_back = normalize_myanmar_intake_text(KAWAY_BROKEN_INCIDENT)
        assert res_back.corrupt_unicode_detected is True
        assert res_back.text == KAWAY_BROKEN_INCIDENT
    finally:
        monkeypatch.setattr(settings, "myanmar_corrupt_unicode_mode", orig_mode)


@pytest.mark.asyncio
async def test_all_intake_call_sites_log_corrupt_counts_without_user_text_or_mutation(
    db_session, caplog, monkeypatch
):
    monkeypatch.setattr(settings, "myanmar_drift_repair_mode", "repair")
    monkeypatch.setattr(settings, "myanmar_corrupt_unicode_mode", "log")
    monkeypatch.setattr(settings, "character_limit_free", 5000)

    user, _ = await get_or_create_user(db_session, telegram_id=889408)
    bal = await get_minute_balance(db_session, user.id)
    bal.purchased_seconds = 3600
    db_session.add(
        VoiceModel(
            name="VoxCPM Cloud",
            slug="voxcpm-cloud-ai",
            type=VoiceModelType.SYSTEM.value,
            owner_user_id=None,
            model_dir="cloud",
            pth_path="voxcpm",
            status=VoiceModelStatus.ACTIVE.value,
        )
    )
    await db_session.commit()

    sample = KAWAY_BROKEN_INCIDENT[:500]
    expected_anomalies = detect_double_converted_myanmar(sample).hard_anomalies
    assert expected_anomalies >= 30

    # 1) Mini App JSON endpoint -> queue.create_voice_clone_job
    caplog.clear()
    with caplog.at_level(logging.INFO):
        req = api_mod.VoiceGenerateRequest(
            text=sample,
            model_slug="voxcpm-cloud-ai",
            preset_voice="komin",
        )
        resp = await api_mod.create_voice_job(req=req, user=user, db=db_session, _gate=user)

    stored = await db_session.get(Job, resp["job_id"])
    assert stored is not None
    assert stored.input_text == sample  # log-only: byte-identical
    logs = [r.getMessage() for r in caplog.records if "myanmar_intake_repair" in r.getMessage()]
    assert len(logs) == 2  # api.py + queue.py (idempotent log-only)
    for msg in logs:
        assert "corrupt_detected=True" in msg
        assert f"corrupt_anomalies={expected_anomalies}" in msg
        assert "ကဝသေငျ်" not in msg
        assert "တာတေ" not in msg
    stored.status = "SUCCESS"
    await db_session.commit()

    # 2) Mini App multipart endpoint -> queue.create_voice_clone_job
    caplog.clear()
    with caplog.at_level(logging.INFO):
        resp_audio = await api_mod.create_voice_job_with_audio(
            text=sample,
            model_slug="voxcpm-cloud-ai",
            speed="normal",
            gender_preset="m2m",
            engine="voxcpm",
            preset_voice="komin",
            reference_audio=None,
            user=user,
            db=db_session,
            _gate=user,
        )
    stored_audio = await db_session.get(Job, resp_audio["job_id"])
    assert stored_audio is not None
    assert stored_audio.input_text == sample
    audio_logs = [r.getMessage() for r in caplog.records if "myanmar_intake_repair" in r.getMessage()]
    assert any("path=api.create_voice_job_with_audio" in m and "corrupt_detected=True" in m for m in audio_logs)
    assert all("တာတေ" not in m for m in audio_logs)
    stored_audio.status = "SUCCESS"
    await db_session.commit()

    # 3) Direct queue.create_voice_clone_job (bot intake path)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        q_job, q_reason = await create_voice_clone_job(
            db_session, user.id, text=sample, preset_voice="komin"
        )
    assert q_reason == "QUEUED" and q_job is not None
    assert q_job.input_text == sample
    q_logs = [r.getMessage() for r in caplog.records if "myanmar_intake_repair" in r.getMessage()]
    assert len(q_logs) == 1
    assert "path=queue.create_voice_clone_job" in q_logs[0]
    assert "corrupt_detected=True" in q_logs[0]
    assert f"corrupt_anomalies={expected_anomalies}" in q_logs[0]
    assert "တာတေ" not in q_logs[0]
    q_job.status = "SUCCESS"
    await db_session.commit()

    # 4) Standalone TTS intake
    caplog.clear()
    with caplog.at_level(logging.INFO):
        tts_job, tts_reason = await create_tts_job(
            db_session,
            user_id=user.id,
            text=sample,
            engine="edge",
            voice="thiha",
            speed_rate="normal",
        )
    assert tts_reason == "QUEUED" and tts_job is not None
    assert tts_job.input_text == sample
    tts_logs = [r.getMessage() for r in caplog.records if "myanmar_intake_repair" in r.getMessage()]
    assert len(tts_logs) == 1
    assert "path=tts.create_tts_job" in tts_logs[0]
    assert "corrupt_detected=True" in tts_logs[0]
    assert f"corrupt_anomalies={expected_anomalies}" in tts_logs[0]
    assert "တာတေ" not in tts_logs[0]
    tts_job.status = "SUCCESS"
    await db_session.commit()

    # 5) Clean Unicode with 1 glitch still does NOT self-corrupt and logs corrupt_detected=False
    caplog.clear()
    with caplog.at_level(logging.INFO):
        glitched_clean = KAWAY_CLEAN_UNICODE[:400] + " စိတ်\u1031မာ"
        g_job, g_reason = await create_voice_clone_job(
            db_session, user.id, text=glitched_clean, preset_voice="komin"
        )
    assert g_reason == "QUEUED" and g_job is not None
    assert "စိတ်မော" in g_job.input_text
    assert g_job.input_text.count("\u103A") == glitched_clean.count("\u103A")
    g_logs = [r.getMessage() for r in caplog.records if "myanmar_intake_repair" in r.getMessage()]
    assert len(g_logs) == 1
    assert "zawgyi_converted=False" in g_logs[0]
    assert "mark_reordered=True" in g_logs[0]
    assert "corrupt_detected=False" in g_logs[0]
    assert "corrupt_anomalies=0" in g_logs[0]
    assert "တာတေ" not in g_logs[0]
