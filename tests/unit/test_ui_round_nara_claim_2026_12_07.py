"""Regression tests for UI Round + Nara Claim Fix (2026-12-07)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import shutil
import struct
import subprocess
import wave
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app import worker as worker_mod
from app.config import settings
from app.models.enums import (
    AccountCategory,
    JobStatus,
    JobType,
    VoiceModelStatus,
    VoiceModelType,
)
from app.models.schema import Job, User, VoiceModel
from app.services import curated_voices as cv_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import queue as queue_mod
from app.webapp import api as api_mod

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"


def _write_sine_wav(dst: Path, dur_s: float = 0.6, sr: int = 24000) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    frames = int(dur_s * sr)
    raw = b"".join(
        struct.pack("<h", int(6000 * math.sin(2.0 * math.pi * 220.0 * i / sr)))
        for i in range(frames)
    )
    with wave.open(str(dst), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(raw)
    return dst


@pytest.mark.asyncio
async def test_nara_voice_clone_job_claimed_and_processed_via_standard_voxcpm_worker_filter(
    db_session, tmp_path, monkeypatch
):
    """§3 regression: QUEUED engine='nara' VOICE_CLONE jobs must be seen by
    has_queued_job_probe and claimed by claim_next_queued_job / claim_and_process_next_job
    under the standard worker loop's engine_filter='voxcpm' (without consuming HF slots)."""
    monkeypatch.setattr(settings, "storage_root", tmp_path / "storage")

    from app.services import billing as billing_mod
    from app.services import ledger as ledger_mod

    user, _ = await ledger_mod.get_or_create_user(
        db_session, telegram_id=970001, username="nara_canary_u", first_name="NaraCanary"
    )
    user.language_code = "my"
    await ledger_mod.grant_daily_free_allowance(db_session, user.id)
    model = VoiceModel(
        name="VoxCPM Cloud AI",
        slug="voxcpm-cloud-ai",
        type=VoiceModelType.SYSTEM.value,
        status=VoiceModelStatus.ACTIVE.value,
        allowed_for_free=True,
        allowed_for_purchased=True,
        is_default_free=True,
        pth_path="voxcpm",
        model_dir="cloud",
    )
    db_session.add(model)
    await db_session.flush()

    await billing_mod.reserve_for_job(
        db_session,
        user_id=user.id,
        job_id="a6f81746-nara-claim-reg",
        job_type=JobType.VOICE_CLONE.value,
        billing_mode=billing_mod.BILLING_MODE_VOICE_ONLY,
        reserve_recap_seconds=0,
        reserve_voice_seconds=8,
        note="nara claim regression reserve",
    )
    nara_job = Job(
        id="a6f81746-nara-claim-reg",
        user_id=user.id,
        chat_id=user.id,
        model_id=model.id,
        status=JobStatus.QUEUED.value,
        job_type=JobType.VOICE_CLONE.value,
        engine="nara",
        preset_voice="kobanyar",
        input_text="မင်္ဂလာပါ ကိုဗညား စမ်းသပ်ချက်။",
        seconds_estimated=8,
    )
    for idx in (1, 2):
        db_session.add(
            Job(
                id=f"vox_running_slot_{idx}",
                user_id=user.id,
                chat_id=user.id,
                model_id=model.id,
                status=JobStatus.RUNNING.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                preset_voice="komin",
                input_text="slot busy",
            )
        )
    db_session.add(nara_job)
    await db_session.commit()

    assert queue_mod.is_job_voxcpm_bound(nara_job) is False

    for allow_rc in (False, True):
        assert (
            await queue_mod.has_queued_job_probe(
                db_session, engine_filter="voxcpm", allow_recap=allow_rc
            )
            is True
        )

    def _fake_nara_gen(self_eng, text, voice, output_path=None, **_kw):
        return _write_sine_wav(Path(output_path))

    with patch(
        "app.services.recap_engine.nara_tts_engine.NaraTTSEngine.generate_channel99_voice",
        autospec=True,
        side_effect=_fake_nara_gen,
    ):
        handled = await worker_mod.claim_and_process_next_job(
            session=db_session,
            bot=None,
            engine_filter="voxcpm",
        )

    assert handled is True
    await db_session.refresh(nara_job)
    assert nara_job.status == JobStatus.SUCCESS.value
    assert nara_job.started_at is not None
    assert nara_job.result_path is not None and Path(nara_job.result_path).is_file()


