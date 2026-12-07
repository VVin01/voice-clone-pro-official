"""Frontend tests for History Redesign (Flat Chips + Bottom Sheet) & §1A Header Unification (2026-12-07)."""

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
APP_JS = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
I18N_JS = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")
STYLE_CSS = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
MONOLITH_SRC = (STATIC / "css" / "monolith.src.css").read_text(encoding="utf-8")
MONOLITH_CSS = (STATIC / "css" / "monolith.css").read_text(encoding="utf-8")

EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\u2300-\u23FF]")


def _section(tab_id: str) -> str:
    m = re.search(rf'<section id="{re.escape(tab_id)}"[^>]*>([\s\S]*?)</section>', INDEX_HTML)
    assert m, f"Missing section #{tab_id}"
    return m.group(1)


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


def test_section_1a_unified_headers_and_zero_emoji_headings():
    # All 4 subview tabs have icon-only chevron back button (no text pill) + bare heading
    for tab_id in ("tab-downloader", "tab-history", "tab-profile", "tab-recap-job"):
        sec = _section(tab_id)
        hdr = sec.split('<div class="pane-header', 1)[1].split("</div>\n", 1)[0]
        assert 'class="vcp-subview-back-btn"' in hdr, tab_id
        assert "<svg" in hdr and "M15 18l-6-6 6-6" in hdr, tab_id
        assert "←" not in hdr, f"Legacy text arrow left in #{tab_id} header"
        h2_m = re.search(r"<h2[^>]*>(.*?)</h2>", hdr)
        assert h2_m, tab_id
        assert not EMOJI_RE.search(h2_m.group(1)), f"Emoji left in #{tab_id} heading: {h2_m.group(1)}"

    # Top-level #tab-admin keeps layout without back button, heading bare (no emoji)
    admin_sec = _section("tab-admin")
    admin_h2 = re.search(r'<h2 data-i18n="admin_title">(.*?)</h2>', admin_sec)
    assert admin_h2 and not EMOJI_RE.search(admin_h2.group(1))

    # History header has right-side icon-only Refresh button; Refresh is NOT in .hub-filter-row
    hist_sec = _section("tab-history")
    assert 'id="hub-refresh-btn"' in hist_sec
    assert 'onclick="refreshUserHistory()"' in hist_sec
    filter_row = hist_sec.split('<div class="hub-filter-row"', 1)[1].split("</div>", 1)[0]
    assert "hub-refresh-chip" not in filter_row
    assert not EMOJI_RE.search(filter_row), f"Emoji found in filter row: {filter_row}"
    for fval in ("all", "VOICE_CLONE", "TTS", "RECAP"):
        assert f'data-hub-filter="{fval}"' in filter_row
    assert filter_row.count("<svg") == 3  # mic, headphones, film (All has no icon)

    # Retention note sits under chips with clock SVG
    assert "hub-retention-clock-svg" in hist_sec
    assert hist_sec.count('data-i18n="history_expiry_note"') == 1

    # Bottom sheet container exists in DOM
    assert 'id="hub-detail-sheet-backdrop"' in INDEX_HTML
    assert 'id="hub-detail-sheet-panel"' in INDEX_HTML
    assert 'id="hub-detail-sheet-content"' in INDEX_HTML


