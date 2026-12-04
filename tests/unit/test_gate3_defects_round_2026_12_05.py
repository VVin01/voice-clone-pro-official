"""Regression guards for Gate 3 UI/i18n defects fixed 2026-12-05."""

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


def test_item1_recap_step2_and_desktop_single_column_inside_480_shell() -> None:
    """Recap Step 2 stays stacked inside the 480px app shell and seek pills wrap."""
    src = _read(MONOLITH_SRC)
    compiled = _read(MONOLITH_CSS)
    tail = _read(STYLE_CSS)[12600:]
    for css_text in (src, tail):
        assert "html[data-theme] body #tab-recap #recap-step-2-body" in css_text or "#tab-recap #recap-step-2-body" in css_text
        assert "flex-direction: column" in css_text
        assert "#tab-recap #tb-panel-seek .seek-presets-pills" in css_text
        assert "flex-wrap: wrap" in css_text
    assert "#tb-panel-seek" in compiled
    assert "seek-presets-pills" in compiled


def test_item2_no_raw_tofu_ui_glyphs_in_index_html_and_admin_paren_clean() -> None:
    """No standalone tofu-prone UI glyphs remain in index.html markup or #tab-admin parens."""
    html = _read(INDEX_HTML)
    bad_chars = ["✕", "▾", "▼", "▲", "▸", "⌃", "›", "‹"]
    for ch in bad_chars:
        assert not re.search(rf">\s*{re.escape(ch)}\s*<", html), f"Raw glyph {ch!r} found in element body"
        assert f'aria-label="{ch}"' not in html, f"Raw glyph {ch!r} in aria-label"

    assert 'class="vcp-glyph-svg' in html

    # Check #tab-admin has no new literal parens inside added inline SVGs.
    admin_start = html.index('id="tab-admin"')
    admin_end = html.index("</section>", admin_start)
    admin_html = html[admin_start:admin_end]
    for svg_match in re.finditer(r"<svg\b[^>]*>.*?</svg>", admin_html, re.S):
        svg_src = svg_match.group(0)
        assert "(" not in svg_src and ")" not in svg_src, f"Parenthesis inside #tab-admin SVG: {svg_src}"


def test_item2_i18n_vcpRenderUiTextWithIcons_preserves_translations_and_swaps_dom_svg() -> None:
    """i18n translation strings stay intact while real Element nodes receive crisp SVG glyphs."""
    i18n_path = json.dumps(str(I18N_JS))
    out = _node_eval(
        f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({i18n_path}, 'utf8');

class FakeElement {{
  constructor(tag) {{
    this.tagName = tag;
    this.attributes = {{}};
    this.innerHTML = '';
    this._text = '';
    this.children = [];
  }}
  get innerText() {{ return this._text; }}
  set innerText(v) {{ this._text = String(v); }}
  get textContent() {{ return this._text; }}
  set textContent(v) {{ this._text = String(v); }}
  setAttribute(k, v) {{ this.attributes[k] = String(v); }}
  getAttribute(k) {{ return this.attributes[k] || null; }}
  hasAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attributes, k); }}
}}

const btnDown = new FakeElement('BUTTON');
btnDown.setAttribute('data-i18n', 'home_more_tools');
const closeBtn = new FakeElement('BUTTON');
closeBtn.setAttribute('data-i18n', 'btn_close');
const opt = new FakeElement('OPTION');
opt.setAttribute('data-i18n', 'home_more_tools');

