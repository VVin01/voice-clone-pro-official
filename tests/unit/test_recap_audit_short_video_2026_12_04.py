"""Regression tests for recap_planner.audit_and_repair_batch on tiny/missing-repair batches.

Reproduces the 2026-12-04 production incidents (rc_1796355184 and rc_1796386803_997a6b)
where a 1-sentence / 1-word short video triggered:
    RuntimeError: Sentence-lock translation audit could not be validated: missing repair translation for ID 1
and verifies safe scoped-repair + pre-repair fallback with observability logging,
while preserving strict audit behavior on normal multi-sentence bad-translation cases.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from app.services.recap_engine import recap_planner as planner


def _row(uid: int, src: str, tr: str, start: float = 0.0, end: float = 2.5) -> dict:
    return {
        "id": uid,
        "video_start": start,
        "video_end": end,
        "speech_start": start,
        "speech_end": end,
        "timestamp": f"00:00:{int(start):02d},000 --> 00:00:{int(end):02d},500",
        "source_text": src,
        "translation": tr,
    }


def _ai_with_job(job_id: str) -> SimpleNamespace:
    ai = SimpleNamespace()
    planner._ensure_planner_telemetry(ai, job_dir_name=job_id)
    return ai


def test_single_word_one_sentence_missing_repair_translation_completes(monkeypatch, caplog):
    """Incident replay (rc_1796386803_997a6b): 1-word source where audit returns status=repair without translation."""
    rows = [_row(1, "Wait.", "ခဏစောင့်ပါ")]
    logs: list[str] = []
    prompts: list[str] = []

    def fake_gemini_json(ai, prompt, retries=1, log=None, rotation_tier=None):
        prompts.append(prompt)
        return {"checks": [{"id": 1, "status": "repair", "translation": ""}]}

    monkeypatch.setattr(planner, "_gemini_json", fake_gemini_json)
    ai = _ai_with_job("rc_1796386803_997a6b")

    with caplog.at_level(logging.WARNING):
        out = planner.audit_and_repair_batch(
            ai,
            rows,
            story_context={"title": "Short"},
            previous_context=[],
            next_context=[],
            log=logs.append,
            narrative_style="viral",
            is_female=False,
        )

    assert len(out) == 1
    assert out[0]["id"] == 1
    assert out[0]["translation"] == "ခဏစောင့်ပါ"
    assert len(prompts) == 3  # 2 normal attempts + 1 scoped repair attempt
    fallback_logs = [m for m in logs if "fallback" in m.lower()]
    assert fallback_logs, f"Expected fallback log in {logs}"
    joined = "\n".join(fallback_logs)
    assert "rc_1796386803_997a6b" in joined
    assert "1" in joined
    assert "repair" in joined
    assert any("rc_1796386803_997a6b" in rec.message for rec in caplog.records)


def test_single_sentence_empty_repair_set_completes(monkeypatch, caplog):
    """1-sentence plan where audit returns an empty checks array (empty repair set) must complete, not fail."""
    rows = [_row(1, "Hello.", "မင်္ဂလာပါ")]
    logs: list[str] = []
    calls = 0

    def fake_gemini_json(ai, prompt, retries=1, log=None, rotation_tier=None):
        nonlocal calls
        calls += 1
        return {"checks": []}

    monkeypatch.setattr(planner, "_gemini_json", fake_gemini_json)
    ai = _ai_with_job("rc_empty_checks_1")

    with caplog.at_level(logging.WARNING):
        out = planner.audit_and_repair_batch(
            ai,
            rows,
            story_context={},
            previous_context=[],
            next_context=[],
            log=logs.append,
            narrative_style="narrator",
        )

    assert len(out) == 1
    assert out[0]["translation"] == "မင်္ဂလာပါ"
    assert calls == 3
    fallback_logs = [m for m in logs if "fallback" in m.lower()]
    assert fallback_logs
    assert "rc_empty_checks_1" in fallback_logs[0]
    assert "[]" in fallback_logs[0]


def test_middle_id_missing_repair_keeps_original_and_preserves_other_repairs(monkeypatch):
    """Multi-sentence batch with missing repair for middle ID keeps ID 2 original and preserves ID 3 repair."""
    rows = [
        _row(1, "He opens the door.", "သူ တံခါးဖွင့်လိုက်တယ်", 0.0, 2.5),
        _row(2, "She freezes inside.", "သူမ အထဲမှာ ရပ်တန့်နေခဲ့တယ်", 2.5, 5.5),
        _row(3, "He runs away fast.", "သူ အမြန် ထွက်ပြေးသွားသည်", 5.5, 8.5),
    ]
    logs: list[str] = []
    calls: list[str] = []

    def fake_gemini_json(ai, prompt, retries=1, log=None, rotation_tier=None):
        calls.append(prompt)
        if "SCOPED REPAIR" in prompt:
            assert "ID 00002" in prompt and "ID 00001" not in prompt and "ID 00003" not in prompt
            return {"checks": [{"id": 2, "status": "repair"}]}  # still missing translation
        return {
            "checks": [
                {"id": 1, "status": "pass"},
                {"id": 2, "status": "repair", "translation": ""},
                {"id": 3, "status": "repair", "translation": "သူ အမြန် ထွက်ပြေးသွားတယ်"},
            ]
        }

    monkeypatch.setattr(planner, "_gemini_json", fake_gemini_json)
    ai = _ai_with_job("rc_mid_missing_2")

    out = planner.audit_and_repair_batch(
        ai,
        rows,
        story_context={},
        previous_context=[],
        next_context=[],
        log=logs.append,
        narrative_style="narrator",
    )

    assert len(calls) == 3
    assert [r["id"] for r in out] == [1, 2, 3]
    assert out[0]["translation"] == "သူ တံခါးဖွင့်လိုက်တယ်"
    assert out[1]["translation"] == "သူမ အထဲမှာ ရပ်တန့်နေခဲ့တယ်"  # original kept
    assert out[2]["translation"] == "သူ အမြန် ထွက်ပြေးသွားတယ်"  # valid repair preserved
    assert any("rc_mid_missing_2" in m and "2" in m for m in logs)


def test_middle_id_scoped_retry_recovers_repair_when_model_answers_focused_prompt(monkeypatch):
    """When scoped repair attempt succeeds for missing middle ID, the repaired translation is used."""
    rows = [
        _row(1, "He enters the room.", "သူ အခန်းထဲ ဝင်လာတယ်", 0.0, 2.5),
        _row(2, "He looks at the key.", "သူ သော့ကို ကြည့်သည်", 2.5, 5.5),
        _row(3, "He grabs it quickly.", "သူ အမြန် ယူလိုက်တယ်", 5.5, 8.5),
    ]
    logs: list[str] = []

    def fake_gemini_json(ai, prompt, retries=1, log=None, rotation_tier=None):
        if "SCOPED REPAIR" in prompt:
            return {"checks": [{"id": 2, "status": "repair", "translation": "သူ သော့ကို ကြည့်လိုက်တယ်"}]}
        return {
            "checks": [
                {"id": 1, "status": "pass"},
                {"id": 2, "status": "repair", "translation": ""},
                {"id": 3, "status": "pass"},
            ]
        }

    monkeypatch.setattr(planner, "_gemini_json", fake_gemini_json)
    out = planner.audit_and_repair_batch(
        _ai_with_job("rc_scoped_ok"),
        rows,
        story_context={},
        previous_context=[],
        next_context=[],
        log=logs.append,
        narrative_style="narrator",
    )

    assert out[1]["translation"] == "သူ သော့ကို ကြည့်လိုက်တယ်"
    assert not any("fallback" in m.lower() for m in logs)


def test_normal_multi_sentence_bad_translation_still_caught_and_repaired(monkeypatch):
    """Normal multi-sentence bad-translation case: audit still catches and repairs defective rows."""
    rows = [
        _row(1, "He walks inside.", "သူ အထဲကို ဝင်လာတယ်", 0.0, 2.5),
        _row(2, "The monster appears.", "This has English words သည်", 2.5, 5.5),
        _row(3, "Everyone screams.", "အားလုံး အော်ဟစ်လိုက်ကြတယ်", 5.5, 8.5),
    ]

    def fake_gemini_json(ai, prompt, retries=1, log=None, rotation_tier=None):
        return {
            "checks": [
                {"id": 1, "status": "pass"},
                {"id": 2, "status": "repair", "translation": "သတ္တဝါကြီး ထွက်ပေါ်လာတယ်"},
                {"id": 3, "status": "pass"},
            ]
        }

    monkeypatch.setattr(planner, "_gemini_json", fake_gemini_json)
    out = planner.audit_and_repair_batch(
        _ai_with_job("rc_normal_bad"),
        rows,
        story_context={},
        previous_context=[],
        next_context=[],
        log=lambda _m: None,
        narrative_style="narrator",
    )

    assert out[1]["translation"] == "သတ္တဝါကြီး ထွက်ပေါ်လာတယ်"


def test_non_speakable_garbage_or_wrong_ids_never_pass_silently(monkeypatch):
    """Garbage (non-speakable placeholder) or renumbered/invalid IDs still fail loudly."""
    rows = [
        _row(1, "He speaks.", "...", 0.0, 2.5),
        _row(2, "She answers.", "သူမ ပြန်ဖြေလိုက်တယ်", 2.5, 5.5),
    ]

    monkeypatch.setattr(
        planner,
        "_gemini_json",
        lambda ai, prompt, retries=1, log=None, rotation_tier=None: {
            "checks": [{"id": 1, "status": "repair", "translation": ""}, {"id": 2, "status": "pass"}]
        },
    )
    with pytest.raises(ValueError, match="no speakable words"):
        planner.audit_and_repair_batch(
            _ai_with_job("rc_garbage"),
            rows,
            story_context={},
            log=lambda _m: None,
        )

    # Renumbered/wrong IDs on multi-sentence batch still fail validation
    rows2 = [
        _row(101, "Line one.", "ပထမ စာကြောင်း ဖြစ်ပါတယ်", 0.0, 2.5),
        _row(102, "Line two.", "ဒုတိယ စာကြောင်း ဖြစ်ပါတယ်", 2.5, 5.5),
    ]
    monkeypatch.setattr(
        planner,
        "_gemini_json",
        lambda ai, prompt, retries=1, log=None, rotation_tier=None: {
            "checks": [{"id": 1, "status": "pass"}, {"id": 2, "status": "pass"}]
        },
    )
    with pytest.raises(RuntimeError, match="audit ID mismatch"):
        planner.audit_and_repair_batch(
            _ai_with_job("rc_wrong_ids"),
            rows2,
            story_context={},
            log=lambda _m: None,
        )


def test_pool_exhaustion_still_propagates_without_fallback(monkeypatch):
    """GeminiKeyPoolExhaustedError / PlannerFullModelUnavailableError must never be swallowed."""
    rows = [_row(1, "Wait.", "ခဏစောင့်ပါ")]

    def fail_pool(ai, prompt, retries=1, log=None, rotation_tier=None):
        raise planner.PlannerFullModelUnavailableError("full models exhausted")

    monkeypatch.setattr(planner, "_gemini_json", fail_pool)
    with pytest.raises(planner.PlannerFullModelUnavailableError):
        planner.audit_and_repair_batch(
            _ai_with_job("rc_pool_dead"),
            rows,
            story_context={},
            log=lambda _m: None,
        )


def test_finalize_batch_translation_single_word_spot_check_succeeds(monkeypatch):
    """Full _finalize_batch_translation hook spot-check for a 1-word source batch completes cleanly."""
    rows = [_row(1, "Run!", "ပြေးတော့")]
    logs: list[str] = []

    monkeypatch.setattr(
        planner,
        "_gemini_json",
        lambda ai, prompt, retries=1, log=None, rotation_tier=None: {
            "checks": [{"id": 1, "status": "repair", "translation": None}]
        },
    )
    out = planner._finalize_batch_translation(
        _ai_with_job("rc_1796355184"),
        rows,
        bi=0,
        total_batches=1,
        story_context={},
        prev_committed=[],
        nxt=[],
        log=logs.append,
        translation_audit=True,
        narrative_style="viral",
        is_female=False,
    )
    assert len(out) == 1
    assert out[0]["translation"] == "ပြေးတော့"
    assert any("rc_1796355184" in m for m in logs)


def test_middle_id_omitted_from_checks_and_female_particle_stripped_empty(monkeypatch):
    """Omitted middle ID in checks and female-particle-only repair both recover with original kept."""
    rows = [
        _row(1, "One.", "တစ်ခု ဖြစ်ပါတယ်", 0.0, 2.5),
        _row(2, "Two.", "နှစ်ခု ဖြစ်ပါတယ်", 2.5, 5.5),
        _row(3, "Three.", "သုံးခု ဖြစ်ပါတယ်", 5.5, 8.5),
    ]
    monkeypatch.setattr(
        planner,
        "_gemini_json",
        lambda ai, prompt, retries=1, log=None, rotation_tier=None: (
            {"checks": [{"id": 2, "status": "repair", "translation": "ဗျာ"}]}
            if "SCOPED REPAIR" in prompt
            else {"checks": [{"id": 1, "status": "pass"}, {"id": 3, "status": "pass"}]}
        ),
    )
    logs: list[str] = []
    out = planner.audit_and_repair_batch(
        _ai_with_job("rc_omitted_mid"),
        rows,
        story_context={},
        log=logs.append,
        is_female=True,
    )
    assert [r["id"] for r in out] == [1, 2, 3]
    assert out[1]["translation"] == "နှစ်ခု ဖြစ်ပါတယ်"
    assert any("rc_omitted_mid" in m and "segment_ids=[2]" in m for m in logs)


def test_large_batch_missing_one_repair_does_not_split_and_scoped_error_falls_back(monkeypatch):
    """A >6-row batch with exact IDs and 1 missing repair recovers directly without V24 splitting, even if scoped call errors."""
    rows = [
        _row(i, f"Sentence {i}.", f"စာကြောင်း {i} ဖြစ်ပါတယ်", float(i - 1), float(i) + 0.5)
        for i in range(1, 9)
    ]
    prompts: list[str] = []
    logs: list[str] = []

    def fake_gemini_json(ai, prompt, retries=1, log=None, rotation_tier=None):
        prompts.append(prompt)
        if "SCOPED REPAIR" in prompt:
            raise RuntimeError("malformed scoped json")
        return {
            "checks": [
                {"id": r["id"], "status": "repair", "translation": ""}
                if r["id"] == 5
                else {"id": r["id"], "status": "pass"}
                for r in rows
            ]
        }

    monkeypatch.setattr(planner, "_gemini_json", fake_gemini_json)
    out = planner.audit_and_repair_batch(
        _ai_with_job("rc_large_one_missing"),
        rows,
        story_context={},
        log=logs.append,
    )
    assert [r["id"] for r in out] == list(range(1, 9))
    assert out[4]["translation"] == "စာကြောင်း 5 ဖြစ်ပါတယ်"
    assert len(prompts) == 3  # no recursive V24 splitting
    assert any("rc_large_one_missing" in m and "<error: malformed scoped json>" in m for m in logs)


def test_multi_sentence_empty_checks_and_nonspeakable_repair_still_fail(monkeypatch):
    """Empty checks on multi-sentence batch, non-speakable repair, and adjacent duplicates still fail loudly."""
    rows = [
        _row(1, "First line.", "ပထမ စာကြောင်း ဖြစ်ပါတယ်", 0.0, 2.5),
        _row(2, "Second line.", "ဒုတိယ စာကြောင်း ဖြစ်ပါတယ်", 2.5, 5.5),
    ]
    monkeypatch.setattr(
        planner,
        "_gemini_json",
        lambda ai, prompt, retries=1, log=None, rotation_tier=None: {"checks": []},
    )
    with pytest.raises(RuntimeError, match="audit ID mismatch"):
        planner.audit_and_repair_batch(
            _ai_with_job("rc_multi_empty"), rows, story_context={}, log=lambda _m: None
        )

    # Non-speakable repair placeholder ("...") must still be rejected
    monkeypatch.setattr(
        planner,
        "_gemini_json",
        lambda ai, prompt, retries=1, log=None, rotation_tier=None: {
            "checks": [{"id": 1, "status": "pass"}, {"id": 2, "status": "repair", "translation": "..."}]
        },
    )
    with pytest.raises(RuntimeError, match="no speakable words"):
        planner.audit_and_repair_batch(
            _ai_with_job("rc_ellipsis_repair"), rows, story_context={}, log=lambda _m: None
        )

    # Adjacent duplicate on fallback must still be rejected
    dup_rows = [
        _row(1, "First unique line.", "တူညီနေတဲ့ စာကြောင်း ဖြစ်ပါတယ်", 0.0, 2.5),
        _row(2, "Second unique line.", "တူညီနေတဲ့ စာကြောင်း ဖြစ်ပါတယ်", 2.5, 5.5),
    ]
    monkeypatch.setattr(
        planner,
        "_gemini_json",
        lambda ai, prompt, retries=1, log=None, rotation_tier=None: {
            "checks": [{"id": 1, "status": "pass"}, {"id": 2, "status": "repair", "translation": ""}]
        },
    )
    with pytest.raises(ValueError, match="Suspicious adjacent duplicate"):
        planner.audit_and_repair_batch(
            _ai_with_job("rc_dup_fallback"), dup_rows, story_context={}, log=lambda _m: None
        )