def test_i18n_keys_symmetry_and_sample_copy():
    res = _node_json(
        f"""
const fs = require("fs");
const vm = require("vm");
const ctx = {{ window: {{}}, document: {{}}, localStorage: {{ getItem: () => null, setItem: () => {{}} }} }};
vm.runInNewContext(fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8") + "; globalThis.__tr = translations;", ctx);
const my = ctx.__tr.my;
const en = ctx.__tr.en;
const keys = [
  "history_title", "profile_title", "admin_title", "dl_title", "recap_job_view_title",
  "history_filter_all", "history_filter_voice", "history_filter_tts", "history_filter_recap",
  "history_expiry_note", "home_recent_time_left_hours",
  "hist_sheet_send_tg", "hist_sheet_dl_wav", "hist_sheet_watch_video",
  "hist_sheet_rerun", "hist_sheet_delete", "hist_sheet_extra_files",
  "hist_sheet_close_aria", "hist_sheet_play_aria", "hist_sheet_tg_short"
];
const out = {{ my: {{}}, en: {{}}, onlyMy: [], onlyEn: [], enLeaks: [] }};
for (const k of keys) {{ out.my[k] = my[k]; out.en[k] = en[k]; }}
const myK = Object.keys(my), enK = Object.keys(en);
out.onlyMy = myK.filter(k => !(k in en));
out.onlyEn = enK.filter(k => !(k in my));
out.enLeaks = enK.filter(k => /[\\u1000-\\u109F]/.test(String(en[k] || "")));
console.log(JSON.stringify(out));
"""
    )
    assert res["onlyMy"] == []
    assert res["onlyEn"] == []
    assert res["enLeaks"] == []

    # Verbatim sample copy & stripped headings
    assert res["my"]["history_title"] == "မှတ်တမ်း"
    assert res["en"]["history_title"] == "History"
    assert res["my"]["profile_title"] == "ကျွန်ုပ်၏ အကောင့်"
    assert res["en"]["profile_title"] == "My Profile"
    assert res["my"]["admin_title"] == "စီမံခန့်ခွဲမှု"
    assert res["en"]["admin_title"] == "Admin Console"
    assert res["en"]["dl_title"] == "Media Downloader"
    assert res["my"]["recap_job_view_title"] == "အလုပ် အခြေအနေ"
    assert res["en"]["recap_job_view_title"] == "Recap Progress"
    assert res["my"]["history_expiry_note"] == "ဖိုင်များကို ၂၄ နာရီအထိ သိမ်းထားပါမည်"
    assert res["en"]["history_expiry_note"] == "Files are kept for 24 hours before auto-deletion"
    assert res["my"]["hist_sheet_send_tg"] == "Telegram သို့ ပို့မည်"
    assert res["en"]["hist_sheet_send_tg"] == "Send to Telegram"
    assert res["my"]["hist_sheet_dl_wav"] == "WAV ဒေါင်းလုဒ်"
    assert res["en"]["hist_sheet_dl_wav"] == "Download WAV"
    assert res["my"]["hist_sheet_watch_video"] == "ဗီဒီယို ကြည့်ရှုမည်"
    assert res["en"]["hist_sheet_watch_video"] == "Watch Video"
    assert res["my"]["hist_sheet_rerun"] == "ထပ်ဖန်တီးမည်"
    assert res["en"]["hist_sheet_rerun"] == "Re-run"
    assert res["my"]["hist_sheet_delete"] == "ဖျက်မည်"
    assert res["en"]["hist_sheet_delete"] == "Delete"
    assert res["my"]["hist_sheet_extra_files"] == "ဖိုင်များ ဒေါင်းလုဒ်ဆွဲရန်"
    assert res["en"]["hist_sheet_extra_files"] == "Download deliverables"

    # Zero emoji across all redesigned History chrome keys
    for k in (
        "history_title", "profile_title", "admin_title", "dl_title", "recap_job_view_title",
        "history_filter_all", "history_filter_voice", "history_filter_tts", "history_filter_recap",
        "history_expiry_note", "home_recent_time_left_hours",
    ):
        assert not EMOJI_RE.search(res["my"][k]), (k, res["my"][k])
        assert not EMOJI_RE.search(res["en"][k]), (k, res["en"][k])


def test_history_chips_sheet_deliverables_and_playback_stop_node_vm():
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

function makeClassList(initial = []) {{
  const s = new Set(initial);
  return {{
    add: (...a) => a.forEach(x => s.add(x)),
    remove: (...a) => a.forEach(x => s.delete(x)),
    toggle: (k, f) => {{ const on = f === undefined ? !s.has(k) : !!f; on ? s.add(k) : s.delete(k); return on; }},
    contains: (k) => s.has(k),
    toArray: () => Array.from(s),
  }};
}}

function makeEl(id, attrs = {{}}, cls = []) {{
  return {{
    id, attrs: Object.assign({{}}, attrs), classList: makeClassList(cls),
    innerHTML: "", dataset: {{}}, style: {{}},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }},
    querySelectorAll() {{ return []; }},
    querySelector() {{ return null; }},
    addEventListener() {{}},
  }};
}}

const chips = ["all", "VOICE_CLONE", "TTS", "RECAP"].map((f, i) => makeEl("chip-" + f, {{ "data-hub-filter": f, "aria-selected": i === 0 ? "true" : "false" }}, i === 0 ? ["hub-filter-chip", "active"] : ["hub-filter-chip"]));
const backdrop = makeEl("hub-detail-sheet-backdrop", {{}}, ["hub-sheet-backdrop", "hidden"]);
let pauseCount = 0;
const fakeAudio = {{
  paused: false, currentTime: 12,
  pause() {{ pauseCount++; this.paused = true; }},
  getAttribute(k) {{ return k === "data-auth-src" ? "/api/audio/download/v1?t=abc" : null; }},
  addEventListener() {{}},
  closest() {{ return null; }},
  dataset: {{}},
}};
const sheetContent = makeEl("hub-detail-sheet-content");
sheetContent.querySelectorAll = (sel) => sel.includes("audio") ? [fakeAudio] : [];
sheetContent.querySelector = (sel) => sel === "audio" ? fakeAudio : null;
const listEl = makeEl("hub-history-list");
const stageEl = makeEl("hub-history-stage");

