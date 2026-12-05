"""Regression guards for Gate 3 follow-up UI/i18n defects fixed 2026-12-05."""

from __future__ import annotations

import json
import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = STATIC / "index.html"
STYLE_CSS = STATIC / "css" / "style.css"
MONOLITH_SRC = STATIC / "css" / "monolith.src.css"
MONOLITH_CSS = STATIC / "css" / "monolith.css"
APP_JS = STATIC / "js" / "app.js"
ADMIN_JS = STATIC / "js" / "admin.js"
I18N_JS = STATIC / "js" / "i18n.js"


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _node_eval(js: str) -> str:
    res = subprocess.run(
        ["node", "-e", js],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if res.returncode != 0:
        raise AssertionError(f"node failed ({res.returncode}): {res.stderr or res.stdout}")
    return res.stdout.strip()


def _style_followup_tail() -> str:
    style = _read(STYLE_CSS)
    marker = "/* Gate 3 Follow-up (2026-12-05):"
    assert marker in style
    return style[style.index(marker) :]


def test_item3_followup_step4_and_recap_myanmar_word_break_audit() -> None:
    """Step 4 summary labels and Recap Steps 1-4 / app-wide Burmese labels avoid mid-word splits."""
    src = _read(MONOLITH_SRC)
    tail = _style_followup_tail()
    compiled = _read(MONOLITH_CSS)

    for css_text in (src, tail):
        assert "gate 3 follow-up (2026-12-05)" in css_text.lower()
        assert ".recap-choice-label" in css_text
        assert ".recap-step4-choice-title" in css_text
        assert ".recap-step4-choice-voice" in css_text
        assert ".recap-step4-choice-ratio" in css_text
        assert ".recap-step4-quote-label" in css_text
        assert ".vcp-quote-voice-settle-note" in css_text
        assert ".style-lbl" in css_text
        assert ".spec-lbl" in css_text
        assert "#tab-recap .dd-acc-title" in css_text
        assert "#tab-recap .card-label" in css_text
        assert "white-space: nowrap !important" in css_text
        assert "word-break: keep-all !important" in css_text
        assert "overflow-wrap: break-word !important" in css_text
        assert "line-break: strict" in css_text

    assert "recap-step4-choice-ratio" in compiled
    assert "word-break:keep-all!important" in compiled


def test_item_a_admin_analytics_no_tofu_cross_glyph() -> None:
    """Admin Analytics & GPU tiles replace U+2717/U+2713 with crisp inline SVG glyphs."""
    admin_js = _read(ADMIN_JS)
    html = _read(INDEX_HTML)

    assert "✗" not in admin_js
    assert html.count("?v=20261129_admin_r4b") == 5

    admin_start = html.index('id="tab-admin"')
    admin_end = html.index("</section>", admin_start)
    admin_html = html[admin_start:admin_end]
    assert "✗" not in admin_html
    assert 'id="adm-fg-batches-sub"><svg class="vcp-glyph-svg vcp-glyph-check"' in admin_html
    for svg_match in re.finditer(r"<svg\b[^>]*>.*?</svg>", admin_html, re.S):
        svg_src = svg_match.group(0)
        assert "(" not in svg_src and ")" not in svg_src

    out = _node_eval(
        f"""
const fs = require('fs');
const vm = require('vm');
const i18nCode = fs.readFileSync({json.dumps(str(I18N_JS))}, 'utf8');
const adminCode = fs.readFileSync({json.dumps(str(ADMIN_JS))}, 'utf8');
const els = {{
  'adm-analytics-body': {{ id: 'adm-analytics-body', innerHTML: '' }},
  'adm-detail-jobs': {{ id: 'adm-detail-jobs', innerHTML: '', innerText: '' }},
  'adm-gpu-workers-sub': {{ id: 'adm-gpu-workers-sub', innerHTML: '', innerText: '' }},
}};
const ctx = {{
  Element: Object,
  window: {{ addEventListener(){{}} }},
  document: {{
    documentElement: {{ lang: 'my', setAttribute(){{}} }},
    body: {{ classList: {{ toggle(){{}}, add(){{}}, remove(){{}} }} }},
    getElementById: (id) => els[id] || null,
    querySelectorAll: () => [],
    querySelector: () => null,
    addEventListener(){{}},
  }},
  localStorage: {{ getItem: () => 'en', setItem(){{}} }},
  state: {{ user: {{ is_admin: true }} }},
  escapeHtml: (s) => String(s ?? ''),
  admFmtDate: () => '', admFmtYangon: () => '', getAuthHeaders: () => ({{}}),
  haptic(){{}}, showStudioToast(){{}}, showStudioConfirm(){{}}, fetch: async () => ({{ ok: true, json: async () => ({{}}) }}),
  fetchWithTimeout: async () => ({{ ok: true, json: async () => ({{
    revenue: {{ top_package: {{ name: 'Pro Studio' }}, package_sales: [{{ name: 'Pro Studio', orders: 2, revenue_mmk: 70000 }}] }},
    usage: {{ total_jobs: 49, success_jobs: 33, failed_jobs: 7, total_recap_credits_consumed: 25, total_voice_minutes_consumed: 14.5, refunded_recap_credits: 2 }},
    costs: {{ estimated_gross_profit_mmk: 210000, total_cost_usd: 12.5, total_cost_mmk: 45000, arpu_mmk: 8500, avg_cost_job_mmk: 918, gemini_text_usd: 3.1, gemini_tts_usd: 2.2, gpu_usd: 6.1, storage_usd: 0.6, bandwidth_usd: 0.5, telemetry_summary: {{ gemini_input_tokens: 120000, gemini_output_tokens: 45000, gpu_runtime_seconds: 940, storage_gb: 2.4 }} }},
    expiration: {{ expiring_7d_count: 3, expired_recap_credits: 4, expired_voice_minutes: 5 }},
  }}) }}),
  setTimeout, clearTimeout, Math, Number, String, Array, Object, Set, Map, JSON, encodeURIComponent,
}};
ctx.window = Object.assign(ctx.window, ctx);
vm.runInNewContext(i18nCode + '; ' + adminCode, ctx);
(async () => {{
  ctx.setLanguage('en', {{ skipPersist: true }});
  await ctx.loadAdminAnalytics(30);
  const enAnalytics = els['adm-analytics-body'].innerHTML;
  ctx.setLanguage('my', {{ skipPersist: true }});
  const myAnalytics = els['adm-analytics-body'].innerHTML;
  ctx.renderAdminGpuStatus({{
    configured: true, gpu_tier_mode: 'paid', balance: {{}},
    health: {{ workers: {{ running: 1, idle: 1, ready: 1, initializing: 0, throttled: 0 }}, jobs: {{ completed: 33, failed: 7 }} }},
    breaker: {{ is_open: false }}, reconcile: {{ k: 1.15 }}, today: {{ jobs: [] }},
  }});
  console.log(JSON.stringify({{ enAnalytics, myAnalytics, workersHtml: els['adm-gpu-workers-sub'].innerHTML }}));
}})();
"""
    )
    res = json.loads(out)
    for html_out in (res["enAnalytics"], res["myAnalytics"], res["workersHtml"]):
        assert "✗" not in html_out
        assert "✓" not in html_out
        assert "vcp-glyph-x" in html_out
        assert "vcp-glyph-check" in html_out
    assert "Jobs: 49 (" in res["enAnalytics"]
    assert "အလုပ်စုစုပေါင်း: 49 (" in res["myAnalytics"]


def test_item_b_home_balance_unlimited_burmese_layout_and_runtime() -> None:
    """Home balance badge keeps 'အကန့်အသတ်မရှိ' on a clean Burmese-only single line without altering EN."""
    src = _read(MONOLITH_SRC)
    tail = _style_followup_tail()
    compiled = _read(MONOLITH_CSS)

    for css_text in (src, tail):
        assert 'html[lang="my"]' in css_text
        assert 'data-vcp-unlimited="1"' in css_text
        assert "clamp(8.5px, 2.5vw, 10px)" in css_text
    assert 'data-vcp-unlimited="1"' in compiled

    app_code = _read(APP_JS).replace("\r\n", "\n")
    fn_match = re.search(r"function paintHomeTilePeriods\([\s\S]*?\n\}", app_code)
    assert fn_match, "paintHomeTilePeriods not found"

    out = _node_eval(
        f"""
const fs = require('fs');
const vm = require('vm');
const i18nCode = fs.readFileSync({json.dumps(str(I18N_JS))}, 'utf8');
const fnCode = {json.dumps(fn_match.group(0))};

function makeDomEl() {{
  return {{
    textContent: '', attrs: {{}},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    removeAttribute(k) {{ delete this.attrs[k]; }},
  }};
}}
const els = {{ tts: makeDomEl(), voice: makeDomEl(), recap: makeDomEl() }};
const ctx = {{
  window: {{ _lastTtsQuota: null }},
  state: {{ user: {{ is_admin: true }} }},
  document: {{
    documentElement: {{ lang: 'my', setAttribute(){{}} }},
    body: {{ classList: {{ toggle(){{}}, add(){{}}, remove(){{}} }} }},
    querySelector: (sel) => {{
      if (sel.includes('home_free_tts_period')) return els.tts;
      if (sel.includes('home_free_voice_period')) return els.voice;
      if (sel.includes('home_free_recap_period')) return els.recap;
      return null;
    }},
    querySelectorAll: () => [],
    getElementById: () => null,
  }},
  localStorage: {{ getItem: () => 'my', setItem(){{}} }},
}};
vm.runInNewContext(i18nCode + '\\n' + fnCode, ctx);
ctx.setLanguage('my', {{ skipPersist: true }});
ctx.paintHomeTilePeriods({{ is_admin: true }}, null);
const adminState = {{ tts: els.tts.textContent, ttsUnl: els.tts.attrs['data-vcp-unlimited'], recapUnl: els.recap.attrs['data-vcp-unlimited'] }};
ctx.paintHomeTilePeriods({{ is_admin: false, is_vip: true }}, null);
const vipState = {{ tts: els.tts.textContent, ttsUnl: els.tts.attrs['data-vcp-unlimited'] || null, voice: els.voice.textContent, voiceUnl: els.voice.attrs['data-vcp-unlimited'] || null }};
console.log(JSON.stringify({{ adminState, vipState }}));
"""
    )
    res = json.loads(out)
    assert res["adminState"] == {"tts": "အကန့်အသတ်မရှိ", "ttsUnl": "1", "recapUnl": "1"}
    assert res["vipState"]["ttsUnl"] is None
    assert res["vipState"]["voiceUnl"] is None


def test_item_c_speed_pills_narrow_widths_and_backdrop_hygiene() -> None:
    """Voice, TTS, and Recap speed pills lock single-line suffix at narrow phone widths."""
    src = _read(MONOLITH_SRC)
    tail = _style_followup_tail()
    compiled = _read(MONOLITH_CSS)

    for css_text in (src, tail):
        assert "max-width: 405px" in css_text
        assert "max-width: 368px" in css_text
        assert "#tab-voice #speed-selector .speed-seg.active .seg-full" in css_text
        assert "#tab-tts #tts-speed-picker .speed-seg.active .seg-full" in css_text
        assert "#tab-recap #recap-speed-picker .speed-seg" in css_text
    assert "405px" in compiled and "368px" in compiled
    assert "backdrop-filter" not in tail.lower()


def test_burmese_copy_key_strings_intact_and_i18n_parity() -> None:
    """Follow-up makes zero changes to Burmese translations and keeps EN/MY key parity."""
    out = _node_eval(
        f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(I18N_JS))}, 'utf8');
