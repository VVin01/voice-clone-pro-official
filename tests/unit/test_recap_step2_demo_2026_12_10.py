"""Regression tests for Recap Step 2: match the demo (2026-12-10):
- Item 1: Viewport-locked Step 2 shell (body.vcp-on-step-2) so only #recap-preview-controls-group scrolls below #recap-step2-sticky-preview
- Item 2: Single visible Step 2 continue control (#vcp-sf-next; duplicate #recap-step-2 .recap-step-next-row hidden via CSS while preserving Step 1/3 & frozen pins)
- Item 3: #tb-panel-seek hidden via CSS to match Demo (voice_clone_pro_recap_demo.html / run_real_miniapp_step2_demo.py) + .seek-pill-btn[data-sec] seek wiring into live player bar
- Item 4: Subtitle pill (#preview-sub-box / .vcp-sub-pill-preview-text) wraps cleanly without ellipsis truncation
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
APP_JS = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
I18N_JS = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")
STYLE_CSS = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
MONOLITH_SRC = (STATIC / "css" / "monolith.src.css").read_text(encoding="utf-8")
MONOLITH_CSS = (STATIC / "css" / "monolith.css").read_text(encoding="utf-8")

STEP2_DEMO_MARKER = "/* ── Recap Step 2 Match Demo Round (2026-12-10): Items 1–4 ── */"
CSS_DEFECTS_MARKER = "/* ── Recap CSS Defects Mini-Round (2026-12-10): Items 1–7 ── */"


def _step2_demo_slice() -> str:
    assert STEP2_DEMO_MARKER in MONOLITH_SRC
    start = MONOLITH_SRC.index(STEP2_DEMO_MARKER)
    end = MONOLITH_SRC.index(CSS_DEFECTS_MARKER, start)
    return MONOLITH_SRC[start:end]


def _between(src: str, start_marker: str, end_marker: str) -> str:
    s = src.index(start_marker)
    e = src.index(end_marker, s)
    return src[s:e]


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


def test_item1_step2_viewport_locked_flex_shell_and_internal_scroll_only():
    css = _step2_demo_slice()
    assert re.search(
        r"body\.vcp-on-step-2\s*\{[^}]*height:\s*100dvh\s*!important;[^}]*overflow:\s*hidden\s*!important;",
        css,
    )
    for selector in (
        "body.vcp-on-step-2 #app main.content-viewport:has(#tab-recap.active)",
        "body.vcp-on-step-2 #tab-recap > .recap-streamlined-container",
        "body.vcp-on-step-2 #tab-recap #recap-step-2",
        "body.vcp-on-step-2 #tab-recap #recap-step-2-body",
        "body.vcp-on-step-2 #tab-recap #recap-step2-sticky-preview",
        "body.vcp-on-step-2 #tab-recap #recap-preview-controls-group",
    ):
        assert selector in css, f"Missing Step 2 locked layout selector: {selector}"

    assert "flex: 0 0 auto !important;" in css
    assert "flex: 1 1 0 !important;" in css
    assert "overflow-y: auto !important;" in css
    assert "border-bottom: 1px solid var(--m-bd) !important;" in css

    # Compiled monolith CSS contains Step 2 viewport lock and sticky preview pin intact
    assert "body.vcp-on-step-2" in MONOLITH_CSS
    assert "overflow-y:auto!important" in MONOLITH_CSS
    assert re.search(r"#recap-step2-sticky-preview[\s\S]{0,120}position:\s*sticky\s*!important", MONOLITH_SRC)
    assert "position:sticky!important" in MONOLITH_CSS

    # refreshRecapStepDock() toggles vcp-on-step-2 strictly on active Step 2 with no modals
    wizard_slice = _between(APP_JS, "const RECAP_STEP_DONE =", "function _cleanStep4VoiceName(")
    out = _run_node_json(
        f"""
