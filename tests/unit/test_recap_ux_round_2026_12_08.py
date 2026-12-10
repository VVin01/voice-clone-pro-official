"""Regression tests for Recap UX Round v2 (2026-12-09):
- §3.0 Single visible stepper (#vcp-step-flow-bar bottom dock; #recap-steps-nav unrendered) + 4 step labels + locked-step gating
- §3.1 Step 1 source tabs, URL well (clear + paste), verify button states, info card + fast-path actions
- §3.2 Step 2 sticky preview, live player bar (play hidden when unplayable), ratio dropdown 1:1 sync, pill subtitle box, full-width blur sliders
- §3.3 / §4.2 / §4.3 Step 3 voice tune card (speed with localized suffix + pitch disabled on non-Edge with Burmese note) + job payload plumbing
- §4.1 PNG-only subtitle render-mode guard & §4.4 zero demo scaffolding in production
- §5 Hard voice-sample cost rule (zero synthesis/pool calls for VoxCPM & Gemini; live tuned preview for Edge & Nara)
- v1 Item 1 & Item 2 frontend (#btn-recap-new, startNewRecap(), sticky CTA unblock, ?tab=tab-recap&new=1 deep link)
- v1 Item 7 silent account-prefs save on subtitle/blur box moves (zero toast, position persisted)
- v1 Item 8 HF rolling probe sweep timeout/transport arity fix + repo-wide AST arity invariant
"""
from __future__ import annotations

import ast
import inspect
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.services import downloader as dl_mod
from app.services import hf_calibration as cal_mod
from app.services.ledger import get_or_create_user
from app.services.recap_engine import recap_pipeline as pipe_mod
from app.webapp import api as api_mod

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
APP_JS = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
I18N_JS = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")
MONOLITH_SRC = (STATIC / "css" / "monolith.src.css").read_text(encoding="utf-8")
MONOLITH_CSS = (STATIC / "css" / "monolith.css").read_text(encoding="utf-8")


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
    assert proc.returncode == 0, f"Node script failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ── §3.0 Single Visible Stepper (Bottom Dock ONLY) + Locked-Step Gating ─────

