"""Unit & Node-VM regression tests for Admin UI Round 2 (2026-12-04, Part B: B1–B5)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"


def _read_static(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8")


def test_b4_overview_readonly_gpu_moved_to_settings_and_payments_shortcut():
    html = _read_static("index.html")
    tab_admin = html.split('<section id="tab-admin"', 1)[1].split("</section>", 1)[0]
    overview = tab_admin.split('id="adm-screen-overview"', 1)[1].split('id="adm-screen-payments"', 1)[0]
    payments = tab_admin.split('id="adm-screen-payments"', 1)[1].split('id="adm-screen-jobs"', 1)[0]
    settings = tab_admin.split('id="adm-screen-settings"', 1)[1]

    # Overview must remain 100% read-only: zero inputs/selects/textareas/save buttons
    for tag in ("<input", "<select", "<textarea"):
        assert tag not in overview.lower(), f"Editable tag {tag} leaked into Overview"
    assert not re.search(r'id="btn-(?:adm-[\w-]+-save|save-[\w-]+)"', overview)

    # Read-only GPU card + Free Overflow telemetry + settings jump remain in Overview
    for keep_id in (
        "adm-gpu-card",
        "adm-gpu-subhead",
        "adm-gpu-tiles-grid",
        "adm-gpu-jobs-list",
        "adm-fg-section",
        "adm-fg-status-pill",
        "adm-fg-spend-card",
        "adm-fg-tiles-grid",
        "btn-adm-gpu-open-settings",
    ):
        assert f'id="{keep_id}"' in overview, f"Missing {keep_id} in Overview"
    assert 'onclick="openAdminGpuSettingsShortcut()"' in overview

    # Editable GPU Route & Free Overflow stacks moved into #adm-acc-gpu in Settings
    gpu_acc = settings.split('id="adm-acc-gpu"', 1)[1].split('id="adm-acc-tutorials"', 1)[0]
    for moved_id in (
        "adm-gpu-controls-stack",
        "adm-gpu-mode-sel",
        "adm-gpu-account-sel",
        "btn-adm-gpu-save",
        "adm-fg-controls-stack",
        "adm-fg-enabled-toggle",
        "btn-adm-fg-flush",
        "btn-adm-fg-pause",
        "adm-fg-params-fold",
        "adm-fg-budget",
        "adm-fg-max-batches",
        "adm-fg-batch-size",
        "adm-fg-backstop-wait",
        "adm-fg-backstop-min",
        "adm-fg-min-balance",
        "adm-fg-per-user",
        "adm-fg-promote-resumes",
        "btn-adm-fg-save",
    ):
        assert f'id="{moved_id}"' in gpu_acc, f"Missing {moved_id} in #adm-acc-gpu"
        assert f'id="{moved_id}"' not in overview, f"{moved_id} must not stay in Overview"

    # Payments has a direct button opening #income-detail-sheet
    assert 'id="btn-adm-payments-income-detail"' in payments
    assert 'onclick="openIncomeDetail(\'all\')"' in payments

    # Excluded internal flags must NOT have Settings UI
    for excluded in (
        "recap_gpu_full_mode",
        "recap_gpu_daily_cap_s",
        "gpu_canary_user_ids",
        "group_command_cleanup_enabled",
    ):
        assert excluded not in tab_admin

    # #adm-acc-pricing and #monolith-adm-pricing-vault appear once and are documented mode-exclusive
    assert tab_admin.count('id="adm-acc-pricing"') == 1
    assert tab_admin.count('id="monolith-adm-pricing-vault"') == 1
    assert "Mode-exclusive" in settings


def test_b1_b2_b3_css_html_contracts_and_pin_compliance():
    html = _read_static("index.html")
    style_css = _read_static("css/style.css")
    monolith_src = _read_static("css/monolith.src.css")
    monolith_css = _read_static("css/monolith.css")
    admin_js = _read_static("js/admin.js")

    # Static cache token pin preserved
    assert html.count("?v=20261129_admin_r4b") == 5

    # Dedicated GPU/Free-Overflow saves remain outside sticky payload bar map
    key_map_block = admin_js.split("const ADMIN_SETTINGS_KEY_TO_IDS = {", 1)[1].split("};", 1)[0]
    for dedicated_id in ("adm-gpu-mode-sel", "adm-gpu-account-sel", "adm-fg-enabled-toggle", "adm-fg-budget"):
        assert dedicated_id not in key_map_block

    # Every payload setting control ID in ADMIN_SETTINGS_KEY_TO_IDS exists once in Settings
    settings = html.split('id="adm-screen-settings"', 1)[1]
    ids_in_map = re.findall(r'"(adm(?:p)?-[\w-]+)"', key_map_block)
    assert len(ids_in_map) >= 40
    for ctrl_id in ids_in_map:
        assert settings.count(f'id="{ctrl_id}"') == 1, ctrl_id

    # Zero non-handler parentheses in #tab-admin
    tab_admin = html.split('<section id="tab-admin"', 1)[1].split("</section>", 1)[0]
    for lineno, line in enumerate(tab_admin.splitlines(), 1):
        if ("(" in line or ")" in line) and not any(
            attr in line for attr in ("onclick=", "ontoggle=", "onchange=", "oninput=", "<!--")
        ):
            raise AssertionError(f"Non-handler parenthesis on #tab-admin line {lineno}: {line.strip()}")

    # B3 unified row classes present across Settings accordions
    for acc_id in (
        "adm-acc-pay-maint",
        "adm-acc-ai-bots",
        "adm-acc-quotas-gates",
        "adm-acc-gpu",
        "adm-acc-tutorials",
        "adm-acc-models-runtime",
    ):
        acc_slice = settings.split(f'id="{acc_id}"', 1)[1].split("</details>", 1)[0]
        assert 'class="admp-field adm-set-row' in acc_slice, acc_id
        assert 'class="adm-set-head' in acc_slice, acc_id

    # B1 header wrap & uniform tiles rules in style.css, monolith.src.css & monolith.css
    for css_text in (style_css, monolith_src):
        assert ".adm-gpu-subhead-row" in css_text
        assert "grid-auto-rows: 1fr" in css_text
        assert "#tab-admin .adm-set-row" in css_text
        assert "#income-detail-sheet .live-jobs-sheet-card" in css_text
    for compiled_needle in (
        ".adm-gpu-subhead-row",
        ".adm-gpu-tiles-grid",
        "#income-detail-sheet",
        ".adm-set-row",
        ".adm-def-badge",
    ):
        assert compiled_needle in monolith_css

    # B2: .live-jobs-sheet-card must NOT be in the translucent var(--m-glass) rule group
    glass_block = monolith_src.split("/* ── UNIVERSAL 24px SMOKED GLASS CARDS ── */", 1)[1].split("background: var(--m-glass)", 1)[0]
    assert ".live-jobs-sheet-card" not in glass_block
    assert "background: var(--m-glass-solid) !important;" in monolith_src

    # Preserve zero backdrop-filter invariant after Phase 5 & R4B markers in style.css
    for marker in (
        "VCP UI REBUILD V2 — PHASE 5: DOWNLOADER, VIP, HISTORY, MODALS & ADMIN CONSOLE",
        "ADMIN CONSOLE ROUND 4B (2026-11-29)",
    ):
        tail = style_css.split(marker, 1)[1]
        assert "backdrop-filter" not in tail
        assert "-webkit-backdrop-filter" not in tail


def test_b4_gpu_shortcut_settings_lazy_load_and_income_sheet_node_vm():
    node = shutil.which("node")
    assert node is not None

    vm_script = rf"""