const sandbox = {{
  Element: FakeElement,
  window: {{}},
  localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  document: {{
    documentElement: {{ lang: 'my', setAttribute: () => {{}} }},
    body: {{ classList: {{ toggle: () => {{}}, add: () => {{}}, remove: () => {{}} }} }},
    querySelectorAll: (sel) => {{
      if (sel === '[data-i18n]') return [btnDown, closeBtn, opt];
      return [];
    }},
    getElementById: () => null,
  }},
}};
sandbox.window = sandbox;
vm.runInNewContext(code, sandbox);
sandbox.setLanguage('my');
const rawVal = sandbox.t('home_more_tools');
console.log(JSON.stringify({{
  btnDownHtml: btnDown.innerHTML,
  closeBtnHtml: closeBtn.innerHTML,
  optText: opt.textContent,
  optHtml: opt.innerHTML,
  rawHasNoSvg: typeof rawVal === 'string' && !rawVal.includes('<svg'),
}}));
"""
    )
    data = json.loads(out)
    assert data["optHtml"] == ""  # <option> keeps plain textContent, never injected HTML
    assert data["rawHasNoSvg"] is True
    # Test explicit icon conversion helper directly
    out2 = _node_eval(
        f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({i18n_path}, 'utf8');
class FakeElement {{
  constructor(t) {{ this.tagName = t; this.innerHTML = ''; this._text = ''; }}
  get innerText() {{ return this._text; }}
  set innerText(v) {{ this._text = String(v); }}
}}
const el1 = new FakeElement('BUTTON');
const el2 = new FakeElement('BUTTON');
const sandbox = {{
  Element: FakeElement,
  window: {{}},
  localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  document: {{
    documentElement: {{ lang: 'my', setAttribute: () => {{}} }},
    body: {{ classList: {{ toggle: () => {{}}, add: () => {{}}, remove: () => {{}} }} }},
    querySelectorAll: () => [],
    getElementById: () => null,
  }},
}};
sandbox.window = sandbox;
vm.runInNewContext(code, sandbox);
sandbox.setLanguage('my');
sandbox.window.vcpRenderUiTextWithIcons(el1, '✕ Close');
sandbox.window.vcpRenderUiTextWithIcons(el2, 'More ▼');
console.log(JSON.stringify({{ h1: el1.innerHTML, h2: el2.innerHTML }}));
"""
    )
    d2 = json.loads(out2)
    assert "vcp-glyph-svg" in d2["h1"] and "Close" in d2["h1"] and "✕" not in d2["h1"]
    assert "vcp-glyph-svg" in d2["h2"] and "More" in d2["h2"] and "▼" not in d2["h2"]


def test_item3a_and_3c_myanmar_word_wrap_and_speed_capsule_rules() -> None:
    """Myanmar mode keeps normal syllable/word wrapping and speed/quality pills avoid cramping."""
    src = _read(MONOLITH_SRC)
    tail = _read(STYLE_CSS)[12600:]
    for css_text in (src, tail):
        assert "html[lang=\"my\"]" in css_text
        assert "word-break: normal" in css_text
        assert "overflow-wrap: break-word" in css_text
        assert "line-break: strict" in css_text
        assert "#tab-history .hub-row-badges .vcp-badge" in css_text
        assert "#speed-selector .speed-seg.active" in css_text
        assert "#tts-speed-picker .speed-seg.active" in css_text
        assert "#recap-quality-picker" in css_text
    assert "max-width: 356px" in src