def test_bottom_step_dock_is_only_visible_stepper_and_gates_steps():
    assert 'id="vcp-step-flow-bar"' in INDEX_HTML
    assert 'id="vcp-sf-back"' in INDEX_HTML
    assert 'id="vcp-sf-title"' in INDEX_HTML
    assert 'id="vcp-sf-next"' in INDEX_HTML
    for step_n, label in (
        ("1", "1 ဗီဒီယို ထည့်သွင်းပါ"),
        ("2", "2 ဆက်တင် ချိန်ရန်"),
        ("3", "3 အသံ"),
        ("4", "4 စစ်ဆေးရန်"),
    ):
        assert f'data-dock-step="{step_n}"' in INDEX_HTML
        assert f'aria-label="{label}"' in INDEX_HTML

    # Top #recap-steps-nav stays unrendered in both source and compiled CSS
    assert re.search(r"#recap-steps-nav[\s\S]{0,260}?\{[^}]*display:\s*none\s*!important", MONOLITH_SRC)
    assert "#recap-steps-nav" in MONOLITH_CSS and "display:none!important" in MONOLITH_CSS

    wizard_slice = _between(APP_JS, "const RECAP_STEP_DONE =", "function _cleanStep4VoiceName(")
    init_slice = _between(APP_JS, "function initRecapSteps()", "// ── TAB 2: Recap Studio Configuration")

    out = _run_node_json(
        f"""
const fs = require("fs");
const vm = require("vm");
function makeEl(id, classes = [], attrs = {{}}) {{
    const set = new Set(classes);
    const listeners = {{}};
    const a = {{ ...attrs }};
    if (id) a.id = id;
    return {{
        id,
        textContent: "",
        innerText: "",
        value: "",
        disabled: false,
        style: {{}},
        _listeners: listeners,
        classList: {{
            add: (...cs) => cs.forEach(c => set.add(c)),
            remove: (...cs) => cs.forEach(c => set.delete(c)),
            toggle: (c, f) => {{ if (f === undefined) {{ set.has(c) ? set.delete(c) : set.add(c); return set.has(c); }} f ? set.add(c) : set.delete(c); return !!f; }},
            contains: (c) => set.has(c),
        }},
        setAttribute: (k, v) => {{ a[k] = String(v); }},
        getAttribute: (k) => (k in a ? a[k] : null),
        removeAttribute: (k) => {{ delete a[k]; }},
        hasAttribute: (k) => (k in a),
        addEventListener: (ev, fn) => {{ (listeners[ev] ||= []).push(fn); }},
        click: function() {{ (listeners.click || []).forEach(fn => fn({{ currentTarget: this, target: this }})); }},
        scrollIntoView: () => {{}},
    }};
}}
const els = {{
    "tab-recap": makeEl("tab-recap", ["tab-pane", "active"]),
    "recap-steps-nav": makeEl("recap-steps-nav"),
    "recap-step-1": makeEl("recap-step-1"),
    "recap-step-2": makeEl("recap-step-2", ["hidden"]),
    "recap-step-3": makeEl("recap-step-3", ["hidden"]),
    "recap-step-4": makeEl("recap-step-4", ["hidden"]),
    "recap-result-box": makeEl("recap-result-box", ["hidden"]),
    "recap-failed-box": makeEl("recap-failed-box", ["hidden"]),
    "recap-script-box": makeEl("recap-script-box", ["hidden"]),
    "vcp-step-flow-bar": makeEl("vcp-step-flow-bar"),
    "vcp-sf-back": makeEl("vcp-sf-back", ["is-hidden"]),
    "vcp-sf-title": makeEl("vcp-sf-title"),
    "vcp-sf-next": makeEl("vcp-sf-next", ["k3d-sec"]),
    "vcp-sf-next-lbl": makeEl("vcp-sf-next-lbl"),
    "btn-start-recap": makeEl("btn-start-recap"),
}};
let startClicks = 0;
els["btn-start-recap"].addEventListener("click", () => {{ startClicks++; }});
const dockDots = [1, 2, 3, 4].map(n => makeEl("", [], {{ "data-dock-step": String(n) }}));
const toasts = [];
let hasSrc = false;
const ctx = {{
    window: {{ scrollTo: () => {{}} }},
    localStorage: {{ getItem: () => null, setItem: () => {{}}, removeItem: () => {{}} }},
    requestAnimationFrame: (fn) => {{ try {{ fn(); }} catch (_) {{}} }},
    document: {{
        body: makeEl("body"),
        getElementById: (id) => els[id] || null,
        querySelector: () => null,
        querySelectorAll: (sel) => sel === "[data-dock-step]" ? dockDots : [],
    }},
    state: {{ recapSourceDuration: 60, user: {{ is_vip: true, is_admin: false }}, recapStepsInitialised: false }},
    haptic: () => {{}},
    showStudioToast: (msg, type) => toasts.push({{ msg, type }}),
    recapHasSource: () => hasSrc,
    recapNormalMaxSeconds: () => 600,
    recapDurationGateState: () => "clear",
    recapJobActive: () => false,
    refreshStickyCtas: () => {{}},
    refreshRecapStep4Output: () => {{}},
    refreshRecapStep4Eta: () => {{}},
    refreshRecapStep4Choices: () => {{}},
    updateRecapSplitCostHint: () => {{}},
    syncTelegramBackButton: () => {{}},
    resetRecapUrlVerification: () => {{}},
}};
ctx.window = Object.assign(ctx.window, ctx);
const i18nSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8");
vm.runInNewContext(i18nSrc + "; currentLang = 'my'; function t(k){{ return translations[currentLang][k] || k; }} function tf(k,p){{ let s=t(k); for(const [x,v] of Object.entries(p||{{}})) s=s.split('{{'+x+'}}').join(String(v)); return s; }}" + {json.dumps(wizard_slice + "\n" + init_slice)} + "; globalThis.__getStep = () => recapCurrentStep;", ctx);

ctx.initRecapSteps();
// Try advancing via dock Next & clicking locked Step 3 dot before Step 1 completes
els["vcp-sf-next"].click();
dockDots[2].click();
const lockedStep = ctx.__getStep();
const lockedToasts = toasts.map(x => x.msg);

// Complete Step 1 and step forward 1 -> 2 -> 3 -> 4 via dock Next
hasSrc = true;
ctx.markRecapStepDone(1, true);
els["vcp-sf-next"].click(); // -> Step 2
const atStep2 = {{ step: ctx.__getStep(), title: els["vcp-sf-title"].textContent, backHidden: els["vcp-sf-back"].classList.contains("is-hidden") }};
els["vcp-sf-next"].click(); // -> Step 3
els["vcp-sf-next"].click(); // -> Step 4
const atStep4 = {{ step: ctx.__getStep(), nextLbl: els["vcp-sf-next-lbl"].textContent }};
els["vcp-sf-next"].click(); // triggers #btn-start-recap

console.log(JSON.stringify({{
    lockedStep,
    lockedToasts,
    arias: dockDots.map(d => d.getAttribute("aria-label")),
    atStep2,
    atStep4,
    startClicks,
}}));
"""
    )
    assert out["lockedStep"] == 1
    assert out["lockedToasts"] == [
        "အဆင့် 1 ကို အရင် ပြီးအောင် လုပ်ပါ",
        "အဆင့် 1 ကို အရင် ပြီးအောင် လုပ်ပါ",
    ]
    assert out["arias"] == [
        "1 ဗီဒီယို ထည့်သွင်းပါ",
        "2 ဆက်တင် ချိန်ရန်",
        "3 အသံ",
        "4 စစ်ဆေးရန်",
    ]
    assert out["atStep2"] == {"step": 2, "title": "အဆင့် ၂ · ဆက်တင် ချိန်ရန်", "backHidden": False}
    assert out["atStep4"] == {"step": 4, "nextLbl": "ဖန်တီးမည်"}
    assert out["startClicks"] == 1


# ── §3.1 Step 1 Inventory ───────────────────────────────────────────────────

def test_step1_source_tabs_url_well_verify_states_and_fast_path():
    step1 = _between(INDEX_HTML, 'id="recap-step-1"', 'id="recap-step-2"')
    for marker in (
        'id="btn-source-mode-url"',
        'id="btn-source-mode-file"',
        'id="recap-url-well"',
        'id="recap-url-input"',
        'id="btn-recap-url-clear"',
        'id="btn-recap-url-paste"',
        'id="btn-fetch-recap-info"',
        'data-i18n="btn_analyze_video"',
        'id="recap-video-drop-zone"',
        'id="recap-free-terms-note"',
        'id="recap-video-info-box"',
        'id="recap-fast-path-bar"',
        'onclick="skipRecapToGenerate()"',
        'onclick="customizeRecapFromStep1()"',
        'id="recap-url-error-card"',
        'id="recap-overlimit-notice"',
    ):
        assert marker in step1, f"Missing Step 1 marker: {marker}"

    assert 'class="recap-notes-collapse mt-3"' in INDEX_HTML
    assert "window.skipRecapToGenerate = function()" in APP_JS
    assert "window.customizeRecapFromStep1 = function()" in APP_JS
    for key in ("btn_analyze_video", "btn_reanalyze_video", "btn_analyzing_video", "btn_paste_link"):
        assert f"{key}:" in I18N_JS