const ctx = {{
  window: {{}},
  localStorage: {{ getItem: () => "en", setItem: () => {{}} }},
  haptic: () => {{}},
  escapeHtml: (s) => String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"),
  brandedDlName: (p, ext, _s, id) => p + "_" + id + "." + ext,
  setSectionState: () => {{}},
  displayJobError: (m) => m,
  document: {{
    documentElement: {{ lang: "en", setAttribute: () => {{}} }},
    body: {{ classList: makeClassList() }},
    getElementById: (id) => ({{
      "hub-detail-sheet-backdrop": backdrop,
      "hub-detail-sheet-content": sheetContent,
      "hub-history-list": listEl,
      "hub-history-stage": stageEl,
    }})[id] || null,
    querySelectorAll: (sel) => sel === ".hub-filter-chip" ? chips : [],
    querySelector: () => null,
    addEventListener: () => {{}},
  }},
}};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(i18nSrc, ctx);
ctx.currentLang = "en";
vm.runInContext({json.dumps(ret_slice + "\n" + hub_slice)}, ctx);

const now = Date.now();
const voiceJob = {{
  id: "v1", job_type: "VOICE_CLONE", status: "SUCCESS",
  input_snippet: "Studio Narrator", voice_display: "Ko Min",
  seconds_consumed: 24, created_at: new Date(now - 600000).toISOString(),
  download_url: "/api/audio/download/v1?t=tok", telegram_sendable: true,
}};
const recapPartial = {{
  id: "r1", job_type: "RECAP", status: "SUCCESS",
  input_snippet: "Action Movie Recap", voice_display: "Thiha",
  seconds_consumed: 198, created_at: new Date(now - 3600000).toISOString(),
  deliverables: {{ video: "/dl/r1.mp4?t=1", srt: "/dl/r1.srt?t=1" }},
  recap_config: {{ engine: "gemini" }}, telegram_sendable: true,
}};
const recapOver50 = {{
  id: "r2", job_type: "RECAP", status: "SUCCESS",
  input_snippet: "Large Recap", created_at: new Date(now - 3600000).toISOString(),
  deliverables: {{ video: "/dl/r2.mp4?t=1" }}, telegram_sendable: false,
}};
const runningJob = {{
  id: "r3", job_type: "RECAP", status: "RUNNING", progress_percent: 45,
  input_snippet: "Rendering Recap", created_at: new Date(now - 60000).toISOString(),
}};
const parkedJob = {{
  id: "r4", job_type: "RECAP", status: "RUNNING", script_ready: true,
  script_ready_at: new Date(now - 3600000).toISOString(),
  input_snippet: "Script Waiting", created_at: new Date(now - 3600000).toISOString(),
  recap_config: {{ engine: "gemini" }},
}};
const failedJob = {{
  id: "r5", job_type: "RECAP", status: "FAILED", error_message: "Timeout",
  credit_refunded: true, credits_refunded: 1, can_retry: true,
  input_snippet: "Failed Recap", created_at: new Date(now - 7200000).toISOString(),
}};
const cancelledJob = {{
  id: "r6", job_type: "RECAP", status: "CANCELLED",
  input_snippet: "Cancelled Recap", created_at: new Date(now - 7200000).toISOString(),
}};

// Seed cache via eval inside context
vm.runInContext("hubHistoryCache = " + JSON.stringify([voiceJob, recapPartial, recapOver50, runningJob, parkedJob, failedJob, cancelledJob]) + ";", ctx);

// 1. Filter chips active state
ctx.setHubHistoryFilter("RECAP");
const chipStatesAfterRecap = chips.map(c => ({{ f: c.getAttribute("data-hub-filter"), active: c.classList.contains("active"), aria: c.getAttribute("aria-selected") }}));
ctx.setHubHistoryFilter("all");

// 2. Row markup: no action buttons on row, status-only footer strip present
const voiceRow = ctx.hubHistoryRowHtml(voiceJob);
const runningRow = ctx.hubHistoryRowHtml(runningJob);

// 3. Tap voice row -> opens bottom sheet with audio player + Telegram + Download WAV + Delete
ctx.toggleHistoryDetail("v1");
const sheetOpenAfterTap = !backdrop.classList.contains("hidden");
const voiceSheetHtml = sheetContent.innerHTML;

// 4. Close sheet -> stops audio playback and hides backdrop
fakeAudio.paused = false;
fakeAudio.currentTime = 15;
ctx.closeHistorySheet();
const closedState = {{ hidden: backdrop.classList.contains("hidden"), pauseCount, currentTime: fakeAudio.currentTime }};

// 5. Tap partial recap -> hides missing MP3 & TXT, keeps MP4 & SRT, has Watch + Telegram + Re-run + Delete
ctx.toggleHistoryDetail("r1");
const recapPartialHtml = sheetContent.innerHTML;

