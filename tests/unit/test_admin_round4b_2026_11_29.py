"""Admin Console Round 4B (2026-11-29) unit & Node VM verification suite.

Covers audit findings F-07, F-08, F-09, F-12, F-13, F-14, F-15, F-16, F-17, F-18
plus F-06 remainder (Group AI stacked cards, full-width Job card action rows).
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
ADMIN_JS = (STATIC / "js" / "admin.js").read_text(encoding="utf-8")
APP_JS = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
I18N_JS = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")
STYLE_CSS = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
SERVER_PY = (ROOT / "app" / "webapp" / "server.py").read_text(encoding="utf-8")

MYANMAR_RE = re.compile(r"[\u1000-\u109F]")


def _tab_admin_html() -> str:
    return INDEX_HTML.split('<section id="tab-admin"', 1)[1].split("</section>", 1)[0]


def test_cache_token_r4b_and_bundle_budget():
    assert INDEX_HTML.count("?v=20261129_admin_r4b") == 5
    assert "20261129_admin_r4a" not in INDEX_HTML
    assert "20261129_admin_r4b" in APP_JS
    assert "?v=20261129_admin_r4b" in SERVER_PY

    lf_total = sum(
        len((STATIC / rel).read_bytes().replace(b"\r\n", b"\n"))
        for rel in ("css/style.css", "js/app.js", "js/i18n.js")
    )
    assert lf_total <= 1_650_000, f"Core LF bundle exceeded 1,650,000 cap: {lf_total}"


def test_part2_and_part5_dom_progressive_disclosure_and_no_parens():
    tab_admin = _tab_admin_html()

    # Invariant: zero '(' or ')' in #tab-admin non-handler lines
    for idx, line in enumerate(tab_admin.splitlines(), 1):
        if ("(" in line or ")" in line) and not any(
            attr in line for attr in ("onclick=", "ontoggle=", "onchange=", "oninput=", "<!--")
        ):
            raise AssertionError(f"Forbidden parenthesis on #tab-admin line {idx}: {line.strip()}")

    # Part 2.6: Settings Accordion 1 starts closed (no open attribute)
    acc1_tag = re.search(r'<details\b[^>]*id="adm-acc-pay-maint"[^>]*>', tab_admin)
    assert acc1_tag is not None
    assert " open" not in acc1_tag.group(0)

    # Part 2.1 (R2 Settings Unnesting): Developer fold collapsed by default inside Group A
    # #adm-acc-models-runtime with warning + 8 model selects & runtime controls;
    # #admin-stage-timings-card sits at top level of Group B (#adm-settings-group-diag), closed by default.
    config_grp_html = tab_admin.split('id="adm-settings-group-config"', 1)[1].split('id="adm-settings-group-diag"', 1)[0]
    models_rt_html = config_grp_html.split('id="adm-acc-models-runtime"', 1)[1]
    dev_fold_tag = re.search(r'<details\b[^>]*id="adm-dev-advanced-fold"[^>]*>', models_rt_html)
    assert dev_fold_tag is not None
    assert "adm-accordion" in dev_fold_tag.group(0)
    assert " open" not in dev_fold_tag.group(0)
    dev_fold_body = models_rt_html.split('id="adm-dev-advanced-fold"', 1)[1]
    assert 'data-i18n="adm_dev_fold_title"' in dev_fold_body
    assert 'data-i18n="adm_dev_fold_warn"' in dev_fold_body
    for model_sel_id in (
        "adm-gemini-primary",
        "adm-gemini-fb1",
        "adm-gemini-fb2",
        "adm-gemini-fb3",
        "adm-tts-primary",
        "adm-tts-fb1",
        "adm-tts-lite",
        "adm-tts-fb2",
        "admp-rt-profile",
        "admp-rt-timeout",
        "admp-rt-conc",
    ):
        assert f'id="{model_sel_id}"' in dev_fold_body, f"{model_sel_id} must be inside #adm-dev-advanced-fold"
    assert 'id="admin-stage-timings-card"' not in dev_fold_body
    diag_grp_html = tab_admin.split('id="adm-settings-group-diag"', 1)[1].split('id="adm-settings-save-bar"', 1)[0]
    timings_tag = re.search(r'<details\b[^>]*id="admin-stage-timings-card"[^>]*>', diag_grp_html)
    assert timings_tag is not None
    assert " open" not in timings_tag.group(0)

    # A1 (Part 1.1): 3 redundant inline Save buttons removed; only single sticky Save bar remains
    for removed_save in (
        "btn-save-watermark-settings",
        "saveWatermarkSettings()",
        "saveGeminiModelSettings()",
        "btn-save-gemini-tts-chain",
        "saveGeminiTtsModelSettings()",
    ):
        assert removed_save not in INDEX_HTML, f"Inline save control still in index.html: {removed_save}"

    # A3 (Part 2.4): Adjust Seconds input removed from HTML & admin.js
    assert "adm-adj-seconds" not in INDEX_HTML
    assert "adm-adj-seconds" not in ADMIN_JS

    # A4 (Part 5.3): Users flag chips replaced by single #adm-users-flag-sel <select>
    assert "admp-users-extra-row" not in INDEX_HTML
    assert "toggleAdminUserFlag(" not in INDEX_HTML
    flag_sel_html = tab_admin.split('id="adm-users-flag-sel"', 1)[1].split("</select>", 1)[0]
    flag_vals = re.findall(r'<option\b[^>]*value="([^"]*)"', flag_sel_html)
    assert flag_vals == ["", "EXPIRING_7D", "BANNED", "BOT_BLOCKED", "BYOK", "TEST"]

    # A5 (Part 5.5a): Analytics 0d unbounded button replaced by 90d
    assert 'onclick="loadAdminAnalytics(0)"' not in INDEX_HTML
    assert 'onclick="loadAdminAnalytics(90)"' in tab_admin

    # Raw GZip · 429 badge removed from paintOverviewOpsFromStats
    paint_ops = ADMIN_JS.split("function paintOverviewOpsFromStats(", 1)[1].split("async function loadDiagOpsHealth(", 1)[0]
    assert "GZip" not in paint_ops
    assert "429:" not in paint_ops

    # Part 2.2: Group AI tuning fold collapsed by default under master toggle + sheet
    ai_html = tab_admin.split('id="adm-acc-ai-bots"', 1)[1].split('id="adm-acc-quotas-gates"', 1)[0]
    tuning_tag = re.search(r'<details\b[^>]*id="adm-group-ai-tuning-fold"[^>]*>', ai_html)
    assert tuning_tag is not None and " open" not in tuning_tag.group(0)
    assert ai_html.index('id="adm-group-ai-master-toggle"') < ai_html.index('id="adm-group-ai-tuning-fold"')
    assert ai_html.index('id="adm-group-ai-sheet"') < ai_html.index('id="adm-group-ai-tuning-fold"')

    # Part 5.1: User Detail folds (closed by default) with count badges + test-flag moved into danger card
    detail_html = tab_admin.split('id="adm-user-detail"', 1)[1].split('id="adm-screen-broadcast"', 1)[0]
    for fold_id, cnt_id in (
        ("adm-detail-breakdown-fold", "adm-cnt-detail-breakdown"),
        ("adm-detail-jobs-fold", "adm-cnt-detail-jobs"),
        ("adm-detail-payments-fold", "adm-cnt-detail-payments"),
        ("adm-detail-ledger-fold", "adm-cnt-detail-ledger"),
        ("adm-detail-chats-fold", "adm-cnt-detail-chats"),
    ):
        tag = re.search(rf'<details\b[^>]*id="{fold_id}"[^>]*>', detail_html)
        assert tag is not None and " open" not in tag.group(0), fold_id
        assert f'id="{cnt_id}"' in detail_html, cnt_id
    danger_html = detail_html.split('class="card glass adm-danger-card mt-3"', 1)[1]
    assert 'id="adm-test-flag-toggle"' in danger_html

    # Part 5.2 & 5.6: Jobs filter fold collapsed, timeframe hidden on initial active view, purge outside #admin-queue-card
    jobs_html = tab_admin.split('id="adm-screen-jobs"', 1)[1].split('id="adm-screen-users"', 1)[0]
    st_sel = re.search(r'<select\b[^>]*id="adm-jobs-status-sel"[^>]*>', jobs_html)
    tf_sel = re.search(r'<select\b[^>]*id="adm-hist-timeframe-sel"[^>]*>', jobs_html)
    assert st_sel is not None and "hidden" not in st_sel.group(0)
    assert tf_sel is not None and "hidden" not in tf_sel.group(0)
    jfold_tag = re.search(r'<details\b[^>]*id="adm-jobs-filter-fold"[^>]*>', jobs_html)
    assert jfold_tag is not None and " open" not in jfold_tag.group(0)
    # Verify #adm-purge-details is a sibling after #admin-queue-card, not nested inside it
    queue_card_only = jobs_html.split('id="admin-queue-card"', 1)[1].split('id="adm-purge-details"', 1)[0]
    assert queue_card_only.count("<div") + 1 == queue_card_only.count("</div>")
    assert "</details>" in jobs_html.split('id="adm-purge-details"', 1)[1]

    # Part 5.4: Broadcast History is a closed <details> with lazy load
    bc_html = tab_admin.split('id="adm-screen-broadcast"', 1)[1].split('id="adm-screen-settings"', 1)[0]
    bc_det = re.search(r'<details\b[^>]*id="adm-bc-history-details"[^>]*>', bc_html)
    assert bc_det is not None and " open" not in bc_det.group(0)
    assert "loadBroadcastHistory" in bc_det.group(0)


def test_part4_audit_filter_options_match_real_backend_prefixes():
    tab_admin = _tab_admin_html()
    sel_html = tab_admin.split('id="admp-aud-prefix"', 1)[1].split("</select>", 1)[0]
    values = re.findall(r'<option\b[^>]*value="([^"]*)"', sel_html)
    assert values == [
        "",
        "payment",
        "settings.payment_account",
        "settings",
        "user",
        "group_mod",
    ]
    # Verify every non-empty option prefix matches real AuditLog writes in app/
    corpus = "\n".join(
        p.read_text(encoding="utf-8")
        for p in (ROOT / "app").rglob("*.py")
    )
    for prefix in values:
        if not prefix:
            continue
        assert f'action="{prefix}' in corpus or f'action=f"{prefix}' in corpus, (
            f"Audit prefix {prefix!r} does not match any AuditLog write in app/"
        )


def test_part3_poll_progress_no_fake_percentages_and_i18n_parity():
    poll_src = ADMIN_JS.split("function pollAdminJobProgress(", 1)[1].split("async function adminDeleteSingleJob(", 1)[0]
    assert "50 : 10" not in poll_src
    assert "? 50" not in poll_src
    assert '"SUCCESS"' not in poll_src or 'data.status === "SUCCESS"' in poll_src
    assert 'badge.innerText = "SUCCESS"' not in poll_src
    assert 'goneRetryBtn.innerText = "🔄 Retry"' not in poll_src
    assert "is-indeterminate" in poll_src

    # Jobs active poll uses limit 30, history uses 50
    load_jobs_src = ADMIN_JS.split("async function loadAdminJobs(", 1)[1].split("window.loadAdminJobs =", 1)[0]
    assert 'isActive ? "30" : "50"' in load_jobs_src
    assert 'limit: "100"' not in load_jobs_src

    # Verify i18n my/en key parity & zero Myanmar character leaks in translations.en
    proc = subprocess.run(
        [
            "node",
            "-e",
            f"""