def test_curated_voices_pool_dependent_flag_and_zero_forbidden_copy(monkeypatch):
    """§1.1 & §4.6: 12 pool-dependent voices vs 4 locally-served voices, zero forbidden wording."""
    monkeypatch.setattr(settings, "nara_tts_mode", "all")
    monkeypatch.setattr(settings, "nara_enabled_voices", "kobanyar,htetmyat,shoon,thazin")
    monkeypatch.setattr(settings, "nara_tier_restructure_enabled", False)

    voices = cv_mod.list_curated_voices("my", user_id=501, is_vip=False, is_admin=False, filter_nara_by_gate=True)
    assert len(voices) == 16
    local_ids = [v["id"] for v in voices if v["pool_dependent"] is False]
    pool_ids = [v["id"] for v in voices if v["pool_dependent"] is True]
    assert local_ids == ["kobanyar", "htetmyat", "shoon", "thazin"]
    assert len(pool_ids) == 12

    # Check updated/new i18n keys in messages.json and i18n.js have zero "system/free/local" or mixed language
    my_json = json.loads((ROOT / "locales/my/messages.json").read_text(encoding="utf-8"))
    en_json = json.loads((ROOT / "locales/en/messages.json").read_text(encoding="utf-8"))
    checked_keys = (
        "hk_notice_daily_cap_title",
        "hk_notice_daily_cap_body",
        "hk_notice_pool_exhausted_title",
        "hk_notice_pool_exhausted_body",
        "hk_btn_continue_local_voice",
        "hk_btn_upgrade_vip",
        "hk_btn_cancel",
        "hk_own_voice_runtime_prompt",
        "hk_local_optin_queued",
        "hk_local_optin_failed",
    )
    for k in checked_keys:
        assert k in my_json and k in en_json
        for bad_en in ("system", "free", "local", "nara", "kokoro", "tomorrow"):
            assert bad_en not in en_json[k].lower(), (k, en_json[k])
        for bad_my in ("စနစ်", "အခမဲ့", "pool", "nara", "kokoro"):
            assert bad_my not in my_json[k].lower(), (k, my_json[k])
        # English copy contains zero Myanmar codepoints
        assert not re.search(r"[က-႟]", en_json[k]), (k, en_json[k])