# ── §3.2 Step 2 Sticky Preview, Live Player, Ratio Sync & Pill Subtitle ─────

def test_step2_sticky_preview_live_player_ratio_sync_and_full_width_blur():
    step2 = _between(INDEX_HTML, 'id="recap-step-2"', 'id="recap-step-3"')
    assert step2.index('id="recap-step2-sticky-preview"') < step2.index('id="recap-preview-controls-group"')
    assert re.search(r"#recap-step2-sticky-preview[\s\S]{0,120}position:\s*sticky\s*!important", MONOLITH_SRC)
    assert "position:sticky!important" in MONOLITH_CSS

    for marker in (
        'id="vcp-live-player-bar"',
        'id="vcp-lpb-play"',
        'id="vcp-lpb-range"',
        'id="vcp-lpb-time"',
        'id="vcp-lpb-fs"',
        'id="vcp-ratio-dd-btn"',
        'id="vcp-ratio-dd-menu"',
        'id="vcp-sub-pill-live-text"',
        'id="recap-mirror-group"',
        'id="recap-subtitle-group"',
        'id="recap-blur-group"',
        'id="recap-logo-group"',
    ):
        assert marker in step2, f"Missing Step 2 marker: {marker}"

    # Pill subtitle styling & unchanged drag handler signatures (v1 Item 5)
    assert re.search(r"#preview-sub-box\s*\{[^}]*border-radius:\s*999px\s*!important", MONOLITH_SRC)
    assert "function enableVerticalDrag(boxElement, onUpdateY, getInitialY, getDeltaScale, getClampRange)" in APP_JS
    assert "function enableHorizontalDrag(boxElement, onUpdateX, getInitialX, getDeltaScaleX, getClampRange)" in APP_JS
    assert 'max="92" value="5" class="studio-slider" id="slider-sub-y"' in step2

    # Blur L2 X/Y/W/H sliders are 4 separate full-width .slider-group rows (§1 & §6)
    blur_l2 = _between(step2, 'id="recap-blur-l2-body"', 'id="recap-logo-group"')
    slider_groups = re.findall(r'<div class="slider-group[^"]*">[\s\S]*?<input[^>]+>\s*</div>', blur_l2)
    assert len(slider_groups) == 4
    for sg, sid in zip(slider_groups, ("slider-blur-x", "slider-blur-y", "slider-blur-w", "slider-blur-h")):
        assert f'id="{sid}"' in sg
        assert "half" not in sg and "grid-cols-2" not in sg

    # Node VM verification: 1:1 ratio sync + play button hidden when source is not playable inline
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
            toggle: (c, f) => {{ if (f === undefined) {{ set.has(c) ? set.delete(c) : set.add(c); return; }} f ? set.add(c) : set.delete(c); }},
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
const ratioCards = ["9:16", "16:9", "1:1", "Original"].map(r => makeEl("", r === "9:16" ? ["active"] : [], {{ "data-ratio": r }}));
const ddOpts = ["9:16", "16:9", "1:1", "Original"].map(r => makeEl("", r === "9:16" ? ["active"] : [], {{ "data-r": r }}));
const menu = makeEl("vcp-ratio-dd-menu");
menu._children = ddOpts;
const els = {{
    "vcp-lpb-play": makeEl("vcp-lpb-play", ["hidden"]),
    "vcp-lpb-range": makeEl("vcp-lpb-range", ["hidden"]),
    "vcp-lpb-time": makeEl("vcp-lpb-time", ["hidden"]),
    "vcp-lpb-spacer": makeEl("vcp-lpb-spacer"),
    "vcp-lpb-fs": makeEl("vcp-lpb-fs"),
    "vcp-ratio-dd-btn": makeEl("vcp-ratio-dd-btn"),
    "vcp-ratio-dd-menu": menu,
    "vcp-fs-modal": makeEl("vcp-fs-modal"),
    "vcp-fs-slot": makeEl("vcp-fs-slot"),
    "vcp-fs-close": makeEl("vcp-fs-close"),
}};
const canvasVideo = makeEl("canvas-video-player", ["hidden"]);
const ctx = {{
    window: {{}},
    localStorage: {{ getItem: () => null, setItem: () => {{}} }},
    state: {{ recapRatio: "9:16", recapPreviewState: "ready", recapPreviewStreamUrl: "", recapSourceDuration: 95 }},
    recapCanvasVideoObjectUrl: null,
    canvasVideo,
    haptic: () => {{}},
    t: (k) => k === "ratio_original" ? "Original" : k,
    syncLockedRecapDefaultsToState: () => {{}},
    updateCanvasMockupVisuals: () => {{}},
    setRecapPreviewLoading: () => {{}},
    document: {{
        getElementById: (id) => els[id] || null,
        addEventListener: () => {{}},
        querySelectorAll: (sel) => {{
            if (sel === "#recap-ratio-picker .ratio-btn") return ratioCards;
            if (sel === "#vcp-ratio-dd-menu .vcp-ratio-opt") return ddOpts;
            return [];
        }},
    }},
}};
vm.runInNewContext({json.dumps(ratio_and_lpb_js)}, ctx);
// 1. No playable stream -> play button stays hidden
ctx.window.syncRecapLivePlayerSource();
const hiddenWhenNoStream = els["vcp-lpb-play"].classList.contains("hidden");
// 2. Verified stream URL arrives -> play button unhides and wires canvasVideo.src
ctx.state.recapPreviewStreamUrl = "https://cdn.example.com/verified.mp4";
ctx.window.syncRecapLivePlayerSource();
const shownWhenStream = !els["vcp-lpb-play"].classList.contains("hidden");
const wiredSrc = canvasVideo.src;
// 3. Picking 16:9 in dropdown updates state.recapRatio AND #recap-ratio-picker active card
ddOpts[1].click();
const afterDropdown = {{
    ratio: ctx.state.recapRatio,
    card16Active: ratioCards[1].classList.contains("active"),
    ddText: els["vcp-ratio-dd-btn"].textContent,
}};
// 4. Clicking 1:1 in #recap-ratio-picker updates dropdown text & active option
ratioCards[2].click();
const afterAccordion = {{
    ratio: ctx.state.recapRatio,
    dd11Active: ddOpts[2].classList.contains("active"),
    ddText: els["vcp-ratio-dd-btn"].textContent,
}};
console.log(JSON.stringify({{ hiddenWhenNoStream, shownWhenStream, wiredSrc, afterDropdown, afterAccordion }}));
"""
    )
    assert out["hiddenWhenNoStream"] is True
    assert out["shownWhenStream"] is True
    assert out["wiredSrc"] == "https://cdn.example.com/verified.mp4"
    assert out["afterDropdown"] == {"ratio": "16:9", "card16Active": True, "ddText": "16:9"}
    assert out["afterAccordion"] == {"ratio": "1:1", "dd11Active": True, "ddText": "1:1"}


# ── §3.3, §4.2, §4.3 Step 3 Tune Card, Pitch Guard & Payload Plumbing ───────

def test_step3_tune_card_pitch_engine_guard_and_job_payload():
    step3 = _between(INDEX_HTML, 'id="recap-step-3"', 'id="recap-step-4"')
    for marker in (
        'id="recap-engine-picker"',
        'id="btn-preview-gemini-voice"',
        'id="btn-recap-edge-preview"',
        'id="btn-recap-persona-preview"',
        'id="vcp-voice-tune-card"',
        'id="vcp-vt-sp-r"',
        'id="vcp-vt-pt-r"',
        'id="vcp-vt-pitch-note"',
        'id="vcp-vt-sample-btn"',
        'id="vcp-vt-sample-note"',
    ):
        assert marker in step3

    # Legacy duplicate speed group is permanently unrendered via display: none !important + aria-hidden="true"
    assert 'id="recap-preview-speed-group" aria-hidden="true"' in step3
    assert re.search(
        r"#recap-pace-acc\s+#recap-preview-speed-group\s*\{[^}]*display:\s*none\s*!important",
        MONOLITH_SRC,
    )

    tune_slice = _between(
        APP_JS,
        "const parseTunePct =",
        "// 6. Narration Speed & Pacing",
    )
    locked_and_extras = _between(APP_JS, 'const RECAP_LOCKED_FILL = "blur";', "function collectAccountPrefs()")
    build_cfg = _between(APP_JS, "function buildRecapConfig(url)", "async function handleStartRecap()")

    out = _run_node_json(
        f"""
