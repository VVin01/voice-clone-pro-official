"""Regression tests for the 2026-12-04 Mini App UI polish round.

Covers:
  1. Notification pills & toasts (#live-jobs-pill, .studio-toast all 4 types,
     .floating-alert-card, progress fills) legibility in Alabaster light and Noir dark.
  2. Sticky CTA, live-jobs pill, floating alert, and Admin settings save bar clearance
     above the 5-tab .bottom-nav (~79px) and 4-tab #monolith-adm-dock.
  3. Empty #home-expiry-pill hidden/cleared when a user has no active time grant,
     while active expiring grants still render '⏳ N ရက်ကျန်'.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
APP_JS = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
STYLE_CSS = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
MONOLITH_SRC_CSS = (STATIC / "css" / "monolith.src.css").read_text(encoding="utf-8")
MONOLITH_CSS = (STATIC / "css" / "monolith.css").read_text(encoding="utf-8")


def _extract_fn(source: str, name: str) -> str:
    marker = f"function {name}("
    start = source.index(marker)
    brace = source.index("{", start)
    depth = 0
    for idx in range(brace, len(source)):
        ch = source[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start : idx + 1]
    raise AssertionError(f"Unbalanced braces in {name}")


def test_home_expiry_pill_node_behavior():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")

    fn_src = _extract_fn(APP_JS, "paintHomeExpiryPill")
    script = f"""
{fn_src}
const classes = new Set(["vcp-badge", "vcp-badge-gold", "hidden"]);
const pill = {{
  textContent: "stale-text",
  innerText: "stale-text",
  classList: {{
    add: (...c) => c.forEach(x => classes.add(x)),
    remove: (...c) => c.forEach(x => classes.delete(x)),
    toggle: (c, force) => {{
      if (force === undefined) {{
        if (classes.has(c)) classes.delete(c); else classes.add(c);
      }} else if (force) classes.add(c);
      else classes.delete(c);
    }},
    contains: (c) => classes.has(c),
  }},
}};
Object.defineProperty(pill, "innerText", {{
  get() {{ return pill.textContent; }},
  set(v) {{ pill.textContent = String(v); }},
}});
global.document = {{ getElementById: (id) => (id === "home-expiry-pill" ? pill : null) }};
global.tf = (key, vars) => (key === "vip_grant_days_left" ? `${{vars.d}} ရက်ကျန်` : key);

paintHomeExpiryPill({{ earliest_days_left: null, earliest_expires_at: null, expiring_soon: false }});
const afterNull = {{
  text: pill.textContent,
  hidden: classes.has("hidden"),
  expSoon: classes.has("exp-soon"),
}};

paintHomeExpiryPill({{ earliest_days_left: 5, earliest_expires_at: "2026-12-09T00:00:00Z", expiring_soon: true }});
const afterGrant = {{
  text: pill.textContent,
  hidden: classes.has("hidden"),
  expSoon: classes.has("exp-soon"),
}};

paintHomeExpiryPill({{ earliest_days_left: undefined, earliest_expires_at: null }});
const afterClear = {{
  text: pill.textContent,
  hidden: classes.has("hidden"),
  expSoon: classes.has("exp-soon"),
}};

console.log(JSON.stringify({{ afterNull, afterGrant, afterClear }}));
"""
    res = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    out = json.loads(res.stdout.strip())

    assert out["afterNull"] == {"text": "", "hidden": True, "expSoon": False}
    assert out["afterGrant"] == {"text": "⏳ 5 ရက်ကျန်", "hidden": False, "expSoon": True}
    assert out["afterClear"] == {"text": "", "hidden": True, "expSoon": False}


def test_home_expiry_pill_wired_into_profile_and_cache_paths():
    load_fn = _extract_fn(APP_JS, "loadUserProfile")
    cache_fn = _extract_fn(APP_JS, "paintCachedUserHeader")
    assert "paintHomeExpiryPill(data)" in load_fn
    assert "paintHomeExpiryPill(data)" in cache_fn
    assert '<span class="vcp-badge vcp-badge-gold hidden" id="home-expiry-pill"></span>' in INDEX_HTML


def test_hidden_badge_rule_beats_inline_flex_in_monolith_and_style():
    # A3 inline-flex rule for .vcp-badge must be overridden cleanly by V22 hidden rule afterwards
    idx_inline_flex = MONOLITH_SRC_CSS.index("display: inline-flex !important;")
    idx_hidden_fix = MONOLITH_SRC_CSS.index("#home-expiry-pill.hidden")
    assert idx_hidden_fix > idx_inline_flex

    for css_text in (MONOLITH_SRC_CSS, STYLE_CSS):
        assert "#home-expiry-pill.hidden" in css_text
        assert "#home-expiry-pill:empty" in css_text
        assert ".vcp-badge.hidden" in css_text
        assert "display: none !important;" in css_text

    # Compiled monolith.css must contain minified V22 selectors & display:none!important
    assert "#home-expiry-pill.hidden" in MONOLITH_CSS
    assert "#home-expiry-pill:empty" in MONOLITH_CSS


def test_light_theme_toast_and_live_pill_contrast_rules_present():
    # Light-mode live jobs pill must override dark-mode white text and white progress fill
    for needle in (
        'html[data-theme="light"] body #live-jobs-pill.live-jobs-pill',
        'html[data-theme="light"] body #live-jobs-pill .live-jobs-pill-stage',
        'html[data-theme="light"] body #live-jobs-pill .live-jobs-pill-dismiss',
        'html[data-theme="light"] body .live-jobs-pill-fill',
        'html[data-theme="light"] body #studio-toast-el.studio-toast .toast-close',
        'html[data-theme="light"] body .studio-toast.success .toast-icon',
        'html[data-theme="light"] body .studio-toast.error .toast-icon',
        'html[data-theme="light"] body .studio-toast.warning .toast-icon',
        'html[data-theme="light"] body .studio-toast.info .toast-icon',
        'html[data-theme="light"] body .floating-alert-card',
        "background: var(--m-bar-active) !important;",
    ):
        assert needle in MONOLITH_SRC_CSS, f"Missing in monolith.src.css: {needle}"

    for needle in ("#live-jobs-pill", ".studio-toast.success", ".studio-toast.error", ".studio-toast.warning", ".studio-toast.info"):
        assert needle in MONOLITH_CSS, f"Missing in compiled monolith.css: {needle}"

    assert 'html[data-theme="light"] .live-jobs-pill .live-jobs-pill-stage' in STYLE_CSS
    assert 'html[data-theme="light"] .live-jobs-pill-fill' in STYLE_CSS


def test_sticky_cta_and_bottom_bars_clear_dock_height():
    # None of the Monolith floating bottom bars may regress to + 68px (under ~79px dock)
    assert "calc(max(10px, env(safe-area-inset-bottom, 10px)) + 68px)" not in MONOLITH_SRC_CSS
    for needle in (
        "calc(max(10px, env(safe-area-inset-bottom, 10px)) + 92px) !important;",
        "#sticky-cta-recap:not(.hidden) ~ #live-jobs-pill:not(.hidden)",
        "z-index: 210 !important;",
        "z-index: 215 !important;",
    ):
        assert needle in MONOLITH_SRC_CSS

    assert "+92px" in MONOLITH_CSS or "+ 92px" in MONOLITH_CSS
    assert "+ 92px" in STYLE_CSS
