"""Regression tests for Recap Full Demo Design Port (2026-12-11):
- Step 1: monochrome SVG icons on dropzone & notes summary, #recap-fast-path-bar hidden,
  exact i18n .closest() compatibility for FakeElement test mocks.
- Step 2: Demo 144x256 / 280x158 / 204x204 frame, floating corner reset, hidden
  #preview-hint-tag / #canvas-source-label / #recap-preview-ratio-group, clean blur box,
  neutral toggles/sliders, syncRecapLivePlayerSource triggers updateCanvasMockupVisuals().
- Step 3: compact Monolith vertical spacing above Bottom Dock, hidden duplicate
  .recap-step-next-row, 3D voice sample keycaps, SVG <use href="#vcp-vol-ico"/> under
  the 350-char button span constraint.
- Bottom Dock (#vcp-step-flow-bar): sleek 12x3px (24px active) hairline dots.
- Guardrails: zero backdrop-filter in the 2026-12-11 CSS block, LF byte cap <= 1,650,000,
  and zero demo scaffolding strings leaked into production assets.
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

FULL_PORT_MARKER = "/* ── Recap Full Demo Design Port (2026-12-11): Steps 1–3 & Bottom Dock ── */"
STEP2_DEMO_MARKER = "/* ── Recap Step 2 Match Demo Round (2026-12-10): Items 1–4 ── */"
CSS_DEFECTS_MARKER = "/* ── Recap CSS Defects Mini-Round (2026-12-10): Items 1–7 ── */"


def _full_port_slice() -> str:
    assert FULL_PORT_MARKER in MONOLITH_SRC
    start = MONOLITH_SRC.index(FULL_PORT_MARKER)
    end = MONOLITH_SRC.index(STEP2_DEMO_MARKER, start)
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


def test_css_slice_order_and_zero_backdrop_filter():
    fp_idx = MONOLITH_SRC.index(FULL_PORT_MARKER)
    s2_idx = MONOLITH_SRC.index(STEP2_DEMO_MARKER)
    cd_idx = MONOLITH_SRC.index(CSS_DEFECTS_MARKER)
    assert fp_idx < s2_idx < cd_idx
    css = _full_port_slice()
    assert "backdrop-filter" not in css


def test_step1_demo_parity_icons_fast_path_and_i18n_closest():
    css = _full_port_slice()
    assert "#tab-recap #recap-step-1 #recap-fast-path-bar" in css
    assert "display: none !important;" in css
    assert 'class="vcp-notes-summary-main"' in INDEX_HTML
    assert 'class="vcp-ico vcp-notes-ico"' in INDEX_HTML
    assert re.search(r'id="recap-drop-icon"[^>]*>\s*<svg\b', INDEX_HTML), (
        "#recap-drop-icon must render monochrome SVG upload glyph"
    )

    # Compiled monolith.css carries Step 1/Dock Demo classes
    assert ".vcp-notes-summary-main" in MONOLITH_CSS

    # Node harness verifying vcpRenderUiTextWithIcons handles both .source-tab-btn
    # and .recap-notes-collapse without combined selector strings in el.closest().
    data = _run_node_json(
        """
        const fs = require('fs');
        const vm = require('vm');
        function FakeEl(parentCls, hasSvg) {
            const p = { querySelector: (s) => (s === '.vcp-ico' && hasSvg ? {} : null) };
            this.tagName = 'SPAN';
            this.dataset = {};
            this.innerText = '';
            this.closest = (sel) => (sel === parentCls ? p : null);
        }
        const ctx = {
            console,
            Element: FakeEl,
            window: {},
            localStorage: { getItem: () => null, setItem: () => {} },
            document: {
                documentElement: { lang: 'my', setAttribute: () => {} },
                body: { classList: { toggle: () => {}, add: () => {}, remove: () => {} } },
                querySelectorAll: () => [],
                getElementById: () => null,
            },
        };
        ctx.window = ctx;
        vm.createContext(ctx);
        vm.runInContext(fs.readFileSync('app/webapp/static/js/i18n.js', 'utf8'), ctx);
        ctx.setLanguage('my');
        const notesEl = new FakeEl('.recap-notes-collapse', true);
        ctx.window.vcpRenderUiTextWithIcons(notesEl, 'ℹ️ သတိပြုရန်နှင့် ကန့်သတ်ချက်များ');
        const linkEl = new FakeEl('.source-tab-btn', true);
        ctx.window.vcpRenderUiTextWithIcons(linkEl, '🔗 ဗီဒီယို လင့်ခ်');
        console.log(JSON.stringify({ notes: notesEl.innerText, link: linkEl.innerText }));
        """
    )
    assert data["notes"] == "သတိပြုရန်နှင့် ကန့်သတ်ချက်များ"
    assert data["link"] == "ဗီဒီယို လင့်ခ်"


def test_step2_demo_parity_frame_floating_reset_and_live_placeholder_hide():
    css = _full_port_slice()
    for selector in (
        "#canvas-source-label",
        "#preview-hint-tag",
        "#recap-preview-ratio-group",
        "#btn-preview-corner-reset",
        "#recap-mockup-frame",
        "#preview-blur-box .box-resize-handle",
        "#recap-mirror-row",
        ".studio-slider",
    ):
        assert selector in css, f"Missing Step 2 Demo selector in CSS: {selector}"

    for dim in ("144px", "256px", "280px", "158px", "204px"):
        assert dim in css, f"Missing Demo mockup dimension {dim}"

    # Hiding #canvas-no-thumb when stream reveals <video> without still image
    body = APP_JS.split("window.syncRecapLivePlayerSource = function()", 1)[1].split("if (pBtn && canvasVideo)", 1)[0]
    assert "noStill" in body
    assert "updateCanvasMockupVisuals" in body


def test_step3_demo_parity_compact_layout_and_preview_svg_buttons():
    css = _full_port_slice()
    assert "#tab-recap #recap-step-3 .recap-step-next-row" in css
    assert "#tab-recap #vcp-voice-tune-card .vcp-vt-sample-btn" in css
    assert "#tab-recap .preview-recap-voice-btn .preview-icon svg" in css
    assert 'symbol id="vcp-vol-ico"' in INDEX_HTML

    for btn_id in ("btn-preview-gemini-voice", "btn-recap-edge-preview", "btn-recap-persona-preview"):
        m = re.search(rf'<button[^>]*id="{btn_id}"[\s\S]{{0,350}}</button>', INDEX_HTML)
        assert m, f"{btn_id} exceeded 350-char frozen test bound or missing"
        assert 'href="#vcp-vol-ico"' in m.group(0)


def test_bottom_dock_hairline_dots_lf_cap_and_no_demo_scaffolding():
    css = _full_port_slice()
    assert "#tab-recap #vcp-step-flow-bar .vcp-sf-dot" in css
    assert "width: 12px !important;" in css
    assert "height: 3px !important;" in css
    assert "width: 24px !important;" in css

    lf_total = sum(
        len(p.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8"))
        for p in (STATIC / "css" / "style.css", STATIC / "js" / "app.js", STATIC / "js" / "i18n.js")
    )
    assert lf_total <= 1_650_000, f"Static LF byte sum {lf_total} exceeds 1,650,000 budget"

    for token in (
        "ဗီဒီယို စမ်းထည့်",
        "demo_clip.mp4",
        "shoon_sample.wav",
        "action_movie_demo",
        "ကိုရီးယား အက်ရှင်ဇာတ်ကား",
    ):
        for name, src in (
            ("index.html", INDEX_HTML),
            ("app.js", APP_JS),
            ("i18n.js", I18N_JS),
            ("style.css", STYLE_CSS),
            ("monolith.src.css", MONOLITH_SRC),
        ):
            assert token not in src, f"Demo scaffolding token {token!r} leaked into {name}"