const fs = require("fs");
const vm = require("vm");
function makeEl(id, val = "") {{
    const set = new Set();
    const listeners = {{}};
    return {{
        id, value: val, textContent: "", disabled: false,
        classList: {{
            add: (...c) => c.forEach(x => set.add(x)),
            remove: (...c) => c.forEach(x => set.delete(x)),
            toggle: (c, f) => {{ f ? set.add(c) : set.delete(c); }},
            contains: (c) => set.has(c),
        }},
        addEventListener: (ev, fn) => {{ (listeners[ev] ||= []).push(fn); }},
        trigger: (ev) => (listeners[ev] || []).forEach(fn => fn()),
    }};
}}
const els = {{
    "vcp-vt-sp-r": makeEl("vcp-vt-sp-r", "12"),
    "vcp-vt-sp-m": makeEl("vcp-vt-sp-m"),
    "vcp-vt-sp-p": makeEl("vcp-vt-sp-p"),
    "vcp-vt-speed-val": makeEl("vcp-vt-speed-val"),
    "vcp-vt-pt-r": makeEl("vcp-vt-pt-r", "0"),
    "vcp-vt-pt-m": makeEl("vcp-vt-pt-m"),
    "vcp-vt-pt-p": makeEl("vcp-vt-pt-p"),
    "vcp-vt-pitch-val": makeEl("vcp-vt-pitch-val"),
    "vcp-vt-pitch-row": makeEl("vcp-vt-pitch-row"),
    "vcp-vt-pitch-note": makeEl("vcp-vt-pitch-note"),
    "vcp-vt-sample-btn": makeEl("vcp-vt-sample-btn"),
    "vcp-vt-sample-note": makeEl("vcp-vt-sample-note"),
}};
const ctx = {{
    window: {{}},
    localStorage: {{ getItem: () => null, setItem: () => {{}} }},
    state: {{
        recapTtsEngine: "voxcpm",
        recapSpeed: "+12%",
        recapPitch: "+0Hz",
        recapRatio: "9:16",
        recapOwnVoiceSelected: false,
        recapEdgeVoice: "thiha",
    }},
    haptic: () => {{}},
    canUseRecapRenderQuality: () => false,
    normalizeEdgeVoiceKey: (v) => v || "thiha",
    document: {{ getElementById: (id) => els[id] || null }},
}};
const i18nSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8");
vm.runInNewContext(i18nSrc + "; currentLang = 'my'; function t(k){{ return translations[currentLang][k] || k; }}" + {json.dumps(locked_and_extras + "\n" + tune_slice + "\n" + build_cfg)}, ctx);