def test_item3b_recap_step4_preserves_video_title_on_language_switch() -> None:
    """Setting a fetched or prefilled recap video title removes data-i18n and survives setLanguage('my')."""
    app_src = _read(APP_JS)
    i18n_src = _read(I18N_JS)
    assert "function setRecapInfoTitle(" in app_src
    assert 'tSpan.removeAttribute("data-i18n")' in app_src
    assert 'tSpan.setAttribute("data-i18n", "recap_default_video_title")' in app_src

    # Verify runtime behavior with i18n.js + extracted setRecapInfoTitle in Node VM
    out = _node_eval(
        f"""
const fs = require('fs');
const vm = require('vm');
const i18nCode = fs.readFileSync({json.dumps(str(I18N_JS))}, 'utf8');
const appCode = fs.readFileSync({json.dumps(str(APP_JS))}, 'utf8');

const mSetTitle = appCode.match(/function setRecapInfoTitle\\([\\s\\S]*?\\n\\}}/);
if (!mSetTitle) throw new Error('setRecapInfoTitle not found');

class FakeElement {{
  constructor(tag, id) {{
    this.tagName = tag;
    this.id = id;
    this.attrs = {{ 'data-i18n': 'recap_default_video_title' }};
    this._text = 'ဗီဒီယို ခေါင်းစဉ်';
    this.innerHTML = '';
  }}
  get innerText() {{ return this._text; }}
  set innerText(v) {{ this._text = String(v); }}
  get textContent() {{ return this._text; }}
  set textContent(v) {{ this._text = String(v); }}
  setAttribute(k, v) {{ this.attrs[k] = String(v); }}
  getAttribute(k) {{ return this.attrs[k] || null; }}
  removeAttribute(k) {{ delete this.attrs[k]; }}
  hasAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attrs, k); }}
}}

const titleEl = new FakeElement('SPAN', 'recap-info-title');
const sandbox = {{
  Element: FakeElement,
  state: {{ recapVideoTitle: '' }},
  window: {{}},
  localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  document: {{
    documentElement: {{ lang: 'en', setAttribute: () => {{}} }},
    body: {{ classList: {{ toggle: () => {{}}, add: () => {{}}, remove: () => {{}} }} }},
    querySelectorAll: (sel) => (sel === '[data-i18n]' && titleEl.hasAttribute('data-i18n') ? [titleEl] : []),
    getElementById: (id) => (id === 'recap-info-title' ? titleEl : null),
  }},
}};
sandbox.window = sandbox;
vm.runInNewContext(i18nCode + '\\n' + mSetTitle[0], sandbox);
sandbox.setRecapInfoTitle('Real Documentary Title 2026');
sandbox.setLanguage('my');
const afterLangMy = titleEl.innerText;
sandbox.setRecapInfoTitle('');
sandbox.setLanguage('my');
const afterClear = titleEl.textContent;
console.log(JSON.stringify({{ afterLangMy, afterClear }}));
"""
    )
    res = json.loads(out)
    assert res["afterLangMy"] == "Real Documentary Title 2026"
    assert res["afterClear"] == "ဗီဒီယို ခေါင်းစဉ်"


def test_item4_history_duration_pill_separation_and_open_unclamp() -> None:
    """Expanded history rows unclamp title and isolate voice text from static duration pill."""
    app_src = _read(APP_JS)
    src = _read(MONOLITH_SRC)
    tail = _read(STYLE_CSS)[12600:]
    assert 'class="hub-meta-voice"' in app_src
    for css_text in (src, tail):
        assert "#tab-history .hub-row.open .hub-row-title" in css_text
        assert "-webkit-line-clamp: unset" in css_text
        assert "#tab-history .hub-row-meta" in css_text
        assert "#tab-history .hub-duration-pill" in css_text
        assert "position: static" in css_text


def test_item5_empty_states_have_reactive_i18n_and_no_style_backdrop_regression() -> None:
    """Profile/VIP/History/Admin empty states carry data-i18n/data-adm-* and style.css stays clean."""
    app_src = _read(APP_JS)
    admin_src = _read(ADMIN_JS)
    for key in (
        'data-i18n="vip_grants_empty"',
        'data-i18n="admin_empty"',
        'data-i18n="live_jobs_empty"',
        'data-i18n="history_empty_hint"',
        'data-i18n="history_filter_empty"',
        'data-i18n="history_show_all"',
    ):
        assert key in app_src, f"Missing reactive {key} in app.js"
    assert "loadVipWalletHistory(true)" in app_src
    assert 'data-i18n="admin_empty"' in admin_src
    assert "data-adm-my=" in admin_src and "data-adm-en=" in admin_src

    style_lines = _read(STYLE_CSS).splitlines()
    gate3_start = next(i for i, line in enumerate(style_lines) if "Gate 3 Round" in line)
    gate3_tail = "\n".join(style_lines[gate3_start:]).lower()
    assert "backdrop-filter" not in gate3_tail
