"""Myanmar intake self-corruption fix & impossible-collision drift repair (2026-11-29).

Covers Commit 2 (Part A):
1. Golden Pair 1 (Intake self-corruption prevention): Eaint Job 3 reconstructed
   user input ``X0_USER_TYPED`` (with the isolated visual-IME ``ရှိနေ\u200cေပး``
   glitch, ``မေတ္တာ``, ``တော့်ကို``, ``ချစ်သူ``, ``မိုင်တွေ``) double-normalized
   through ``normalize_myanmar_intake_text`` (simulating ``api.py`` -> ``queue.py``)
   produces ``0`` drift sites, preserves all ``83`` ``U+103A`` asats, and keeps
   exact target words intact.
2. Golden Pair 2 (Post-corruption rescue): ``R3`` (``eaint_job3_text.txt``, 778 chars)
   and ``R2`` (stored DB form) are NOT misclassified as Zawgyi, and
   ``repair_burmese_syllable_drift_with_count`` clears impossible ``U+1031``
   collisions ``17 -> 0`` on ``R3`` and ``13 -> 0`` on ``R2``.
3. Negative corpus byte-identical guarantee: every string in
   ``locales/my/messages.json`` (300+), ``TRICKY_UNICODE``, ``IDENTITY_WORDS``,
   Pali stacks, kinzi, mixed scripts/ZWNJ/ZWSP, and all 11 look-alike trap words
   (``သဘော မနော အပြော မပြော အရောင် မရောက် မကောင်း ခဏစောင့် တရားဟော ဓနရော ဒသမေ``)
   pass through byte-identical with ``0`` detected/repaired sites.
4. Property tests (20,000+ cluster & multi-syllable strings): strict idempotency
   ``f(f(x)) == f(x)`` and lossless codepoint multiset ``sorted(f(x)) == sorted(x)``.
5. Dynamic setting ``myanmar_drift_repair_mode`` registration (``Settings``,
   ``SETTING_TYPES``, ``DYNAMIC_SETTING_KEYS``, ``CONFIG_SETTING_KEYS``), runtime
   modes (``repair | log_only | off``), and intake wiring + structured count-only
   logging (never logging user text).
"""
from __future__ import annotations

import json
import logging
import random
from pathlib import Path

import pytest

from app.config import settings
from app.models.enums import VoiceModelStatus, VoiceModelType
from app.models.schema import Job, VoiceModel
from app.services import dynamic_settings as ds_mod
from app.services.ledger import get_minute_balance, get_or_create_user
from app.services.myanmar_text import (
    MYANMAR_DRIFT_REPAIR_MODES,
    MyanmarIntakeResult,
    _convert,
    convert_zawgyi_to_unicode,
    count_impossible_e_drift_sites,
    is_probably_zawgyi,
    normalize_myanmar_intake_text,
    repair_burmese_mark_order,
    repair_burmese_syllable_drift,
    repair_burmese_syllable_drift_with_count,
)
from app.services.queue import create_voice_clone_job
from app.services.tts_service import create_tts_job
from app.webapp import api as api_mod
from tests.unit.test_burmese_mark_order_2026_11_03 import IDENTITY_WORDS
from tests.unit.test_myanmar_text_zawgyi_2026_10_31 import TRICKY_UNICODE, VECTORS, U

REPO_ROOT = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------------------
# Forensic ground-truth fixtures from Eaint Job 3 (13cc3267, 778 chars)
# ---------------------------------------------------------------------------