const voxPitchDisabled = els["vcp-vt-pt-r"].disabled && !els["vcp-vt-pitch-note"].classList.contains("hidden");
const initSpeedText = els["vcp-vt-speed-val"].textContent;

ctx.state.recapTtsEngine = "gemini";
ctx.window.syncRecapTuneCardUi();
const gemPitchDisabled = els["vcp-vt-pt-r"].disabled && !els["vcp-vt-pitch-note"].classList.contains("hidden");

ctx.state.recapTtsEngine = "edge";
ctx.window.syncRecapTuneCardUi();
const edgePitchEnabled = !els["vcp-vt-pt-r"].disabled && els["vcp-vt-pitch-note"].classList.contains("hidden");

els["vcp-vt-sp-r"].value = "18";
els["vcp-vt-sp-r"].trigger("input");
els["vcp-vt-pt-r"].value = "-5";
els["vcp-vt-pt-r"].trigger("input");
const tunedSpeedText = els["vcp-vt-speed-val"].textContent;
const payloadEdge = ctx.buildRecapConfig("https://example.com/video.mp4");

console.log(JSON.stringify({{ voxPitchDisabled, gemPitchDisabled, edgePitchEnabled, initSpeedText, tunedSpeedText, payloadEdge }}));
"""
    )
    assert out["voxPitchDisabled"] is True
    assert out["gemPitchDisabled"] is True
    assert out["edgePitchEnabled"] is True
    assert out["initSpeedText"] == "+12% အကြံပြု"
    assert out["tunedSpeedText"] == "+18% မြန်"
    assert out["payloadEdge"]["voice_speed"] == "+18%"
    assert out["payloadEdge"]["voice_pitch"] == "-5Hz"

    # Backend schema & pipeline acceptance
    req = api_mod.RecapConfigRequest(
        url="https://example.com/video.mp4",
        tts_engine="edge",
        voice_speed="+18%",
        voice_pitch="-5Hz",
    )
    assert req.voice_speed == "+18%"
    assert req.voice_pitch == "-5Hz"
    assert "voice_pitch" in inspect.signature(dl_mod.MediaDownloader.generate_recap_video).parameters
    assert "voice_pitch" in inspect.signature(pipe_mod.run_recap_pipeline).parameters


# ── §4.1 PNG-Only Render-Mode Guard & §4.4 Zero Demo Scaffolding ────────────

def test_section4_png_only_render_mode_and_no_demo_scaffolding():
    sel_match = re.search(r'<select[^>]*id="recap-sub-render-mode"[^>]*>([\s\S]*?)</select>', INDEX_HTML)
    assert sel_match is not None
    opt_values = re.findall(r'value="([^"]+)"', sel_match.group(1))
    assert opt_values == ["timeline", "png"]

    for ok_mode in ("timeline", "png"):
        assert api_mod.RecapConfigRequest(url="https://example.com/v.mp4", sub_render_mode=ok_mode).sub_render_mode == ok_mode
    for bad_mode in ("ass", "karaoke", "soft"):
        assert api_mod.RecapConfigRequest(url="https://example.com/v.mp4", sub_render_mode=bad_mode).sub_render_mode == "timeline"

    for prod_text in (INDEX_HTML, APP_JS, I18N_JS, MONOLITH_SRC):
        for forbidden in (
            "ဗီဒီယို စမ်းထည့်",
            "demo_clip.mp4",
            "shoon_sample.wav",
            "action_movie_demo",
            "ကိုရီးယား အက်ရှင်ဇာတ်ကား",
        ):
            assert forbidden not in prod_text, f"Demo scaffolding leaked: {forbidden}"


# ── §5 Voice-Sample Cost Rule (Zero Pool Calls for VoxCPM/Gemini) ───────────

@pytest.mark.asyncio
async def test_section5_voice_sample_cost_rule_zero_pool_and_live_edge_nara(db_session, tmp_path, monkeypatch):
    sample_fn = _between(APP_JS, 'const VCP_CPU_FREE_SLUGS =', "window.previewSelectedTtsVoice =")
    tempo_fn = _between(APP_JS, "function speedTempoFactor(v)", "window.VCP_SPEED_OPTIONS =")
    tune_fn = _between(APP_JS, "const parseTunePct =", "// 6. Narration Speed & Pacing")

    out = _run_node_json(
        f"""
