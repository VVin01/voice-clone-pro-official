"""Regression tests for Recap CSS Defects Mini-Round (2026-12-10):
- Defect 1 (§2): Scoped Step 3 tune-card Speed row header Padauk strut & edge clearance (no clip; full-width layout & Pitch/Sample untouched)
- Defect 2 (§3): Step 1 notes disclosure summary legible via theme-aware var(--m-text) in Dark theme without altering Light theme
- Defect 3 (§3B): #tab-recap clears #vcp-step-flow-bar (no transform trap on #tab-recap.tab-pane.active + >= 118px bottom padding)
- Defect 4 (§3C): Full Step 4 dock label ("အဆင့် ၄ · အတည်ပြု စစ်ဆေးရန်") + Burmese descender clearance without truncation
- Defect 5 (§3D): Single visible Step 4 create control (#vcp-sf-next; duplicate in-page #btn-start-recap / #sticky-cta-recap hidden via CSS while preserving frozen DOM IDs)
- Defect 6 (§3E): Single link icon rendered on #btn-source-mode-url (matching #btn-source-mode-file via vcpRenderUiTextWithIcons while preserving frozen i18n dictionary strings)
- Defect 7 (§3F): Sticky header opaque backing + top scrim occludes scrolled content cleanly without boundary half-slicing
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
I18N_JS = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")
MONOLITH_SRC = (STATIC / "css" / "monolith.src.css").read_text(encoding="utf-8")
MONOLITH_CSS = (STATIC / "css" / "monolith.css").read_text(encoding="utf-8")
STYLE_CSS = (STATIC / "css" / "style.css").read_text(encoding="utf-8")

ROUND_MARKER = "/* ── Recap CSS Defects Mini-Round (2026-12-10): Items 1–7 ── */"
MINOR_MARKER = "/* ── Minor Defects Round (2026-12-07):"


def _round_css_slice() -> str:
    assert ROUND_MARKER in MONOLITH_SRC
    start = MONOLITH_SRC.index(ROUND_MARKER)
    end = MONOLITH_SRC.index(MINOR_MARKER, start)
    return MONOLITH_SRC[start:end]


def _run_node_json(script: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    proc = subprocess.run(
        [node, "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_defect1_speed_row_header_scoped_padauk_clearance_and_regression():
    round_css = _round_css_slice()
    m = re.search(
        r"#tab-recap\s+#recap-pace-acc\s+#vcp-voice-tune-card\s+#vcp-vt-speed-row\s+\.vcp-vt-head\s*\{([^}]+)\}",
        round_css,
    )
    assert m, "Missing scoped Speed row header rule in monolith.src.css"
    rule = m.group(1)
    assert "overflow: visible" in rule
    assert "height: auto" in rule
    assert "min-height: 28px" in rule
    assert re.search(r"line-height:\s*1\.88", rule)
    assert re.search(r"padding:\s*2px\s+10px\s+4px", rule)
    assert "Padauk" in round_css

    # Full-width row layout preserved; Pitch row & Sample button markup + label strings unchanged
    assert 'data-i18n="recap_tune_speed_lbl">အမြန်နှုန်း<' in INDEX_HTML
    assert 'data-i18n="speed_12_capsule">+12% အကြံပြု<' in INDEX_HTML
    assert 'id="vcp-vt-pitch-row"' in INDEX_HTML
    assert 'id="vcp-vt-sample-btn"' in INDEX_HTML
    assert 'recap_tune_speed_lbl: "အမြန်နှုန်း"' in I18N_JS
    assert 'speed_12_capsule: "+12% အကြံပြု"' in I18N_JS
    assert 'recap_dock_next_4: "ဖန်တီးမည်"' in I18N_JS
    assert "justify-content: space-between" in MONOLITH_SRC
    assert "#vcp-vt-speed-row .vcp-vt-head" in MONOLITH_CSS


def test_defect2_step1_notes_summary_theme_aware_in_dark_mode():
    round_css = _round_css_slice()
    m = re.search(
        r'html:not\(\[data-theme="light"\]\)\s+body\s+#tab-recap\s+details\.recap-notes-collapse\s*>\s*summary[\s\S]*?\{([^}]+)\}',
        round_css,
    )
    assert m, "Missing Dark-theme summary legibility rule"
    rule = m.group(1)
    assert "var(--m-text)" in rule
    assert "color: #" not in rule
    assert 'data-i18n="recap_step1_notes_toggle">ℹ️ သတိပြုရန်နှင့် ကန့်သတ်ချက်များ<' in INDEX_HTML
    assert 'recap_step1_notes_toggle: "ℹ️ သတိပြုရန်နှင့် ကန့်သတ်ချက်များ"' in I18N_JS
    assert "details.recap-notes-collapse>summary" in MONOLITH_CSS


def test_defect3_bottom_dock_containment_and_scroll_clearance():
    round_css = _round_css_slice()
    assert "animation: monolithRecapFadeIn" in round_css
    assert "transform: none !important;" in round_css
    assert "padding-bottom: calc(118px + env(safe-area-inset-bottom, 0px)) !important;" in round_css
    assert "transform:none!important" in MONOLITH_CSS
    assert "118px" in MONOLITH_CSS


def test_defect4_dock_step4_full_label_and_descender_clearance():
    round_css = _round_css_slice()
    out = _run_node_json(
        f"""