const sandbox = {{
  window: {{}},
  localStorage: {{ getItem: () => null, setItem(){{}} }},
  document: {{
    documentElement: {{ lang: 'my', setAttribute(){{}} }},
    body: {{ classList: {{ toggle(){{}}, add(){{}}, remove(){{}} }} }},
    querySelectorAll: () => [], getElementById: () => null,
  }},
}};
vm.runInNewContext(code + '; globalThis.__tr = translations;', sandbox);
const myKeys = Object.keys(sandbox.__tr.my).sort();
const enKeys = Object.keys(sandbox.__tr.en).sort();
console.log(JSON.stringify({{
  parity: JSON.stringify(myKeys) === JSON.stringify(enKeys),
  recapTitle: sandbox.__tr.my.recap_choice_title_label,
  recapRatio: sandbox.__tr.my.recap_choice_ratio_label,
  recapRatio2: sandbox.__tr.my.recap_ratio_label,
  unlimited: sandbox.__tr.my.home_tile_period_unlimited,
  s12: sandbox.__tr.my.speed_12_capsule,
  s25: sandbox.__tr.my.speed_25,
  guide: sandbox.__tr.my.btn_tutorial,
}}));
"""
    )
    res = json.loads(out)
    assert res["parity"] is True
    assert res["recapTitle"] == "ဗီဒီယို"
    assert res["recapRatio"] == "အချိုးအစား"
    assert res["recapRatio2"] == "ဗီဒီယို အချိုးအစား:"
    assert res["unlimited"] == "အကန့်အသတ်မရှိ"
    assert res["s12"] == "+12% အကြံပြု"
    assert res["s25"] == "+25% အထူးမြန်"
    assert res["guide"] == "လမ်းညွှန်"