const vm = require("vm");
const calls = [];
function makeEl(id, val = "") {{
    const set = new Set();
    return {{
        id, value: val, textContent: "", disabled: false,
        classList: {{
            add: (...c) => c.forEach(x => set.add(x)),
            remove: (...c) => c.forEach(x => set.delete(x)),
            toggle: (c, f) => {{ f ? set.add(c) : set.delete(c); }},
            contains: (c) => set.has(c),
        }},
        addEventListener: () => {{}},
    }};
}}
const els = {{
    "recap-persona-select": makeEl("recap-persona-select", "komin"),
    "recap-edge-voice-select": makeEl("recap-edge-voice-select", "thiha"),
    "vcp-vt-sample-btn": makeEl("vcp-vt-sample-btn"),
    "vcp-vt-sample-note": makeEl("vcp-vt-sample-note"),
    "vcp-vt-pitch-note": makeEl("vcp-vt-pitch-note"),
    "vcp-vt-pitch-row": makeEl("vcp-vt-pitch-row"),
    "vcp-vt-sp-r": makeEl("vcp-vt-sp-r", "20"),
    "vcp-vt-speed-val": makeEl("vcp-vt-speed-val"),
    "vcp-vt-pt-r": makeEl("vcp-vt-pt-r", "-4"),
    "vcp-vt-pitch-val": makeEl("vcp-vt-pitch-val"),
    "vcp-vt-pt-m": makeEl("vcp-vt-pt-m"),
    "vcp-vt-pt-p": makeEl("vcp-vt-pt-p"),
}};
const ctx = {{
    window: {{}},
    URL: {{ createObjectURL: () => "blob:own", revokeObjectURL: () => {{}} }},
    GEMINI_VOICE_PREVIEW_DIR: "/static/audio/gemini",
    currentPreviewButton: null,
    state: {{
        recapTtsEngine: "voxcpm",
        recapVoice: "komin",
        recapSpeed: "+20%",
        recapPitch: "-4Hz",
        recapOwnVoiceSelected: false,
        recapOwnVoiceFile: null,
        selectedReferenceFile: null,
        recapOwnVoiceRefId: "",
        savedCustomVoiceId: "",
        recapEdgeVoice: "thiha",
    }},
    haptic: () => {{}},
    t: (k) => k,
    stopCurrentVoicePreview: () => {{}},
    showStudioToast: () => {{}},
    resolveGeminiPreviewVoice: () => "Kore",
    normalizeEdgeVoiceKey: (k) => k || "thiha",
    runSharedVoicePreview: async (url, _btn, tag, opts) => {{ calls.push({{ url, tag, opts: opts || null }}); }},
    document: {{ getElementById: (id) => els[id] || null }},
}};
vm.runInNewContext({json.dumps(tempo_fn + "\n" + tune_fn + "\n" + sample_fn)}, ctx);
(async () => {{
    // 1. VoxCPM persona -> stored static sample + local playbackRate (ZERO synthesis/pool call)
    await ctx.playRecapTunedSample(null);
    // 2. Gemini voice -> static MP3 + local playbackRate (ZERO synthesis/pool call)
    ctx.state.recapTtsEngine = "gemini";
    await ctx.playRecapTunedSample(null);
    // 3. Own Voice with NO stored sample -> disabled button + Burmese note + ZERO network calls
    ctx.state.recapTtsEngine = "voxcpm";
    ctx.state.recapOwnVoiceSelected = true;
    ctx.window.syncRecapTuneCardUi();
    const ownNoSampleState = {{
        disabled: els["vcp-vt-sample-btn"].disabled,
        noteShown: !els["vcp-vt-sample-note"].classList.contains("hidden"),
    }};
    const beforeCount = calls.length;
    await ctx.playRecapTunedSample(null);
    const afterCount = calls.length;
    // 4. Nara local CPU voice -> live /api/voices/nara-sample/{{slug}}?rate=...
    ctx.state.recapOwnVoiceSelected = false;
    els["recap-persona-select"].value = "shoon";
    ctx.state.recapVoice = "shoon";
    await ctx.playRecapTunedSample(null);
    // 5. Edge voice -> live /api/voices/edge-sample/{{key}}?rate=...&pitch=...
    ctx.state.recapTtsEngine = "edge";
    await ctx.playRecapTunedSample(null);
    console.log(JSON.stringify({{ calls, ownNoSampleState, beforeCount, afterCount }}));
}})();
"""
    )
    assert out["ownNoSampleState"] == {"disabled": True, "noteShown": True}
    assert out["beforeCount"] == out["afterCount"] == 2
    assert out["calls"][0] == {
        "url": "/api/voices/sample/komin",
        "tag": "persona:komin",
        "opts": {"playbackRate": 1.2},
    }
    assert out["calls"][1] == {
        "url": "/static/audio/gemini/preview_kore.mp3",
        "tag": "gemini:Kore",
        "opts": {"playbackRate": 1.2},
    }
    assert out["calls"][2]["url"] == "/api/voices/free-sample/shoon?rate=%2B20%25"
    assert out["calls"][3]["url"] == "/api/voices/edge-sample/thiha?rate=%2B20%25&pitch=-4Hz"
    for banned in ("/api/voices/generate", "/api/recap/generate", "/api/tts"):
        assert banned not in sample_fn

    # Verify backend Nara live preview endpoint creates zero jobs & passes chosen rate
    user, _ = await get_or_create_user(db_session, telegram_id=945501)
    monkeypatch.setattr(api_mod.settings, "storage_root", tmp_path / "storage")
    captured_nara: dict = {}

    class _FakeNaraEngine:
        def __init__(self, *, work_dir, rate="+12%"):
            captured_nara["rate"] = rate

        def generate_channel99_voice(self, text, voice_slug, output_path=None):
            captured_nara["text"] = text
            captured_nara["slug"] = voice_slug
            p = Path(output_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"RIFF" + b"\x00" * 1500)
            return p

    import app.services.recap_engine.nara_tts_engine as nara_mod
    monkeypatch.setattr(nara_mod, "NaraTTSEngine", _FakeNaraEngine)
    resp = await api_mod.get_nara_voice_sample_audio("shoon", rate="+20%", user=user)
    assert resp.status_code == 200
    assert captured_nara["rate"] == "+20%"
    assert captured_nara["slug"] == "shoon"
    assert 0 < len(captured_nara["text"]) <= 160


# ── v1 Item 1 & Item 2 (Frontend): #btn-recap-new, startNewRecap & new=1 ────

def test_item1_and_item2_new_recap_button_reset_sticky_cta_and_deeplink():
    result_box = _between(INDEX_HTML, 'id="recap-result-box"', 'id="recap-failed-box"')
    assert 'id="btn-recap-new"' in result_box
    assert 'onclick="startNewRecap()"' in result_box
    assert 'data-i18n="btn_new_recap"' in result_box
    assert result_box.index('id="btn-recap-send-telegram"') < result_box.index('id="btn-recap-new"')
    assert 'btn_new_recap: "🎬 Recap အသစ် ဖန်တီးမည်"' in I18N_JS
    assert 'btn_new_recap: "🎬 Create a new recap"' in I18N_JS

    deeplink_fn = _between(APP_JS, "async function checkStartupDeepLinks()", "if (jobId) {")
    assert 'tabParam === "tab-recap" && urlParams.get("new") === "1"' in deeplink_fn
    assert "startNewRecap();" in deeplink_fn

    sticky_fn = _between(APP_JS, "const STICKY_CTA_PAIRS =", "function setupStickyCtas()")
    wizard_slice = _between(APP_JS, "const RECAP_STEP_DONE =", "function _cleanStep4VoiceName(")

    out = _run_node_json(
        f"""
