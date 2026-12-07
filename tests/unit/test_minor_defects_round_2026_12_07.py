"""Regression tests for Minor Defects Round (2026-12-07) — Items 1 through 8."""
from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job, JobCostTelemetry, User
from app.services import group_ai_admin as gai
from app.services import key_rotation as kr
from app.services import private_ai as pai
from app.services import recap_eta
from app.webapp import api as api_mod

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
APP_JS = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
ADMIN_JS = (STATIC / "js" / "admin.js").read_text(encoding="utf-8")
I18N_JS = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")
STYLE_CSS = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
MONOLITH_SRC = (STATIC / "css" / "monolith.src.css").read_text(encoding="utf-8")
MONOLITH_CSS = (STATIC / "css" / "monolith.css").read_text(encoding="utf-8")


def _node_json(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-"],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(proc.stdout.strip())


async def _open_store(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'minor_defects.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.db.session.AsyncSessionLocal", maker)
    api_mod._RECAP_ETA_MEDIAN_CACHE.update({"at": 0.0, "seconds": None, "medians": None})
    return engine, maker


# ── Item 1: Language persists across Mini App reopen (MY & EN, zero flash) ──

def test_item1_language_persists_across_reopen_my_and_en_and_cleared_webview():
    boot_m = re.search(
        r"<script>\s*\(function\s*\(\)\s*\{([\s\S]*?)\}\)\(\);\s*</script>",
        INDEX_HTML,
    )
    assert boot_m is not None
    boot_src = boot_m.group(1)

    res = _node_json(
        f"""
const fs = require("fs");
const vm = require("vm");
const bootSrc = {json.dumps(boot_src)};
const i18nSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8");

function makeStorage(seed = {{}}) {{
  const m = new Map(Object.entries(seed));
  return {{
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
    dump: () => Object.fromEntries(m.entries()),
  }};
}}

function runBoot(storage, tgLangCode) {{
  const classes = new Set();
  const docEl = {{ lang: "", attrs: {{}}, setAttribute(k, v) {{ this.attrs[k] = String(v); }} }};
  const body = {{
    attrs: {{}},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    classList: {{ toggle(c, on) {{ on ? classes.add(c) : classes.delete(c); }} }},
  }};
  const ctx = {{
    window: {{}},
    location: {{ search: "", hash: "" }},
    URLSearchParams,
    localStorage: storage,
    document: {{
      documentElement: docEl,
      body,
      addEventListener() {{}},
      getElementById: () => null,
      querySelectorAll: () => [],
    }},
    Telegram: {{ WebApp: {{ initDataUnsafe: {{ user: {{ id: 42, language_code: tgLangCode }} }} }} }},
  }};
  ctx.window = ctx;
  ctx.window.Telegram = ctx.Telegram;
  ctx.window.location = ctx.location;
  vm.createContext(ctx);
  vm.runInContext(bootSrc, ctx);
  vm.runInContext(i18nSrc, ctx);
  return {{ ctx, docEl, storage }};
}}

// 1. User with English Telegram client switches to Burmese -> reopen stays Burmese
const st1 = makeStorage();
let s1 = runBoot(st1, "en");
const initialOnFreshEnClient = vm.runInContext("currentLang", s1.ctx);
s1.ctx.setLanguage("my");
let s1Reopen = runBoot(st1, "en");
const afterReopenMy = {{
  resolved: s1Reopen.ctx.__vcpResolveInitialLang(),
  currentLang: vm.runInContext("currentLang", s1Reopen.ctx),
  htmlLang: s1Reopen.docEl.lang,
}};

// 2. User switches to English -> reopen stays English even on Burmese Telegram client
s1Reopen.ctx.setLanguage("en");
let s1ReopenEn = runBoot(st1, "my");
const afterReopenEn = {{
  resolved: s1ReopenEn.ctx.__vcpResolveInitialLang(),
  currentLang: vm.runInContext("currentLang", s1ReopenEn.ctx),
  htmlLang: s1ReopenEn.docEl.lang,
}};

// 3. Reopen when studio_lang is set without vcp_lang_manual still preserves Burmese over tgLang='en'
const st2 = makeStorage({{ studio_lang: "my" }});
let s2 = runBoot(st2, "en");
const storedWinsOverTg = vm.runInContext("currentLang", s2.ctx);

console.log(JSON.stringify({{ initialOnFreshEnClient, afterReopenMy, afterReopenEn, storedWinsOverTg }}));
"""
    )
    assert res["initialOnFreshEnClient"] == "en"
    assert res["afterReopenMy"] == {"resolved": "my", "currentLang": "my", "htmlLang": "my"}
    assert res["afterReopenEn"] == {"resolved": "en", "currentLang": "en", "htmlLang": "en"}
    assert res["storedWinsOverTg"] == "my"

    # Also verify loadUserProfile prefers server data.language_code over tgLang when localStorage is empty
    assert "const preferred = serverLang || tgLang;" in APP_JS
    assert "persistLocal: true" in APP_JS


# ── Item 2: Recap time estimate brackets reality for Nara local voice ───────

@pytest.mark.asyncio
async def test_item2_recap_eta_nara_10min_brackets_reality_and_ignores_hf_medians(tmp_path, monkeypatch):
    engine, maker = await _open_store(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(settings, "nara_tts_mode", "all")
        monkeypatch.setattr(settings, "nara_enabled_voices", "shoon,thazin,kobanyar,htetmyat")
        uid = 910201
        base = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        async with maker() as s:
            s.add(User(id=uid, language_code="my", account_category=AccountCategory.PURCHASED.value))
            # Seed 6 slow legacy HF VoxCPM jobs (40 min = 2400s) — must NOT inflate Nara estimate!
            for i in range(6):
                s.add(
                    Job(
                        id=f"rc_hf_old_{i}",
                        user_id=uid,
                        chat_id=uid,
                        status=JobStatus.SUCCESS.value,
                        job_type=JobType.RECAP.value,
                        engine="recap",
                        preset_voice="komin",
                        input_text="old hf",
                        recap_config=json.dumps(
                            {
                                "config": {"tts_engine": "voxcpm", "duration_seconds": 600},
                                "source_duration_seconds": 600.0,
                            }
                        ),
                        seconds_estimated=600,
                        created_at=base + timedelta(hours=i),
                        started_at=base + timedelta(hours=i),
                        finished_at=base + timedelta(hours=i, seconds=2400),
                    )
                )
            await s.commit()

        user = User(id=uid, language_code="my", account_category=AccountCategory.PURCHASED.value)
        res = await api_mod.get_recap_eta_estimate(
            duration_seconds=600,
            tts_engine="voxcpm",
            render_quality="standard",
            voice_slug="shoon",
            user=user,
        )
        low, high = res["eta_range_seconds"]
        assert low <= 5 * 60, f"Low end too high for 10-min Nara recap: {low}s"
        assert high <= 20 * 60, f"High end too high for 10-min Nara recap: {high}s"
        assert low < high and (high / max(1, low)) <= 4.0

        # Once 5 real Nara jobs (~5 min = 300s) exist in DB, route_bucket median drives the range
        async with maker() as s:
            for i in range(5):
                s.add(
                    Job(
                        id=f"rc_nara_real_{i}",
                        user_id=uid,
                        chat_id=uid,
                        status=JobStatus.SUCCESS.value,
                        job_type=JobType.RECAP.value,
                        engine="recap",
                        preset_voice="shoon",
                        input_text="nara job",
                        recap_config=json.dumps(
                            {
                                "config": {"tts_engine": "voxcpm", "duration_seconds": 600},
                                "source_duration_seconds": 600.0,
                                "narration_route": "nara",
                            }
                        ),
                        seconds_estimated=600,
                        created_at=base + timedelta(days=1, hours=i),
                        started_at=base + timedelta(days=1, hours=i),
                        finished_at=base + timedelta(days=1, hours=i, seconds=300),
                    )
                )
            await s.commit()

        api_mod._RECAP_ETA_MEDIAN_CACHE.update({"at": 0.0, "seconds": None, "medians": None})
        res_real = await api_mod.get_recap_eta_estimate(
            duration_seconds=600,
            tts_engine="voxcpm",
            render_quality="standard",
            voice_slug="shoon",
            user=user,
        )
        r_low, r_high = res_real["eta_range_seconds"]
        assert r_low == int(round(300 * recap_eta.MEDIAN_SPREAD[0]))
        assert r_high == int(round(300 * recap_eta.MEDIAN_SPREAD[1]))
    finally:
        await engine.dispose()


# ── Item 3: Recap completion copy omits burned-subtitle claim when burn OFF ─

def test_item3_recap_completion_message_burn_off_vs_burn_on():
    msg_off_en = api_mod.build_recap_completion_message(
        "en",
        clean_title="Big Buck Bunny",
        voice_name="Shoon",
        duration_seconds=180,
        job_id="rc_12345",
        burn_subtitles=False,
        has_srt=True,
    )
    assert "MP4 (Myanmar narration · SRT separate)" in msg_off_en
    assert "Myanmar narration + subtitles" not in msg_off_en

    msg_off_my = api_mod.build_recap_completion_message(
        "my",
        clean_title="Big Buck Bunny",
        voice_name="ရွှန်း",
        duration_seconds=180,
        job_id="rc_12345",
        burn_subtitles=False,
        has_srt=True,
    )
    assert "MP4 (မြန်မာ အသံ · SRT ဖိုင် သီးသန့်)" in msg_off_my
    assert "စာတန်းထိုး" not in msg_off_my

    msg_off_no_srt_my = api_mod.build_recap_completion_message(
        "my",
        clean_title="Big Buck Bunny",
        voice_name="ရွှန်း",
        duration_seconds=180,
        job_id="rc_12345",
        burn_subtitles=False,
        has_srt=False,
    )
    assert "MP4 (မြန်မာ အသံ)" in msg_off_no_srt_my
    assert "စာတန်းထိုး" not in msg_off_no_srt_my
    assert "SRT" not in msg_off_no_srt_my

    msg_on_en = api_mod.build_recap_completion_message(
        "en",
        clean_title="Big Buck Bunny",
        voice_name="Shoon",
        duration_seconds=180,
        job_id="rc_12345",
        burn_subtitles=True,
        has_srt=True,
    )
    assert "MP4 (Myanmar narration + subtitles)" in msg_on_en


# ── Item 4: Admin job counts unified + Today stats populated ────────────────

@pytest.mark.asyncio
async def test_item4_admin_history_counts_unified_and_overview_today_stats(tmp_path, monkeypatch):
    engine, maker = await _open_store(tmp_path, monkeypatch)
    try:
        admin_id = 999901
        monkeypatch.setattr(settings, "admin_ids_raw", str(admin_id))
        now = datetime.now(timezone.utc)
        async with maker() as s:
            admin = User(id=admin_id, username="boss", first_name="Boss", language_code="my")
            s.add(admin)
            # 24h jobs: 2 active (QUEUED, RUNNING), 3 SUCCESS, 1 FAILED = 6 total
            for jid, st, offset_h in (
                ("j_q1", JobStatus.QUEUED.value, 1),
                ("j_r1", JobStatus.RUNNING.value, 2),
                ("j_s1", JobStatus.SUCCESS.value, 3),
                ("j_s2", JobStatus.SUCCESS.value, 4),
                ("j_s3", JobStatus.SUCCESS.value, 5),
                ("j_f1", JobStatus.FAILED.value, 6),
                # Older than 24h: 1 active job
                ("j_old_r", JobStatus.RUNNING.value, 48),
            ):
                s.add(
                    Job(
                        id=jid,
                        user_id=admin_id,
                        chat_id=admin_id,
                        status=st,
                        job_type=JobType.VOICE_CLONE.value,
                        engine="voxcpm",
                        preset_voice="shoon",
                        input_text="hi",
                        created_at=now - timedelta(hours=offset_h),
                    )
                )
            # Seed today's Nara telemetry row for Today stats
            s.add(
                JobCostTelemetry(
                    job_id="j_s1",
                    user_id=admin_id,
                    provider="nara_cpu",
                    requests_count=4,
                    audio_seconds=45.0,
                    runtime_seconds=12.0,
                    estimated_cost_usd=0.0,
                    created_at=now,
                )
            )
            await s.commit()

        async with maker() as s:
            admin = await s.get(User, admin_id)
            res_24h = await api_mod.get_admin_global_history(
                timeframe="24h", status="SUCCESS", job_type="all", limit=50, user=admin, db=s
            )
            c24 = res_24h["counts"]
            assert c24["active"] == 2
            assert c24["success"] == 3
            assert c24["failed"] == 1
            assert c24["window_total"] == 6
            assert c24["window_total"] == c24["active"] + c24["success"] + c24["failed"] + c24["cancelled"]

            res_all = await api_mod.get_admin_global_history(
                timeframe="all", status="active", job_type="all", limit=30, user=admin, db=s
            )
            call = res_all["counts"]
            assert call["active"] == 3
            assert call["success"] == 3
            assert call["failed"] == 1
            assert call["window_total"] == 7
            assert call["window_total"] >= call["active"]

            ov = await api_mod.get_admin_overview(admin=admin, db=s)
            assert ov["total_users"] == 1
            assert ov["income"]["today_mmk"] == 0
            assert ov["local_cpu_tts"]["today"]["requests"] >= 4
            assert ov["local_cpu_tts"]["today"]["audio_seconds"] >= 45.0
            assert ov["local_cpu_tts"]["today"]["jobs_total"] >= 1
    finally:
        await engine.dispose()

    assert "br.last_error || lt.last_error" in ADMIN_JS


# ── Item 5: Recap speed pills show full labels (MY & EN) on every pill ──────

def test_item5_recap_speed_pills_show_full_burmese_and_english_labels():
    m = re.search(r'<div[^>]*id="recap-speed-picker"[\s\S]*?</div>', INDEX_HTML)
    assert m is not None
    block = m.group(0)
    expected_keys = ["speed_m6", "speed_0", "speed_12_capsule", "speed_20", "speed_25"]
    for key in expected_keys:
        assert f'data-i18n="{key}"' in block

    res = _node_json(
        f"""
const fs = require("fs");
const vm = require("vm");
const ctx = {{ window: {{}}, document: {{}}, localStorage: {{ getItem: () => null, setItem: () => {{}} }} }};
vm.runInNewContext(fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8") + "; globalThis.__tr = translations;", ctx);
const keys = {json.dumps(expected_keys)};
const my = {{}}, en = {{}};
for (const k of keys) {{ my[k] = ctx.__tr.my[k]; en[k] = ctx.__tr.en[k]; }}
console.log(JSON.stringify({{ my, en }}));
"""
    )
    for k in expected_keys:
        assert "%" in res["my"][k] and re.search(r"[\u1000-\u109F]", res["my"][k]), (k, res["my"][k])
        assert "%" in res["en"][k] and re.search(r"[A-Za-z]", res["en"][k]), (k, res["en"][k])

    for css_text in (STYLE_CSS, MONOLITH_SRC):
        tail = css_text.split("Minor Defects Round (2026-12-07)", 1)[1]
        assert "#tab-recap #recap-speed-picker .speed-seg:not(.active) .seg-full" in tail
        assert "display: inline-block !important;" in tail
        assert "#tab-recap #recap-speed-picker .speed-seg:not(.active) .seg-short" in tail
        assert "display: none !important;" in tail
        assert "backdrop-filter" not in tail.lower()
    assert ".hub-sheet-receipt" in MONOLITH_CSS


# ── Item 6: Multi-topic DM turn retains TTS free-minutes fact ───────────────

def test_item6_multi_topic_tiktok_plus_tts_free_minutes_retains_tts_section(monkeypatch):
    monkeypatch.setattr(settings, "ai_prompt_profile", "v2")
    monkeypatch.setattr(settings, "group_ai_knowledge_sheet", "")
    monkeypatch.setattr(settings, "tts_daily_limit_minutes_free", 15)
    question = "Recap TikTok error + TTS Tab မှာ Free တစ်နေ့ ဘယ်နှစ်မိနစ် ရလဲ?"

    # Cold turn
    p_cold = pai.build_private_prompt(text=question, author_name="User")
    assert "【TTS Tab — စာသားမှ အသံပြောင်း】" in p_cold
    assert "15 မိနစ်" in p_cold
    assert "【Recap — ဗီဒီယို ပြန်ပြောပြချက်】" in p_cold
    assert kr.estimate_prompt_tokens(p_cold) <= gai.PROMPT_TOKEN_BUDGET

    # Multi-turn DM with heavy prior history (mirroring sequential live probes)
    history = [
        ("user", "Business Plan က သက်တမ်း ဘယ်နှစ်ရက်လဲ?"),
        ("assistant", "Business Plan က 180 Days (6 လ) သက်တမ်း ဖြစ်ပါတယ်ရှင့်။"),
        ("user", "Voice Studio မှာ Persona အသံ ဘယ်နှစ်မျိုး ရှိလဲ?"),
        ("assistant", "Persona အသံ 16 မျိုး ရှိပါတယ်ရှင့်။"),
        ("user", "TikTok လင့်ခ် error တက်ပြီး ကြာနေတယ် ဘယ်လို လုပ်ရမလဲ?"),
        ("assistant", "ဗီဒီယိုဖိုင်ကို Download ဆွဲပြီး Video Upload ကနေ တိုက်ရိုက် တင်ပေးပါရှင့်။"),
    ]
    p_hist = pai.build_private_prompt(text=question, author_name="User", history=history)
    assert "【TTS Tab — စာသားမှ အသံပြောင်း】" in p_hist
    assert "15 မိနစ်" in p_hist
    assert kr.estimate_prompt_tokens(p_hist) <= gai.PROMPT_TOKEN_BUDGET


# ── Item 7: History bottom sheet restores expiry line + recap receipt ───────

def test_item7_history_bottom_sheet_expiry_and_receipt_node_vm():
    hub_start = APP_JS.index("// ── Dedicated History Hub")
    hub_end = APP_JS.index("async function loadUserHistory()", hub_start)
    hub_slice = APP_JS[hub_start:hub_end]
    ret_start = APP_JS.index("function computeRetentionBadgeHtml(j)")
    ret_end = APP_JS.index("function toggleVcpHelpHub(", ret_start)
    ret_slice = APP_JS[ret_start:ret_end]

    res = _node_json(
        f"""
const fs = require("fs");
const vm = require("vm");
const i18nSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8");
const ctx = {{
  window: {{}},
  localStorage: {{ getItem: () => "my", setItem: () => {{}} }},
  haptic: () => {{}},
  escapeHtml: (s) => String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"),
  brandedDlName: (p, ext, _s, id) => p + "_" + id + "." + ext,
  setSectionState: () => {{}},
  displayJobError: (m) => m,
  document: {{
    documentElement: {{ lang: "my", setAttribute: () => {{}} }},
    body: {{ classList: {{ toggle: () => {{}} }} }},
    getElementById: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }},
}};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(i18nSrc, ctx);
ctx.currentLang = "my";
vm.runInContext({json.dumps(ret_slice + "\n" + hub_slice)}, ctx);

const now = Date.now();
const voiceFresh = {{
  id: "v_exp", job_type: "VOICE_CLONE", status: "SUCCESS",
  input_snippet: "Test Voice", voice_display: "Shoon",
  seconds_consumed: 20, created_at: new Date(now - 3600000).toISOString(),
  download_url: "/api/audio/download/v_exp?t=1", telegram_sendable: true,
}};
const ttsFresh = {{
  id: "t_exp", job_type: "TTS", status: "SUCCESS",
  input_snippet: "Test TTS", voice_display: "Nilar",
  seconds_consumed: 15, created_at: new Date(now - 7200000).toISOString(),
  download_url: "/api/audio/download/t_exp?t=2", telegram_sendable: true,
}};
const recapPaid = {{
  id: "r_paid", job_type: "RECAP", status: "SUCCESS",
  input_snippet: "Paid Recap", voice_display: "Shoon",
  seconds_consumed: 185, created_at: new Date(now - 3600000).toISOString(),
  credits_charged: 3.1, voice_seconds_charged: 145,
  deliverables: {{ video: "/dl/r_paid.mp4?t=1" }},
}};
const recapFreeAdmin = {{
  id: "r_free", job_type: "RECAP", status: "SUCCESS",
  input_snippet: "Admin Recap", voice_display: "Shoon",
  seconds_consumed: 120, created_at: new Date(now - 3600000).toISOString(),
  credits_charged: 0, voice_seconds_charged: 0,
  deliverables: {{ video: "/dl/r_free.mp4?t=1" }},
}};

const voiceRow = ctx.hubHistoryRowHtml(voiceFresh);
const voiceSheetMy = ctx.hubHistoryDetailHtml(voiceFresh);
const ttsSheetMy = ctx.hubHistoryDetailHtml(ttsFresh);
const recapPaidMy = ctx.hubHistoryDetailHtml(recapPaid);
const recapFreeMy = ctx.hubHistoryDetailHtml(recapFreeAdmin);

ctx.setLanguage("en", {{ skipPersist: true }});
const voiceSheetEn = ctx.hubHistoryDetailHtml(voiceFresh);
const recapPaidEn = ctx.hubHistoryDetailHtml(recapPaid);

console.log(JSON.stringify({{ voiceRow, voiceSheetMy, ttsSheetMy, recapPaidMy, recapFreeMy, voiceSheetEn, recapPaidEn }}));
"""
    )
    assert "နာရီ ကျန်" in res["voiceRow"]
    assert "hub-sheet-expiry-row" in res["voiceSheetMy"]
    assert "နာရီ ကျန်" in res["voiceSheetMy"]
    assert "hub-sheet-expiry-row" in res["ttsSheetMy"]
    assert "နာရီ ကျန်" in res["ttsSheetMy"]
    assert "h left" in res["voiceSheetEn"]

    assert "hub-sheet-receipt" in res["recapPaidMy"]
    assert "3.1 Cr" in res["recapPaidMy"]
    assert "2" in res["recapPaidMy"] and "25" in res["recapPaidMy"]
    assert "Billing receipt" in res["recapPaidEn"]
    assert "3.1 Cr" in res["recapPaidEn"]
    assert "2m 25s" in res["recapPaidEn"]

    assert "hub-sheet-receipt" not in res["recapFreeMy"]


@pytest.mark.asyncio
async def test_item7_history_api_returns_settled_credits_and_voice_seconds(tmp_path, monkeypatch):
    engine, maker = await _open_store(tmp_path, monkeypatch)
    try:
        uid = 910701
        now = datetime.now(timezone.utc)
        async with maker() as s:
            u = User(id=uid, language_code="my")
            s.add(u)
            s.add(
                Job(
                    id="rc_receipt_1",
                    user_id=uid,
                    chat_id=uid,
                    status=JobStatus.SUCCESS.value,
                    job_type=JobType.RECAP.value,
                    engine="recap",
                    preset_voice="shoon",
                    input_text="Receipt Movie",
                    recap_credits_charged=2.5,
                    recap_config=json.dumps(
                        {
                            "config": {"tts_engine": "voxcpm"},
                            "credits_charged": 2.5,
                            "voice_seconds_settled": 135,
                        }
                    ),
                    seconds_consumed=150,
                    created_at=now,
                )
            )
            await s.commit()

        async with maker() as s:
            u = await s.get(User, uid)
            payload = await api_mod.get_user_history(user=u, db=s)
        item = payload["history"][0]
        assert item["credits_charged"] == 2.5
        assert item["voice_seconds_charged"] == 135
    finally:
        await engine.dispose()


# ── Item 8: GROQ_FREE_TPM_CAP updated to 8000 (verified unused for pacing) ─

def test_item8_groq_free_tpm_cap_updated_to_8000():
    assert kr.GROQ_FREE_TPM_CAP == 8000
