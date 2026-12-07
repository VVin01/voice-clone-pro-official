"""Recap Planner Translation-Stage Resilience tests (2026-12-07).

Covers §1–§6 of the translation-resilience implementation brief:
1. 23-key pool full-model RPD exhaustion -> reaches gemini-3.5-flash-lite within 48 attempts.
2. KeyHealth RPM pacer (4 RPM full / 12 RPM lite, in-memory only) + classified cooldowns
   (auth / RPD / RPM retryDelay & strike ladder) + TTL dead keys + bounded in-call RPM wait.
3. Rolling wave commits (wave_size=6) + abort_wave cancellation preserving Wave 1 progress.
4. Long vs short threshold (<=180 units unchanged; >180 units -> 36 items / 3 workers / 35s).
5. Planner-quota park (WAITING_CHOICE) + Wait/Cancel-only UI + Burmese/English i18n +
   auto-resume sweep + host affinity TTL + dp_resume local source reuse + auth-dead fail-fast
   + same-user 24h retry seeding (never cross-user).
6. Checkpoint content fingerprint & invalidation matrix (mtime/path/voice-slug reuse vs
   duration_budget_key / is_female / narrative_style / part_index / full_only downgrade).
7. Hot-reloadable settings registration and exact defaults.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.config.settings import Settings
from app.db.base import Base
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Job, User
from app.services import dynamic_settings as ds_mod
from app.services import key_rotation as kr
from app.services import voice_choice as vc
from app.services.i18n import load_locales, t
from app.services.recap_engine import exceptions as recap_exc
from app.services.recap_engine import recap_pipeline as pipeline_mod
from app.services.recap_engine import recap_planner as planner_mod


@pytest.fixture(autouse=True)
def _reset_planner_and_health():
    planner_mod._reset_model_rotation()
    kr.health_for("gemini").reset()
    yield
    planner_mod._reset_model_rotation()
    kr.health_for("gemini").reset()


class _FakeAI:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.attempts: list[tuple[str, str, int | None]] = []
        self.client = None
        self.text_model = ""
        self.api_key = ""

    def _enable_proxy(self):
        pass

    def _disable_proxy(self):
        pass

    def factory(self, *, api_key, http_options=None):
        ai = self
        to_ms = (http_options or {}).get("timeout")

        class _Models:
            def generate_content(self, model=None, contents=None):
                ai.attempts.append((api_key, model, to_ms))
                res = ai.behaviour(api_key, model, contents)
                if isinstance(res, BaseException):
                    raise res
                return SimpleNamespace(text=json.dumps(res) if isinstance(res, (dict, list)) else str(res))

        return SimpleNamespace(models=_Models())


def _make_23_pool() -> list[tuple[str, str]]:
    return [(f"GEMINI_IMAGE_PROJECT_{i}_KEY", f"free-key-{i:02d}") for i in range(1, 24)]


# ── 1. 23-key pool: full-model RPD exhaustion reaches 3.5-flash-lite <= 48 attempts ──


def test_1_23_key_pool_full_rpd_exhausted_reaches_lite_within_48_attempts(monkeypatch):
    monkeypatch.setattr(settings, "gemini_primary_model", "gemini-3.6-flash")
    monkeypatch.setattr(settings, "gemini_fallback_1", "gemini-3.5-flash")
    monkeypatch.setattr(settings, "gemini_fallback_2", "gemini-3.5-flash-lite")
    monkeypatch.setattr(settings, "gemini_fallback_3", "gemini-flash-lite-latest")
    monkeypatch.setattr(settings, "recap_narration_floor_mode", "degrade_stamped")
    monkeypatch.setattr(settings, "recap_gemini_max_key_probes_per_model", 8)
    monkeypatch.setenv("GEMINI_API_KEY", "sentinel")

    pool = _make_23_pool()

    def _behaviour(_key, model, _contents):
        if model in ("gemini-3.6-flash", "gemini-3.5-flash"):
            return RuntimeError("429 RESOURCE_EXHAUSTED: GenerateRequestsPerDayPerProjectPerModel")
        return {"ok": True, "served": model}

    dead_map: dict[tuple[str, str], float] = {}
    cursor = [0]
    ai = _FakeAI(_behaviour)
    planner_mod._configure_gemini_key_pool(
        ai,
        pool,
        client_factory=ai.factory,
        log=lambda _m: None,
        model_chain=["gemini-3.8-flash"],
        dead_model_keys=dead_map,
        key_cursor=cursor,
    )

    with planner_mod._planner_stage(ai, "translate"):
        out = planner_mod._gemini_json(ai, "{}", retries=1, rotation_tier="full")

    assert out == {"ok": True, "served": "gemini-3.5-flash-lite"}
    # Cold start probed at most 8 keys on each of the two full models (<= 16), then hit lite!
    full_attempts = [a for a in ai.attempts if a[1] in ("gemini-3.6-flash", "gemini-3.5-flash")]
    assert len(full_attempts) == 16
    assert len(ai.attempts) == 17
    assert len(ai.attempts) <= planner_mod.GEMINI_JSON_MAX_HTTP_ATTEMPTS
    assert planner_mod.GEMINI_JSON_MAX_HTTP_ATTEMPTS == 48

    # Now mark ALL 23 keys of both full models RPD-exhausted in KeyHealth ->
    # next call skips BOTH full models in 0 HTTP attempts and lands on lite on attempt #1!
    kh = kr.health_for("gemini")
    for _lbl, k in pool:
        kh.mark_failure(k, model="gemini-3.6-flash", failure_kind="rpd")
        kh.mark_failure(k, model="gemini-3.5-flash", failure_kind="rpd")
    ai.attempts.clear()
    with planner_mod._planner_stage(ai, "translate"):
        out2 = planner_mod._gemini_json(ai, "{}", retries=1, rotation_tier="full")
    assert out2 == {"ok": True, "served": "gemini-3.5-flash-lite"}
    assert len(ai.attempts) == 1
    assert ai.attempts[0][1] == "gemini-3.5-flash-lite"


# ── 2. RPM pacer + classified cooldowns + TTL dead keys + bounded in-call RPM wait ──


def test_2a_key_health_rpm_pacer_in_memory_only_and_classified_cooldowns():
    now = [1_765_000_000.0]
    kh = kr.KeyHealth(clock=lambda: now[0])

    # RPM cap constants (20% headroom under 5 RPM full / 15 RPM lite)
    assert kr.rpm_cap_for_model("gemini-3.6-flash") == 4
    assert kr.rpm_cap_for_model("gemini-3.5-flash") == 4
    assert kr.rpm_cap_for_model("gemini-3.8-flash") == 4
    assert kr.rpm_cap_for_model("gemini-3.5-flash-lite") == 12
    assert kr.rpm_cap_for_model("gemini-flash-lite-latest") == 12
    assert kr.rpm_cap_for_model("unknown-future-model") == 4

    # 4 dispatches allowed in 60s window; 5th requires waiting until oldest exits 60s
    for i in range(4):
        assert kh.acquire_or_wait_seconds("gemini-3.6-flash", "k1") == 0.0
        kh.record_dispatch("gemini-3.6-flash", "k1")
        now[0] += 5.0
    wait_s = kh.acquire_or_wait_seconds("gemini-3.6-flash", "k1")
    assert 39.0 <= wait_s <= 41.0  # oldest was at t=0, now is t=20 -> 40s left

    # Strictly in-memory: snapshot_state NEVER contains RPM timestamps
    snap = kh.snapshot_state()
    assert "rpm" not in json.dumps(snap).lower()

    # After 40.5s, window reopens
    now[0] += 40.5
    assert kh.acquire_or_wait_seconds("gemini-3.6-flash", "k1") == 0.0

    # Classified failures:
    # (a) Auth 401 -> key-wide 1800s cooldown + is_auth_dead
    ttl_auth = kh.mark_failure("k_auth", model="gemini-3.6-flash", error=RuntimeError("401 API_KEY_INVALID"))
    assert ttl_auth == 1800.0
    assert kh.is_auth_dead("k_auth") is True
    assert kh.in_cooldown("k_auth", model="gemini-3.5-flash-lite") is True

    # (b) RPD -> Pacific midnight (min 1800s) + is_rpd_dead scoped to model
    ttl_rpd = kh.mark_failure(
        "k_rpd",
        model="gemini-3.6-flash",
        error=RuntimeError("429 RESOURCE_EXHAUSTED: RequestsPerDay quota exceeded"),
    )
    assert ttl_rpd >= 1800.0
    assert kh.is_rpd_dead("k_rpd", "gemini-3.6-flash") is True
    assert kh.is_rpd_dead("k_rpd", "gemini-3.5-flash-lite") is False

    # (c) Daily usage reaching MODEL_DAILY_CAPS triggers RPD exhaustion automatically
    for _ in range(20):
        kh.record_usage("k_used", "gemini-3.6-flash")
    assert kh.is_rpd_dead("k_used", "gemini-3.6-flash") is True
    assert kh.acquire_or_wait_seconds("gemini-3.6-flash", "k_used") >= 1800.0

    # (d) RPM 429 honors Google retryDelay, else escalates 25-30s -> 65s -> 300s -> 1800s
    ttl_hint = kh.mark_failure(
        "k_hint",
        model="gemini-3.6-flash",
        error=RuntimeError('429 RESOURCE_EXHAUSTED {"retryDelay": "42s"}'),
    )
    assert ttl_hint == 42.0

    s1 = kh.mark_failure("k_rpm", model="gemini-3.6-flash", error=RuntimeError("429 RESOURCE_EXHAUSTED"))
    assert 25.0 <= s1 <= 30.0
    s2 = kh.mark_failure("k_rpm", model="gemini-3.6-flash", error=RuntimeError("429 RESOURCE_EXHAUSTED"))
    assert s2 == 65.0
    s3 = kh.mark_failure("k_rpm", model="gemini-3.6-flash", error=RuntimeError("429 RESOURCE_EXHAUSTED"))
    assert s3 == 300.0
    s4 = kh.mark_failure("k_rpm", model="gemini-3.6-flash", error=RuntimeError("429 RESOURCE_EXHAUSTED"))
    assert s4 == 1800.0

    # has_ready_capacity respects auth/RPD/cooldown
    assert kh.has_ready_capacity(["gemini-3.6-flash"], keys=["k_auth", "k_rpd", "k_used"]) is False
    assert kh.has_ready_capacity(["gemini-3.5-flash-lite"], keys=["k_auth", "k_rpd"]) is True


def test_2b_rpm_pacer_spreads_23_keys_and_recovers_after_ttl_without_consuming_validation_retry(monkeypatch):
    now = [1_765_000_000.0]
    kh = kr.health_for("gemini")
    monkeypatch.setattr(kh, "_clock", lambda: now[0])
    monkeypatch.setattr(settings, "gemini_primary_model", "gemini-3.6-flash")
    monkeypatch.setattr(settings, "gemini_fallback_1", "gemini-3.5-flash")
    monkeypatch.setattr(settings, "gemini_fallback_2", "gemini-3.5-flash-lite")
    monkeypatch.setattr(settings, "gemini_fallback_3", "gemini-flash-lite-latest")
    monkeypatch.setattr(settings, "recap_narration_floor_mode", "full_only")
    monkeypatch.setattr(settings, "recap_gemini_rpm_wait_max_seconds", 70)
    monkeypatch.setenv("GEMINI_API_KEY", "sentinel")

    pool = _make_23_pool()
    dead_map: dict[tuple[str, str], float] = {}
    cursor = [0]

    # Part A: 23 calls spread across all 23 keys (not stuck on 5 fixed stride keys)
    ai_spread = _FakeAI(lambda _k, _m, _c: {"ok": True})
    planner_mod._configure_gemini_key_pool(
        ai_spread,
        pool,
        client_factory=ai_spread.factory,
        log=lambda _m: None,
        model_chain=["gemini-3.8-flash"],
        dead_model_keys=dead_map,
        key_cursor=cursor,
    )
    for _ in range(23):
        with planner_mod._planner_stage(ai_spread, "translate"):
            planner_mod._gemini_json(ai_spread, "{}", retries=1, rotation_tier="full")
    used_keys = {k for k, _m, _to in ai_spread.attempts}
    assert len(used_keys) == 23

    # Part B: All keys temporarily hit 12s RPM 429 -> bounded in-call RPM wait advances clock
    # and recovers on the EXACT same logical call with retries=1 (no validation retry consumed!).
    kh.reset()
    dead_map.clear()
    slept: list[float] = []

    def _fake_sleep(dt: float):
        slept.append(dt)
        now[0] += dt

    monkeypatch.setattr(planner_mod.time, "sleep", _fake_sleep)
    start_t = now[0]

    def _rpm_then_ok(_k, _m, _c):
        if now[0] < start_t + 10.0:
            return RuntimeError('429 RESOURCE_EXHAUSTED {"retryDelay": "12s"}')
        return {"ok": True, "recovered": True}

    ai_wait = _FakeAI(_rpm_then_ok)
    planner_mod._configure_gemini_key_pool(
        ai_wait,
        pool,
        client_factory=ai_wait.factory,
        log=lambda _m: None,
        model_chain=["gemini-3.8-flash"],
        dead_model_keys=dead_map,
        key_cursor=cursor,
    )
    # Pre-cool all keys for 12s so soonest RPM wait = 12s <= 70s
    for _lbl, k in pool:
        for m in ("gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.8-flash"):
            kh.mark_failure(k, model=m, error=RuntimeError('429 RESOURCE_EXHAUSTED {"retryDelay": "12s"}'))
            dead_map[(m, k)] = now[0] + 12.0

    with planner_mod._planner_stage(ai_wait, "translate"):
        res = planner_mod._gemini_json(ai_wait, "{}", retries=1, rotation_tier="full")
    assert res == {"ok": True, "recovered": True}
    assert sum(slept) >= 12.0
    # Key recovered cleanly after TTL expiry — no permanent poisoning!
    assert any(not kh.in_cooldown(k, model="gemini-3.6-flash") for _lbl, k in pool)


# ── 3. Rolling wave commits + abort_wave cancellation ──


def test_3_rolling_wave_commits_preserve_wave1_and_cancel_wave2(monkeypatch):
    units = [
        {"id": i + 1, "timestamp": f"00:00:{i:02d},000 --> 00:00:{i+1:02d},000", "source_text": f"Line {i+1}"}
        for i in range(10)
    ]
    batches = [[u] for u in units]
    unit_index = {int(u["id"]): i for i, u in enumerate(units)}
    commits: list[int] = []
    started_batches: list[int] = []
    started_lock = threading.Lock()

    def _fake_translate(
        ai, *, source_title, story_context, previous_context, current, next_context,
        log, narrative_style="narrator", is_female=False, previous_context_is_source=False, **_kw
    ):
        uid = int(current[0]["id"])
        with started_lock:
            started_batches.append(uid)
        if uid == 7:
            raise planner_mod.GeminiKeyPoolExhaustedError(
                "quota exhausted at batch 7", stage="translate", quota_recoverable=True
            )
        if uid >= 8:
            time.sleep(0.05)
        return [{**current[0], "translation": f"မြန်မာ ဘာသာပြန် {uid}"}]

    monkeypatch.setattr(planner_mod, "translate_batch", _fake_translate)

    with pytest.raises(planner_mod.GeminiKeyPoolExhaustedError) as excinfo:
        planner_mod.translate_batches_in_parallel(
            ai=SimpleNamespace(),
            worker_ai_factory=lambda idx: SimpleNamespace(idx=idx),
            batches=batches,
            pending=list(range(len(batches))),
            units=units,
            unit_index=unit_index,
            initial_translated=[],
            story_context={},
            source_title="Film",
            log=lambda _m: None,
            should_stop=lambda: False,
            context_overlap=2,
            lookahead=2,
            translation_audit=False,
            narrative_style="narrator",
            is_female=False,
            max_workers=2,
            on_commit=lambda rows: commits.append(len(rows)),
            wave_size=6,
        )

    # All 6 batches of Wave 1 were committed BEFORE Wave 2 even started!
    assert commits == [1, 2, 3, 4, 5, 6]
    assert excinfo.value.completed_units == 6
    assert excinfo.value.total_units == 10
    assert excinfo.value.quota_recoverable is True
    assert "Saved progress: 6/10" in str(excinfo.value)
    # Wave 2 had 4 batches (7, 8, 9, 10) with 2 workers: batch 7 aborted immediately so
    # at least the queued tail batch (10) was cancelled before running!
    assert 10 not in started_batches


# ── 4. Long vs short adaptation threshold ──


def test_4_long_vs_short_adaptation_and_stage_timeouts(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "recap_long_unit_threshold", 180)
    monkeypatch.setattr(settings, "recap_long_batch_max_items", 36)
    monkeypatch.setattr(settings, "recap_long_translate_workers", 3)
    monkeypatch.setattr(settings, "recap_long_translate_timeout_seconds", 35)
    monkeypatch.setattr(settings, "recap_translate_timeout_seconds", 28)

    # Stage timeout applies 28s for <=28 items and 35s ONLY for >28 items (clamped [20, 60])
    assert planner_mod._get_stage_timeout_seconds("translate", batch_size=28) == 28
    assert planner_mod._get_stage_timeout_seconds("translate", batch_size=36) == 35
    monkeypatch.setattr(settings, "recap_long_translate_timeout_seconds", 99)
    assert planner_mod._get_stage_timeout_seconds("translate", batch_size=36) == 60
    monkeypatch.setattr(settings, "recap_long_translate_timeout_seconds", 10)
    assert planner_mod._get_stage_timeout_seconds("translate", batch_size=36) == 20
    monkeypatch.setattr(settings, "recap_long_translate_timeout_seconds", 35)

    def _run_build_capture(unit_count: int) -> dict:
        job_dir = tmp_path / f"job_{unit_count}"
        job_dir.mkdir(parents=True, exist_ok=True)
        src = tmp_path / f"src_{unit_count}.mp4"
        src.write_bytes(b"FAKEVIDEO" * 50)
        runtime_root = Path(planner_mod.__file__).resolve().parent

        captured: dict = {}

        def _fake_parallel(**kw):
            captured["batch_sizes"] = [len(b) for b in kw["batches"]]
            captured["max_workers"] = kw["max_workers"]
            captured["p2_override"] = kw.get("phase2_workers_override")
            return [
                {**u, "translation": f"မြန်မာ ဘာသာပြန် {u['id']}"}
                for u in kw["units"]
            ]

        fake_units = [
            {
                "id": i + 1,
                "source_transcript_id": i + 1,
                "source_transcript_ids": [i + 1],
                "speech_start": float(i * 3),
                "speech_end": float(i * 3 + 2.5),
                "timestamp": f"00:00:{i:02d}.000 --> 00:00:{i+1:02d}.000",
                "source_text": f"Short line number {i + 1}.",
            }
            for i in range(unit_count)
        ]

        class _FakeWhisperMod:
            class WhisperTimestampService:
                def __init__(self, **_kw): pass
                def transcribe(self, _path, _dur):
                    return {
                        "language": "en",
                        "text": " ".join(u["source_text"] for u in fake_units),
                        "segments": [
                            {"id": u["id"], "start": u["speech_start"], "end": u["speech_end"], "text": u["source_text"]}
                            for u in fake_units
                        ],
                    }

        class _FakeAIMod:
            class genai:
                @staticmethod
                def Client(**_kw):
                    return SimpleNamespace(models=SimpleNamespace(generate_content=lambda **_k: SimpleNamespace(text='{}')))
            class AIService:
                def __init__(self, api_key="", text_model=""):
                    self.api_key = api_key
                    self.text_model = text_model
                    self.client = None
                def _enable_proxy(self): pass
                def _disable_proxy(self): pass

        monkeypatch.setattr(planner_mod, "_probe_video_duration", lambda *_a: float(unit_count * 3 + 5))
        monkeypatch.setattr(planner_mod, "_probe_audio_duration", lambda *_a: float(unit_count * 3 + 5))
        monkeypatch.setattr(planner_mod, "_prepare_whisper_audio", lambda *_a: src)
        monkeypatch.setattr(planner_mod, "_load_module", lambda name, _p: _FakeWhisperMod if "whisper" in name else _FakeAIMod)
        monkeypatch.setattr(planner_mod, "atomicize_timestamp_segments", lambda *_a, **_kw: [dict(u) for u in fake_units])
        monkeypatch.setattr(planner_mod, "_filter_local_whisper_artifact_units", lambda u, *_a, **_kw: u)
        monkeypatch.setattr(planner_mod, "build_story_context", lambda *_a, **_kw: {"characters": []})
        monkeypatch.setattr(planner_mod, "translate_batches_in_parallel", _fake_parallel)
        monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")

        builder = planner_mod.RecapPlanBuilder(
            runtime_root=str(runtime_root),
            ffprobe_path="ffprobe",
            log=lambda _m: None,
            progress=lambda _c, _t, _l: None,
            should_stop=lambda: False,
        )
        builder.build(source=src, job_dir=job_dir, source_title="Test", reuse=False)
        return captured

    short_cap = _run_build_capture(60)
    assert max(short_cap["batch_sizes"]) == 28
    assert short_cap["max_workers"] == 5

    long_cap = _run_build_capture(200)
    assert max(long_cap["batch_sizes"]) == 36
    assert long_cap["max_workers"] == 3
    assert long_cap["p2_override"] <= 2


# ── 5. Park & auto-resume + dp_resume file reuse + auth fail-fast + retry seeding ──


@pytest.mark.asyncio
async def test_5_planner_quota_park_resume_ui_and_auth_fail_fast(monkeypatch, tmp_path):
    load_locales()
    from app.db import session as db_sess_mod
    from app.services import downloader as downloader_mod
    from app.services.billing import BILLING_MODE_CREDIT_PLUS_VOICE, reserve_for_job
    from app.services.ledger import (
        get_minute_balance,
        get_or_create_user,
    )
    from app.webapp import api as api_mod

    # 5a. Pipeline converts recoverable GeminiKeyPoolExhaustedError -> RecapParkRequested(planner_quota)
    src_mp4 = tmp_path / "film.mp4"
    src_mp4.write_bytes(b"MP4DATA" * 64)
    monkeypatch.setattr(settings, "recap_planner_quota_park_enabled", True)

    def _raise_recoverable(self, **_kw):
        raise planner_mod.GeminiKeyPoolExhaustedError(
            "all keys exhausted",
            completed_units=28,
            total_units=1166,
            stage="translate",
            quota_recoverable=True,
        )

    monkeypatch.setattr(pipeline_mod.RecapPlanBuilder, "build", _raise_recoverable)
    with pytest.raises(recap_exc.RecapParkRequested) as park_exc:
        pipeline_mod.build_recap_script_plan(src_mp4, job_dir=tmp_path / "ws")
    assert park_exc.value.reason_tag == "planner_quota"
    assert park_exc.value.completed_units == 28
    assert park_exc.value.total_units == 1166
    assert park_exc.value.source_path == str(src_mp4.resolve())

    # 5b. Auth-only non-recoverable error does NOT park — propagates as GeminiKeyPoolExhaustedError
    def _raise_auth_dead(self, **_kw):
        raise planner_mod.GeminiKeyPoolExhaustedError(
            "all keys 401 invalid",
            completed_units=0,
            total_units=100,
            stage="translate",
            quota_recoverable=False,
        )

    monkeypatch.setattr(pipeline_mod.RecapPlanBuilder, "build", _raise_auth_dead)
    with pytest.raises(planner_mod.GeminiKeyPoolExhaustedError):
        pipeline_mod.build_recap_script_plan(src_mp4, job_dir=tmp_path / "ws2")

    # 5c. Prompt UI: Wait + Cancel ONLY (no voice-choice buttons), Burmese & English copy present
    pq_state = vc.new_choice_state(
        vc.KIND_RECAP,
        completed_units=28,
        total_units=1166,
        needed_gpu_s=0.0,
        worker_host="host-a",
        park_reason=vc.PARK_REASON_PLANNER_QUOTA,
        source_path=str(src_mp4),
    )
    kb = vc.build_choice_keyboard("rc_pq_1", vc.KIND_RECAP, "my", state=pq_state)
    callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert callbacks == ["dp:wait:rc_pq_1", "dp:cancel:rc_pq_1"]
    assert all("edgeall" not in c and "localvoice" not in c for c in callbacks)

    my_prompt = vc.choice_prompt_text(vc.KIND_RECAP, "my", state=pq_state)
    en_prompt = vc.choice_prompt_text(vc.KIND_RECAP, "en", state=pq_state)
    assert "28/1166" in my_prompt and "dp_prompt_recap_planner_quota" not in my_prompt
    assert "28/1166" in en_prompt and "dp_prompt_recap_planner_quota" not in en_prompt
    assert t("dp_parked_label_planner", "my") != "dp_parked_label_planner"
    assert t("dp_parked_label_planner", "en") != "dp_parked_label_planner"

    meta = api_mod._serialize_voice_choice_meta(pq_state, "my")
    assert meta["can_edge_all"] is False
    assert meta["can_local_voice"] is False

    # 5d. Host affinity stays active past 15 minutes for planner_quota parks (up to 24h TTL)
    pq_state_old = dict(pq_state)
    pq_state_old["parked_at"] = time.time() - (2 * 3600)  # 2h ago (> 15m, < 24h)
    assert vc.is_host_affinity_blocked(pq_state_old, candidate_host="host-b") is True
    assert vc.is_host_affinity_blocked(pq_state_old, candidate_host="host-a") is False

    # 5e. Full DB integration: _execute_recap_job parks -> sweep auto-resumes -> dp_resume skips yt-dlp
    db_file = tmp_path / "resilience.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_sess_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(settings, "storage_root", tmp_path / "storage")
    monkeypatch.setattr(settings, "bot_token", "")

    uid = 990101
    jid = "rc_pq_e2e_1"
    job_dir = settings.storage_root / "recap_output" / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    saved_mp4 = job_dir / "downloaded_film.mp4"
    saved_mp4.write_bytes(b"VIDEO_BYTES" * 128)
    ws_dir = job_dir / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "timestamp_translations.json").write_text(
        json.dumps({"completed": 28, "total": 1166, "items": []}), encoding="utf-8"
    )

    async with maker() as s:
        user, _ = await get_or_create_user(s, telegram_id=uid)
        user.account_category = AccountCategory.PURCHASED.value
        user.language_code = "my"
        user.recap_credits = 5
        bal = await get_minute_balance(s, uid)
        bal.purchased_seconds = 600
        await s.flush()
        await reserve_for_job(
            s, uid, jid,
            job_type=JobType.RECAP.value,
            billing_mode=BILLING_MODE_CREDIT_PLUS_VOICE,
            reserve_recap_seconds=60,
            reserve_voice_seconds=60,
            note="Recap submit",
        )
        s.add(
            Job(
                id=jid, user_id=uid, chat_id=uid,
                status=JobStatus.RUNNING.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                preset_voice="komin",
                input_text="Long Film",
                source_audio_path="https://www.youtube.com/watch?v=resilience123",
                recap_config=json.dumps({"billing_mode": BILLING_MODE_CREDIT_PLUS_VOICE}),
            )
        )
        await s.commit()

    class _ParkingDownloader:
        def generate_recap_video(self, *args, **kw):
            raise recap_exc.RecapParkRequested(
                "quota exhausted",
                completed_units=28,
                total_units=1166,
                reason_tag="planner_quota",
                source_path=str(saved_mp4),
            )

    monkeypatch.setattr(downloader_mod, "MediaDownloader", _ParkingDownloader)
    from app.services import url_safety as url_safety_mod
    monkeypatch.setattr(url_safety_mod, "validate_public_url", lambda u: u)
    monkeypatch.setattr(downloader_mod, "unshorten_url", lambda u: u)

    entry = {
        "id": jid, "user_id": uid, "title": "Long Film",
        "url": "https://www.youtube.com/watch?v=resilience123",
        "status": "QUEUED", "progress_percent": 0, "progress_step": "0/4",
        "progress_label": "queued", "error_message": None,
        "billing_mode": BILLING_MODE_CREDIT_PLUS_VOICE,
        "credit_deducted": True, "credits_charged": 1.0,
        "recap_seconds_held": 60, "voice_seconds_held": 60,
    }
    api_mod.RECAP_JOBS_REGISTRY[jid] = entry
    req = api_mod.RecapConfigRequest(
        url="https://www.youtube.com/watch?v=resilience123",
        tts_engine="edge",
    )
    await api_mod._run_recap_background_job(
        jid, req, uid, uid, is_vip=True, credit_deducted=True, phase="full"
    )

    assert entry["status"] == "WAITING_CHOICE"
    assert saved_mp4.is_file()  # Media NOT stripped for parked job!
    assert (ws_dir / "timestamp_translations.json").is_file()
    async with maker() as s:
        row = await s.get(Job, jid)
        assert row.status == JobStatus.WAITING_CHOICE.value
        st = vc.parse_choice_state(row.voice_choice_state)
        assert st["park_reason"] == "planner_quota"
        assert st["completed_units"] == 28
        assert st["total_units"] == 1166
        assert st["source_path"] == str(saved_mp4)

    # Sweep stays parked while capacity unavailable, then auto-resumes when capacity returns
    monkeypatch.setattr(vc, "planner_quota_capacity_available", lambda: False)
    res_wait = await vc.sweep_parked_jobs(bot=None)
    assert res_wait["resumed"] == 0 and res_wait["still_parked"] == 1

    monkeypatch.setattr(vc, "planner_quota_capacity_available", lambda: True)
    res_go = await vc.sweep_parked_jobs(bot=None)
    assert res_go["resumed"] == 1
    async with maker() as s:
        row2 = await s.get(Job, jid)
        assert row2.status == JobStatus.QUEUED.value

    # dp_resume=True reuses saved_mp4 directly and NEVER calls yt-dlp on the HTTP URL!
    received_sources: list[str] = []

    class _ResumeSpyDownloader:
        def generate_recap_video(self, *args, **kw):
            received_sources.append(str(kw.get("url_or_path") or (args[0] if args else "")))
            raise RuntimeError("stop-after-spy")

    monkeypatch.setattr(downloader_mod, "MediaDownloader", _ResumeSpyDownloader)
    entry["status"] = "QUEUED"
    await api_mod._run_recap_background_job(
        jid, req, uid, uid, is_vip=True, credit_deducted=True, phase="full", dp_resume=True
    )
    assert received_sources == [str(saved_mp4.resolve())]

    # 5f. Same-user 24h retry seeding copies checkpoints for same user, NEVER cross-user
    prior_id = "rc_prior_failed"
    prior_ws = settings.storage_root / "recap_output" / prior_id / "workspace"
    prior_ws.mkdir(parents=True, exist_ok=True)
    (prior_ws / "whisper_transcript.json").write_text('{"text":"hi"}', encoding="utf-8")
    (prior_ws / "timestamp_translations.json").write_text(
        json.dumps({"completed": 28, "source_content_hash": "hash_abc"}), encoding="utf-8"
    )
    async with maker() as s:
        s.add(
            Job(
                id=prior_id, user_id=uid, chat_id=uid,
                status=JobStatus.FAILED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                source_audio_path="https://www.youtube.com/watch?v=same_video",
                created_at=datetime.now(timezone.utc) - timedelta(hours=1),
            )
        )
        await s.commit()

    other_dir = settings.storage_root / "recap_output" / "rc_other_user"
    seeded_other = await api_mod._seed_same_user_retry_checkpoints(
        user_id=uid + 1, job_id="rc_other_user", job_dir=other_dir,
        canonical_source_url="https://www.youtube.com/watch?v=same_video",
        source_content_hash="hash_abc",
    )
    assert seeded_other == 0

    same_dir = settings.storage_root / "recap_output" / "rc_same_user_retry"
    seeded_same = await api_mod._seed_same_user_retry_checkpoints(
        user_id=uid, job_id="rc_same_user_retry", job_dir=same_dir,
        canonical_source_url="https://www.youtube.com/watch?v=same_video",
        source_content_hash="hash_abc",
    )
    assert seeded_same == 2
    assert (same_dir / "workspace" / "whisper_transcript.json").is_file()
    assert (same_dir / "workspace" / "timestamp_translations.json").is_file()

    # 5g. Widened GeminiKeyPoolExhaustedError catch uses localized planner congestion copy (not generic)
    jid_fail = "rc_fail_msg"
    async with maker() as s:
        s.add(
            Job(
                id=jid_fail, user_id=uid, chat_id=uid,
                status=JobStatus.RUNNING.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                source_audio_path="https://www.youtube.com/watch?v=fail_copy",
            )
        )
        await s.commit()

    class _AuthDeadDownloader:
        def generate_recap_video(self, *args, **kw):
            raise planner_mod.GeminiKeyPoolExhaustedError("401 dead", quota_recoverable=False)

    monkeypatch.setattr(downloader_mod, "MediaDownloader", _AuthDeadDownloader)
    entry_f = {
        "id": jid_fail, "user_id": uid, "title": "Fail Copy",
        "url": "https://www.youtube.com/watch?v=fail_copy",
        "status": "QUEUED", "progress_percent": 0, "progress_step": "0/4",
        "progress_label": "queued", "error_message": None,
        "credit_deducted": False, "credits_charged": 0,
    }
    api_mod.RECAP_JOBS_REGISTRY[jid_fail] = entry_f
    await api_mod._run_recap_background_job(
        jid_fail,
        api_mod.RecapConfigRequest(url="https://www.youtube.com/watch?v=fail_copy", tts_engine="edge"),
        uid, uid, is_vip=True, credit_deducted=False, phase="full",
    )
    assert entry_f["status"] == "FAILED"
    assert entry_f["error_message"] == t("recap_failure_reason_planner_congestion", "my")

    await engine.dispose()


# ── 6. Content fingerprint & checkpoint invalidation matrix ──


def test_6_checkpoint_content_fingerprint_and_invalidation_matrix(monkeypatch, tmp_path):
    # 6a. Sampled content fingerprint survives path move AND mtime_ns change
    f1 = tmp_path / "dir_a" / "video.mp4"
    f1.parent.mkdir(parents=True, exist_ok=True)
    payload = b"HEADER" + (b"0123456789ABCDEF" * 200_000) + b"FOOTER"
    f1.write_bytes(payload)

    f2 = tmp_path / "dir_b" / "renamed_copy.mp4"
    f2.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(f1, f2)
    os.utime(f2, (f2.stat().st_atime, f2.stat().st_mtime + 1234))

    assert planner_mod._source_content_hash(f1) == planner_mod._source_content_hash(f2)
    assert planner_mod._source_fingerprint_for_mode(f1, "modeX") == planner_mod._source_fingerprint_for_mode(f2, "modeX")
    # Legacy stat fp differs (proving the old fingerprint would have invalidated!)
    assert planner_mod._legacy_source_fingerprint_for_mode(f1, "modeX") != planner_mod._legacy_source_fingerprint_for_mode(f2, "modeX")

    # 6b. End-to-end invalidation matrix through RecapPlanBuilder.build()
    runtime_root = Path(planner_mod.__file__).resolve().parent
    fake_units = [
        {
            "id": i + 1,
            "source_transcript_id": i + 1,
            "source_transcript_ids": [i + 1],
            "speech_start": float(i * 4),
            "speech_end": float(i * 4 + 3.5),
            "timestamp": f"00:00:{i*4:02d}.000 --> 00:00:{i*4+3:02d}.500",
            "source_text": f"Scene line {i + 1}.",
        }
        for i in range(4)
    ]

    class _FakeWhisperMod:
        class WhisperTimestampService:
            def __init__(self, **_kw): pass
            def transcribe(self, _path, _dur):
                return {
                    "language": "en",
                    "text": " ".join(u["source_text"] for u in fake_units),
                    "segments": [
                        {"id": u["id"], "start": u["speech_start"], "end": u["speech_end"], "text": u["source_text"]}
                        for u in fake_units
                    ],
                }

    class _FakeAIMod:
        class genai:
            @staticmethod
            def Client(**_kw):
                return SimpleNamespace(models=SimpleNamespace(generate_content=lambda **_k: SimpleNamespace(text='{}')))
        class AIService:
            def __init__(self, api_key="", text_model=""):
                self.api_key = api_key
                self.text_model = text_model
                self.client = None
            def _enable_proxy(self): pass
            def _disable_proxy(self): pass

    translate_calls = {"n": 0}

    def _fake_translate_batch(ai, *, current, **_kw):
        translate_calls["n"] += 1
        tel = getattr(ai, "_recap_telemetry", None)
        if tel is not None:
            tel.record_call("translate", "gemini-3.5-flash-lite")  # degraded lite call
        return [{**u, "translation": f"မြန်မာ ဘာသာပြန် {u['id']}"} for u in current]

    monkeypatch.setattr(planner_mod, "_probe_video_duration", lambda *_a: 20.0)
    monkeypatch.setattr(planner_mod, "_probe_audio_duration", lambda *_a: 20.0)
    monkeypatch.setattr(planner_mod, "_prepare_whisper_audio", lambda *_a: f1)
    monkeypatch.setattr(planner_mod, "_load_module", lambda name, _p: _FakeWhisperMod if "whisper" in name else _FakeAIMod)
    monkeypatch.setattr(planner_mod, "atomicize_timestamp_segments", lambda *_a, **_kw: [dict(u) for u in fake_units])
    monkeypatch.setattr(planner_mod, "_filter_local_whisper_artifact_units", lambda u, *_a, **_kw: u)
    monkeypatch.setattr(planner_mod, "build_story_context", lambda *_a, **_kw: {"characters": []})
    monkeypatch.setattr(planner_mod, "translate_batch", _fake_translate_batch)
    monkeypatch.setattr(planner_mod, "_finalize_batch_translation", lambda _ai, rows, **_kw: rows)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setattr(settings, "recap_narration_floor_mode", "degrade_stamped")

    ws = tmp_path / "matrix_ws"

    def _build(source_p: Path, **kw):
        # Remove smart_sync_plan.json so we specifically exercise timestamp_translations.json reuse!
        (ws / "smart_sync_plan.json").unlink(missing_ok=True)
        b = planner_mod.RecapPlanBuilder(
            runtime_root=str(runtime_root),
            ffprobe_path="ffprobe",
            log=lambda _m: None,
            progress=lambda _c, _t, _l: None,
            should_stop=lambda: False,
            translate_workers=1,
            translation_audit=False,
            **kw,
        )
        b.build(source=source_p, job_dir=ws, source_title="My Film", reuse=True)

    # Initial build translates once (stamping contains_degraded_units=True under degrade_stamped)
    _build(f1, narrative_style="narrator", is_female=False, voice_speed="+12%", part_index=1, total_parts=1)
    assert translate_calls["n"] == 1

    # Re-run on MOVED + mtime-changed copy f2 with same params -> 100% REUSED (0 translate calls!)
    _build(f2, narrative_style="narrator", is_female=False, voice_speed="+12%", part_index=1, total_parts=1)
    assert translate_calls["n"] == 1

    # Invalidate on duration_budget_key (voice_speed changed)
    _build(f2, narrative_style="narrator", is_female=False, voice_speed="+25%", part_index=1, total_parts=1)
    assert translate_calls["n"] == 2

    # Restore +12% baseline
    _build(f2, narrative_style="narrator", is_female=False, voice_speed="+12%", part_index=1, total_parts=1)
    assert translate_calls["n"] == 3

    # Invalidate on is_female change
    _build(f2, narrative_style="narrator", is_female=True, voice_speed="+12%", part_index=1, total_parts=1)
    assert translate_calls["n"] == 4

    # Invalidate on narrative_style change
    _build(f2, narrative_style="dramatic", is_female=True, voice_speed="+12%", part_index=1, total_parts=1)
    assert translate_calls["n"] == 5

    # Invalidate on part_index change
    _build(f2, narrative_style="dramatic", is_female=True, voice_speed="+12%", part_index=2, total_parts=2)
    assert translate_calls["n"] == 6

    # Invalidate when switching degrade_stamped -> full_only over saved degraded units!
    monkeypatch.setattr(settings, "recap_narration_floor_mode", "full_only")
    _build(f2, narrative_style="dramatic", is_female=True, voice_speed="+12%", part_index=2, total_parts=2)
    assert translate_calls["n"] == 7


# ── 7. New settings registration & defaults (§5) ──


def test_7_new_resilience_settings_registered_with_exact_defaults():
    fresh = Settings(_env_file=None)
    expected = {
        "recap_long_unit_threshold": (int, 180),
        "recap_long_batch_max_items": (int, 36),
        "recap_long_translate_workers": (int, 3),
        "recap_long_translate_timeout_seconds": (int, 35),
        "recap_planner_commit_wave_size": (int, 6),
        "recap_gemini_max_key_probes_per_model": (int, 8),
        "recap_gemini_rpm_wait_max_seconds": (int, 70),
        "recap_planner_quota_park_enabled": (bool, True),
    }
    for key, (typ, default_val) in expected.items():
        assert getattr(fresh, key) == default_val, key
        assert ds_mod.SETTING_TYPES.get(key) is typ, key
        assert key in ds_mod.DYNAMIC_SETTING_KEYS, key
        assert key in ds_mod.CONFIG_SETTING_KEYS, key