const vm = require("vm");
function makeEl(id, classes = []) {{
    const set = new Set(classes);
    return {{
        id, value: "", innerText: "", textContent: "", disabled: false,
        querySelector: () => ({{ innerText: "ဖန်တီးမည်" }}),
        pause: () => {{}}, load: () => {{}}, removeAttribute: () => {{}}, setAttribute: () => {{}},
        scrollIntoView: () => {{}},
        classList: {{
            add: (...c) => c.forEach(x => set.add(x)),
            remove: (...c) => c.forEach(x => set.delete(x)),
            toggle: (c, f) => {{ if (f === undefined) {{ set.has(c) ? set.delete(c) : set.add(c); return; }} f ? set.add(c) : set.delete(c); }},
            contains: (c) => set.has(c),
        }},
    }};
}}
const els = {{
    "tab-recap": makeEl("tab-recap", ["tab-pane", "active"]),
    "recap-step-1": makeEl("recap-step-1", ["hidden"]),
    "recap-step-2": makeEl("recap-step-2", ["hidden"]),
    "recap-step-3": makeEl("recap-step-3", ["hidden"]),
    "recap-step-4": makeEl("recap-step-4"),
    "recap-result-box": makeEl("recap-result-box"), // visible after SUCCESS
    "recap-failed-box": makeEl("recap-failed-box"),
    "recap-result-player": makeEl("recap-result-player"),
    "recap-url-input": Object.assign(makeEl("recap-url-input"), {{ value: "https://youtu.be/finished123" }}),
    "btn-recap-url-clear": makeEl("btn-recap-url-clear", ["show"]),
    "btn-start-recap": makeEl("btn-start-recap"),
    "sticky-cta-recap": makeEl("sticky-cta-recap"),
    "btn-start-recap-sticky": makeEl("btn-start-recap-sticky"),
    "vcp-step-flow-bar": makeEl("vcp-step-flow-bar", ["hidden"]),
}};
const ctx = {{
    window: {{ scrollTo: () => {{}}, resetRecapUploadPreview: () => {{}} }},
    localStorage: {{ removeItem: () => {{}} }},
    requestAnimationFrame: (fn) => {{ try {{ fn(); }} catch (_) {{}} }},
    state: {{
        recapVerifiedSourceUrl: "https://youtu.be/finished123",
        lastRecapInfo: {{ title: "Old Movie" }},
        recapVideoTitle: "Old Movie",
        recapJobId: "rc_done_1",
        recapSourceDuration: 60,
        user: {{ is_vip: true }},
    }},
    haptic: () => {{}},
    t: (k) => k,
    tf: (k) => k,
    showStudioToast: () => {{}},
    recapHasSource: () => Boolean(ctx.state.recapVerifiedSourceUrl),
    recapNormalMaxSeconds: () => 600,
    recapDurationGateState: () => "clear",
    recapJobIsActive: () => false,
    resetRecapUrlVerification: () => {{}},
    refreshRecapStep4Output: () => {{}},
    refreshRecapStep4Eta: () => {{}},
    refreshRecapStep4Choices: () => {{}},
    updateRecapSplitCostHint: () => {{}},
    syncTelegramBackButton: () => {{}},
    document: {{
        body: makeEl("body"),
        getElementById: (id) => els[id] || null,
        querySelector: () => null,
        querySelectorAll: () => [],
    }},
}};
vm.runInNewContext({json.dumps(sticky_fn + "\n" + wizard_slice)} + '; stickyCtaInView["btn-start-recap"] = false; globalThis.__getStep = () => recapCurrentStep; globalThis.__getDone = () => RECAP_STEP_DONE;', ctx);
// Simulate post-SUCCESS state on Step 4 with result box visible -> sticky CTA is force-hidden
[1, 2, 3].forEach(s => ctx.markRecapStepDone(s, true));
ctx.showRecapStep(4);
const stickyHiddenDuringResult = els["sticky-cta-recap"].classList.contains("hidden");

// Click #btn-recap-new -> startNewRecap()
ctx.startNewRecap();
const afterReset = {{
    step: ctx.__getStep(),
    resultHidden: els["recap-result-box"].classList.contains("hidden"),
    failedHidden: els["recap-failed-box"].classList.contains("hidden"),
    urlVal: els["recap-url-input"].value,
    verifiedUrl: ctx.state.recapVerifiedSourceUrl,
    lastInfo: ctx.state.lastRecapInfo,
    jobId: ctx.state.recapJobId,
    stepsDone: [1, 2, 3].map(s => ctx.__getDone()[s]),
}};
// When a new source completes and reaches Step 4, sticky CTA is NO LONGER blocked by result box
ctx.state.recapVerifiedSourceUrl = "https://youtu.be/fresh456";
[1, 2, 3].forEach(s => ctx.markRecapStepDone(s, true));
ctx.showRecapStep(4);
const stickyVisibleOnFreshStep4 = !els["sticky-cta-recap"].classList.contains("hidden");

