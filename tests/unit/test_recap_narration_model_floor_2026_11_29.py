"""Unit tests for Recap Narration Full-Model Floor & Stage Timeouts (2026-11-29).

Covers Consult §6 / Implementation Parts 1–6:
1. Incident replay (504 on 3.6-flash + 3.5-flash -> critical stages never touch lite,
   1 strided key retry per full model on 504, 3.8-flash last, then PlannerFullModelUnavailableError;
   503 advances immediately without same-model key retry).
2. Groq 3-path exclusion for critical stages (attempt-budget cap, 429 pool exhaustion,
   504/503 transient exhaustion) + story_context Groq recovery under 6,000-token cap (max_tokens=1000).
3. Stage-timeout wiring (context=25_000 ms, translate=45_000 ms, audit=35_000 ms, compress=35_000 ms)
   + live DB dynamic-setting override + legacy rollback.
4. Parallel telemetry correctness (max_workers=5, incl. checkpoint-reused context & shared _usage_stats),
   degrade_stamped mode stamping + recap_planner_alert, and /api/admin/stage-timings planner_models summary.
5. Paid fail-fast + 100% credit & voice-minute refund + Burmese congestion DM + surviving *.json
   checkpoints + D4 segmented Part-2+ whole-job abort on PlannerFullModelUnavailableError.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db import session as session_mod
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job, User
from app.services import downloader as downloader_mod
from app.services import dynamic_settings as ds_mod
from app.services import key_rotation as kr_mod
from app.services.billing import BILLING_MODE_CREDIT_PLUS_VOICE, reserve_for_job
from app.services.i18n import load_locales, t
from app.services.ledger import get_minute_balance, get_or_create_user
from app.services.recap_engine import recap_planner as planner_mod
from app.webapp import api as api_mod


_PROD_MODELS = (
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
)
_PROD_TAIL = "gemini-3.8-flash"
_FOUR_KEYS = [
    ("K0", "gem-key-0"),
    ("K1", "gem-key-1"),
    ("K2", "gem-key-2"),
    ("K3", "gem-key-3"),
]


@pytest.fixture(autouse=True)
def _reset_planner_and_settings(monkeypatch):
    load_locales()
    planner_mod._reset_model_rotation()
    kr_mod.health_for("gemini").reset()
    kr_mod.health_for(kr_mod.GROQ_TEXT_PROVIDER).reset()
    monkeypatch.setattr(settings, "gemini_primary_model", _PROD_MODELS[0])
    monkeypatch.setattr(settings, "gemini_fallback_1", _PROD_MODELS[1])
    monkeypatch.setattr(settings, "gemini_fallback_2", _PROD_MODELS[2])
    monkeypatch.setattr(settings, "gemini_fallback_3", _PROD_MODELS[3])
    monkeypatch.setattr(settings, "recap_narration_floor_mode", "full_only")
    monkeypatch.setattr(settings, "recap_translate_timeout_seconds", 45)
    monkeypatch.setattr(settings, "recap_audit_timeout_seconds", 35)
    monkeypatch.setattr(settings, "recap_context_timeout_seconds", 25)
    monkeypatch.setattr(settings, "recap_critical_timeout_key_retries", 1)
    monkeypatch.setattr(settings, "recap_context_allow_groq_fallback", True)
    monkeypatch.delenv("GROQ_API_KEYS", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    yield
    planner_mod._reset_model_rotation()
    kr_mod.health_for("gemini").reset()
    kr_mod.health_for(kr_mod.GROQ_TEXT_PROVIDER).reset()


class _FakeTransportAI:
    """Fake AIService recording (key, model, timeout_ms) on every HTTP call."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str, int | None]] = []
        self.client_timeouts: list[tuple[str | None, int | None]] = []
        self.client = None
        self.text_model = ""
        self.api_key = ""

    def _enable_proxy(self):
        pass

    def _disable_proxy(self):
        pass

    def factory(self, *, api_key, http_options=None):
        ai = self
        timeout_ms = (http_options or {}).get("timeout") if isinstance(http_options, dict) else None
        stage_now = planner_mod._get_active_planner_stage(ai)
        ai.client_timeouts.append((stage_now, timeout_ms))

        class _Models:
            def generate_content(self, model=None, contents=None, config=None):
                ai.calls.append((api_key, model, timeout_ms))
                return ai.handler(api_key, model, contents, timeout_ms)

        return SimpleNamespace(models=_Models())


def _sample_units(n: int = 2) -> list[dict]:
    return [
        {
            "id": idx + 1,
            "timestamp": f"00:00:0{idx + 1},000 --> 00:00:0{idx + 5},000",
            "source_text": f"The doctor quietly examined patient number {idx + 1} in the ward.",
        }
        for idx in range(n)
    ]


# ── Test 1: Incident replay + 504 strided key retry + 3.8 tail + D3 503 ──────