def test_yangon_time_formatter_python_and_js_parity():
    """§1.4: Verify all 5 Burmese period buckets, Burmese numerals, English AM/PM, and JS parity."""
    tz = ZoneInfo("Asia/Yangon")
    ref_now = datetime(2026, 12, 7, 4, 0, 0, tzinfo=tz).timestamp()

    cases = [
        # (target Yangon datetime, expected my, expected en)
        (datetime(2026, 12, 7, 8, 5, tzinfo=tz), "ဒီနေ့ မနက် ၈:၀၅", "8:05 AM today"),
        (datetime(2026, 12, 7, 12, 30, tzinfo=tz), "ဒီနေ့ နေ့လယ် ၁၂:၃၀", "12:30 PM today"),
        (datetime(2026, 12, 7, 15, 40, tzinfo=tz), "ဒီနေ့ နေ့ခင်း ၃:၄၀", "3:40 PM today"),
        (datetime(2026, 12, 7, 18, 15, tzinfo=tz), "ဒီနေ့ ညနေ ၆:၁၅", "6:15 PM today"),
        (datetime(2026, 12, 7, 22, 0, tzinfo=tz), "ဒီနေ့ ည ၁၀:၀၀", "10:00 PM today"),
        (datetime(2026, 12, 8, 0, 0, tzinfo=tz), "မနက်ဖြန် ည ၁၂:၀၀", "12:00 AM tomorrow"),
    ]
    next_mid = hf_ledger.next_yangon_midnight_utc(ref_now)
    assert next_mid == datetime(2026, 12, 8, 0, 0, tzinfo=tz).astimezone(timezone.utc)

    for dt_tgt, exp_my, exp_en in cases:
        got_my = hf_ledger.format_yangon_time_i18n(dt_tgt, now_ts=ref_now, lang="my")
        got_en = hf_ledger.format_yangon_time_i18n(dt_tgt, now_ts=ref_now, lang="en")
        assert got_my == exp_my
        assert got_en == exp_en
        assert not re.search(r"[0-9A-Za-z]", got_my)
        assert not re.search(r"[က-႟]", got_en)

    node = shutil.which("node")
    if node:
        script = f"""
const fs = require("fs"), vm = require("vm");
const i18nSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8");
const appSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "app.js"))}, "utf8");
function extractFn(name) {{
    const idx = appSrc.indexOf("function " + name + "(");
    let i = appSrc.indexOf("{{", idx), d = 0, s = null, e = false;
    for (; i < appSrc.length; i++) {{
        const c = appSrc[i];
        if (e) {{ e = false; continue; }}
        if (s) {{ if (c.charCodeAt(0) === 92) e = true; else if (c === s) s = null; continue; }}
        if (c === '"' || c === "'" || c === "`") {{ s = c; continue; }}
        if (c === "{{") d++; else if (c === "}}") {{ d--; if (d === 0) return appSrc.slice(idx, i + 1); }}
    }}
}}
const ctx = vm.createContext({{
    window: {{}},
    document: {{ documentElement: {{ lang: "my", setAttribute() {{}} }}, body: {{ classList: {{ toggle() {{}} }} }}, getElementById: () => null, querySelectorAll: () => [] }},
    localStorage: {{ getItem: () => "my", setItem() {{}} }},
    Date, Math, Number, String, Array, Object, RegExp, currentLang: "my",
}});
vm.runInContext(i18nSrc, ctx);
const nl = String.fromCharCode(10);
vm.runInContext(
    [
        "const _VCP_YANGON_OFFSET_MS = (6 * 60 + 30) * 60 * 1000;",
        'const _VCP_MY_DIGITS = ["၀","၁","၂","၃","၄","၅","၆","၇","၈","၉"];',
        ...["toBurmeseDigits", "nextYangonMidnightIso", "formatYangonTimeI18n"].map(extractFn),
    ].join(nl),
    ctx
);
const refMs = {int(ref_now * 1000)};
const out = {json.dumps([int(c[0].timestamp() * 1000) for c in cases])}.map(ms => [
    ctx.formatYangonTimeI18n(ms, "my", refMs),
    ctx.formatYangonTimeI18n(ms, "en", refMs),
]);
console.log(JSON.stringify(out));
"""
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8")
        assert proc.returncode == 0, proc.stderr
        js_pairs = json.loads(proc.stdout.strip())
        for idx, (_dt, exp_my, exp_en) in enumerate(cases):
            assert js_pairs[idx] == [exp_my, exp_en]