const fs = require("fs");
const vm = require("vm");

const realSetTimeout = setTimeout;
const fetches = [];
const els = {{}};
const mk = (id, tag = "div") => ({{
    id,
    tagName: tag.toUpperCase(),
    value: "",
    checked: false,
    open: false,
    type: tag === "input" ? "text" : "",
    innerText: "",
    textContent: "",
    innerHTML: "",
    disabled: false,
    scrolled: false,
    style: {{}},
    dataset: {{}},
    attrs: {{}},
    options: [],
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return this.attrs[k] ?? null; }},
    classList: {{
        _s: new Set(["adm-screen", "hidden"]),
        add(...a) {{ a.forEach(x => this._s.add(x)); }},
        remove(...a) {{ a.forEach(x => this._s.delete(x)); }},
        toggle(k, force) {{
            if (force === undefined) {{ if (this._s.has(k)) this._s.delete(k); else this._s.add(k); }}
            else if (force) this._s.add(k); else this._s.delete(k);
        }},
        contains(k) {{ return this._s.has(k); }},
    }},
    scrollIntoView() {{ this.scrolled = true; }},
    closest() {{ return null; }},
    addEventListener() {{}},
    querySelectorAll() {{ return []; }},
    querySelector() {{ return null; }},
    appendChild() {{}},
}});