R0_CLEAN_UNICODE = (
    "အဝေးကချစ်သူ\n"
    "ကလေးရေ...\n"
    "ကိုတို့ကမိုင်တွေဘယ်လောက်ဘဲဝေးနေပါစေကိုယ်ကြိုးစားနေတာကမင်းအတွက်ဆိုတာသိစေချင်တယ်။\n\n"
    "ဘာသာမတူ၊နေရာဒေသတွေမတူဦးတော့်ကိုတို့ရဲ့မေတ္တာတွေစစ်မှန်ရင်ဘယ်လိုအရာတွေကကိုတို့နှစ်ဦးကိုကွဲစေနိုင်ဦးမလည်း။\n\n"
    "ဝမ်းနည်းနေတဲ့အခါမျက်ရည်တွေမသုတ်ပေးနိုင်ခဲ့တဲ့အတွက်ကိုဝမ်းနည်းရပါတယ်။\n"
    "အခြေအနေအရမို့မင်းလိုအပ်ချိန်တိုင်းအနားကိုပြေးမလာပေးနိုင်တာလည်းကိုယ်ကိုယ်တိုင်အားမလိုအားမရဖြစ်ရပါတယ်။\n\n"
    "ပတ်ဝန်းကျင်နဲ့အဆင်မပြေမှုတွေ၊မိသားစုနဲ့အဆင်မပြေမှုတွေရှိနေခဲ့ရင်ကိုယ့်ကိုရင်ဖွင့်နိုင်ပါတယ်။"
    "ဘယ်အခြေအနေမျိုးဖြစ်ဖြစ်မင်းရှေ့မှာကိုယ်ရပ်တည်မယ်။"
    "မင်းဘေးမှာဘယ်သူမှမရှိတော့်ဘူးလို့တွေ့မိပြီးအားငယ်နေချိန်ကြမင်းဘေးမှာကိုအမြဲရှိနေ\u200cပေးတယ်ဆိုတာရုံကြည်ပေးပါ။\n\n"
    "ကိုတို့ရဲ့တွေ့ဆုံချင်းကဆန်းကျယ်ပါတယ်။"
    "ဘယ်လိုမှမဖြစ်နိုင်တဲ့အခြေအနေနဲ့တွေ့ဆုံခဲ့ကြတယ်။"
    "အဆက်အသွယ်အကြာကြီးပြတ်သွားကြတာတောင်တစ်နည်းနည်းနဲ့ပြန်ဆုံနိုင်ကြတယ်။"
)

# User's actual typed input X0: 99.9% clean Unicode with a single mobile
# visual-IME pre-posed e after ZWNJ ("ရှိနေ\u200cေပး").
X0_USER_TYPED = R0_CLEAN_UNICODE.replace(
    "ရှိနေ\u200cပေး",
    "ရှိနေ\u200c\u1031\u1015\u1038",
)

# R2: exact DB stored form produced by old api.py + queue.py double _convert()
R2_DB_STORED = (
    "အဝေးကခစွသြူ\n"
    "ကလေးရေ...\n"
    "ကိုတို့ကမိုငတြှဘယေလြောကဘြဲဝေးနပေါစကေိုယကြှိုးစားနတောကမငြးအတှကဆြိုတာသိစခငွေတြယြ။\n\n"
    "ဘာသာမတူ၊နရောဒသတှေမတေူဦးတော့ကြိုတို့ရဲ့မတေျတာတှစစေမြှနရြငဘြယလြိုအရာတှကကေိုတို့နှစြဦးကိုကှဲစနေိုငြဦးမလညြး။\n\n"
    "ဝမြးနညြးနတေဲ့အခါမကွရြညတြှမသေုတပြေးနိုငခြဲ့တဲ့အတှကကြိုဝမြးနညြးရပါတယြ။\n"
    "အခှအနေအရေမို့မငြးလိုအပခြွိနတြိုငြးအနားကိုပှေးမလာပေးနိုငတြာလညြးကိုယကြိုယတြိုငအြားမလိုအားမရဖှစရြပါတယြ။\n\n"
    "ပတဝြနြးကငွနြဲ့အဆငမြပှမှေုတှေ၊မိသားစုနဲ့အဆငမြပှမှေုတှရှေိနခေဲ့ရငကြိုယြ့ကိုရငဖြှငြ့နိုငပြါတယြ။"
    "ဘယအြခှအနေမွေိုးဖှစဖြှစမြငြးရှေ့မှာကိုယရြပတြညမြယြ။"
    "မငြးဘေးမှာဘယသြူမှမရှိတော့ဘြူးလို့တှေ့မိပှီးအားငယနြခွေိနကြှမငြးဘေးမှာကိုအမှဲရှိနေ\u200cပေးတယဆြိုတာရုံကှညပြေးပါ။\n\n"
    "ကိုတို့ရဲ့တှေ့ဆုံခငွြးကဆနြးကယွပြါတယြ။"
    "ဘယလြိုမှမဖှစနြိုငတြဲ့အခှအနေနေဲ့တှေ့ဆုံခဲ့ကှတယြ။"
    "အဆကအြသှယအြကှာကှီးပှတသြှားကှတာတောငတြစနြညြးနညြးနဲ့ပှနဆြုံနိုငကြှတယြ။"
)