def test_1_incident_replay_504_full_model_floor_strided_retry_and_38_tail(caplog):
    # Verify Part 1 registration of all 6 settings in Settings + SETTING_TYPES + CONFIG_SETTING_KEYS
    expected_settings = {
        "recap_narration_floor_mode": (str, "full_only"),
        "recap_translate_timeout_seconds": (int, 45),
        "recap_audit_timeout_seconds": (int, 35),
        "recap_context_timeout_seconds": (int, 25),
        "recap_critical_timeout_key_retries": (int, 1),
        "recap_context_allow_groq_fallback": (bool, True),
    }
    for key, (typ, default_val) in expected_settings.items():
        assert hasattr(settings, key), key
        assert getattr(settings, key) == default_val
        assert ds_mod.SETTING_TYPES.get(key) is typ
        assert key in ds_mod.DYNAMIC_SETTING_KEYS
        assert key in ds_mod.CONFIG_SETTING_KEYS

    # (A) Incident replay where 3.6, 3.5, and 3.8 all 504 while lite models would return 200 OK:
    # Critical stages MUST NEVER call lite models, must try 1 strided key per body full model,
    # visit gemini-3.8-flash last (total 5 attempts <= 5), emit WARNING alert, and raise
    # PlannerFullModelUnavailableError.
    def _incident_all_full_504(_key, model, _contents, _to):
        if "lite" in str(model):
            return SimpleNamespace(
                text=json.dumps(
                    {"items": [{"id": 1, "translation": "အပေါ့စားစာသား"}, {"id": 2, "translation": "ဒုတိယစာသား"}]}
                )
            )
        raise RuntimeError("504 DEADLINE_EXCEEDED: Gateway Timeout")

    units = _sample_units(2)

    # 1a. translate_batch
    planner_mod._reset_model_rotation()
    ai_tr = _FakeTransportAI(_incident_all_full_504)
    planner_mod._configure_gemini_key_pool(
        ai_tr, list(_FOUR_KEYS), client_factory=ai_tr.factory, log=lambda _m: None, model_chain=[_PROD_TAIL]
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        with pytest.raises(planner_mod.PlannerFullModelUnavailableError) as exc_tr:
            planner_mod.translate_batch(
                ai_tr,
                source_title="Gate 3 Test",
                story_context={},
                previous_context=[],
                current=units,
                next_context=[],
                log=lambda _m: None,
                narrative_style="narrator",
            )
    assert isinstance(exc_tr.value, planner_mod.GeminiKeyPoolExhaustedError)
    assert [(k, m) for k, m, _ in ai_tr.calls] == [
        ("gem-key-0", "gemini-3.6-flash"),
        ("gem-key-2", "gemini-3.6-flash"),  # strided +2 across 4-key pool on 504
        ("gem-key-0", "gemini-3.5-flash"),
        ("gem-key-2", "gemini-3.5-flash"),  # strided +2 across 4-key pool on 504
        ("gem-key-0", "gemini-3.8-flash"),  # slow tail #3 last-resort (total 5 <= 5)
    ]
    assert all("lite" not in m for _, m, _ in ai_tr.calls)
    assert any(
        "recap_planner_alert event=full_model_exhausted" in rec.message
        and "stage=translate" in rec.message
        for rec in caplog.records
    )

    # 1b. audit_and_repair_batch
    planner_mod._reset_model_rotation()
    ai_aud = _FakeTransportAI(_incident_all_full_504)
    planner_mod._configure_gemini_key_pool(
        ai_aud, list(_FOUR_KEYS), client_factory=ai_aud.factory, log=lambda _m: None, model_chain=[_PROD_TAIL]
    )
    seed_translated = [
        {**units[0], "translation": "ဆရာဝန်က လူနာကို တိတ်ဆိတ်စွာ စမ်းသပ်ကြည့်ရှုနေပါတယ်။"},
        {**units[1], "translation": "ထို့နောက် ကုသမှုမှတ်တမ်းကို သေချာစွာ ရေးမှတ်လိုက်ပါတယ်။"},
    ]
    with pytest.raises(planner_mod.PlannerFullModelUnavailableError):
        planner_mod.audit_and_repair_batch(
            ai_aud, seed_translated, story_context={}, log=lambda _m: None, narrative_style="narrator"
        )
    assert len(ai_aud.calls) == 5
    assert all("lite" not in m for _, m, _ in ai_aud.calls)

    # 1c. _compress_overbudget_rows
    planner_mod._reset_model_rotation()
    ai_cmp = _FakeTransportAI(_incident_all_full_504)
    planner_mod._configure_gemini_key_pool(
        ai_cmp, list(_FOUR_KEYS), client_factory=ai_cmp.factory, log=lambda _m: None, model_chain=[_PROD_TAIL]
    )
    overbudget_rows = [
        {
            "id": 1,
            "timestamp": "00:00:01,000 --> 00:00:02,000",
            "source_text": "Wait.",
            "translation": "ဒီအချိန်မှာတော့ ဆရာဝန်ကြီးက လူနာခန်းထဲကို အလျင်အမြန် ဝင်ရောက်လာပြီး သေချာစွာ စစ်ဆေးကြည့်ရှုနေပါတော့တယ်။",
        }
    ]
    with pytest.raises(planner_mod.PlannerFullModelUnavailableError):
        planner_mod._compress_overbudget_rows(
            ai_cmp,
            overbudget_rows,
            story_context={},
            previous_context=[],
            next_context=[],
            log=lambda _m: None,
            narrative_style="narrator",
        )
    assert len(ai_cmp.calls) == 5
    assert all("lite" not in m for _, m, _ in ai_cmp.calls)

    # (B) D2: When 3.6 and 3.5 504, gemini-3.8-flash (#3) recovers cleanly without touching lite
    def _tail_recovers(_key, model, _contents, _to):
        if model == "gemini-3.8-flash":
            return SimpleNamespace(
                text=json.dumps(
                    {
                        "items": [
                            {"id": 1, "translation": "ဆရာဝန်က ကုသဆောင်ထဲမှာ လူနာကို ညင်သာစွာ စစ်ဆေးပေးနေပါတယ်။"},
                            {"id": 2, "translation": "အဲဒီနောက် ဒုတိယလူနာရဲ့ အခြေအနေကိုပါ ဆက်လက်ကြည့်ရှုပေးလိုက်ပါတယ်။"},
                        ]
                    }
                )
            )
        raise RuntimeError("504 Gateway Timeout")

    planner_mod._reset_model_rotation()
    ai_ok_tail = _FakeTransportAI(_tail_recovers)
    planner_mod._configure_gemini_key_pool(
        ai_ok_tail, list(_FOUR_KEYS), client_factory=ai_ok_tail.factory, log=lambda _m: None, model_chain=[_PROD_TAIL]
    )
    out_tail = planner_mod.translate_batch(
        ai_ok_tail,
        source_title="Tail Recovery",
        story_context={},
        previous_context=[],
        current=units,
        next_context=[],
        log=lambda _m: None,
        narrative_style="narrator",
    )
    assert len(out_tail) == 2
    assert [m for _, m, _ in ai_ok_tail.calls] == [
        "gemini-3.6-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash",
        "gemini-3.5-flash",
        "gemini-3.8-flash",
    ]

    # (C) D3: HTTP 503 advances IMMEDIATELY to the next full model (zero same-model key retry)
    def _503_first_full(_key, model, _contents, _to):
        if model == "gemini-3.6-flash":
            raise RuntimeError("503 UNAVAILABLE: This model is currently experiencing high demand")
        return SimpleNamespace(
            text=json.dumps(
                {
                    "items": [
                        {"id": 1, "translation": "ဆရာဝန်က ပထမလူနာကို တည်ငြိမ်စွာ စမ်းသပ်စစ်ဆေးပေးပါတယ်။"},
                        {"id": 2, "translation": "ပြီးနောက် ဒုတိယလူနာဆီ ဆက်လက်လျှောက်သွားလိုက်ပါတယ်။"},
                    ]
                }
            )
        )

    planner_mod._reset_model_rotation()
    ai_503 = _FakeTransportAI(_503_first_full)
    planner_mod._configure_gemini_key_pool(
        ai_503, list(_FOUR_KEYS), client_factory=ai_503.factory, log=lambda _m: None, model_chain=[_PROD_TAIL]
    )
    planner_mod.translate_batch(
        ai_503,
        source_title="503 Advance",
        story_context={},
        previous_context=[],
        current=units,
        next_context=[],
        log=lambda _m: None,
    )
    assert [(k, m) for k, m, _ in ai_503.calls] == [
        ("gem-key-0", "gemini-3.6-flash"),
        ("gem-key-0", "gemini-3.5-flash"),
    ]


# ── Test 2: Groq 3-path exclusion on critical stages + context 6K cap ─────────


def test_2_groq_3_path_exclusion_for_critical_stages_and_context_6k_cap(monkeypatch):
    assert planner_mod.GROQ_RECAP_MAX_PROMPT_TOKENS == 6000
    monkeypatch.setenv("GROQ_API_KEYS", "gsk_live_test_1")

    groq_invocations: list[dict] = []

    def _spy_ask_groq(prompt: str, **kwargs) -> str:
        groq_invocations.append({"prompt": prompt, **kwargs})
        return json.dumps(
            {
                "characters": ["Dr. Lin"],
                "relationships": [],
                "places": ["Ward"],
                "terms": [],
                "plot_state": ["Examining patient"],
                "name_consistency": [],
                "unresolved": [],
            }
        )

    monkeypatch.setattr(kr_mod, "ask_groq_text_sync", _spy_ask_groq)
    units = _sample_units(1)

    # Path 1: HTTP attempt-budget cap exhaustion (GEMINI_JSON_MAX_HTTP_ATTEMPTS)
    monkeypatch.setattr(planner_mod, "GEMINI_JSON_MAX_HTTP_ATTEMPTS", 2)
    ai_cap = _FakeTransportAI(lambda *_a: (_ for _ in ()).throw(RuntimeError("429 RESOURCE_EXHAUSTED")))
    planner_mod._configure_gemini_key_pool(
        ai_cap, list(_FOUR_KEYS), client_factory=ai_cap.factory, log=lambda _m: None, model_chain=[_PROD_TAIL]
    )
    with pytest.raises(planner_mod.PlannerFullModelUnavailableError):
        planner_mod.translate_batch(
            ai_cap, source_title="", story_context={}, previous_context=[], current=units, next_context=[], log=lambda _m: None
        )
    assert groq_invocations == []

    # Restore standard budget cap for Paths 2 & 3
    monkeypatch.setattr(planner_mod, "GEMINI_JSON_MAX_HTTP_ATTEMPTS", 48)

    # Path 2: Key-pool exhaustion (all 429s across full models) on audit_and_repair_batch
    ai_429 = _FakeTransportAI(lambda *_a: (_ for _ in ()).throw(RuntimeError("429 RESOURCE_EXHAUSTED")))
    planner_mod._configure_gemini_key_pool(
        ai_429, [("K0", "only-key")], client_factory=ai_429.factory, log=lambda _m: None, model_chain=[_PROD_TAIL]
    )
    with pytest.raises(planner_mod.PlannerFullModelUnavailableError):
        planner_mod.audit_and_repair_batch(
            ai_429,
            [{**units[0], "translation": "ဆရာဝန်က လူနာကို ကြည့်ရှုနေပါတယ်။"}],
            story_context={},
            log=lambda _m: None,
        )
    assert groq_invocations == []

    # Path 3: Transient exhaustion (504s across full models) on _compress_overbudget_rows
    ai_504 = _FakeTransportAI(lambda *_a: (_ for _ in ()).throw(RuntimeError("504 Gateway Timeout")))
    planner_mod._configure_gemini_key_pool(
        ai_504, list(_FOUR_KEYS), client_factory=ai_504.factory, log=lambda _m: None, model_chain=[_PROD_TAIL]
    )
    with pytest.raises(planner_mod.PlannerFullModelUnavailableError):
        planner_mod._compress_overbudget_rows(
            ai_504,
            [
                {
                    "id": 1,
                    "timestamp": "00:00:01,000 --> 00:00:02,000",
                    "source_text": "Wait.",
                    "translation": "ဆရာဝန်ကြီးက လူနာခန်းထဲသို့ အလျင်အမြန် ဝင်လာပြီး သေချာစွာ စမ်းသပ်စစ်ဆေးနေပါတော့တယ်။",
                }
            ],
            story_context={},
            previous_context=[],
            next_context=[],
            log=lambda _m: None,
        )
    assert groq_invocations == []

    # Non-critical build_story_context (< 6,000 tokens) DOES recover via Groq with max_tokens=1000
    ai_ctx = _FakeTransportAI(lambda *_a: (_ for _ in ()).throw(RuntimeError("429 RESOURCE_EXHAUSTED")))
    planner_mod._configure_gemini_key_pool(
        ai_ctx, [("K0", "only-key")], client_factory=ai_ctx.factory, log=lambda _m: None, model_chain=[_PROD_TAIL]
    )
    ctx_mem = planner_mod.build_story_context(
        ai_ctx,
        units,
        batch_max_items=80,
        log=lambda _m: None,
        should_stop=lambda: False,
        reuse=False,
    )
    assert ctx_mem["characters"] == ["Dr. Lin"]
    assert len(groq_invocations) == 1
    assert groq_invocations[0]["max_tokens"] == 1000
    assert groq_invocations[0]["max_prompt_tokens"] == 6000
    ctx_snap = ai_ctx._recap_telemetry.to_dict()
    assert ctx_snap["groq_stages"] == ["context"]
    assert ctx_snap["narration_degraded"] is False

    # Oversize context prompt (> 6,000 tokens) skips Groq cleanly
    groq_invocations.clear()
    huge_units = [
        {"id": 1, "timestamp": "00:00:01,000 --> 00:00:05,000", "source_text": "word " * 5500}
    ]
    with pytest.raises(planner_mod.GeminiKeyPoolExhaustedError):
        planner_mod.build_story_context(
            ai_ctx,
            huge_units,
            batch_max_items=80,
            log=lambda _m: None,
            should_stop=lambda: False,
            reuse=False,
        )
    assert groq_invocations == []


# ── Test 3: Stage-timeout wiring + DB dynamic-setting override ────────────────


@pytest.mark.asyncio
async def test_3_stage_timeout_wiring_and_dynamic_setting_override(db_session):
    units = _sample_units(1)

    def _ok_all_stages(_key, _model, contents, _to):
        txt = str(contents or "")
        if "building CONTEXT MEMORY" in txt:
            return SimpleNamespace(
                text=json.dumps(
                    {
                        "characters": [],
                        "relationships": [],
                        "places": [],
                        "terms": [],
                        "plot_state": [],
                        "name_consistency": [],
                        "unresolved": [],
                    }
                )
            )
        if "AUDITOR" in txt:
            return SimpleNamespace(text=json.dumps({"checks": [{"id": 1, "status": "pass"}]}))
        if "Compression Round" in txt:
            return SimpleNamespace(text=json.dumps({"items": [{"id": 1, "translation": "ခဏစောင့်ပါ။"}]}))
        return SimpleNamespace(
            text=json.dumps({"items": [{"id": 1, "translation": "ဆရာဝန်က လူနာကို စစ်ဆေးပါတယ်။"}]})
        )

    ai = _FakeTransportAI(_ok_all_stages)
    planner_mod._configure_gemini_key_pool(
        ai,
        [("K0", "gem-key-0")],
        client_factory=ai.factory,
        log=lambda _m: None,
        request_timeout_seconds=25,
        model_chain=[_PROD_TAIL],
    )
    ai.calls.clear()

    planner_mod.build_story_context(
        ai, units, batch_max_items=80, log=lambda _m: None, should_stop=lambda: False, reuse=False
    )
    tr_rows = planner_mod.translate_batch(
        ai, source_title="", story_context={}, previous_context=[], current=units, next_context=[], log=lambda _m: None
    )
    planner_mod.audit_and_repair_batch(ai, tr_rows, story_context={}, log=lambda _m: None)
    planner_mod._compress_overbudget_rows(
        ai,
        [
            {
                "id": 1,
                "timestamp": "00:00:01,000 --> 00:00:01,800",
                "source_text": "Wait.",
                "translation": "ဒီအချိန်မှာ ဆရာဝန်ကြီးက လူနာခန်းထဲသို့ အမြန်ဝင်လာပြီး သေချာစမ်းသပ်ကြည့်ရှုနေပါတယ်။",
            }
        ],
        story_context={},
        previous_context=[],
        next_context=[],
        log=lambda _m: None,
    )

    observed_timeouts = [to_ms for _k, _m, to_ms in ai.calls]
    assert observed_timeouts == [25_000, 45_000, 35_000, 35_000]

    # Live DB dynamic-setting override (including >60s up to 120s clamp)
    await ds_mod.set_dynamic_setting(db_session, "recap_context_timeout_seconds", 30, admin_id=1)
    await ds_mod.set_dynamic_setting(db_session, "recap_translate_timeout_seconds", 75, admin_id=1)
    await ds_mod.set_dynamic_setting(db_session, "recap_audit_timeout_seconds", 50, admin_id=1)
    await db_session.commit()

    ai.calls.clear()
    planner_mod.build_story_context(
        ai, units, batch_max_items=80, log=lambda _m: None, should_stop=lambda: False, reuse=False
    )
    tr_rows2 = planner_mod.translate_batch(
        ai, source_title="", story_context={}, previous_context=[], current=units, next_context=[], log=lambda _m: None
    )
    planner_mod.audit_and_repair_batch(ai, tr_rows2, story_context={}, log=lambda _m: None)
    assert [to_ms for _k, _m, to_ms in ai.calls] == [30_000, 75_000, 50_000]


# ── Test 4: Parallel telemetry (max_workers=5), degrade_stamped & stage-timings ─


@pytest.mark.asyncio
async def test_4_parallel_telemetry_degrade_stamped_and_stage_timings(db_session, monkeypatch, caplog):
    units = [
        {
            "id": i + 1,
            "timestamp": f"00:00:{i + 1:02d},000 --> 00:00:{i + 4:02d},000",
            "source_text": f"Scene beat number {i + 1} unfolds in the courtroom.",
        }
        for i in range(6)
    ]
    batches = [[u] for u in units]
    unit_index = {int(u["id"]): i for i, u in enumerate(units)}
    dead_shared: set[tuple[str, str]] = set()
    dead_lock = threading.Lock()

    def _parallel_handler(_key, _model, contents, _to):
        txt = str(contents or "")
        if "AUDITOR" in txt:
            # Batch 1 hook spot-check
            return SimpleNamespace(
                text=json.dumps({"checks": [{"id": 1, "status": "pass"}]}),
                usage_metadata=SimpleNamespace(prompt_token_count=120, candidates_token_count=30),
            )
        # Extract expected ID from prompt's `[N]` JSON sequence
        m_id = 1
        for u in units:
            if f"[{u['id']}]" in txt:
                m_id = int(u["id"])
                break
        return SimpleNamespace(
            text=json.dumps(
                {"items": [{"id": m_id, "translation": f"တရားခွင်ထဲမှာ အဖြစ်အပျက် အမှတ် {planner_mod._clean(str(m_id)).translate(str.maketrans('0123456789', '၀၁၂၃၄၅၆၇၈၉'))} ဆက်လက်ဖြစ်ပေါ်လာပါတယ်။"}]}
            ),
            usage_metadata=SimpleNamespace(prompt_token_count=200, candidates_token_count=50),
        )

    base_ai = _FakeTransportAI(_parallel_handler)
    # Simulate story_context reused from checkpoint (ai._usage_stats starts None!)
    tel = planner_mod._ensure_planner_telemetry(base_ai, job_dir_name="rc_par_test")
    tel.merge_snapshot(
        {"stages": {"context": {"models": {"gemini-3.5-flash-lite": 2}, "calls": 2, "transient_switches": 0, "quota_switches": 0}}},
        only_stages=("context",),
    )
    assert getattr(base_ai, "_usage_stats", None) is None

    planner_mod._configure_gemini_key_pool(
        base_ai, list(_FOUR_KEYS), client_factory=base_ai.factory, log=lambda _m: None, model_chain=[_PROD_TAIL]
    )

    def _worker_factory(w_idx: int):
        w_ai = copy.copy(base_ai)
        planner_mod._configure_gemini_key_pool(
            w_ai,
            list(_FOUR_KEYS),
            client_factory=base_ai.factory,
            log=lambda _m: None,
            model_chain=[_PROD_TAIL],
            worker_index=w_idx,
            dead_model_keys=dead_shared,
            dead_lock=dead_lock,
        )
        return w_ai

    committed_snaps: list[int] = []
    translated_out = planner_mod.translate_batches_in_parallel(
        ai=base_ai,
        worker_ai_factory=_worker_factory,
        batches=batches,
        pending=list(range(len(batches))),
        units=units,
        unit_index=unit_index,
        initial_translated=[],
        story_context={},
        source_title="Courtroom",
        log=lambda _m: None,
        should_stop=lambda: False,
        context_overlap=1,
        lookahead=1,
        translation_audit=True,
        narrative_style="narrator",
        max_workers=5,
        on_commit=lambda rows: committed_snaps.append(len(rows)),
    )
    assert len(translated_out) == 6
    assert committed_snaps == [1, 2, 3, 4, 5, 6]

    # 6 parallel translate calls + 1 Batch-1 audit call = 7 requests, zero thread-loss!
    assert base_ai._usage_stats["requests"] == 7
    assert base_ai._usage_stats["input_tokens"] == 6 * 200 + 120
    assert base_ai._usage_stats["output_tokens"] == 6 * 50 + 30

    pm_clean = tel.to_dict()
    assert pm_clean["floor_mode"] == "full_only"
    assert pm_clean["stages"]["context"]["models"] == {"gemini-3.5-flash-lite": 2}
    assert pm_clean["stages"]["translate"]["calls"] == 6
    assert set(pm_clean["stages"]["translate"]["models"].keys()) == {"gemini-3.6-flash", "gemini-3.5-flash"}
    assert pm_clean["stages"]["audit"]["calls"] == 1
    assert pm_clean["narration_degraded"] is False
    assert pm_clean["degraded_stages"] == []
    summary_line = tel.format_summary_line(style="narrator", units_count=6, batches_count=6)
    assert "recap_planner_summary job_dir=rc_par_test style=narrator units=6 batches=6 floor=full_only" in summary_line
    assert "narration_degraded=false" in summary_line

    # Now switch to degrade_stamped and verify lite fallback stamps narration_degraded=True + emits WARNING alert
    monkeypatch.setattr(settings, "recap_narration_floor_mode", "degrade_stamped")

    def _full_down_lite_up(_key, model, _contents, _to):
        if "lite" not in str(model):
            raise RuntimeError("503 service unavailable")
        return SimpleNamespace(
            text=json.dumps({"items": [{"id": 1, "translation": "အပေါ့စားမော်ဒယ်မှ ရေးသားသော စာကြောင်းဖြစ်ပါတယ်။"}]})
        )

    deg_ai = _FakeTransportAI(_full_down_lite_up)
    deg_tel = planner_mod._ensure_planner_telemetry(deg_ai, job_dir_name="rc_deg_job")
    planner_mod._configure_gemini_key_pool(
        deg_ai, list(_FOUR_KEYS), client_factory=deg_ai.factory, log=lambda _m: None, model_chain=[_PROD_TAIL]
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        planner_mod.translate_batch(
            deg_ai,
            source_title="",
            story_context={},
            previous_context=[],
            current=[units[0]],
            next_context=[],
            log=lambda _m: None,
        )
    pm_deg = deg_tel.to_dict()
    assert pm_deg["narration_degraded"] is True
    assert pm_deg["degraded_stages"] == ["translate"]
    assert any(
        "recap_planner_alert event=narration_degraded" in rec.message
        and "serving_model=gemini-3.5-flash-lite" in rec.message
        for rec in caplog.records
    )

    # Verify GET /api/admin/stage-timings sibling `planner_models` aggregation
    api_mod.clear_admin_stage_timings_cache()
    admin, _ = await get_or_create_user(db_session, telegram_id=980101)
    cur_admins = str(settings.admin_ids_raw or "").strip()
    monkeypatch.setattr(settings, "admin_ids_raw", f"{cur_admins},{admin.id}" if cur_admins else str(admin.id))
    now_dt = datetime.now(timezone.utc)
    db_session.add_all(
        [
            Job(
                id="rc_st_clean",
                user_id=admin.id,
                job_type=JobType.RECAP.value,
                engine="recap",
                status=JobStatus.SUCCESS.value,
                input_text="Clean",
                recap_config=json.dumps({"stage_timings": {"translate": 18.5}, "planner_models": pm_clean}),
                started_at=now_dt,
                finished_at=now_dt,
                created_at=now_dt,
            ),
            Job(
                id="rc_st_deg",
                user_id=admin.id,
                job_type=JobType.RECAP.value,
                engine="recap",
                status=JobStatus.SUCCESS.value,
                input_text="Degraded",
                recap_config=json.dumps({"stage_timings": {"translate": 52.0}, "planner_models": pm_deg}),
                started_at=now_dt,
                finished_at=now_dt,
                created_at=now_dt,
            ),
        ]
    )
    await db_session.commit()

    from app.db.session import get_db_session
    from app.webapp.server import webapp_app

    async def _override_db():
        yield db_session

    webapp_app.dependency_overrides[get_db_session] = _override_db
    try:
        monkeypatch.setattr(api_mod, "parse_and_verify_init_data", lambda _raw: {"id": admin.id})
        monkeypatch.setattr(api_mod, "init_data_auth_date", lambda _raw: time.time())
        async with AsyncClient(transport=ASGITransport(app=webapp_app), base_url="http://test") as client:
            resp = await client.get("/api/admin/stage-timings?refresh=1", headers={"X-Telegram-Init-Data": "adm"})
            assert resp.status_code == 200
            body = resp.json()
            assert set(body["stages"]) == set(api_mod._RECAP_STAGE_TIMINGS_STAGES)
            pm_sum = body["planner_models"]
            assert pm_sum["jobs_with_models"] == 2
            assert pm_sum["degraded_count"] == 1
            assert pm_sum["degraded_job_ids"] == ["rc_st_deg"]
            assert pm_sum["narration_model_counts"]["gemini-3.6-flash"] == 1
            assert pm_sum["narration_model_counts"]["gemini-3.5-flash-lite"] == 1
            assert pm_sum["transient_switch_jobs"] == 1
    finally:
        webapp_app.dependency_overrides.clear()
        api_mod.clear_admin_stage_timings_cache()


# ── Test 5: Paid fail-fast + 100% refund + Burmese DM + checkpoints + D4 ─────


@pytest.mark.asyncio
async def test_5_paid_fail_fast_100pct_refund_dm_checkpoints_and_segmented_d4_abort(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/floor_refund.db", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    monkeypatch.setattr(session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(settings, "storage_root", tmp_path)
    monkeypatch.setattr(settings, "bot_token", "123456:TEST_BOT_TOKEN")
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(api_mod, "RECAP_EXECUTION_SEMAPHORE", asyncio.Semaphore(2))

    sent_dms: list[dict] = []

    class _FakeBot:
        def __init__(self):
            self.session = SimpleNamespace(close=AsyncMock())

        async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
            sent_dms.append({"chat_id": chat_id, "text": text, "parse_mode": parse_mode})
            return SimpleNamespace(message_id=77)

    monkeypatch.setattr(api_mod, "create_telegram_bot", lambda *a, **kw: _FakeBot())

    partial_pm = {
        "floor_mode": "full_only",
        "stages": {
            "context": {"models": {"gemini-3.5-flash-lite": 1}, "calls": 1, "transient_switches": 0, "quota_switches": 0},
            "translate": {"models": {"gemini-3.6-flash": 1}, "calls": 1, "transient_switches": 4, "quota_switches": 0},
            "audit": {"models": {}, "calls": 0, "transient_switches": 0, "quota_switches": 0},
            "compress": {"models": {}, "calls": 0, "transient_switches": 0, "quota_switches": 0},
        },
        "narration_models": ["gemini-3.6-flash"],
        "narration_degraded": False,
        "degraded_stages": [],
        "groq_stages": [],
    }

    class _FloorExhaustingDownloader:
        def generate_recap_video(self, *args, **kw):
            dest_dir = kw.get("target_dir") or kw.get("dest_dir") or args[1]
            ws = Path(dest_dir) / "workspace"
            ws.mkdir(parents=True, exist_ok=True)
            # Bulky intermediate media should be stripped on failure, while *.json checkpoints survive!
            (ws / "temp_source.mp4").write_bytes(bytes(2048))
            (ws / "timestamp_translations.json").write_text(
                json.dumps({"completed": 28, "total": 56, "items": [{"id": 1, "translation": "စမ်းသပ်"}], "planner_models": partial_pm}),
                encoding="utf-8",
            )
            (ws / "planner_checkpoint.json").write_text(
                json.dumps({"version": 5, "plan_ready": False, "planner_models": partial_pm}),
                encoding="utf-8",
            )
            raise planner_mod.PlannerFullModelUnavailableError(
                planner_mod._gemini_key_pool_message(4, 3)
            )

    monkeypatch.setattr(downloader_mod, "MediaDownloader", _FloorExhaustingDownloader)

    jid = "rc_paid_floor_1"
    uid = 840501
    async with maker() as s:
        user, _ = await get_or_create_user(s, telegram_id=uid)
        user.account_category = AccountCategory.PURCHASED.value
        user.language_code = "my"
        user.recap_credits = 3
        bal = await get_minute_balance(s, uid)
        bal.purchased_seconds = 600
        await s.flush()
        spendable_before = int(bal.clone_spendable_seconds)

        await reserve_for_job(
            s,
            uid,
            jid,
            job_type=JobType.RECAP.value,
            billing_mode=BILLING_MODE_CREDIT_PLUS_VOICE,
            reserve_recap_seconds=60,
            reserve_voice_seconds=60,
            note="Paid recap submit",
        )
        s.add(
            Job(
                id=jid,
                user_id=uid,
                chat_id=uid,
                status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                preset_voice="komin",
                input_text="Paid Narrator Film",
                source_audio_path="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                recap_config=json.dumps({"billing_mode": BILLING_MODE_CREDIT_PLUS_VOICE}),
            )
        )
        await s.commit()

        # Sanity: reservation held 1 credit (60s) and 60 voice seconds upfront
        await s.refresh(user)
        await s.refresh(bal)
        assert float(user.recap_credits) == 2.0
        assert int(bal.clone_spendable_seconds) == spendable_before - 60

    entry = {
        "id": jid,
        "user_id": uid,
        "title": "Paid Narrator Film",
        "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "status": "QUEUED",
        "progress_percent": 5,
        "progress_step": "0/4",
        "progress_label": "queued",
        "error_message": None,
        "billing_mode": BILLING_MODE_CREDIT_PLUS_VOICE,
        "credit_deducted": True,
        "credits_charged": 1.0,
        "recap_seconds_held": 60,
        "voice_seconds_held": 60,
        "parts": [],
    }
    api_mod.RECAP_JOBS_REGISTRY[jid] = entry
    req = api_mod.RecapConfigRequest(
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        title="Paid Narrator Film",
        voice_slug="komin",
        tts_engine="voxcpm",
        duration_seconds=60,
    )

    try:
        await asyncio.wait_for(
            api_mod._run_recap_background_job(
                jid, req, uid, uid, is_vip=True, credit_deducted=True
            ),
            timeout=15,
        )
    finally:
        api_mod.RECAP_JOBS_REGISTRY.pop(jid, None)

    # 1. Job FAILED with Burmese female-persona congestion message
    expected_my_reason = t("recap_failure_reason_planner_congestion", "my")
    assert "ရှင့်" in expected_my_reason
    assert "၁၀၀% အပြည့် ပြန်အမ်းပေးထားပါသည်" in expected_my_reason
    assert entry["status"] == "FAILED"
    assert entry["error_message"] == expected_my_reason
    assert entry["credit_refunded"] is True
    assert entry["voice_refunded"] is True

    # 2. 100% of credits + held voice seconds restored in DB + partial planner_models persisted
    async with maker() as s:
        u_after = await s.get(User, uid)
        bal_after = await get_minute_balance(s, uid)
        job_after = await s.get(Job, jid)
        assert float(u_after.recap_credits) == 3.0
        assert int(bal_after.clone_spendable_seconds) == spendable_before
        assert job_after.status == JobStatus.FAILED.value
        assert job_after.error_message == expected_my_reason
        saved_cfg = json.loads(job_after.recap_config)
        assert saved_cfg["planner_models"]["narration_models"] == ["gemini-3.6-flash"]

    # 3. Telegram congestion DM sent once with reason & refund note
    assert len(sent_dms) == 1
    assert expected_my_reason in sent_dms[0]["text"]

    # 4. Bulky media stripped while *.json batch checkpoints survive for resume
    ws_dir = tmp_path / "recap_output" / jid / "workspace"
    assert not (ws_dir / "temp_source.mp4").exists()
    assert (ws_dir / "timestamp_translations.json").is_file()
    assert (ws_dir / "planner_checkpoint.json").is_file()

    # 5. D4: Segmented multi-part job (split_video=True) hitting PlannerFullModelUnavailableError
    # on Part 2 aborts the WHOLE job to FAILED + 100% refund (no partial delivery!)
    sent_dms.clear()
    jid_seg = "rc_paid_seg_d4"
    src_video = tmp_path / "long_vip_source.mp4"
    src_video.write_bytes(bytes(1024))
    part1_src = tmp_path / "seg_in_01.mp4"
    part2_src = tmp_path / "seg_in_02.mp4"
    part1_src.write_bytes(bytes(512))
    part2_src.write_bytes(bytes(512))

    from app.services.recap_engine import video_splitter as splitter_mod

    monkeypatch.setattr(downloader_mod, "probe_local_media", lambda _p: {"duration": 720.0})
    monkeypatch.setattr(
        splitter_mod,
        "split_source_into_segments",
        lambda *_a, **_kw: [
            {"n": 1, "path": str(part1_src), "start": 0.0, "end": 360.0, "duration": 360.0},
            {"n": 2, "path": str(part2_src), "start": 360.0, "end": 720.0, "duration": 360.0},
        ],
    )

    class _Part2ExhaustingDownloader:
        def generate_recap_video(self, *args, **kw):
            dest_dir = kw.get("target_dir") or kw.get("dest_dir") or args[1]
            part_index = kw.get("part_index", 1)
            out_d = Path(dest_dir)
            out_d.mkdir(parents=True, exist_ok=True)
            if int(part_index) == 1:
                v1 = out_d / "rendered_p1.mp4"
                v1.write_bytes(bytes(512))
                return {
                    "final_video": str(v1),
                    "duration": 180.0,
                    "segments": 10,
                    "part_summary": "Part 1 done",
                    "planner_models": partial_pm,
                }
            raise planner_mod.PlannerFullModelUnavailableError(
                planner_mod._gemini_key_pool_message(4, 3)
            )

    monkeypatch.setattr(downloader_mod, "MediaDownloader", _Part2ExhaustingDownloader)

    async with maker() as s:
        await reserve_for_job(
            s,
            uid,
            jid_seg,
            job_type=JobType.RECAP.value,
            billing_mode=BILLING_MODE_CREDIT_PLUS_VOICE,
            reserve_recap_seconds=120,
            reserve_voice_seconds=120,
            note="Paid segmented recap",
        )
        s.add(
            Job(
                id=jid_seg,
                user_id=uid,
                chat_id=uid,
                status=JobStatus.QUEUED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                preset_voice="komin",
                input_text="Segmented Film",
                source_audio_path=str(src_video),
                recap_config=json.dumps({"billing_mode": BILLING_MODE_CREDIT_PLUS_VOICE}),
            )
        )
        await s.commit()

    entry_seg = {
        "id": jid_seg,
        "user_id": uid,
        "title": "Segmented Film",
        "url": str(src_video),
        "source_path": str(src_video),
        "status": "QUEUED",
        "progress_percent": 5,
        "progress_step": "0/4",
        "progress_label": "queued",
        "error_message": None,
        "billing_mode": BILLING_MODE_CREDIT_PLUS_VOICE,
        "credit_deducted": True,
        "credits_charged": 2.0,
        "recap_seconds_held": 120,
        "voice_seconds_held": 120,
        "parts": [],
    }
    api_mod.RECAP_JOBS_REGISTRY[jid_seg] = entry_seg
    req_seg = api_mod.RecapConfigRequest(
        url=str(src_video),
        title="Segmented Film",
        voice_slug="komin",
        tts_engine="voxcpm",
        duration_seconds=720,
        split_video=True,
    )
    try:
        await asyncio.wait_for(
            api_mod._run_recap_background_job(
                jid_seg, req_seg, uid, uid, is_vip=True, credit_deducted=True
            ),
            timeout=15,
        )
    finally:
        api_mod.RECAP_JOBS_REGISTRY.pop(jid_seg, None)

    assert entry_seg["status"] == "FAILED"
    assert entry_seg["error_message"] == expected_my_reason
    async with maker() as s:
        u_final = await s.get(User, uid)
        bal_final = await get_minute_balance(s, uid)
        job_seg_after = await s.get(Job, jid_seg)
        assert job_seg_after.status == JobStatus.FAILED.value
        assert float(u_final.recap_credits) == 3.0
        assert int(bal_final.clone_spendable_seconds) == spendable_before

    await engine.dispose()