for (const id of [
    "adm-screen-overview","adm-screen-payments","adm-screen-jobs","adm-screen-users",
    "adm-screen-broadcast","adm-screen-settings","adm-settings-save-bar","adm-acc-gpu",
    "adm-gpu-mode-sel","adm-gpu-account-sel","adm-gpu-bal-val","adm-gpu-bal-sub",
    "adm-gpu-today-val","adm-gpu-today-sub","adm-gpu-workers-val","adm-gpu-workers-sub",
    "adm-gpu-breaker-val","adm-gpu-breaker-sub","adm-gpu-jobs-list",
    "adm-fg-status-pill","adm-fg-spend-val","adm-fg-spend-sub","adm-fg-spend-bar",
    "adm-fg-batches-val","adm-fg-batches-sub","adm-fg-queue-val","adm-fg-queue-sub",
    "adm-fg-floor-val","adm-fg-floor-sub","adm-fg-block-val","adm-fg-block-sub",
    "adm-fg-enabled-toggle","btn-adm-fg-pause",
    "adm-fg-budget","adm-fg-max-batches","adm-fg-batch-size","adm-fg-backstop-wait",
    "adm-fg-backstop-min","adm-fg-min-balance","adm-fg-per-user","adm-fg-promote-resumes",
    "adm-fg-budget-def","adm-fg-max-batches-def","adm-fg-batch-size-def","adm-fg-backstop-wait-def",
    "adm-fg-backstop-min-def","adm-fg-min-balance-def","adm-fg-per-user-def","adm-fg-promote-resumes-def",
    "income-detail-sheet","income-detail-list","income-detail-total","income-detail-show-test",
]) {{
    els[id] = mk(id, id.endsWith("-sel") ? "select" : "div");
}}

const periodChips = ["today", "7d", "30d", "all"].map(p => {{
    const chip = mk("chip-" + p, "button");
    chip.dataset.incomePeriod = p;
    chip.classList._s = new Set(["filter-chip"]);
    return chip;
}});