const fs = require("fs");
const vm = require("vm");
const ctx = {{ window: {{}}, document: {{}}, localStorage: {{ getItem: () => null, setItem: () => {{}} }} }};
vm.runInNewContext(fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8") + "; globalThis.__tr = translations;", ctx);
const myKeys = Object.keys(ctx.__tr.my);
const enKeys = Object.keys(ctx.__tr.en);
const onlyMy = myKeys.filter(k => !(k in ctx.__tr.en));
const onlyEn = enKeys.filter(k => !(k in ctx.__tr.my));
const myRe = /[\\u1000-\\u109F]/;
const enLeaks = enKeys.filter(k => myRe.test(String(ctx.__tr.en[k] || "")));
console.log(JSON.stringify({{ onlyMy, onlyEn, enLeaks, r4bTitle: ctx.__tr.my.admin_title, r4bDevWarn: ctx.__tr.my.adm_dev_fold_warn }}));
""",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert res["onlyMy"] == []
    assert res["onlyEn"] == []
    assert res["enLeaks"] == []
    assert res["r4bTitle"] == "🛡️ စီမံခန့်ခွဲမှု"
    assert MYANMAR_RE.search(res["r4bDevWarn"])


def test_part6_accessibility_sticky_nav_and_css_overrides():
    tab_admin = _tab_admin_html()
    nav_html = tab_admin.split('id="adm-nav"', 1)[1].split("</div>", 1)[0]
    assert nav_html.count('role="tab"') == 6
    assert 'aria-selected="true" data-adm-section="overview"' in nav_html
    assert nav_html.count('aria-selected="false"') == 5

    assert "toast.setAttribute('aria-live', 'polite')" in APP_JS
    assert 'aria-live="polite"' in INDEX_HTML
    assert "window.admHandleBackButton()" in APP_JS

    r4b_css = STYLE_CSS.split("ADMIN CONSOLE ROUND 4B (2026-11-29)", 1)[1]
    assert "backdrop-filter" not in r4b_css
    assert "position: sticky;" in r4b_css
    assert "#tab-admin .adm-nav#adm-nav" in r4b_css
    assert "grid-template-columns: repeat(6, minmax(0, 1fr))" in r4b_css
    assert "#tab-admin .adm-diag-sub" in r4b_css
    assert "border-radius: 0 !important;" in r4b_css
    assert "min-height: 44px;" in r4b_css


def test_node_vm_dirty_scope_audit_formatting_pricing_drafts_and_egress():
    script = f"""
const fs = require("fs");
const vm = require("vm");

const listeners = {{}};
const els = {{}};
function makeEl(id, tag = "div") {{
    const el = {{
        id,
        tagName: tag.toUpperCase(),
        type: tag === "input" ? "text" : "",
        value: "",
        checked: false,
        open: false,
        disabled: false,
        innerText: "",
        textContent: "",
        innerHTML: "",
        style: {{}},
        dataset: {{}},
        attributes: {{}},
        options: [],
        selectedOptions: [],
        children: [],
        _listeners: {{}},
        classList: {{
            _s: new Set(id === "adm-settings-save-bar" ? ["hidden"] : []),
            add(...cs) {{ cs.forEach(c => this._s.add(c)); }},
            remove(...cs) {{ cs.forEach(c => this._s.delete(c)); }},
            toggle(c, force) {{
                const next = force === undefined ? !this._s.has(c) : !!force;
                if (next) this._s.add(c); else this._s.delete(c);
                return next;
            }},
            contains(c) {{ return this._s.has(c); }},
        }},
        setAttribute(k, v) {{ this.attributes[k] = String(v); }},
        getAttribute(k) {{ return this.attributes[k] ?? null; }},
        removeAttribute(k) {{ delete this.attributes[k]; }},
        addEventListener(ev, fn) {{
            if (!this._listeners[ev]) this._listeners[ev] = [];
            this._listeners[ev].push(fn);
        }},
        dispatchEvent(e) {{
            (this._listeners[e.type] || []).forEach(fn => fn(e));
        }},
        closest(sel) {{
            if (sel === "#adm-settings-save-bar" && this.id === "btn-save-admin-settings") return els["adm-settings-save-bar"];
            if (sel === '[role="button"]' && this.attributes.role === "button") return this;
            return null;
        }},
        querySelector() {{ return null; }},
        querySelectorAll() {{ return []; }},
        scrollIntoView() {{}},
        appendChild(ch) {{ this.children.push(ch); }},
        remove() {{}},
        click() {{ this._clicked = (this._clicked || 0) + 1; }},
    }};
    els[id] = el;
    return el;
}}

[
    "tab-admin", "adm-nav", "adm-screen-overview", "adm-screen-payments",
    "adm-screen-jobs", "adm-screen-users", "adm-screen-broadcast", "adm-screen-settings",
    "adm-settings-save-bar", "btn-save-admin-settings",
    "adm-set-char-limit-free", "adm-set-maintenance", "adm-wm-opacity",
    "admp-aud-q", "admp-aud-prefix", "adm-group-ai-sheet",
    "admp-b-provider", "admp-b-number",
    "admin-pricing-list", "adm-orders-details", "adm-orders-list",
    "adm-analytics-card", "adm-analytics-body", "adm-refunds-details", "adm-refunds-list",
    "adm-bc-history-details", "admp-bc-history", "adm-broadcast-sub", "admp-bc-count",
    "adm-broadcast-text", "adm-broadcast-btn", "adm-broadcast-btn-text", "adm-broadcast-report",
    "admin-queue-list", "adm-jobs-status-sel", "adm-hist-timeframe-sel", "adm-hist-type-sel", "adm-hist-jobid",
    "adm-detail-breakdown", "adm-cnt-detail-breakdown", "adm-user-jobs", "adm-cnt-detail-jobs",
    "adm-detail-payments", "adm-cnt-detail-payments", "adm-detail-payments-total",
    "adm-detail-ledger", "adm-cnt-detail-ledger", "adm-detail-ai-chats", "adm-cnt-detail-chats",
    "adm-detail-grants", "adm-group-ai-recent-actions", "admin-slips-list"
].forEach(id => makeEl(id));
els["tab-admin"].classList.add("active");
els["adm-set-maintenance"].type = "checkbox";

const navBtns = ["overview", "payments", "jobs", "users", "broadcast", "settings"].map(sec => {{
    const b = makeEl("nav-" + sec, "button");
    b.setAttribute("role", "tab");
    b.setAttribute("data-adm-section", sec);
    b.setAttribute("aria-selected", sec === "overview" ? "true" : "false");
    return b;
}});

let fetchCalls = [];
let lastConfirmMsg = "";
let pricingPlansServer = [
    {{ code: "v_starter", name: "Voice Starter", category: "voice", price_mmk: 5000, minutes: 30, recap_credits: 0, validity_days: 30, is_active: true }},
    {{ code: "r_pro", name: "Recap Pro", category: "recap", price_mmk: 15000, minutes: 0, recap_credits: 20, validity_days: 30, is_active: true }},
];

const ctx = {{
    _lastAdminOverview: {{ real_users: 10 }},
    scrollTo() {{}},
    addEventListener() {{}},
    document: {{
        hidden: false,
        getElementById: (id) => els[id] || null,
        querySelector: () => null,
        querySelectorAll: (sel) => {{
            if (sel === "#adm-nav .adm-nav-btn") return navBtns;
            return [];
        }},
        addEventListener() {{}},
        createElement: (t) => makeEl("dyn-" + Math.random(), t),
    }},
    localStorage: {{ getItem: () => "my", setItem: () => {{}} }},
    currentLang: "my",
    state: {{ user: {{ is_admin: true }} }},
     escapeHtml: (s) => String(s ?? ""),
    admFmtDate: (s) => String(s || "2026-11-29"),
    admFmtYangon: (s) => String(s || "2026-11-29"),
    getAuthHeaders: () => ({{}}),
    haptic: () => {{}},
    showStudioToast: () => {{}},
    showStudioConfirm: (msg, onOk) => {{ lastConfirmMsg = msg; if (onOk) onOk(); }},
    jobStatusText: (st) => ({{ QUEUED: "တန်းစီနေ", RUNNING: "လုပ်ဆောင်နေ", SUCCESS: "ပြီးစီး", FAILED: "မအောင်မြင်" }}[st] || st),
    displayJobError: (e) => String(e || ""),
    urlCarriesStreamToken: () => true,
    tutorialDisplayTitle: (s) => String(s || ""),
    updateTutorialUI: () => {{}},
    syncTelegramBackButton: () => {{}},
    adminErrorText: (k, m) => String(m || k),
    setTimeout, clearTimeout, setInterval, clearInterval, URLSearchParams, FormData: function(){{}}, console,
    fetch: async (url, opts) => {{
        fetchCalls.push({{ url, method: (opts && opts.method) || "GET", body: opts && opts.body }});
        if (url === "/api/admin/settings" && (!opts || !opts.method || opts.method === "GET")) {{
            return {{ ok: true, json: async () => ({{ character_limit_free: 3000, maintenance_mode: false, watermark_opacity: 20 }}) }};
        }}
        if (url === "/api/admin/settings" && opts && opts.method === "POST") {{
            return {{ ok: true, json: async () => ({{ success: true, message: "ok" }}) }};
        }}
        if (url === "/api/admin/group-ai") {{
            return {{
                ok: true,
                json: async () => ({{
                    knowledge_sheet: "sheet",
                    budgets: {{}},
                    recent_actions: [
                        {{ user_id: 501, category: "selling", action: "warn", created_at: "2026-11-29T01:00:00Z" }},
                        {{ user_id: 502, category: "manual", action: "manual_mute", duration_seconds: 3600, admin_id: 1, created_at: "2026-11-29T02:00:00Z" }}
                    ]
                }})
            }};
        }}
        return {{ ok: true, json: async () => ({{ success: true }}) }};
    }},
    fetchWithTimeout: async (url, opts) => {{
        fetchCalls.push({{ url, method: (opts && opts.method) || "GET", body: opts && opts.body }});
        if (url.startsWith("/api/admin/pricing") && (!opts || !opts.method || opts.method === "GET")) {{
            return {{ ok: true, json: async () => ({{ plans: pricingPlansServer }}) }};
        }}
        if (url.startsWith("/api/admin/pricing/")) {{
            const b = JSON.parse(opts.body);
            pricingPlansServer[0].price_mmk = b.price_mmk;
            return {{ ok: true, json: async () => ({{ success: true, message: "saved" }}) }};
        }}
        if (url.startsWith("/api/admin/history?")) {{
            return {{ ok: true, json: async () => ({{ counts: {{ active: 0 }}, history: [] }}) }};
        }}
        if (url.startsWith("/api/admin/broadcast/preview")) {{
            return {{ ok: false, status: 500, json: async () => ({{}}) }};
        }}
        if (url === "/api/admin/broadcast") {{
            return {{ ok: true, json: async () => ({{ sent_count: 5, total_targeted: 5 }}) }};
        }}
        return {{ ok: true, json: async () => ({{ orders: [], refunds: [], campaigns: [] }}) }};
    }},
}};

ctx.window = ctx;
vm.runInNewContext(fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8") + "; globalThis.__tr = translations;", ctx);
ctx.t = (k) => (ctx.__tr.my && ctx.__tr.my[k]) || k;
ctx.tf = (k, p = {{}}) => {{
    let s = ctx.t(k);
    for (const [a, b] of Object.entries(p)) s = s.split("{{" + a + "}}").join(String(b));
    return s;
}};
vm.runInNewContext(fs.readFileSync({json.dumps(str(STATIC / "js" / "admin.js"))}, "utf8") + "; globalThis.__admProState = _admProState;", ctx);

(async () => {{
    // 1. Settings dirty-bar scope test
    ctx.showAdminSection("settings");
    await ctx.loadAdminSettings();
    const bar = els["adm-settings-save-bar"];
    const fireInput = (id, val) => {{
        if (!els[id]) makeEl(id, "input");
        els[id].value = val;
        els["adm-screen-settings"].dispatchEvent({{ type: "input", target: els[id] }});
    }};
    fireInput("admp-aud-q", "slip");
    fireInput("admp-aud-prefix", "payment");
    fireInput("adm-group-ai-sheet", "edited knowledge sheet");
    fireInput("adm-price-v_starter", "9999");
    fireInput("admp-b-provider", "KBZPay");
    const nonSettingsTriggeredBar = !bar.classList.contains("hidden");

    fireInput("adm-set-char-limit-free", "4500");
    fireInput("adm-wm-opacity", "35");
    fireInput("adm-groq-whisper-model", "whisper-large-v3");
    const realSettingTriggeredBar = !bar.classList.contains("hidden");

    fetchCalls = [];
    await ctx.saveAdminSettings();
    const savedSettingsCall = fetchCalls.find(c => c.url === "/api/admin/settings" && c.method === "POST");
    const savedSettingsPayload = savedSettingsCall ? JSON.parse(savedSettingsCall.body) : {{}};
    const barHiddenAfterSave = bar.classList.contains("hidden");

    // 2. Audit details human-readable Burmese formatting
    const auditFmt = ctx.admFormatAuditDetails(JSON.stringify({{
        amount_mmk: 15000,
        package_code: "v_starter",
        reason: "",
        empty_null: null,
        add_minutes: 30,
    }}));
    const auditEmpty = ctx.admFormatAuditDetails("{{}}");

    // 3. Breakdown hides 0 referral_seconds & 0 consumed_seconds; User Detail counts & Play/Refund actions
    ctx.renderAdminDetailExtras({{
        id: 77,
        balance_breakdown: {{
            daily_free_seconds: 180,
            welcome_seconds: 60,
            referral_voice_seconds: 0,
            referral_seconds: 0,
            purchased_seconds: 600,
            consumed_seconds: 0,
        }},
        recent_jobs: [
            {{ id: "rc_test1", job_type: "RECAP", status: "SUCCESS", download_url: "/api/recap/stream/rc_test1/video?st=1", deliverables: {{ video: "/dl" }}, seconds_consumed: 45 }}
        ],
        payments: [{{ plan: "Starter", status: "APPROVED", amount_mmk: 5000, created_at: "2026-11-29" }}],
        wallet_transactions_recent: [],
        ledger_recent: [],
        recap_ledger_recent: [],
        ai_chats: [],
    }});
    const bdHtmlZero = els["adm-detail-breakdown"].innerHTML;
    const userJobsHtml = els["adm-user-jobs"].innerHTML;
    const userPaymentsHtml = els["adm-detail-payments"].innerHTML;

    // 4. Pricing single-plan save preserves sibling unsaved edits
    await ctx.loadAdminPricing();
    ["v_starter", "r_pro"].forEach(code => {{
        const p = pricingPlansServer.find(x => x.code === code);
        makeEl("adm-price-" + code, "input").value = String(p.price_mmk);
        makeEl("adm-min-" + code, "input").value = String(p.minutes);
        makeEl("adm-cr-" + code, "input").value = String(p.recap_credits);
        makeEl("adm-vdays-" + code, "input").value = String(p.validity_days);
        const chk = makeEl("adm-act-" + code, "input");
        chk.type = "checkbox";
        chk.checked = !!p.is_active;
    }});
    //Override renderAdminPricingList to repopulate inputs from plan objects so clobber would happen without draft restore
    const origRenderPricing = ctx.renderAdminPricingList;
    ctx.window.renderAdminPricingList = ctx.renderAdminPricingList = (plans) => {{
        origRenderPricing(plans);
        plans.forEach(p => {{
            if (els["adm-price-" + p.code]) els["adm-price-" + p.code].value = String(p.price_mmk);
        }});
    }};
    els["adm-price-v_starter"].value = "6500";
    els["adm-price-r_pro"].value = "22000"; // unsaved edit on sibling card!
    await ctx.adminSavePrice("v_starter");
    await new Promise(r => setTimeout(r, 20));
    const siblingPreservedPrice = els["adm-price-r_pro"].value;

    // 5. Broadcast dynamic subtitle, no eager history fetch, no "? ဦး" on preview failure
    fetchCalls = [];
    ctx.showAdminSection("broadcast");
    const eagerHistoryCalls = fetchCalls.filter(c => c.url.includes("/api/admin/broadcast/history")).length;
    ctx.setBroadcastAudience("paid");
    const paidSub = els["adm-broadcast-sub"].innerText;
    els["adm-broadcast-text"].value = "မင်္ဂလာပါ သတင်းကောင်း";
    await ctx.adminSendBroadcast();
    const bcConfirm = lastConfirmMsg;

    // 6. Egress gating on slip approve & manual refund when drawers are closed vs open
    fetchCalls = [];
    els["adm-orders-details"].open = false;
    ctx.__admProState.orderStatus = "APPROVED";
    await ctx.adminApproveSlip("SLIP-1");
    await new Promise(r => setTimeout(r, 20));
    const closedOrdersCalls = fetchCalls.filter(c => c.url.startsWith("/api/admin/orders")).length;

    fetchCalls = [];
    els["adm-orders-details"].open = true;
    await ctx.adminApproveSlip("SLIP-2");
    await new Promise(r => setTimeout(r, 20));
    const openOrdersCall = fetchCalls.find(c => c.url.startsWith("/api/admin/orders"));

    // 7. Jobs active vs history limit + Back button sub-section return to overview
    fetchCalls = [];
    ctx.setAdminJobsStatus("active");
    await new Promise(r => setTimeout(r, 10));
    const activeJobUrl = (fetchCalls.find(c => c.url.startsWith("/api/admin/history?")) || {{}}).url || "";
    const tfHiddenOnActive = !!els["adm-hist-timeframe-sel"].disabled && els["adm-hist-timeframe-sel"].value === "all";

    fetchCalls = [];
    ctx.setAdminJobsStatus("FAILED");
    await new Promise(r => setTimeout(r, 10));
    const failedJobUrl = (fetchCalls.find(c => c.url.startsWith("/api/admin/history?")) || {{}}).url || "";
    const tfVisibleOnFailed = !els["adm-hist-timeframe-sel"].disabled && els["adm-hist-timeframe-sel"].value === "24h";

    const backFromJobsHandled = ctx.admHandleBackButton();
    const navOverviewSelected = navBtns[0].getAttribute("aria-selected");
    const backFromOverviewHandled = ctx.admHandleBackButton();

    // 8. Group AI recent actions renders stacked cards, zero <table>
    await ctx.loadAdminGroupAiConsole(true);
    const gaiHtml = els["adm-group-ai-recent-actions"].innerHTML;

    console.log(JSON.stringify({{
        nonSettingsTriggeredBar,
        realSettingTriggeredBar,
        savedSettingsPayload,
        barHiddenAfterSave,
        auditFmt,
        auditEmpty,
        bdHtmlZero,
        userJobsHtml,
        userPaymentsHtml,
        cntJobs: els["adm-cnt-detail-jobs"].innerText,
        cntPayments: els["adm-cnt-detail-payments"].innerText,
        siblingPreservedPrice,
        eagerHistoryCalls,
        paidSub,
        bcConfirm,
        closedOrdersCalls,
        openOrdersUrl: openOrdersCall ? openOrdersCall.url : "",
        activeJobUrl,
        tfHiddenOnActive,
        failedJobUrl,
        tfVisibleOnFailed,
        backFromJobsHandled,
        navOverviewSelected,
        backFromOverviewHandled,
        gaiHtml,
    }}));
}})();
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=False)
    assert proc.returncode == 0, f"Node VM failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    # Part 1 assertions
    assert out["nonSettingsTriggeredBar"] is False
    assert out["realSettingTriggeredBar"] is True
    assert out["savedSettingsPayload"].get("character_limit_free") == 4500
    assert out["savedSettingsPayload"].get("watermark_opacity") == 35
    assert out["savedSettingsPayload"].get("groq_whisper_model") == "whisper-large-v3"
    assert out["barHiddenAfterSave"] is True

    # Part 4 assertions
    assert "ပမာဏ: 15,000 ကျပ်" in out["auditFmt"]
    assert "ပက်ကေ့ချ်: v_starter" in out["auditFmt"]
    assert "အသံချိန်: 30m" in out["auditFmt"]
    assert "reason" not in out["auditFmt"] and "empty_null" not in out["auditFmt"]
    assert "{" not in out["auditFmt"]
    assert out["auditEmpty"] == ""

    # Part 2.5 + Part 5.1 + Part 3.1 assertions
    assert "သုံးပြီး" not in out["bdHtmlZero"]
    assert "မိတ်ဆက် လက်ဆောင်" not in out["bdHtmlZero"]
    assert "ဝယ်ယူထားသော" in out["bdHtmlZero"]
    assert out["cntJobs"] == "1"
    assert out["cntPayments"] == "1"
    assert "adm-ujob-play-btn" in out["userJobsHtml"]
    assert "adminManualRefundJob" in out["userJobsHtml"]
    assert "အတည်ပြုပြီး" in out["userPaymentsHtml"]

    # Part 3.2 + Part 5.4 + Part 5.5 + Part 6.2 + Part 2.3 assertions
    assert out["siblingPreservedPrice"] == "22000"
    assert out["eagerHistoryCalls"] == 0
    assert "VIP" in out["paidSub"]
    assert "? ဦး" not in out["bcConfirm"]
    assert "အရေအတွက် မသိရသေးပါ" in out["bcConfirm"]
    assert out["closedOrdersCalls"] == 0
    assert "status=APPROVED" in out["openOrdersUrl"]
    assert "limit=30" in out["activeJobUrl"]
    assert out["tfHiddenOnActive"] is True
    assert "limit=50" in out["failedJobUrl"]
    assert out["tfVisibleOnFailed"] is True
    assert out["backFromJobsHandled"] is True
    assert out["navOverviewSelected"] == "true"
    assert out["backFromOverviewHandled"] is False
    assert "<table" not in out["gaiHtml"]
    assert "adm-gai-action-card" in out["gaiHtml"]
    assert "သတိပေးချက် · ပထမအကြိမ်" in out["gaiHtml"]
    assert "စီမံသူ စာပိတ်" in out["gaiHtml"]