const vm = require("vm");
function makeEl(id, classes = [], attrs = {{}}) {{
    const set = new Set(classes);
    return {{
        id, textContent: "", innerText: "", value: "", disabled: false, style: {{}},
        classList: {{
            add: (...cs) => cs.forEach(c => set.add(c)),
            remove: (...cs) => cs.forEach(c => set.delete(c)),
            toggle: (c, f) => (f === undefined ? (set.has(c) ? (set.delete(c), false) : (set.add(c), true)) : (f ? set.add(c) : set.delete(c))),
            contains: (c) => set.has(c),
        }},
        setAttribute: () => {{}},
        getAttribute: () => null,
        addEventListener: () => {{}},
        querySelector: () => null,
        querySelectorAll: () => [],
        scrollIntoView: () => {{}},
    }};
}}
const els = {{
    "vcp-step-flow-bar": makeEl("vcp-step-flow-bar"),
    "tab-recap": makeEl("tab-recap", ["tab-pane", "active"]),
    "recap-step-1": makeEl("recap-step-1"),
    "recap-step-2": makeEl("recap-step-2", ["hidden"]),
    "recap-step-3": makeEl("recap-step-3", ["hidden"]),
    "recap-step-4": makeEl("recap-step-4", ["hidden"]),
    "recap-result-box": makeEl("recap-result-box", ["hidden"]),
    "recap-failed-box": makeEl("recap-failed-box", ["hidden"]),
    "recap-script-box": makeEl("recap-script-box", ["hidden"]),
    "vcp-sf-back": makeEl("vcp-sf-back"),
    "vcp-sf-title": makeEl("vcp-sf-title"),
    "vcp-sf-next": makeEl("vcp-sf-next"),
}};
const bodyClasses = new Set();
const sandbox = {{
    window: {{ scrollTo: () => {{}} }},
    t: (k) => k,
    tf: (k) => k,
    haptic: () => {{}},
    showStudioToast: () => {{}},
    requestAnimationFrame: () => {{}},
    state: {{ recapSourceDuration: 60, user: {{ is_vip: true, is_admin: false }} }},
    recapHasSource: () => true,
    recapJobActive: () => false,
    recapNormalMaxSeconds: () => 600,
    recapDurationGateState: () => "clear",
    refreshStickyCtas: () => {{}},
    refreshRecapStep4Output: () => {{}},
    refreshRecapStep4Eta: () => {{}},
    refreshRecapStep4Choices: () => {{}},
    updateRecapSplitCostHint: () => {{}},
    syncTelegramBackButton: () => {{}},
    document: {{
        body: {{
            setAttribute: () => {{}},
            classList: {{
                toggle: (c, f) => (f ? bodyClasses.add(c) : bodyClasses.delete(c)),
                contains: (c) => bodyClasses.has(c),
            }},
        }},
        getElementById: (id) => els[id] || null,
        querySelector: () => null,
        querySelectorAll: () => [],
    }},
}};
sandbox.window = Object.assign(sandbox.window, sandbox);
vm.runInNewContext({json.dumps(wizard_slice)}, sandbox);
sandbox.markRecapStepDone(1, true);
sandbox.showRecapStep(1);
const step1Lock = bodyClasses.has("vcp-on-step-2");
sandbox.showRecapStep(2);
const step2Lock = bodyClasses.has("vcp-on-step-2");
els["tab-recap"].classList.remove("active");
sandbox.refreshRecapStepDock();
const otherTabLock = bodyClasses.has("vcp-on-step-2");
console.log(JSON.stringify({{ step1Lock, step2Lock, otherTabLock }}));
"""
    )
    assert out == {"step1Lock": False, "step2Lock": True, "otherTabLock": False}


def test_item2_step2_single_visible_continue_control_via_monolith_css():
    css = _step2_demo_slice()
    m = re.search(r"#tab-recap #recap-step-2 \.recap-step-next-row\s*\{([^}]+)\}", css)
    assert m and "display: none !important;" in m.group(1)
    # Scope boundary (§4): Step 1 and Step 3 inline rows are untouched
    assert "#recap-step-1 .recap-step-next-row" not in css
    assert "#recap-step-3 .recap-step-next-row" not in css
    # Frozen DOM pins & dock continue control preserved
    assert '<div class="recap-step-next-row mt-3">' in INDEX_HTML
    assert 'id="vcp-sf-next"' in INDEX_HTML
    assert re.search(r"#recap-step-2\s+\.recap-step-next-row[^{]*\{[^}]*display:none!important", MONOLITH_CSS)


def test_item3_time_jump_matches_demo_and_wires_seek_pills():
    css = _step2_demo_slice()
    m = re.search(r"#tab-recap #tb-panel-seek\s*\{([^}]+)\}", css)
    assert m and "display: none !important;" in m.group(1)
    assert re.search(r"#tab-recap\s+#tb-panel-seek[^{]*\{[^}]*display:none!important", MONOLITH_CSS)

    # Frozen DOM & CSS markers remain intact
    assert 'id="tb-panel-seek"' in INDEX_HTML
    assert 'data-sec="15"' in INDEX_HTML
    assert "#tab-recap #tb-panel-seek .seek-presets-pills" in MONOLITH_SRC

    # Node VM verification: clicking a seek pill wires into canvasVideo, #vcp-lpb-range, #vcp-lpb-time
    ratio_and_lpb_js = _between(
        APP_JS,
        'const ratioBtns = document.querySelectorAll("#recap-ratio-picker .ratio-btn");',
        "const parseTunePct =",
    )
    out = _run_node_json(
        f"""