@pytest.mark.asyncio
async def test_picker_lock_state_a_and_state_b_and_paid_exempt(db_session, monkeypatch):
    """§1.2: State A (pool_exhausted), State B (daily_cap only under home-key gate), Paid/Admin never locked."""
    hf_ledger.reset_ledger_for_tests()
    now_ts = datetime.now(timezone.utc).timestamp()

    free_u = User(id=880101, username="free_lk", language_code="my", account_category=AccountCategory.FREE.value)
    paid_u = User(id=880102, username="paid_lk", language_code="my", account_category=AccountCategory.PURCHASED.value)
    db_session.add_all([free_u, paid_u])
    await db_session.commit()

    # 1) Exhausted pool with home-key OFF -> Free locked with State A (pool_exhausted, no reset_at_utc), Paid unlocked
    monkeypatch.setattr(settings, "hf_home_key_enabled", False)
    monkeypatch.setattr(settings, "hf_home_key_canary_user_ids", "")
    hf_ledger.save_pool_state(
        {
            "tokens": {
                hf_ledger.token_digest("tok_dry"): {
                    "status": "ok",
                    "remaining_s": 5.0,
                    "base_s": 300.0,
                    "resets_at": "",
                    "cooldown_until": "",
                    "updated_at": "",
                }
            },
            "space_gates": {"yunaisbusy/voxcpm2-9": 60},
            "in_flight_gpu_s": 0,
        },
        now_ts=now_ts,
    )
    lk_free_a = await api_mod._compute_free_voxcpm_picker_lock(db_session, free_u)
    lk_paid_a = await api_mod._compute_free_voxcpm_picker_lock(db_session, paid_u)
    assert lk_free_a == {"locked": True, "variant": "pool_exhausted", "reset_at_utc": None}
    assert lk_paid_a == {"locked": False, "variant": None, "reset_at_utc": None}

    # 2) Seed 180s used today for free_u: while home-key is OFF, State B MUST NOT activate!
    hf_ledger.save_pool_state(
        {
            "tokens": {
                hf_ledger.token_digest("tok_healthy"): {
                    "status": "ok",
                    "remaining_s": 300.0,
                    "base_s": 300.0,
                    "resets_at": "",
                    "cooldown_until": "",
                    "updated_at": "",
                }
            },
            "space_gates": {"yunaisbusy/voxcpm2-9": 60},
            "in_flight_gpu_s": 0,
        },
        now_ts=now_ts,
    )
    db_session.add(
        Job(
            id="vc_cap_used_180",
            user_id=free_u.id,
            chat_id=free_u.id,
            status=JobStatus.SUCCESS.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            preset_voice="komin",
            input_text="daily cap test",
            seconds_consumed=180,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    )
    await db_session.commit()

    lk_dark = await api_mod._compute_free_voxcpm_picker_lock(db_session, free_u)
    assert lk_dark["locked"] is False

    # 3) Enable canary for free_u -> State B activates with exact next Asia/Yangon midnight!
    monkeypatch.setattr(settings, "hf_home_key_canary_user_ids", str(free_u.id))
    monkeypatch.setattr(settings, "free_daily_voxcpm_cap_seconds", 180)
    lk_cap = await api_mod._compute_free_voxcpm_picker_lock(db_session, free_u)
    assert lk_cap["locked"] is True
    assert lk_cap["variant"] == "daily_cap"
    assert lk_cap["reset_at_utc"] == hf_ledger.next_yangon_midnight_utc().isoformat()
    hf_ledger.reset_ledger_for_tests()


@pytest.mark.skipif(shutil.which("node") is None, reason="node required")
def test_frontend_flat_picker_pool_lock_and_own_voice_interception():
    """§1.1 & §1.2 JS DOM behavior: flat 16 options (zero optgroup), 12 locked / 4 selectable,
    tapping locked reverts + flashes banner, own-voice upload opens FREE_VOXCPM_NOTICE."""
    node = shutil.which("node")
    script = f"""
const fs = require("fs"), vm = require("vm");
const i18nSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8");
const appSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "app.js"))}, "utf8");

const els = {{}};
function mkEl(id, tag = "div") {{
    const listeners = {{}};
    const el = {{
        id, tagName: tag.toUpperCase(), value: "", innerHTML: "", innerText: "", textContent: "",
        disabled: false, dataset: {{}}, children: [], options: [],
        classList: {{
            _s: new Set(["hidden"].filter(() => id.includes("banner") || id.includes("modal") || id.includes("hint"))),
            add(...c) {{ c.forEach(x => this._s.add(x)); }},
            remove(...c) {{ c.forEach(x => this._s.delete(x)); }},
            toggle(c, force) {{ if (force === undefined) {{ if (this._s.has(c)) this._s.delete(c); else this._s.add(c); }} else if (force) this._s.add(c); else this._s.delete(c); }},
            contains(c) {{ return this._s.has(c); }},
        }},
        appendChild(ch) {{
            this.children.push(ch);
            if (ch.tagName === "OPTION") this.options.push(ch);
            return ch;
        }},
        setAttribute(k, v) {{ this[k] = v; }},
        addEventListener(ev, fn) {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
        dispatch(ev, arg) {{ (listeners[ev] || []).forEach(fn => fn(arg || {{ target: el, preventDefault() {{}}, stopPropagation() {{}} }})); }},
        scrollIntoView() {{}},
    }};
    Object.defineProperty(el, "innerHTML", {{
        get() {{ return this._html || ""; }},
        set(v) {{ this._html = v; if (v === "") {{ this.children = []; this.options = []; }} }},
    }});
    return el;
}}

[
    "voice-persona-select", "recap-persona-select", "voice-pool-lock-banner", "voice-pool-lock-text",
    "btn-voice-pool-upgrade", "recap-pool-lock-banner", "recap-pool-lock-text", "btn-recap-pool-upgrade",
    "hk-voxcpm-notice-modal", "hk-notice-title", "hk-notice-body", "btn-hk-notice-local",
    "btn-hk-notice-vip", "btn-hk-notice-cancel", "curated-personas-card", "persona-picker-card",
    "ref-audio-section", "btn-submode-curated", "btn-submode-custom", "voice-own-vip-hint",
    "voice-persona-vip-hint", "btn-generate-voice", "recap-own-voice-input", "recap-own-voice-upload-btn",
].forEach(id => els[id] = mkEl(id, id.endsWith("-select") ? "select" : "div"));

const voices = [
    ...["kobanyar", "htetmyat", "shoon", "thazin"].map((id, i) => ({{
        id, name: id + " (desc)", gender: i < 2 ? "male" : "female", tier_required: "free", pool_dependent: false
    }})),
    ...["komin", "kothura", "koaung", "mahnin", "manadi", "mamay", "kozayar", "komyat", "kophone", "mayoon", "machaw", "mathiri"].map((id, i) => ({{
        id, name: id + " (desc)", gender: i < 3 ? "male" : "female", tier_required: "free", pool_dependent: true
    }})),
];

let toastCalls = 0;
const ctx = vm.createContext({{
    window: {{}},
    document: {{
        documentElement: {{ lang: "my", setAttribute() {{}} }},
        body: {{ classList: {{ toggle() {{}} }} }},
        getElementById: (id) => els[id] || null,
        querySelectorAll: () => [],
        querySelector: () => null,
        createElement: (t) => mkEl(t, t),
    }},
    localStorage: {{ getItem: () => "my", setItem() {{}} }},
    haptic() {{}},
    showStudioToast() {{ toastCalls++; }},
    switchTab() {{}},
    state: {{
        user: {{ is_vip: false, is_admin: false, persona_tier_gate_enabled: false, free_default_persona: "kobanyar" }},
        voicePoolLock: {{ locked: true, variant: "pool_exhausted", reset_at_utc: null }},
        voxcpmSubMode: "custom",
        selectedPersona: "komin",
        recapVoice: "komin",
        recapTtsEngine: "voxcpm",
        recapOwnVoiceSelected: false,
        savedCustomVoiceId: "saved_ref_1",
        curatedVoices: voices,
    }},
    JSON, Array, Map, Set, String, Number, Math, Boolean, RegExp, Object, Date,
}});
vm.runInContext(i18nSrc, ctx);
function extractFn(name) {{
    const idx = appSrc.indexOf("function " + name + "(");
    let i = appSrc.indexOf("{{", idx), d = 0, s = null, e = false;
    for (; i < appSrc.length; i++) {{
        const c = appSrc[i];
        if (e) {{ e = false; continue; }}
        if (s) {{ if (c.charCodeAt(0) === 92) e = true; else if (c === s) s = null; continue; }}
        if (c === '"' || c === "'" || c === "`") {{ s = c; continue; }}
        if (c === "{{") d++; else if (c === "}}") {{ d--; if (d === 0) return appSrc.slice(idx, i + 1); }}
    }}
}}
const fnNames = [
    "personaShortName", "toBurmeseDigits", "nextYangonMidnightIso", "formatYangonTimeI18n",
    "getActiveVoicePoolLock", "isFreeVoxcpmLocked", "isVoiceSlugPoolLocked", "getFirstUnlockedPersonaSlug",
    "getVoicePoolLockResetLabel", "getVoicePoolLockReasonText", "flashPoolLockBanner", "syncVoicePoolLockUi",
    "closeHkVoxcpmNoticeModal", "openHkVoxcpmNoticeModal", "openClientVoxcpmLockNotice",
    "formatPersonaOptionLabel", "renderCuratedVoices", "isFreePersonaSlug", "getDefaultPersonaSlug",
    "isPersonaTierGateActive", "_applyTierButtonLock", "updateVoiceTabTierGate", "updateRecapPersonaVipGate",
    "switchVoxCPMSubMode", "applySavedCustomVoiceToVoice",
];
const nl = String.fromCharCode(10);
vm.runInContext(
    [
        "const _VCP_YANGON_OFFSET_MS = (6 * 60 + 30) * 60 * 1000;",
        'const _VCP_MY_DIGITS = ["၀","၁","၂","၃","၄","၅","၆","၇","၈","၉"];',
        "let _hkNoticeOnContinueLocal = null;",
        ...fnNames.map(extractFn),
    ].join(nl),
    ctx
);

ctx.renderCuratedVoices();
const optCount = els["voice-persona-select"].options.length;
const optgroupCount = els["voice-persona-select"].children.filter(c => c.tagName === "OPTGROUP").length;
const lockedOpts = els["voice-persona-select"].options.filter(o => o.textContent.startsWith("🔒 ")).length;
const unlockedOpts = els["voice-persona-select"].options.filter(o => !o.textContent.startsWith("🔒 ")).length;
const snappedVal = els["voice-persona-select"].value;
const bannerHidden = els["voice-pool-lock-banner"].classList.contains("hidden");

// Tap locked voice -> reverts to unlocked & flashes banner
els["voice-persona-select"].value = "komin";
els["voice-persona-select"].dispatch("change");
const revertedVal = els["voice-persona-select"].value;
const bannerFlashed = els["voice-pool-lock-banner"].classList.contains("is-flashing");

// Attempt own-voice apply while locked -> opens FREE_VOXCPM_NOTICE modal; choosing local switches to curated
ctx.applySavedCustomVoiceToVoice();
const modalOpen = !els["hk-voxcpm-notice-modal"].classList.contains("hidden");
els["btn-hk-notice-local"].onclick();
const switchedToCurated = ctx.state.voxcpmSubMode === "curated";

console.log(JSON.stringify({{
    optCount, optgroupCount, lockedOpts, unlockedOpts, snappedVal,
    bannerHidden, revertedVal, bannerFlashed, toastCalls, modalOpen, switchedToCurated,
}}));
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["optCount"] == 16
    assert out["optgroupCount"] == 0
    assert out["lockedOpts"] == 12
    assert out["unlockedOpts"] == 4
    assert out["snappedVal"] == "kobanyar"
    assert out["bannerHidden"] is False
    assert out["revertedVal"] == "kobanyar"
    assert out["bannerFlashed"] is True
    assert out["toastCalls"] >= 1
    assert out["modalOpen"] is True
    assert out["switchedToCurated"] is True


@pytest.mark.asyncio
async def test_history_endpoint_includes_cancelled_within_24h_retention(db_session):
    """§2.3: GET /api/history returns SUCCESS, FAILED, and CANCELLED within 24h, excluding QUEUED/RUNNING and >24h."""
    user = User(id=990201, username="hist_cancel_u", language_code="my", account_category=AccountCategory.FREE.value)
    db_session.add(user)
    await db_session.commit()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db_session.add_all(
        [
            Job(
                id="hist_ok_1",
                user_id=user.id,
                chat_id=user.id,
                status=JobStatus.SUCCESS.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                preset_voice="kobanyar",
                input_text="ok job",
                created_at=now - timedelta(minutes=30),
            ),
            Job(
                id="hist_cancel_vc",
                user_id=user.id,
                chat_id=user.id,
                status=JobStatus.CANCELLED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="nara",
                preset_voice="shoon",
                input_text="cancelled clone",
                created_at=now - timedelta(minutes=10),
            ),
            Job(
                id="hist_cancel_rc",
                user_id=user.id,
                chat_id=user.id,
                status=JobStatus.CANCELLED.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                input_text="cancelled recap",
                recap_config=json.dumps({"config": {"url": "https://youtu.be/abc", "tts_engine": "edge"}}),
                created_at=now - timedelta(minutes=5),
            ),
            Job(
                id="hist_queued_excl",
                user_id=user.id,
                chat_id=user.id,
                status=JobStatus.QUEUED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                input_text="still queued",
                created_at=now - timedelta(minutes=2),
            ),
            Job(
                id="hist_cancel_old",
                user_id=user.id,
                chat_id=user.id,
                status=JobStatus.CANCELLED.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                input_text="older than 24h",
                created_at=now - timedelta(hours=26),
            ),
        ]
    )
    await db_session.commit()

    payload = await api_mod.get_user_history(user=user, db=db_session)
    returned_ids = [item["id"] for item in payload["history"]]
    assert "hist_cancel_rc" in returned_ids
    assert "hist_cancel_vc" in returned_ids
    assert "hist_ok_1" in returned_ids
    assert "hist_queued_excl" not in returned_ids
    assert "hist_cancel_old" not in returned_ids
    by_id = {item["id"]: item for item in payload["history"]}
    assert by_id["hist_cancel_vc"]["status"] == "CANCELLED"
    assert by_id["hist_cancel_vc"]["job_type"] == "VOICE_CLONE"
    assert by_id["hist_cancel_rc"]["status"] == "CANCELLED"
    assert by_id["hist_cancel_rc"]["job_type"] == "RECAP"