const fs = require("fs");
const vm = require("vm");
const ctx = {{ window: {{}}, document: {{}}, localStorage: {{ getItem: () => null, setItem: () => {{}} }} }};
vm.runInNewContext(fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8") + "; globalThis.__tr = translations;", ctx);
console.log(JSON.stringify({{ s4my: ctx.__tr.my.recap_dock_s4, s4en: ctx.__tr.en.recap_dock_s4, next4my: ctx.__tr.my.recap_dock_next_4 }}));
"""
    )
    assert out["s4my"] == "အဆင့် ၄ · အတည်ပြု စစ်ဆေးရန်"
    assert out["s4my"].endswith("ရန်")
    assert out["s4en"] == "Step 4 · Review & create"
    assert out["next4my"] == "ဖန်တီးမည်"

    m = re.search(
        r'#tab-recap\s+#vcp-step-flow-bar\s+\.vcp-sf-title\s*\{([^}]+)\}',
        round_css,
    )
    assert m, "Missing .vcp-sf-title dock clearance rule"
    rule = m.group(1)
    assert "overflow: visible" in rule
    assert "line-height: 1.85" in rule
    assert "height: 40px" not in rule


def test_defect5_step4_single_visible_create_control_via_monolith_css():
    round_css = _round_css_slice()
    m = re.search(
        r"#sticky-cta-recap\.sticky-cta-bar\s*\{([^}]+)\}",
        round_css,
    )
    assert m and "display: none !important;" in m.group(1)
    # Verify DOM IDs remain intact for frozen pins
    assert 'id="btn-start-recap"' in INDEX_HTML
    assert 'id="vcp-sf-next"' in INDEX_HTML
    assert "sticky-cta-bar" in MONOLITH_CSS
    assert re.search(r"#sticky-cta-recap\.sticky-cta-bar[^}]*\{display:none!important\}", MONOLITH_CSS)


def test_defect6_step1_link_tab_renders_single_icon():
    btn_url = INDEX_HTML[INDEX_HTML.index('id="btn-source-mode-url"'):INDEX_HTML.index('id="btn-source-mode-file"')]
    assert btn_url.count("<svg") == 1
    out = _run_node_json(
        f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8");
class FakeElement {{
  constructor(tag, cls = "", hasIco = false) {{
    this.tagName = tag;
    this.className = cls;
    this._hasIco = hasIco;
    this.innerHTML = "";
    this._text = "";
  }}
  get innerText() {{ return this._text; }}
  set innerText(v) {{ this._text = String(v); }}
  closest(sel) {{
    if (sel === ".source-tab-btn" && this._parentBtn) return this._parentBtn;
    return null;
  }}
  querySelector(sel) {{
    return sel === ".vcp-ico" && this._hasIco ? {{}} : null;
  }}
}}
const urlBtn = new FakeElement("BUTTON", "source-tab-btn", true);
const urlSpan = new FakeElement("SPAN", "");
urlSpan._parentBtn = urlBtn;
const fileBtn = new FakeElement("BUTTON", "source-tab-btn", true);
const fileSpan = new FakeElement("SPAN", "");
fileSpan._parentBtn = fileBtn;

const sandbox = {{
  Element: FakeElement,
  window: {{}},
  localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  document: {{
    documentElement: {{ lang: "my", setAttribute: () => {{}} }},
    body: {{ classList: {{ toggle: () => {{}}, add: () => {{}}, remove: () => {{}} }} }},
    querySelectorAll: () => [],
    getElementById: () => null,
  }},
}};
sandbox.window = sandbox;
vm.runInNewContext(code, sandbox);
sandbox.setLanguage("my");
sandbox.window.vcpRenderUiTextWithIcons(urlSpan, "🔗 ဗီဒီယို လင့်ခ်");
sandbox.window.vcpRenderUiTextWithIcons(fileSpan, "📁 ဗီဒီယိုဖိုင် တင်ရန်");
console.log(JSON.stringify({{
  urlRendered: urlSpan.innerText,
  fileRendered: fileSpan.innerText,
  rawDictUrl: sandbox.t("recap_source_tab_url"),
}}));
"""
    )
    assert out["urlRendered"] == "ဗီဒီယို လင့်ခ်"
    assert "🔗" not in out["urlRendered"]
    assert out["fileRendered"] == "ဗီဒီယိုဖိုင် တင်ရန်"
    assert "📁" not in out["fileRendered"]
    assert out["rawDictUrl"] == "🔗 ဗီဒီယို လင့်ခ်"


def test_defect7_sticky_header_top_mask_and_zero_backdrop_regression():
    round_css = _round_css_slice()
    assert "html[data-theme] body header.top-nav" in round_css
    assert "background: var(--m-glass-solid) !important;" in round_css
    assert "html[data-theme] body .app-shell::before" in round_css
    assert "z-index: 174;" in round_css
    assert ".app-shell:before" in MONOLITH_CSS or ".app-shell::before" in MONOLITH_CSS
    assert "backdrop-filter" not in round_css.lower()
    # Static LF byte cap safety check
    total = sum(len(s.encode("utf-8")) for s in (STYLE_CSS, (STATIC / "js" / "app.js").read_text(encoding="utf-8"), I18N_JS))
    assert total <= 1_650_000