# R3: eaint_job3_text.txt (778 chars, 3rd _convert() + mark-order canonicalisation)
R3_SAMPLE_TEXT = (
    "အဝေးကခစှသွူ\n"
    "ကလေးရေ...\n"
    "ကိုတို့ကမိုငတွှဘယလွေောကဘွဲဝေးနပေါစကေိုယကွှိုးစားနတောကမငွးအတှကဆွိုတာသိစခငှတွေယွ။\n\n"
    "ဘာသာမတူ၊နရောဒသတှမေတေူဦးတော့ကွိုတို့ရဲ့မတတြောတှစစမွှေနရွငဘွယလွိုအရာတှကကေိုတို့နှစွဦးကိုကှဲစနေိုငွဦးမလညွး။\n\n"
    "ဝမွးနညွးနတေဲ့အခါမကှရွညတွှမသေုတပွေးနိုငခွဲ့တဲ့အတှကကွိုဝမွးနညွးရပါတယွ။\n"
    "အခှအနအေရမေို့မငွးလိုအပခွှိနတွိုငွးအနားကိုပှေးမလာပေးနိုငတွာလညွးကိုယကွိုယတွိုငအွားမလိုအားမရဖှစရွပါတယွ။\n\n"
    "ပတဝွနွးကငှနွဲ့အဆငမွပှမှေုတှေ၊မိသားစုနဲ့အဆငမွပှမှေုတှရှေိနခေဲ့ရငကွိုယွ့ကိုရငဖွှငွ့နိုငပွါတယွ။"
    "ဘယအွခှအနမှေေိုးဖှစဖွှစမွငွးရှေ့မှာကိုယရွပတွညမွယွ။"
    "မငွးဘေးမှာဘယသွူမှမရှိတော့ဘွူးလို့တှေ့မိပှီးအားငယနွခှေိနကွှမငွးဘေးမှာကိုအမှဲရှိနေ\u200cပေးတယဆွိုတာရုံကှညပွေးပါ။\n\n"
    "ကိုတို့ရဲ့တှေ့ဆုံခငွှးကဆနွးကယှပွါတယွ။"
    "ဘယလွိုမှမဖှစနွိုငတွဲ့အခှအနနေေဲ့တှေ့ဆုံခဲ့ကှတယွ။"
    "အဆကအွသှယအွကှာကှီးပှတသွှားကှတာတောငတွစနွညွးနညွးနဲ့ပှနဆွုံနိုငကွှတယွ။"
)