// 6. Switch filter while sheet is open -> closes sheet and stops audio
fakeAudio.paused = false;
const pausesBeforeFilter = pauseCount;
ctx.setHubHistoryFilter("TTS");
const filterStopState = {{ hidden: backdrop.classList.contains("hidden"), pausedOnFilter: pauseCount > pausesBeforeFilter }};

// 7. Other statuses detail HTML
const recapOver50Html = ctx.hubHistoryDetailHtml(recapOver50);
const runningDetailHtml = ctx.hubHistoryDetailHtml(runningJob);
const parkedDetailHtml = ctx.hubHistoryDetailHtml(parkedJob);
const failedDetailHtml = ctx.hubHistoryDetailHtml(failedJob);
const cancelledDetailHtml = ctx.hubHistoryDetailHtml(cancelledJob);

console.log(JSON.stringify({{
  chipStatesAfterRecap, voiceRow, runningRow, sheetOpenAfterTap,
  voiceSheetHtml, closedState, recapPartialHtml, filterStopState,
  recapOver50Html, runningDetailHtml, parkedDetailHtml, failedDetailHtml, cancelledDetailHtml
}}));
"""
    )

    # Filter chip active states
    by_f = {c["f"]: c for c in res["chipStatesAfterRecap"]}
    assert by_f["RECAP"]["active"] is True and by_f["RECAP"]["aria"] == "true"
    assert by_f["all"]["active"] is False and by_f["all"]["aria"] == "false"

    # Rows have ZERO action links/buttons beyond the single row tap button; status-only footer strip present
    assert res["voiceRow"].count("<button") == 1
    assert "data-dl-url" not in res["voiceRow"]
    assert "vcp-job-footer-row" in res["voiceRow"]
    assert "vcp-job-progress" in res["runningRow"]

    # Voice sheet actions + audio player + working data-dl-url
    assert res["sheetOpenAfterTap"] is True
    vhtml = res["voiceSheetHtml"]
    assert "hub-sheet-play-btn" in vhtml
    assert 'class="hub-detail-audio"' in vhtml
    assert "sendVoiceToTelegram('v1')" in vhtml
    assert 'data-dl-url="/api/audio/download/v1?t=tok"' in vhtml
    assert "Download WAV" in vhtml
    assert "deleteHistoryItem('v1')" in vhtml

    # Close stops playback & resets time
    assert res["closedState"]["hidden"] is True
    assert res["closedState"]["pauseCount"] >= 1
    assert res["closedState"]["currentTime"] == 0

    # Recap partial hides missing deliverables (MP3, TXT) and renders existing (MP4, SRT)
    rhtml = res["recapPartialHtml"]
    assert "openRecapInPlayer('r1')" in rhtml
    assert "sendRecapToTelegram('r1')" in rhtml
    assert 'data-hub-deliv="MP4"' in rhtml
    assert 'data-hub-deliv="SRT"' in rhtml
    assert 'data-hub-deliv="MP3"' not in rhtml
    assert 'data-hub-deliv="TXT"' not in rhtml
    assert "rerunRecapFromHistory('r1')" in rhtml
    assert "deleteHistoryItem('r1')" in rhtml

    # Over-50MB recap hides Telegram action
    assert "sendRecapToTelegram" not in res["recapOver50Html"]

    # Filter switch closes sheet and stops audio
    assert res["filterStopState"]["hidden"] is True
    assert res["filterStopState"]["pausedOnFilter"] is True

    # Non-SUCCESS statuses preserve actions in sheet
    assert "openRecapDetail('r3')" in res["runningDetailHtml"]
    assert "cancelRecapJob('r3')" in res["runningDetailHtml"]
    assert "openRecapScriptEditor('r4')" in res["parkedDetailHtml"]
    assert "retryRecapJob('r5')" in res["failedDetailHtml"]
    assert "deleteHistoryItem('r6')" in res["cancelledDetailHtml"]


def test_css_theme_tokens_and_zero_backdrop_filter():
    marker = "HISTORY REDESIGN: FLAT MINIMAL CHIPS + BOTTOM SHEET"
    style_tail = STYLE_CSS.split(marker, 1)[1]
    mono_tail = MONOLITH_SRC.split(marker, 1)[1]
    for css_block in (style_tail, mono_tail):
        assert "backdrop-filter" not in css_block.lower()
        assert "rgba(0, 0, 0, 0.42)" in css_block
        assert "var(--st-text" in css_block
        assert "var(--st-inv-bg" in css_block
        assert "var(--st-surface" in css_block
        assert ".hub-sheet-panel" in css_block
        assert ".vcp-pane-header" in css_block
    assert "hub-sheet-backdrop" in MONOLITH_CSS
    assert "vcp-pane-header" in MONOLITH_CSS