const ctx = {{
    window: {{ addEventListener() {{}}, scrollTo() {{}} }},
    document: {{
        documentElement: {{ lang: "my", setAttribute() {{}} }},
        body: {{ classList: {{ _s: new Set(), add(){{}}, remove(){{}}, toggle(){{}}, contains(){{return false;}} }} }},
        getElementById: (id) => els[id] || null,
        querySelectorAll: (sel) => sel === "#income-detail-periods .filter-chip" ? periodChips : [],
        querySelector: () => null,
        addEventListener() {{}},
        createElement: (t) => mk(t, t),
    }},
    localStorage: {{ getItem: () => "my", setItem() {{}} }},
    state: {{ user: {{ is_admin: true }} }},
    escapeHtml: (s) => String(s ?? ""),
    admFmtDate: () => "2026-12-04",
    admFmtYangon: () => "2026-12-04 12:00",
    getAuthHeaders: () => ({{}}),
    haptic() {{}},
    showStudioToast() {{}},
    showStudioConfirm: (_m, cb) => cb && cb(),
    scheduleAdminQueuePoll() {{}},
    syncTelegramBackButton() {{}},
    fetch: async (url) => {{
        fetches.push(url);
        if (url.startsWith("/api/admin/settings")) return {{ ok: true, json: async () => ({{}}) }};
        return {{ ok: true, json: async () => ({{}}) }};
    }},
    fetchWithTimeout: async (url) => {{
        fetches.push(url);
        if (url.startsWith("/api/admin/gpu")) {{
            return {{
                ok: true,
                json: async () => ({{
                    configured: true,
                    active_account: "reserve",
                    configured_account_setting: "reserve",
                    gpu_tier_mode: "admin",
                    balance: {{ live_usd: 5.0, balance_est_usd: 4.9 }},
                    health: {{ workers: {{ running: 0, idle: 1 }}, jobs: {{ completed: 2, failed: 0 }} }},
                    breaker: {{ is_open: false }},
                    reconcile: {{ k: 1.15 }},
                    today: {{ jobs_count: 0, total_cost_est_usd: 0, total_gpu_seconds_used: 0, jobs: [] }},
                    free_overflow: {{ enabled: false, paused: false, settings: {{ free_gpu_batch_size: 10 }}, defaults: {{ free_gpu_batch_size: 10 }} }},
                }}),
            }};
        }}
        if (url.startsWith("/api/admin/income-detail")) {{
            return {{
                ok: true,
                json: async () => ({{
                    total_mmk: 25000,
                    count: 1,
                    payments: [{{ user_name: "Aung", username: "aung", package_code: "pro_30", minutes: 60, amount_mmk: 25000, paid_at: "2026-12-04T00:00:00Z", is_test: false }}],
                }}),
            }};
        }}
        return {{ ok: true, json: async () => ({{}}) }};
    }},
    setTimeout: (fn, ms = 0) => ms >= 100 ? (typeof fn === "function" && fn(), 1) : realSetTimeout(fn, ms),
    clearTimeout() {{}},
    URLSearchParams, console, Date, Math, Number, String, Array, Object, Set, Map, JSON,
}};

const vctx = vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8") + "; window.__translations = translations;", vctx);
vm.runInContext(fs.readFileSync({json.dumps(str(STATIC / "js" / "admin.js"))}, "utf8"), vctx);

(async () => {{
    // 1. Clicking shortcut from Overview opens Settings + #adm-acc-gpu and loads GPU status once concurrently
    ctx.window.openAdminGpuSettingsShortcut();
    await new Promise(r => setTimeout(r, 20));
    const gpuFetchesAfterShortcut = fetches.filter(u => u.startsWith("/api/admin/gpu")).length;

    // 2. Clicking Payments income detail button reveals #income-detail-sheet and highlights 'all'
    ctx.window.openIncomeDetail("all");
    await new Promise(r => setTimeout(r, 20));

    // 3. i18n parity & zero Myanmar leaks in en
    const myKeys = Object.keys(ctx.window.__translations.my).sort();
    const enKeys = Object.keys(ctx.window.__translations.en).sort();
    const enLeaks = enKeys.filter(k => /[\u1000-\u109F]/.test(String(ctx.window.__translations.en[k])));

    console.log(JSON.stringify({{
        settingsVisible: !els["adm-screen-settings"].classList.contains("hidden"),
        overviewHidden: els["adm-screen-overview"].classList.contains("hidden"),
        gpuAccOpen: els["adm-acc-gpu"].open,
        gpuAccScrolled: els["adm-acc-gpu"].scrolled,
        gpuModeVal: els["adm-gpu-mode-sel"].value,
        gpuAccVal: els["adm-gpu-account-sel"].value,
        gpuFetchesAfterShortcut,
        incomeHidden: els["income-detail-sheet"].classList.contains("hidden"),
        incomeTotal: els["income-detail-total"].innerText,
        allActive: periodChips[3].classList.contains("active"),
        i18nParity: JSON.stringify(myKeys) === JSON.stringify(enKeys),
        enLeaks,
    }}));
}})();
"""
    proc = subprocess.run([node, "-e", vm_script], capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, f"Node stderr: {proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["settingsVisible"] is True
    assert out["overviewHidden"] is True
    assert out["gpuAccOpen"] is True
    assert out["gpuAccScrolled"] is True
    assert out["gpuModeVal"] == "admin"
    assert out["gpuAccVal"] == "reserve"
    assert out["gpuFetchesAfterShortcut"] == 1
    assert out["incomeHidden"] is False
    assert "25,000" in out["incomeTotal"]
    assert out["allActive"] is True
    assert out["i18nParity"] is True
    assert out["enLeaks"] == []