TRAP_WORDS = [
    "သဘော",
    "မနော",
    "အပြော",
    "မပြော",
    "အရောင်",
    "မရောက်",
    "မကောင်း",
    "ခဏစောင့်",
    "တရားဟော",
    "ဓနရော",
    "ဒသမေ",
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


# ---------------------------------------------------------------------------
# 1. Golden Pair 1 — Intake Self-Corruption Prevention (X0_USER_TYPED)
# ---------------------------------------------------------------------------


def test_golden_pair_1_x0_double_normalize_prevents_self_corruption():
    """Eaint's typed Unicode X0 (with ``ရှိနေ\u200cေပး``, ``မေတ္တာ``,
    ``တော့်ကို``, ``ချစ်သူ``, ``မိုင်တွေ``) must NEVER be misclassified as
    Zawgyi, and double-normalising (``api.py`` -> ``queue.py``) must yield
    0 drift sites, all 83 U+103A preserved, and exact target words intact.
    """
    assert len(X0_USER_TYPED) == 778
    assert "ရှိနေ\u200c\u1031\u1015\u1038" in X0_USER_TYPED
    assert X0_USER_TYPED.count("\u103A") == 83

    # Forensic causal chain proof: 2x and 3x _convert(X0) reproduce R2 and R3
    r1 = _convert(X0_USER_TYPED)
    assert _convert(r1) == R2_DB_STORED
    assert repair_burmese_mark_order(_convert(R2_DB_STORED)) == R3_SAMPLE_TEXT

    # Hardened detector rejects X0 as Zawgyi
    assert is_probably_zawgyi(X0_USER_TYPED) is False
    assert convert_zawgyi_to_unicode(X0_USER_TYPED) == X0_USER_TYPED

    # Simulate Mini App double-intake: api.create_voice_job -> queue.create_voice_clone_job
    pass1 = normalize_myanmar_intake_text(X0_USER_TYPED, mode="repair")
    assert isinstance(pass1, MyanmarIntakeResult)
    assert pass1.zawgyi_converted is False
    assert pass1.mark_reordered is True
    assert pass1.drift_sites_detected == 0
    assert pass1.drift_sites_repaired == 0
    assert pass1.fired is True

    pass2 = normalize_myanmar_intake_text(pass1.text, mode="repair")
    assert pass2.zawgyi_converted is False
    assert pass2.mark_reordered is False
    assert pass2.drift_sites_detected == 0
    assert pass2.drift_sites_repaired == 0
    assert pass2.fired is False
    assert pass2.text == pass1.text

    out = pass2.text
    assert count_impossible_e_drift_sites(out) == 0
    assert out.count("\u103A") == 83
    for exact_word in (
        "အဝေးကချစ်သူ",
        "မိုင်တွေ",
        "မေတ္တာတွေစစ်မှန်ရင်",
        "မျက်ရည်တွေမသုတ်",
        "ရှိနေ\u200cပေးတယ်",
    ):
        assert exact_word in out, f"Missing expected clean word: {exact_word!r}"
    assert "ရှိနေ\u200c\u1031\u1015\u1038" not in out


# ---------------------------------------------------------------------------
# 2. Golden Pair 2 — Post-Corruption Rescue on R3 & R2 Sample Texts
# ---------------------------------------------------------------------------


def test_golden_pair_2_r3_and_r2_impossible_drift_counts_drop_to_zero():
    """On R3 (eaint_job3_text.txt) and R2 (DB stored form), hardened Zawgyi
    detection returns False (halting further escalation), and Layer B clears
    all provably impossible U+1031 vowel-slot collisions: 17 -> 0 and 13 -> 0.
    """
    nb_path = Path(r"C:\Users\awint\Downloads\eaint_colab_job3_2026-11-29.ipynb")
    if nb_path.exists():
        nb_raw = nb_path.read_text(encoding="utf-8")
        nb_joined = "\n".join(
            "".join(cell.get("source", []))
            for cell in json.loads(nb_raw).get("cells", [])
        )
        assert R3_SAMPLE_TEXT in nb_joined

    assert is_probably_zawgyi(R2_DB_STORED) is False
    assert is_probably_zawgyi(R3_SAMPLE_TEXT) is False

    # R3: 17 impossible U+1031 sites -> 0
    assert count_impossible_e_drift_sites(R3_SAMPLE_TEXT) == 17
    repaired_r3, cnt_r3 = repair_burmese_syllable_drift_with_count(R3_SAMPLE_TEXT)
    assert cnt_r3 == 17
    assert count_impossible_e_drift_sites(repaired_r3) == 0
    assert sorted(repaired_r3) == sorted(R3_SAMPLE_TEXT)
    # Concrete rescued collisions on R3 slices
    assert "စကေို" in R3_SAMPLE_TEXT and "စေကို" in repaired_r3
    assert "နတေဲ့" in R3_SAMPLE_TEXT and "နေတဲ့" in repaired_r3
    assert "တှရှေိ" in R3_SAMPLE_TEXT and "တှေရှိ" in repaired_r3
    assert "နခေဲ့" in R3_SAMPLE_TEXT and "နေခဲ့" in repaired_r3
    assert "အခှအနနေေဲ့" in R3_SAMPLE_TEXT and "အခှအေနေနဲ့" in repaired_r3

    # R2 (DB stored form): 13 impossible U+1031 sites -> 0
    assert count_impossible_e_drift_sites(R2_DB_STORED) == 13
    repaired_r2, cnt_r2 = repair_burmese_syllable_drift_with_count(R2_DB_STORED)
    assert cnt_r2 == 13
    assert count_impossible_e_drift_sites(repaired_r2) == 0
    assert sorted(repaired_r2) == sorted(R2_DB_STORED)


# ---------------------------------------------------------------------------
# 3. Full Negative Corpus & Scoped-Out Boundaries (Byte-Identical Guarantee)
# ---------------------------------------------------------------------------


def test_negative_corpus_and_trap_words_pass_byte_identical():
    locale_strs = _locale_strings()
    assert len(locale_strs) > 300

    pali_and_kinzi_extras = [
        "သဒ္ဒါ",
        "ပဋိပက္ခ",
        "အဋ္ဌကထာ",
        "မေတ္တာ",
        "စက္ကူ",
        "ဗုဒ္ဓဘာသာ",
        "မင်္ဂလာပါ",
        "သင်္ချိုင်း",
        "သင်္ကြန်",
        "အင်္ဂလိပ်",
        "ရှိနေ\u200cပေးတယ်",
        "မြန်မာ\u200bစာသား Voice Clone 123 https://t.me/VoiceClonePro",
        " ".join(TRAP_WORDS),
    ]

    for s in (*locale_strs, *TRICKY_UNICODE, *IDENTITY_WORDS, *TRAP_WORDS, *pali_and_kinzi_extras):
        assert is_probably_zawgyi(s) is False, f"False Zawgyi hit on {s!r}"
        assert count_impossible_e_drift_sites(s) == 0, f"False drift count on {s!r}"
        assert repair_burmese_syllable_drift_with_count(s) == (s, 0), f"Mutated valid text {s!r}"
        res = normalize_myanmar_intake_text(s, mode="repair")
        if repair_burmese_mark_order(s) == s:
            assert res.text == s, f"Intake mutated canonical text {s!r}"
            assert res.fired is False, f"Intake fired on clean text {s!r}"


def test_scoped_out_patterns_and_boundary_barriers_respected():
    """Verify report §Q2 rules:
    - Ambiguous open-syllable landings (နရော, နတော, သဘော, ဒသမေ) are untouched.
    - Spaces, newlines, punctuation, and ZWNJ strictly block leftward movement.
    - Closed/voweled syllables block leftward movement across them.
    - Existing 17 Zawgyi VECTORS still convert accurately via intake choke point.
    """
    for ambig in ("နရော", "နတော", "နပေါ", "သဘော", "ဒသမေ"):
        assert repair_burmese_syllable_drift_with_count(ambig) == (ambig, 0)

    # Space / newline / ZWNJ / punctuation block movement onto preceding open bare "န"
    for sep in (" ", "\n", "၊", "။", "\u200c", "-"):
        blocked = "န" + sep + "တေဲ့"
        assert count_impossible_e_drift_sites(blocked) == 1
        assert repair_burmese_syllable_drift_with_count(blocked) == (blocked, 0)

    # Closed syllable "မင်း" blocks excess e on "တေဲ့" from jumping over it to "န"
    closed_blocker = "နမင်းတေဲ့"
    assert count_impossible_e_drift_sites(closed_blocker) == 1
    assert repair_burmese_syllable_drift_with_count(closed_blocker) == (closed_blocker, 0)

    # Genuine Zawgyi vectors still convert via normalize_myanmar_intake_text
    for label, uni_cps, zg_cps in VECTORS:
        uni, zg = U(*uni_cps), U(*zg_cps)
        res = normalize_myanmar_intake_text(zg, mode="repair")
        assert res.zawgyi_converted is True, label
        assert res.text == repair_burmese_mark_order(uni), label


# ---------------------------------------------------------------------------
# 4. Idempotency & Codepoint-Multiset Losslessness Property Tests
# ---------------------------------------------------------------------------


def test_drift_repair_property_idempotent_and_codepoint_multiset_lossless():
    rng = random.Random(20261129)
    alphabet = (
        "\u1000", "\u1004", "\u1010", "\u1014", "\u1019", "\u101B", "\u1021", "\u1026",
        "\u1039", "\u103A", "\u103B", "\u103C", "\u103D", "\u103E",
        "\u1031", "\u1031", "\u1031",
        "\u102B", "\u102C", "\u102D", "\u102E", "\u102F", "\u1030", "\u1032", "\u1036",
        "\u1037", "\u1038", " ", "\u200c", "\n", "၊",
    )
    corpus = [
        "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 20)))
        for _ in range(22000)
    ]
    assert len(corpus) >= 20000

    for sample in corpus:
        once = repair_burmese_syllable_drift(sample)
        assert sorted(once) == sorted(sample), f"Lossy drift repair on {sample!r} -> {once!r}"
        twice, second_cnt = repair_burmese_syllable_drift_with_count(once)
        assert twice == once and second_cnt == 0, (
            f"Non-idempotent drift repair: {sample!r} -> {once!r} -> {twice!r}"
        )


# ---------------------------------------------------------------------------
# 5. Dynamic Setting, Mode Switches (repair / log_only / off) & Intake Logs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dynamic_setting_registration_and_mode_switches(db_session, monkeypatch):
    assert settings.myanmar_drift_repair_mode == "repair"
    assert MYANMAR_DRIFT_REPAIR_MODES == ("repair", "log_only", "off")
    assert ds_mod.SETTING_TYPES.get("myanmar_drift_repair_mode") is str
    assert "myanmar_drift_repair_mode" in ds_mod.DYNAMIC_SETTING_KEYS
    assert "myanmar_drift_repair_mode" in ds_mod.CONFIG_SETTING_KEYS

    orig_mode = settings.myanmar_drift_repair_mode
    try:
        # 1) DB round-trip to log_only
        await ds_mod.set_dynamic_setting(db_session, "myanmar_drift_repair_mode", "log_only")
        await ds_mod.load_dynamic_settings(db_session, quiet=True)
        assert settings.myanmar_drift_repair_mode == "log_only"

        res_log = normalize_myanmar_intake_text(R3_SAMPLE_TEXT)
        assert res_log.drift_mode == "log_only"
        assert res_log.drift_sites_detected == 17
        assert res_log.drift_sites_repaired == 0
        assert res_log.fired is True
        assert res_log.text == R3_SAMPLE_TEXT

        # 2) DB round-trip to off
        await ds_mod.set_dynamic_setting(db_session, "myanmar_drift_repair_mode", "off")
        await ds_mod.load_dynamic_settings(db_session, quiet=True)
        assert settings.myanmar_drift_repair_mode == "off"

        res_off = normalize_myanmar_intake_text(R3_SAMPLE_TEXT)
        assert res_off.drift_mode == "off"
        assert res_off.drift_sites_detected == 0
        assert res_off.drift_sites_repaired == 0
        assert res_off.fired is False
        assert res_off.text == R3_SAMPLE_TEXT

        # Even when drift mode == "off", Layer A (Unicode-proof detector + mark order)
        # still prevents intake self-corruption on X0_USER_TYPED!
        res_x0_off = normalize_myanmar_intake_text(X0_USER_TYPED)
        assert res_x0_off.zawgyi_converted is False
        assert res_x0_off.mark_reordered is True
        assert res_x0_off.text.count("\u103A") == 83
        assert "ရှိနေ\u200cပေးတယ်" in res_x0_off.text

        # 3) DB round-trip back to repair
        await ds_mod.set_dynamic_setting(db_session, "myanmar_drift_repair_mode", "repair")
        await ds_mod.load_dynamic_settings(db_session, quiet=True)
        assert settings.myanmar_drift_repair_mode == "repair"

        res_rep = normalize_myanmar_intake_text(R3_SAMPLE_TEXT)
        assert res_rep.drift_mode == "repair"
        assert res_rep.drift_sites_detected == 17
        assert res_rep.drift_sites_repaired == 17
        assert count_impossible_e_drift_sites(res_rep.text) == 0
    finally:
        monkeypatch.setattr(settings, "myanmar_drift_repair_mode", orig_mode)


@pytest.mark.asyncio
async def test_intake_call_sites_wire_normalize_and_log_counts_without_user_text(
    db_session, caplog, monkeypatch
):
    monkeypatch.setattr(settings, "myanmar_drift_repair_mode", "repair")
    monkeypatch.setattr(settings, "character_limit_free", 5000)

    user, _ = await get_or_create_user(db_session, telegram_id=889401)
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

    # 1) Mini App JSON endpoint -> queue.create_voice_clone_job with X0_USER_TYPED
    caplog.clear()
    with caplog.at_level(logging.INFO):
        req = api_mod.VoiceGenerateRequest(
            text=X0_USER_TYPED,
            model_slug="voxcpm-cloud-ai",
            preset_voice="komin",
        )
        resp = await api_mod.create_voice_job(req=req, user=user, db=db_session, _gate=user)

    assert resp["job_id"]
    stored_clone = await db_session.get(Job, resp["job_id"])
    assert stored_clone is not None
    assert stored_clone.input_text.count("\u103A") == 83
    assert "အဝေးကချစ်သူ" in stored_clone.input_text
    assert "ရှိနေ\u200cပေးတယ်" in stored_clone.input_text

    repair_logs = [r.getMessage() for r in caplog.records if "myanmar_intake_repair" in r.getMessage()]
    # Fired once at api.create_voice_job; second pass inside queue.create_voice_clone_job is idempotent no-op
    assert len(repair_logs) == 1
    assert f"user={user.id}" in repair_logs[0]
    assert "path=api.create_voice_job" in repair_logs[0]
    assert "zawgyi_converted=False" in repair_logs[0]
    assert "mark_reordered=True" in repair_logs[0]
    assert "drift_sites_detected=0" in repair_logs[0]
    assert "drift_mode=repair" in repair_logs[0]
    assert "အဝေးကချစ်သူ" not in repair_logs[0]
    assert "ရှိနေ" not in repair_logs[0]

    stored_clone.status = "SUCCESS"
    await db_session.commit()

    # 2) Mini App multipart audio endpoint -> queue.create_voice_clone_job
    caplog.clear()
    with caplog.at_level(logging.INFO):
        resp_audio = await api_mod.create_voice_job_with_audio(
            text=X0_USER_TYPED,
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
    stored_audio_clone = await db_session.get(Job, resp_audio["job_id"])
    assert stored_audio_clone is not None
    assert stored_audio_clone.input_text.count("\u103A") == 83
    audio_logs = [r.getMessage() for r in caplog.records if "myanmar_intake_repair" in r.getMessage()]
    assert len(audio_logs) == 1
    assert "path=api.create_voice_job_with_audio" in audio_logs[0]
    assert "အဝေးကချစ်သူ" not in audio_logs[0]

    stored_audio_clone.status = "SUCCESS"
    await db_session.commit()

    # 3) Direct queue.create_voice_clone_job (bot intake path) with R3_SAMPLE_TEXT
    caplog.clear()
    with caplog.at_level(logging.INFO):
        q_job, q_reason = await create_voice_clone_job(
            db_session,
            user.id,
            text=R3_SAMPLE_TEXT,
            preset_voice="komin",
        )
    assert q_reason == "QUEUED" and q_job is not None
    assert count_impossible_e_drift_sites(q_job.input_text) == 0
    q_logs = [r.getMessage() for r in caplog.records if "myanmar_intake_repair" in r.getMessage()]
    assert len(q_logs) == 1
    assert "path=queue.create_voice_clone_job" in q_logs[0]
    assert "drift_sites_detected=17" in q_logs[0]
    assert "အဝေး" not in q_logs[0]

    q_job.status = "SUCCESS"
    await db_session.commit()

    # 4) Standalone TTS intake with R3_SAMPLE_TEXT repairs drift & logs counts only
    caplog.clear()
    with caplog.at_level(logging.INFO):
        tts_job, reason = await create_tts_job(
            db_session,
            user_id=user.id,
            text=R3_SAMPLE_TEXT,
            engine="edge",
            voice="thiha",
            speed_rate="normal",
        )
    assert reason == "QUEUED" and tts_job is not None
    assert count_impossible_e_drift_sites(tts_job.input_text) == 0
    tts_logs = [r.getMessage() for r in caplog.records if "myanmar_intake_repair" in r.getMessage()]
    assert len(tts_logs) == 1
    assert "path=tts.create_tts_job" in tts_logs[0]
    assert "drift_sites_detected=17" in tts_logs[0]
    assert "အဝေး" not in tts_logs[0]

    tts_job.status = "SUCCESS"
    await db_session.commit()

    # 5) Clean Unicode emits ZERO myanmar_intake_repair logs
    caplog.clear()
    with caplog.at_level(logging.INFO):
        clean_job, clean_reason = await create_voice_clone_job(
            db_session,
            user.id,
            text="မင်္ဂလာပါ ခင်ဗျာ။ သဘောထား မှန်ကန်စွာ ပြောဆိုပါတယ်။",
            preset_voice="komin",
        )
    assert clean_reason == "QUEUED" and clean_job is not None
    assert [r for r in caplog.records if "myanmar_intake_repair" in r.getMessage()] == []
