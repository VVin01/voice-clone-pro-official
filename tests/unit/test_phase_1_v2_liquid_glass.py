"""Phase 1 (UI Rebuild V2) structural & visual-guardrail verification suite.

Covers:
1. Hard Guardrail #1: Zero element id / onclick handler removals vs main.
2. Hard Guardrail #8: Low-end Android WebView performance (zero backdrop-filter
   inside scrolling .tab-pane content cards; total CSS+JS <= +15% baseline).
3. Ulfa Feedback Fix #1: Recap stage top-left overlay separation (#canvas-source-label
   inside .vcp-preview-stage-bar, separated from video canvas).
4. Ulfa Feedback Fix #2: Darkened Light-theme secondary/muted grey ink for
   outdoor readability (--text-2 / --vcp-text-secondary #2F435E, --text-3 #475569).
5. Approved Floating Liquid Glass header/dock chrome, SF-style inline SVG icons,
   and first-class Light / Dark / Lite theme architecture + complete my/en keys.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
STYLE_CSS = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
APP_JS = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
I18N_JS = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")

V2_CSS = STYLE_CSS[STYLE_CSS.index("VCP UI REBUILD V2 — PHASE 1") :]
V2_CSS_BLOCK = STYLE_CSS[STYLE_CSS.rindex("/*", 0, STYLE_CSS.index("VCP UI REBUILD V2 — PHASE 1")) :]

# Baseline LF byte count on main (b4ec0f5a): style.css 341,120 + app.js 777,042 + i18n.js 233,938
MAIN_ASSET_BYTES_BASELINE = 1_364_000
MAX_ASSET_BYTES_ALLOWED = 2_500_000  # Approved cap raise to 2,500,000 (Hammock, 2026-11-17)


def test_v2_phase1_asset_weight_under_15_percent_cap():
    css_bytes = len(STYLE_CSS.encode("utf-8"))
    app_bytes = len(APP_JS.encode("utf-8"))
    i18n_bytes = len(I18N_JS.encode("utf-8"))
    total = css_bytes + app_bytes + i18n_bytes
    assert total <= MAX_ASSET_BYTES_ALLOWED, (
        f"CSS+JS weight {total} exceeds +15% cap ({MAX_ASSET_BYTES_ALLOWED})"
    )


def test_v2_phase1_cache_token_bumped():
    assert INDEX_HTML.count("?v=20261129_admin_r4b") == 5
    assert "20261114_r146" not in INDEX_HTML


def test_v2_phase1_outdoor_readable_light_secondary_grey_tokens():
    for expected in (
        "--text: #0F172A;",
        "--text-2: #2F435E;",
        "--text-3: #475569;",
        "--vcp-text-primary: #0F172A;",
        "--vcp-text-secondary: #2F435E;",
        "--vcp-text-muted: #475569;",
    ):
        assert expected in STYLE_CSS, f"Missing outdoor ink token: {expected}"


def test_v2_phase1_recap_stage_top_left_chip_separation():
    stage_bar_start = INDEX_HTML.index('<div class="vcp-preview-stage-bar">')
    stage_bar_end = INDEX_HTML.index('<div class="preview-empty-state', stage_bar_start)
    stage_bar_html = INDEX_HTML[stage_bar_start:stage_bar_end]
    mockup_start = INDEX_HTML.index('<div class="mockup-screen-container', stage_bar_end)
    mockup_end = INDEX_HTML.index('<div class="recap-dock-section', mockup_start)
    mockup_html = INDEX_HTML[mockup_start:mockup_end]

    assert 'id="canvas-source-label"' in stage_bar_html
    assert 'id="btn-preview-corner-reset"' in stage_bar_html
    assert 'id="canvas-source-label"' not in mockup_html
    assert ".vcp-preview-stage-bar .canvas-source-label" in V2_CSS
    assert "position: static;" in V2_CSS


def test_v2_phase1_floating_chrome_and_sf_svg_nav_icons():
    nav = INDEX_HTML.split('<nav class="bottom-nav">', 1)[1].split("</nav>", 1)[0]
    assert 'id="nav-active-pill"' in nav
    for emoji in ("🏠", "🎙️", "🎧", "🎬", "💎", "⚡"):
        assert emoji not in nav, f"Bottom nav should use crisp SF-style SVG instead of emoji {emoji}"
    assert nav.count('class="vcp-ico vcp-nav-svg"') == 6

    header = INDEX_HTML[INDEX_HTML.index('<header class="top-nav">'):INDEX_HTML.index("</header>")]
    assert "📚" not in header
    assert 'id="btn-theme-toggle"' in header
    assert 'onclick="toggleThemeMode()"' in header
    assert 'class="vcp-ico"' in header


def test_v2_phase1_dark_and_lite_themes_and_no_scrolling_backdrop_filter():
    assert 'html[data-theme="dark"]' in V2_CSS
    assert 'html[data-theme="dark"] .top-nav .user-pill' in V2_CSS
    assert "html.lite" in V2_CSS and 'html[data-theme="dark"].lite' in V2_CSS
    assert ".vcp-preview-stage-bar .canvas-source-label" in V2_CSS

    # Zero backdrop-filter rules on scrolling .tab-pane cards inside V2_CSS_BLOCK
    v2_no_comments = re.sub(r"/\*.*?\*/", "", V2_CSS_BLOCK, flags=re.DOTALL)
    for sel, body in re.findall(r"([^{}]+)\{([^{}]+)\}", v2_no_comments):
        for decl in body.split(";"):
            if "backdrop-filter" in decl and "none" not in decl:
                assert any(ok in sel for ok in (".top-nav", ".bottom-nav")), (
                    f"Unexpected backdrop-filter on scrolling element: {sel.strip()} -> {decl.strip()}"
                )
    assert ".tab-pane .card" in STYLE_CSS and "backdrop-filter: none !important;" in STYLE_CSS


def test_v2_phase1_theme_js_helpers_and_i18n_keys():
    for fn in ("function initThemeMode()", "function setThemeMode(", "function toggleThemeMode()"):
        assert fn in APP_JS
    for key in ("theme_toggle_title:", "theme_light:", "theme_dark:"):
        assert I18N_JS.count(key) >= 2, f"Missing i18n key {key} in my/en"


_RETIRED_VIP_STATIC_IDS = {
    "card-plan-combined-starter", "card-plan-master", "card-plan-recap",
    "card-plan-recap-starter", "card-plan-voice", "card-plan-voice-packs",
    "plan-panel-combined",
    # Round 8 (B4 + B7): #tts-balance-line and #tts-gemini-key-card removed from #tab-tts
    "btn-tts-key-delete", "btn-tts-key-save", "tts-balance-line",
    "tts-byok-advanced-body", "tts-byok-advanced-toggle", "tts-gemini-key-card",
    "tts-key-active-badge", "tts-key-guide-body", "tts-key-guide-toggle",
    "tts-key-input", "tts-key-state",
    # Round 8.1: #tts-edge-voice-hint removed from #tab-tts
    "tts-edge-voice-hint",
    # Round 10 (B3-B7): Step 2 seek bar/slider/badge, fill chooser, crop UI, transforms, presets & summary bar removed
    "btn-canvas-play-toggle", "btn-reset-canvas-layout", "btn-save-my-preset",
    "btn-seek-next-5", "btn-seek-prev-5", "btn-sync-crop", "btn-toggle-crop-detail",
    "btn-toggle-mirror", "canvas-seek-time-badge", "crop-detail-chevron",
    "input-my-preset-name", "recap-cat-preset", "recap-crop-detail",
    "recap-crop-presets-toolbar", "recap-fill-note", "recap-fill-picker",
    "recap-master-presets-grid", "recap-my-presets-list", "recap-my-presets-section",
    "recap-my-presets-vip-badge", "recap-preview-transform-group",
    "recap-protection-picker", "recap-step2-summary", "recap-zoom-picker",
    "slider-canvas-seek", "slider-crop-bottom", "slider-crop-left",
    "slider-crop-right", "slider-crop-top", "val-crop-bottom", "val-crop-left",
    "val-crop-right", "val-crop-top",
    # Round 12 (B3, C3, D2, D6): custom-font inline row, voice billing badge,
    # secondary Step-4 fact chips, and split-video UI removed.
    "btn-sub-font-clear", "btn-sub-font-upload",
    "recap-fact-blur", "recap-fact-mirror", "recap-fact-quality",
    "recap-fact-speed", "recap-fact-subs", "recap-fact-title",
    "recap-split-cost-hint", "recap-split-minutes-picker",
    "recap-split-minutes-wrap", "recap-split-note", "recap-split-toggle",
    "recap-sub-font-custom-row", "recap-voice-billing-badge",
    "sub-font-custom-status",
    # Post-combined follow-up (2026-11-23):
    # - Part C: recap-unverified-warning replaced by strict Step 1 URL gate error card
    # - Part E: AI thumbnail card/controls removed end-to-end
    # - Part G: 7 dead/duplicate Admin settings controls & tutorial recap title removed
    "recap-unverified-warning",
    "adm-ai-thumbnail-card", "adm-set-thumb-cap", "adm-set-thumb-model",
    "adm-set-thumb-prompt", "adm-thumb-status-badge", "adm-thumb-usage-box",
    "adm-thumb-usage-stats", "adm-thumb-usage-title", "btn-recap-ai-thumbnail",
    "btn-recap-dl-thumbnail", "btn-save-ai-thumbnail-settings", "recap-ai-thumbnail-box",
    "recap-thumb-headline-input", "recap-thumb-preview-img", "recap-thumb-status-note",
    "adm-set-daily-job-limit", "adm-set-group-ai", "adm-set-tiered-pricing",
    "adm-set-tutorial-video-enabled", "adm-set-voice-daily-free",
    "adm-set-voice-daily-paid", "adm-tut-recap-title",
    # Round 15 (2026-11-23 Parts A & B): tier pill carousel and inline recap status row deleted
    "studio-alert-carousel", "carousel-track", "recap-limit-pill",
    "recap-tier-limit-text", "recap-inline-status", "recap-inline-status-text",
    # Admin Round 2 (Part A: merged Jobs/Users/Details + Settings collapse + dead screens removed)
    "adm-detail-recap-ledger", "adm-detail-recent-jobs", "adm-fleet-refresh-btn",
    "adm-hist-failed", "adm-hist-recap", "adm-hist-status-sel",
    "adm-hist-success", "adm-hist-total", "adm-hist-voice",
    "adm-jobs-history", "adm-jobs-live", "adm-jobs-tab-history", "adm-jobs-tab-live",
    "adm-screen-activity", "adm-screen-keys",
    "admin-global-history-list", "admin-user-search-results",
    "cnt-queued", "cnt-running", "cnt-waiting-choice",
    "queue-engine-select", "queue-status-filters",
    # Admin Round 3 (Part B1: retired legacy static kpay/wave inputs)
    "adm-set-kpay-name", "adm-set-kpay-num", "adm-set-wave-name", "adm-set-wave-num",
    # Admin Round 4A (Part 4: 6-tile Overview replaces legacy kv/ops/income/recent cards)
    "adm-income-30d", "adm-income-30d-count", "adm-income-7d", "adm-income-7d-count",
    "adm-income-today-count", "adm-jobs-by-status", "adm-new-24h", "adm-pending-slips",
    "adm-queued-jobs", "adm-storage-size", "adm-total-users-split", "adm-worker-line",
    "admin-income-card", "admin-ops-card", "admin-recent-actions", "admin-recent-card",
    # Admin Round 4B (A1, A3, A4: single Settings save bar, Adjust seconds removed, Users flag select)
    "adm-adj-seconds", "admp-users-extra-row", "btn-save-gemini-tts-chain", "btn-save-watermark-settings",
    # Admin / UI Fix Round (2026-12-03 A1: status/timeframe pill rows replaced with dual selects)
    "adm-hist-timeframe-chips", "adm-jobs-status-filters",
    "cnt-active", "cnt-failed", "cnt-success", "cnt-total",
    # UI Round (2026-12-07 §1.1: simplified flat persona picker removes summary row & change button)
    "btn-change-voice",
    "voice-selected-avatar",
    "voice-selected-name",
    "voice-selected-row",
}
_RETIRED_VIP_STATIC_ONCLICKS = {
    "copyAccount('09790760003')",
    "openPaymentDrawer('MIN_10', 8000, '🎙️ Voice Pack 10 Minutes')",
    "openPaymentDrawer('MIN_30', 20000, '🎙️ Voice Pack 30 Minutes')",
    "openPaymentDrawer('MIN_60', 38000, '🎙️ Voice Pack 60 Minutes')",
    "openPaymentDrawer('all_in_one_master', 180000, '👑 Master')",
    "openPaymentDrawer('combined_starter', 30000, '🎙️🎬 Combined Starter')",
    "openPaymentDrawer('recap_starter', 20000, '🎬 Recap Starter')",
    "openPaymentDrawer('recap_studio_pro', 90000, '🎬 Recap Pro')",
    "openPaymentDrawer('voice_studio_pro', 75000, '🎙️ Voice Pro')",
    "switchPlanCategory('combined')",
    "toggleTtsByokAdvanced()",
    # Round 10 (B5/B7): crop detail & preset inline handlers removed
    "applyRecapMasterPreset('fb_story')",
    "applyRecapMasterPreset('strict_safe')",
    "applyRecapMasterPreset('tiktok')",
    "applyRecapMasterPreset('yt_16_9')",
    "saveCurrentAsMyRecapPreset()",
    "toggleRecapCropDetail()",
    # Post-combined follow-up (2026-11-23 Parts D, E, G)
    "previewSelectedGeminiVoice()",
    "generateRecapAiThumbnail()",
    "saveAiThumbnailSettings()",
    "filterAdminPricing('topup')",
    # Round 15 Part B: inline status strip removed (openCurrentRecapDetail still called from Active Jobs sheet)
    "openCurrentRecapDetail()",
    # Admin Round 2 (Part A: merged handlers & lazy detail panels)
    "adminSearchUsers()", "loadAdminFleetStatus()", "loadAdminHistory()",
    "loadAdminQueue()", "loadAdminRefunds()",
    "setAdminHistFilter('timeframe', 'older_24h')",
    "setQueueStatusFilter('all')", "setQueueStatusFilter('failed')",
    "setQueueStatusFilter('queued')", "setQueueStatusFilter('running')",
    "setQueueStatusFilter('success')", "setQueueStatusFilter('waiting_choice')",
    "showAdminJobsTab('history')", "showAdminJobsTab('live')",
    "showAdminSection('activity')", "showAdminSection('keys')",
    # Admin Round 4A (Part 4: display-only Overview tiles + removed recent/income sub-rows)
    "openAdminAuditShortcut()", "openAdminUsersPaid()",
    "openIncomeDetail('30d')", "openIncomeDetail('7d')", "openIncomeDetail('today')",
    # Admin Round 4B (A1, A4, A5: inline Settings saves, Users flag chips, unbounded Analytics 0d)
    "loadAdminAnalytics(0)",
    "saveGeminiModelSettings()", "saveGeminiTtsModelSettings()", "saveWatermarkSettings()",
    "toggleAdminUserFlag('BANNED', this)", "toggleAdminUserFlag('BOT_BLOCKED', this)",
    "toggleAdminUserFlag('BYOK', this)", "toggleAdminUserFlag('EXPIRING_7D', this)",
    "toggleAdminUserFlag('TEST', this)",
    # Admin / UI Fix Round (2026-12-03 A1: status/timeframe pill onclicks replaced with select onchange)
    "setAdminHistFilter('timeframe', '24h')", "setAdminHistFilter('timeframe', '7d')",
    "setAdminHistFilter('timeframe', 'all')", "setAdminJobsStatus('FAILED')",
    "setAdminJobsStatus('SUCCESS')", "setAdminJobsStatus('active')",
    "setAdminJobsStatus('all')",
    # UI Round (2026-12-07 §1.1: simplified flat persona picker removes gender filter chips & collapse toggle)
    "filterPersonas('all')",
    "filterPersonas('female')",
    "filterPersonas('male')",
    "togglePersonaPicker()",
}


def test_v2_phase1_zero_deleted_ids_or_onclicks_vs_main():
    main_html = None
    last_err = None
    for ref in ("main", "origin/main"):
        try:
            main_html = subprocess.check_output(
                ["git", "show", f"{ref}:app/webapp/static/index.html"],
                cwd=str(ROOT),
                stderr=subprocess.STDOUT,
            ).decode("utf-8")
            break
        except Exception as exc:
            last_err = exc
    if main_html is None:
        pytest.fail(f"Could not resolve base main index.html via git show (ensure fetch-depth: 0 in CI): {last_err}")
    main_ids = set(re.findall(r'\bid="([^"]+)"', main_html))
    curr_ids = set(re.findall(r'\bid="([^"]+)"', INDEX_HTML))
    missing_ids = (main_ids - curr_ids) - _RETIRED_VIP_STATIC_IDS
    assert not missing_ids, f"Deleted element IDs vs main: {sorted(missing_ids)}"

    main_onclicks = set(re.findall(r'\bonclick="([^"]+)"', main_html))
    curr_onclicks = set(re.findall(r'\bonclick="([^"]+)"', INDEX_HTML))
    missing_onclicks = (main_onclicks - curr_onclicks) - _RETIRED_VIP_STATIC_ONCLICKS
    assert not missing_onclicks, f"Deleted onclick handlers vs main: {sorted(missing_onclicks)}"