const vm = require("vm");
function makeEl(id, classes = [], attrs = {{}}) {{
    const set = new Set(classes);
    const listeners = {{}};
    return {{
        id, textContent: "", value: "0", src: "", muted: true, paused: true, duration: 0, currentTime: 0,
        _attrs: {{ ...attrs }},
        classList: {{
            add: (...cs) => cs.forEach(c => set.add(c)),
            remove: (...cs) => cs.forEach(c => set.delete(c)),
            toggle: (c, f) => (f === undefined ? (set.has(c) ? (set.delete(c), false) : (set.add(c), true)) : (f ? set.add(c) : set.delete(c))),
            contains: (c) => set.has(c),
        }},
        setAttribute: function(k, v) {{ this._attrs[k] = String(v); }},
        getAttribute: function(k) {{ return k in this._attrs ? this._attrs[k] : null; }},
        removeAttribute: function(k) {{ delete this._attrs[k]; if (k === "src") this.src = ""; }},
        addEventListener: (ev, fn) => {{ (listeners[ev] ||= []).push(fn); }},
        querySelectorAll: function() {{ return this._children || []; }},
        click: function() {{ (listeners.click || []).forEach(fn => fn({{ stopPropagation: () => {{}} }})); }},
    }};
}}
const seek15 = makeEl("", [], {{ "data-sec": "15" }});
const menu = makeEl("vcp-ratio-dd-menu");
menu._children = [];
const canvasVideo = makeEl("canvas-video-player", ["hidden"]);
canvasVideo.src = "/sample.mp4";
canvasVideo.duration = 73;
const els = {{
    "vcp-lpb-play": makeEl("vcp-lpb-play"),
    "vcp-lpb-range": makeEl("vcp-lpb-range"),
    "vcp-lpb-time": makeEl("vcp-lpb-time"),
    "vcp-lpb-spacer": makeEl("vcp-lpb-spacer", ["hidden"]),
    "vcp-lpb-fs": makeEl("vcp-lpb-fs"),
    "vcp-ratio-dd-btn": makeEl("vcp-ratio-dd-btn"),
    "vcp-ratio-dd-menu": menu,
}};
const sandbox = {{
    window: {{}},
    state: {{ recapRatio: "9:16", recapSourceDuration: 73, recapPreviewStreamUrl: "/sample.mp4", recapPreviewState: "ready" }},
    recapCanvasVideoObjectUrl: "",
    canvasVideo,
    haptic: () => {{}},
    syncRecapRatioDropdownUi: () => {{}},
    syncLockedRecapDefaultsToState: () => {{}},
    updateCanvasMockupVisuals: () => {{}},
    setRecapPreviewLoading: () => {{}},
    document: {{
        getElementById: (id) => els[id] || null,
        querySelectorAll: (sel) => {{
            if (sel === ".seek-pill-btn[data-sec]") return [seek15];
            return [];
        }},
        addEventListener: () => {{}},
    }},
}};
sandbox.window = sandbox;
vm.runInNewContext({json.dumps(ratio_and_lpb_js)}, sandbox);
seek15.click();
console.log(JSON.stringify({{
    currentTime: canvasVideo.currentTime,
    videoHidden: canvasVideo.classList.contains("hidden"),
    rangeVal: els["vcp-lpb-range"].value,
    timeText: els["vcp-lpb-time"].textContent,
}}));
"""
    )
    assert out == {
        "currentTime": 15,
        "videoHidden": False,
        "rangeVal": str(round((15 / 73) * 1000)),
        "timeText": "0:15 / 1:13",
    }


def test_item4_subtitle_pill_unellipsised_full_text():
    css = _step2_demo_slice()
    m_pill = re.search(r"#tab-recap \.vcp-sub-pill-preview-text\s*\{([^}]+)\}", css)
    assert m_pill
    rule = m_pill.group(1)
    assert "white-space: normal !important;" in rule
    assert "overflow: visible !important;" in rule
    assert "text-overflow: clip !important;" in rule
    assert "word-break: normal !important;" in rule
    assert re.search(
        r"\.vcp-sub-pill-preview-text[^}]*\{[^}]*white-space:normal!important;overflow:visible!important;text-overflow:clip!important",
        MONOLITH_CSS,
    )
    assert 'id="vcp-sub-pill-live-text" data-i18n="recap_sub_pill_sample">ဒီဇာတ်လမ်းကို ကြည့်ကြရအောင်<' in INDEX_HTML
    assert 'recap_sub_pill_sample: "ဒီဇာတ်လမ်းကို ကြည့်ကြရအောင်"' in I18N_JS


def test_step2_round_zero_backdrop_and_static_asset_budget():
    css = _step2_demo_slice()
    assert "backdrop-filter" not in css.lower()
    total = sum(
        len(p.read_text(encoding="utf-8").encode("utf-8"))
        for p in (STATIC / "css" / "style.css", STATIC / "js" / "app.js", STATIC / "js" / "i18n.js")
    )
    assert total <= 1_650_000, f"Static asset budget exceeded: {total}"