console.log(JSON.stringify({{ stickyHiddenDuringResult, afterReset, stickyVisibleOnFreshStep4 }}));
"""
    )
    assert out["stickyHiddenDuringResult"] is True
    assert out["afterReset"]["step"] == 1
    assert out["afterReset"]["resultHidden"] is True
    assert out["afterReset"]["failedHidden"] is True
    assert out["afterReset"]["urlVal"] == ""
    assert out["afterReset"]["verifiedUrl"] is None
    assert out["afterReset"]["lastInfo"] is None
    assert out["afterReset"]["jobId"] is None
    assert out["stickyVisibleOnFreshStep4"] is True


# ── v1 Item 7: Silent Subtitle/Blur Move Persists Without Toast ─────────────

def test_item7_subtitle_blur_box_moves_persist_silently_without_toast():
    prefs_slice = _between(APP_JS, "function showPrefsSavedNote()", "function setupAccountPrefs()")

    out = _run_node_json(
        f"""
const vm = require("vm");
const toasts = [];
const puts = [];
let subY = 5;
let story = "pov";
const ctx = {{
    window: {{}},
    userPrefsSaveTimer: null,
    state: {{ _lastBoxMoveTs: 0 }},
    t: (k) => k,
    showStudioToast: (msg, type) => toasts.push({{ msg, type }}),
    collectAccountPrefs: () => ({{ recapSubMargin: subY, recapStoryStyle: story }}),
    cacheAccountPrefs: () => {{}},
    getAuthHeaders: () => ({{}}),
    fetch: async (_url, opts) => {{ puts.push(JSON.parse(opts.body)); return {{ ok: true }}; }},
    setTimeout: (fn) => {{ fn(); return 1; }},
    clearTimeout: () => {{}},
    document: {{ querySelector: () => null }},
}};
vm.runInNewContext({json.dumps(prefs_slice)}, ctx);
(async () => {{
    // 1. Moving subtitle slider / box saves via PUT with ZERO toast
    subY = 22;
    ctx.saveAccountPrefsSoon({{ target: {{ id: "slider-sub-y", closest: () => null }} }});
    await new Promise(r => setImmediate(r));
    const afterSubSlider = {{ puts: puts.length, savedMargin: puts[0].preferences.recapSubMargin, toasts: toasts.length }};

    // 2. Canvas drag pointerup (#preview-blur-box) saves via PUT with ZERO toast
    subY = 35;
    ctx.saveAccountPrefsSoon({{ target: {{ id: "", closest: (sel) => sel.includes("#preview-blur-box") ? {{}} : null }} }});
    await new Promise(r => setImmediate(r));
    const afterCanvasDrag = {{ puts: puts.length, savedMargin: puts[1].preferences.recapSubMargin, toasts: toasts.length }};

    // 3. Non-box account preference change STILL fires live_prefs_saved toast
    story = "funny";
    ctx.saveAccountPrefsSoon({{ target: {{ id: "story-style-funny", closest: () => null }} }});
    await new Promise(r => setImmediate(r));
    const afterNonBox = {{ puts: puts.length, toasts: toasts.map(x => x.msg) }};

    console.log(JSON.stringify({{ afterSubSlider, afterCanvasDrag, afterNonBox }}));
}})();
"""
    )
    assert out["afterSubSlider"] == {"puts": 1, "savedMargin": 22, "toasts": 0}
    assert out["afterCanvasDrag"] == {"puts": 2, "savedMargin": 35, "toasts": 0}
    assert out["afterNonBox"] == {"puts": 3, "toasts": ["live_prefs_saved"]}


# ── v1 Item 8: HF Probe-Sweep Arity Fix & Repo-Wide AST Invariant ───────────

def test_item8_hf_rolling_probe_sweep_classifies_timeout_without_type_error(monkeypatch):
    monkeypatch.setattr(cal_mod.hf_ledger, "load_pool_state", lambda **kw: {})
    monkeypatch.setattr(
        cal_mod,
        "plan_rolling_probe_candidates",
        lambda pool, **kw: [SimpleNamespace(token="hf_tok_a"), SimpleNamespace(token="hf_tok_b")],
    )
    monkeypatch.setattr(cal_mod, "select_calibration_space", lambda spaces, **kw: "owner/voxcpm-space")
    monkeypatch.setattr(cal_mod, "_record_last_rolling_probe_ts", lambda ts: None)

    def _raise_timeout(*_args, **_kwargs):
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(cal_mod, "_invoke_gradio_endpoint", _raise_timeout)

    res = cal_mod.run_rolling_probe_sweep(
        tokens=["hf_tok_a", "hf_tok_b"],
        spaces=["owner/voxcpm-space"],
        client_factory=lambda space, tok: object(),
        max_consecutive_transport_errors=2,
    )
    assert res["skipped"] is False
    assert res["probed_count"] == 0
    assert res["aborted_reason"] == "transport_errors"


def test_item8_ast_invariant_no_two_positional_arg_calls_in_app():
    target_names = {"_is_pair_space_timeout", "_is_pair_transport_error"}
    offenders: list[str] = []
    for py_path in sorted((ROOT / "app").rglob("*.py")):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn_name = None
            if isinstance(node.func, ast.Name):
                fn_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                fn_name = node.func.attr
            if fn_name in target_names and len(node.args) != 1:
                rel = py_path.relative_to(ROOT).as_posix()
                offenders.append(f"{rel}:{node.lineno} ({fn_name} with {len(node.args)} positional args)")
    assert offenders == [], f"Wrong-arity call sites found: {offenders}"
