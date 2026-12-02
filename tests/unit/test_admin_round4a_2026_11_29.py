"""Unit tests for Admin Console Round 4A (2026-11-29): Parts 1, 2, 3b/3c, 4, and 5."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType, PaymentStatus, UserStatus
from app.models.schema import Job, PaymentRequest, PricingPlan, User, WalletGrant
from app.webapp import api as api_mod

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
APP_JS = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
ADMIN_JS = (STATIC / "js" / "admin.js").read_text(encoding="utf-8")
I18N_JS = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")
STYLE_CSS = (STATIC / "css" / "style.css").read_text(encoding="utf-8")

RANGOON = timezone(timedelta(hours=6, minutes=30))
ADMIN_ID = 994101


def _rel_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    vals = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in vals]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_ratio(hex_a: str, hex_b: str) -> float:
    la, lb = _rel_luminance(hex_a), _rel_luminance(hex_b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


# ── Part 1, 2, 3b/3c: Node VM behavioural tests ─────────────────────────


def test_part1_part2_part3_frontend_flows_in_node_vm(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")

    script = f"""
const fs = require("fs");
const vm = require("vm");

let fetchLog = [];
let toastLog = [];
let confirmLog = [];
let nextFetchError = null;
let autoConfirm = true;

function makeClassList(initial = []) {{
    const set = new Set(initial);
    return {{
        add(...cs) {{ cs.forEach(c => set.add(c)); }},
        remove(...cs) {{ cs.forEach(c => set.delete(c)); }},
        toggle(c, force) {{
            if (force === undefined) force = !set.has(c);
            if (force) set.add(c); else set.delete(c);
            return force;
        }},
        contains(c) {{ return set.has(c); }},
    }};
}}

const els = {{}};
function registerTree(el) {{
    if (!el) return;
    if (el.id) els[el.id] = el;
    (el.children || []).forEach(registerTree);
}}

function makeEl(id = "", tag = "div") {{
    const listeners = {{}};
    const attrs = {{}};
    const el = {{
        id,
        tagName: tag.toUpperCase(),
        value: "",
        checked: false,
        disabled: false,
        open: false,
        innerText: "",
        textContent: "",
        _html: "",
        style: {{}},
        dataset: {{}},
        children: [],
        isConnected: true,
        scrolled: false,
        classList: makeClassList(),
        setAttribute(k, v) {{ attrs[k] = String(v); if (k === "id") {{ this.id = String(v); els[this.id] = this; }} }},
        getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; }},
        removeAttribute(k) {{ delete attrs[k]; }},
        addEventListener(ev, fn) {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
        dispatchEvent(evObj) {{ (listeners[evObj.type] || []).forEach(fn => fn(evObj)); }},
        scrollIntoView() {{ this.scrolled = true; }},
        appendChild(child) {{
            child.parentElement = this;
            this.children.push(child);
            registerTree(child);
            return child;
        }},
        remove() {{
            this.isConnected = false;
            if (this.id && els[this.id] === this) delete els[this.id];
            // clean nested ids registered via innerHTML parser
            (this._ownedIds || []).forEach(oid => {{ delete els[oid]; }});
        }},
        closest() {{ return null; }},
        querySelectorAll(sel) {{
            if (sel === "#admp-es-presets .admp-preset-chip") return this._presetChips || [];
            if (sel === "[data-bank-toggle]") return this._bankToggleBtns || [];
            return [];
        }},
        querySelector() {{ return null; }},
    }};
    Object.defineProperty(el, "innerHTML", {{
        get() {{ return this._html; }},
        set(v) {{
            this._html = String(v || "");
            this._ownedIds = [];
            const idRe = /id="([^"]+)"/g;
            let m;
            while ((m = idRe.exec(this._html)) !== null) {{
                const cid = m[1];
                if (!els[cid]) {{
                    const sub = makeEl(cid);
                    // extract value="..." and checked if present near id
                    const slice = this._html.slice(Math.max(0, m.index - 80), Math.min(this._html.length, m.index + 180));
                    const vm2 = slice.match(/value="([^"]*)"/);
                    if (vm2) sub.value = vm2[1];
                    if (/\\bchecked\\b/.test(slice)) sub.checked = true;
                    els[cid] = sub;
                    this._ownedIds.push(cid);
                }}
            }}
            // extract preset chips if present
            if (this._html.includes("admp-preset-chip")) {{
                const chipRe = /class="admp-preset-chip[^"]*"\\s+data-mult="([^"]+)"[^>]*>([^<]+)</g;
                const chips = [];
                let cm;
                while ((cm = chipRe.exec(this._html)) !== null) {{
                    const cEl = makeEl("", "button");
                    cEl.dataset.mult = cm[1];
                    cEl.textContent = cm[2];
                    chips.push(cEl);
                }}
                this._presetChips = chips;
            }}
            if (this._html.includes("data-bank-toggle")) {{
                const btRe = /data-bank-toggle="([^"]+)"/g;
                const btns = [];
                let bm;
                while ((bm = btRe.exec(this._html)) !== null) {{
                    const bEl = makeEl("", "button");
                    bEl.dataset.bankToggle = bm[1];
                    btns.push(bEl);
                }}
                this._bankToggleBtns = btns;
            }}
        }},
    }});
    if (id) els[id] = el;
    return el;
}}

for (const id of [
    "tab-admin", "adm-nav", "adm-screen-overview", "adm-screen-payments", "adm-screen-jobs",
    "adm-screen-users", "adm-screen-broadcast", "adm-screen-settings", "adm-settings-save-bar",
    "admin-slips-list", "adm-users-main", "adm-user-detail", "adm-detail-name", "admin-users-recent", "admp-banks-body",
    "adm-triage-card", "adm-triage-title", "adm-triage-sub", "btn-adm-triage-review",
    "adm-total-users", "adm-tile-users-sub", "adm-income-all", "adm-income-all-count",
    "adm-free-users", "adm-vip-users", "adm-tile-vip-sub", "adm-tile-month-lbl",
    "adm-income-month", "adm-income-month-count", "adm-income-today", "adm-tile-today-sub",
    "adm-top-plans-list", "adm-failed-24h", "adm-banned-users", "adm-banned-split",
    "adm-nav-slips-badge"
]) {{
    makeEl(id);
}}
els["adm-user-detail"].classList.add("hidden");

let backSyncCalls = 0;
const bodyEl = makeEl("body", "body");

const ctx = {{
    window: {{
        scrollTo() {{}},
        addEventListener() {{}},
    }},
    document: {{
        body: bodyEl,
        documentElement: {{ lang: "my", setAttribute() {{}}, classList: makeClassList() }},
        hidden: false,
        getElementById: (id) => els[id] || null,
        querySelectorAll: () => [],
        querySelector: () => null,
        addEventListener() {{}},
        createElement: (tag) => makeEl("", tag),
    }},
    localStorage: {{ getItem: () => "my", setItem() {{}}, removeItem() {{}} }},
    state: {{ user: {{ is_admin: true }} }},
    escapeHtml: (s) => String(s ?? ""),
    admFmtDate: (s) => String(s || "—"),
    admFmtYangon: (s) => String(s || "—"),
    getAuthHeaders: () => ({{ Authorization: "tma test" }}),
    haptic: () => {{}},
    showStudioToast: (msg, type) => toastLog.push({{ msg, type }}),
    showStudioConfirm: (msg, onOk, onCancel) => {{
        confirmLog.push(msg);
        if (autoConfirm && onOk) return onOk();
        if (!autoConfirm && onCancel) return onCancel();
    }},
    syncTelegramBackButton: () => {{ backSyncCalls++; }},
    refreshPlanPrices: () => {{}},
    FormData: class FormData {{ constructor() {{ this._items = []; }} append(k, v) {{ this._items.push([k, v]); }} }},
    setTimeout, clearTimeout, setInterval, clearInterval, URLSearchParams, console,
    fetchWithTimeout: async (url, opts = {{}}) => {{
        fetchLog.push({{ url, method: opts.method || "GET", body: opts.body || null }});
        if (nextFetchError) {{
            const err = nextFetchError;
            nextFetchError = null;
            throw err;
        }}
        if (url.startsWith("/api/admin/users/")) {{
            return {{ ok: true, status: 200, json: async () => ({{ id: 777, first_name: "Ko Min", account_category: "PURCHASED", balance_seconds: 600, recap_credits: 5 }}) }};
        }}
        if (url === "/api/admin/payment-accounts" && (!opts.method || opts.method === "GET")) {{
            return {{
                ok: true, status: 200,
                json: async () => ({{
                    accounts: [{{ id: "kpay_primary", provider: "KBZPay", account_type: "mobile_wallet", number: "09111", name: "U Aung", is_active: true, color: "#0047BA" }}],
                    presets: [],
                }}),
            }};
        }}
        return {{
            ok: true,
            status: 200,
            json: async () => ({{ success: true, message: "OK", orders: [], slips: [] }}),
        }};
    }},
}};
ctx.fetch = ctx.fetchWithTimeout;

vm.runInNewContext(fs.readFileSync({json.dumps(str(STATIC / "js" / "i18n.js"))}, "utf8"), ctx);
vm.runInNewContext(fs.readFileSync({json.dumps(str(STATIC / "js" / "admin.js"))}, "utf8"), ctx);

(async () => {{
    // 1. Part 1 (F-01): Edit-Approve modal +20% promo -> before->after confirm -> POST /api/admin/edit-approve-slip
    const slip = {{
        id: "PAY-TEST-4A",
        user_id: 777,
        user_name: "Ma Su",
        username: "masu",
        package_code: "pkg_starter",
        package_name: "Starter",
        amount_mmk: 14900,
        minutes: 100,
        recap_credits: 15,
        validity_days: 30,
    }};
    ctx.renderAdminSlips([slip]);
    const slipHtml = els["admin-slips-list"].innerHTML;

    ctx.openEditApproveModal(slip);
    const modalEl = els["admp-edit-slip-modal"];
    const dialogRole = modalEl.getAttribute("role");
    const ariaModal = modalEl.getAttribute("aria-modal");
    // Click +20% promo preset (index 2)
    const promoChip = modalEl._presetChips.find(c => c.dataset.mult === "1.2");
    promoChip.onclick();
    els["admp-es-days"].value = "45";

    fetchLog = [];
    confirmLog = [];
    await els["admp-es-submit"].onclick();
    // Wait microtasks
    await new Promise(r => setTimeout(r, 20));
    const editConfirm = confirmLog[0] || "";
    const editCall = fetchLog.find(c => c.url === "/api/admin/edit-approve-slip");
    const wrongApproveCall = fetchLog.find(c => c.url === "/api/admin/approve-slip");

    // Network error catch test on Edit-Approve
    ctx.openEditApproveModal(slip);
    toastLog = [];
    nextFetchError = new Error("Network timeout");
    await els["admp-es-submit"].onclick();
    await new Promise(r => setTimeout(r, 20));
    const editErrToast = toastLog[0] || null;
    // Backdrop click closes modal
    els["admp-edit-slip-modal"].dispatchEvent({{ type: "click", target: els["admp-edit-slip-modal"] }});
    const backdropClosed = !els["admp-edit-slip-modal"];

    // Plain approve still calls POST /api/admin/approve-slip with WHO + PACKAGE + MMK confirm
    ctx.renderAdminSlips([slip]);
    fetchLog = [];
    confirmLog = [];
    await ctx.adminApproveSlip("PAY-TEST-4A");
    await new Promise(r => setTimeout(r, 20));
    const plainConfirm = confirmLog[0] || "";
    const plainCall = fetchLog.find(c => c.url === "/api/admin/approve-slip");

    // 2. Part 2 (F-03): admFillUser switches from payments -> users and opens user detail
    ctx.showAdminSection("payments");
    await ctx.admFillUser(777);
    const switchedToUsers = !els["adm-screen-users"].classList.contains("hidden") && !els["adm-user-detail"].classList.contains("hidden");

    // 3. Part 3b/3c (F-02): Bank form scrollIntoView, POST wraps {{ account: payload }}, toggle confirms before PUT
    ctx.mountSettingsAuxUi();
    await ctx.loadBankAccounts();
    const bankHtml = els["admp-banks-list"].innerHTML;
    ctx.openBankForm(null);
    const bankScrolled = els["admp-bank-form-wrap"].scrolled;
    els["admp-b-provider"].value = "AYA Pay";
    els["admp-b-type"].value = "mobile_wallet";
    els["admp-b-number"].value = "09777888999";
    els["admp-b-name"].value = "Daw Aye";
    fetchLog = [];
    confirmLog = [];
    await ctx.saveBankAccountForm();
    await new Promise(r => setTimeout(r, 20));
    const bankCreateConfirm = confirmLog[0] || "";
    const bankPostCall = fetchLog.find(c => c.url === "/api/admin/payment-accounts" && c.method === "POST");

    fetchLog = [];
    confirmLog = [];
    const toggleBtn = els["admp-banks-list"]._bankToggleBtns[0];
    toggleBtn.onclick();
    await new Promise(r => setTimeout(r, 20));
    const bankToggleConfirm = confirmLog[0] || "";
    const bankPutToggleCall = fetchLog.find(c => c.url === "/api/admin/payment-accounts/kpay_primary" && c.method === "PUT");

    // 4. Part 4: Overview tile mapping + dynamic triage CTA + filter deep-links
    ctx.renderAdminOverview({{
        total_users: 500,
        real_users: 210,
        gate_completed_users: 350,
        gate_channel_only_users: 15,
        gate_group_only_users: 10,
        gate_none_users: 125,
        free_users: 460,
        vip_users: 40,
        active_grants_count: 44,
        new_users_today: 9,
        new_users_24h: 12,
        pending_slips: 0,
        queued_jobs: 0,
        failed_jobs_24h: 3,
        banned_users: 4,
        banned_by_admin: 1,
        bot_blocked_users: 3,
        month_income_mmk: 285000,
        month_income_count: 10,
        month_num: 11,
        month_name_my: "နိုဝင်ဘာ",
        month_name_en: "November",
        income: {{ today_mmk: 28500, today_count: 1, last_7d_mmk: 100000, last_7d_count: 4, last_30d_mmk: 285000, last_30d_count: 10, all_time_mmk: 950000, all_time_count: 42 }},
        top_plans: [
            {{ package_code: "pkg_creator", name: "Creator", count: 10, amount_mmk: 285000 }},
            {{ package_code: "voice_200", name: "Voice 200m", count: 5, amount_mmk: 99000 }},
        ],
    }});
    const triageFailedVisible = !els["btn-adm-triage-review"].classList.contains("hidden");
    const triageFailedTxt = els["btn-adm-triage-review"].innerText;
    // Trigger failed CTA -> opens Jobs with FAILED filter
    els["btn-adm-triage-review"].onclick();
    const jobsFailedNavigated = !els["adm-screen-jobs"].classList.contains("hidden");

    // Clear state hides CTA
    ctx.renderAdminOverview({{
        total_users: 500, real_users: 210,
        gate_completed_users: 350, gate_channel_only_users: 15, gate_group_only_users: 10, gate_none_users: 125,
        free_users: 460, vip_users: 40, active_grants_count: 44,
        new_users_today: 0, pending_slips: 0, failed_jobs_24h: 0,
        month_income_mmk: 0, month_income_count: 0, month_name_my: "နိုဝင်ဘာ", month_name_en: "November",
        income: {{ today_mmk: 0, today_count: 0, all_time_mmk: 950000, all_time_count: 42 }},
        top_plans: [],
    }});
    const triageClearHidden = els["btn-adm-triage-review"].classList.contains("hidden");

    // Banned deep-link sets BANNED filter on Users
    fetchLog = [];
    ctx.openAdminUsersBanned();
    const bannedUserFetch = fetchLog.find(c => c.url.includes("/api/admin/users?") && c.url.includes("filter=BANNED"));

    console.log(JSON.stringify({{
        slipHtml,
        dialogRole,
        ariaModal,
        editConfirm,
        editCall: editCall ? {{ url: editCall.url, body: JSON.parse(editCall.body) }} : null,
        wrongApproveCall: !!wrongApproveCall,
        editErrToast,
        backdropClosed,
        plainConfirm,
        plainCall: plainCall ? {{ url: plainCall.url, body: JSON.parse(plainCall.body) }} : null,
        switchedToUsers,
        bankHtml,
        bankScrolled,
        bankCreateConfirm,
        bankPostBody: bankPostCall ? JSON.parse(bankPostCall.body) : null,
        bankToggleConfirm,
        bankPutToggleBody: bankPutToggleCall ? JSON.parse(bankPutToggleCall.body) : null,
        tiles: {{
            users: els["adm-total-users"].innerText,
            usersSub: els["adm-tile-users-sub"].innerText,
            incAll: els["adm-income-all"].innerText,
            incAllSub: els["adm-income-all-count"].innerText,
            free: els["adm-free-users"].innerText,
            vip: els["adm-vip-users"].innerText,
            vipSub: els["adm-tile-vip-sub"].innerText,
            monthLbl: els["adm-tile-month-lbl"].innerText,
            incMonth: els["adm-income-month"].innerText,
            incMonthSub: els["adm-income-month-count"].innerText,
            incToday: els["adm-income-today"].innerText,
            todaySub: els["adm-tile-today-sub"].innerText,
        }},
        triageFailedVisible,
        triageFailedTxt,
        jobsFailedNavigated,
        triageClearHidden,
        bannedUserFetch: !!bannedUserFetch,
        backSyncCalls,
    }}));
}})();
"""
    js_path = tmp_path / "_r4a_vm.js"
    js_path.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, str(js_path)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])

    # Part 1 assertions
    assert out["dialogRole"] == "dialog" and out["ariaModal"] == "true"
    assert "100m → 120m" in out["editConfirm"]
    assert "15 → 18" in out["editConfirm"]
    assert "30 ရက် → 45 ရက်" in out["editConfirm"]
    assert out["editCall"] == {
        "url": "/api/admin/edit-approve-slip",
        "body": {
            "request_id": "PAY-TEST-4A",
            "corrected_minutes": 120,
            "corrected_recap_credits": 18,
            "validity_days": 45,
        },
    }
    assert out["wrongApproveCall"] is False
    assert out["editErrToast"] is not None and out["editErrToast"]["type"] == "error"
    assert "မအောင်မြင်ပါ" in out["editErrToast"]["msg"]
    assert out["backdropClosed"] is True

    # Plain approve assertions (F-01 + F-05)
    assert "Ma Su" in out["plainConfirm"] and "Starter" in out["plainConfirm"] and "14,900" in out["plainConfirm"]
    assert out["plainCall"] == {
        "url": "/api/admin/approve-slip",
        "body": {"request_id": "PAY-TEST-4A"},
    }

    # Part 2 assertions (F-03 + F-06 slip row)
    assert "admFillUser(777)" in out["slipHtml"]
    assert "adm-slip-actions" in out["slipHtml"] and "adm-slip-reject-btn" in out["slipHtml"]
    assert out["switchedToUsers"] is True
    assert out["backSyncCalls"] >= 2

    # Part 3b/3c assertions (F-02)
    assert "(mobile_wallet)" not in out["bankHtml"] and "(bank)" not in out["bankHtml"]
    assert "အကောင့် ဖျက်မည်" in out["bankHtml"]
    assert out["bankScrolled"] is True
    assert "AYA Pay" in out["bankCreateConfirm"] and "09777888999" in out["bankCreateConfirm"]
    assert out["bankPostBody"] is not None and "account" in out["bankPostBody"]
    assert out["bankPostBody"]["account"]["provider"] == "AYA Pay"
    assert "KBZPay" in out["bankToggleConfirm"]
    assert out["bankPutToggleBody"] == {"is_active": False}

    # Part 4 assertions (F-11)
    tiles = out["tiles"]
    assert str(tiles["users"]) == "500"
    assert str(tiles["free"]) == "460"
    assert str(tiles["vip"]) == "40"
    assert tiles["vipSub"] == "သက်တမ်းရှိ Plan 44 ခု"
    assert tiles["monthLbl"] == "ဒီလ ဝင်ငွေ · နိုဝင်ဘာ"
    assert tiles["incAll"] == "950,000 ကျပ်"
    assert out["triageFailedVisible"] is True
    assert "အမှား စစ်မည်" in out["triageFailedTxt"]
    assert out["jobsFailedNavigated"] is True
    assert out["triageClearHidden"] is True
    assert out["bannedUserFetch"] is True


def test_part2_overlay_stack_and_payment_user_links():
    assert 'document.getElementById("admp-edit-slip-modal") || document.getElementById("admp-grant-ext-modal")' in APP_JS
    # Confirm modal must still close BEFORE .admp-modal so confirming inside Edit-Approve works cleanly
    close_fn = APP_JS.split("function closeTopmostOverlay()", 1)[1].split("window.closeTopmostOverlay =", 1)[0]
    assert close_fn.index("studio-confirm-modal") < close_fn.index("admp-edit-slip-modal")

    # All 3 Payments -> User links route through admFillUser
    assert ADMIN_JS.count("onclick=\"admFillUser(${Number(") == 3
    assert 'id="admp-bank-adv"' in ADMIN_JS


# ── Part 4: Backend SQL/scalar aggregation & Yangon boundary tests ──────


@pytest.mark.asyncio
async def test_part4_overview_aggregates_top_plans_and_yangon_boundaries(db_session, monkeypatch):
    monkeypatch.setattr(settings, "admin_ids_raw", str(ADMIN_ID))

    # Pin "now" to 2026-11-15 10:00:00 Asia/Yangon (03:30:00 UTC)
    fixed_now_ygn = datetime(2026, 11, 15, 10, 0, 0, tzinfo=RANGOON)
    fixed_now_utc = fixed_now_ygn.astimezone(timezone.utc)
    today_start_utc = fixed_now_ygn.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    month_start_utc = fixed_now_ygn.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)

    monkeypatch.setattr(
        api_mod,
        "_income_window_bounds",
        lambda: (today_start_utc, fixed_now_utc - timedelta(days=7), fixed_now_utc - timedelta(days=30)),
    )

    admin = User(
        id=ADMIN_ID,
        first_name="Owner",
        account_category=AccountCategory.PURCHASED.value,
        created_at=month_start_utc - timedelta(days=20),
    )
    free_old = User(
        id=801001,
        first_name="FreeOld",
        account_category=AccountCategory.FREE.value,
        created_at=today_start_utc - timedelta(seconds=1),  # 23:59:59 MMT yesterday -> NOT today
    )
    free_today = User(
        id=801002,
        first_name="FreeToday",
        account_category=AccountCategory.FREE.value,
        created_at=today_start_utc + timedelta(seconds=1),  # 00:00:01 MMT today -> new_users_today
    )
    vip_buyer = User(
        id=801003,
        first_name="VipBuyer",
        account_category=AccountCategory.PURCHASED.value,
        created_at=today_start_utc + timedelta(minutes=30),  # also created today
    )
    test_flagged = User(
        id=801004,
        first_name="TestAcct",
        account_category=AccountCategory.PURCHASED.value,
        is_test_account=True,
        created_at=month_start_utc - timedelta(days=5),
    )
    banned_u = User(
        id=801005,
        first_name="BannedU",
        account_category=AccountCategory.FREE.value,
        status=UserStatus.BLOCKED.value,
        created_at=month_start_utc - timedelta(days=10),
    )
    db_session.add_all([admin, free_old, free_today, vip_buyer, test_flagged, banned_u])
    await db_session.flush()

    # Custom DB PricingPlan for display-name mapping test
    db_session.add(
        PricingPlan(
            code="promo_tazaungdaing",
            name="တန်ဆောင်တိုင် အထူး Plan",
            category="combo",
            sub_type="combo",
            minutes=300,
            recap_credits=40,
            price_mmk=35000,
            validity_days=30,
            is_active=True,
        )
    )

    # 2 ACTIVE WalletGrants + 1 EXPIRED WalletGrant
    db_session.add_all(
        [
            WalletGrant(user_id=vip_buyer.id, source_type="COMBO", status="ACTIVE", initial_voice_seconds=6000, remaining_voice_seconds=6000),
            WalletGrant(user_id=admin.id, source_type="COMBO", status="ACTIVE", initial_voice_seconds=6000, remaining_voice_seconds=3000),
            WalletGrant(user_id=free_old.id, source_type="COMBO", status="EXPIRED", initial_voice_seconds=6000, remaining_voice_seconds=0),
        ]
    )

    # Seed payments across Yangon midnight & month boundaries (created_at deliberately in prior month/day)
    oct_created = month_start_utc - timedelta(days=3)
    db_session.add_all(
        [
            # 1) Approved 1s BEFORE Nov 1 00:00 MMT -> excluded from Nov month_income, included in all_time
            PaymentRequest(
                id="P-OCT-END",
                user_id=vip_buyer.id,
                package_code="pkg_business",
                minutes=1000,
                recap_credits=180,
                amount_mmk=114900,
                status=PaymentStatus.APPROVED.value,
                created_at=oct_created,
                reviewed_at=month_start_utc - timedelta(seconds=1),
            ),
            # 2) Created in Oct, approved 1s AFTER Nov 1 00:00 MMT -> included in Nov month_income!
            PaymentRequest(
                id="P-NOV-START",
                user_id=vip_buyer.id,
                package_code="promo_tazaungdaing",
                minutes=300,
                recap_credits=40,
                amount_mmk=35000,
                status=PaymentStatus.APPROVED.value,
                created_at=oct_created,
                reviewed_at=month_start_utc + timedelta(seconds=1),
            ),
            # 3) Approved 1s BEFORE today 00:00 MMT -> in Nov month_income, NOT in today_mmk
            PaymentRequest(
                id="P-YDAY-END",
                user_id=vip_buyer.id,
                package_code="promo_tazaungdaing",
                minutes=300,
                recap_credits=40,
                amount_mmk=35000,
                status=PaymentStatus.APPROVED.value,
                created_at=today_start_utc - timedelta(days=2),
                reviewed_at=today_start_utc - timedelta(seconds=1),
            ),
            # 4) Created yesterday, approved 1s AFTER today 00:00 MMT -> in today_mmk AND Nov month_income!
            PaymentRequest(
                id="P-TODAY-START",
                user_id=vip_buyer.id,
                package_code="voice_200",
                minutes=200,
                recap_credits=0,
                amount_mmk=19800,
                status=PaymentStatus.APPROVED.value,
                created_at=today_start_utc - timedelta(hours=5),
                reviewed_at=today_start_utc + timedelta(seconds=1),
            ),
            # Additional packages to test Top 5 cap & ordering (6 distinct package_codes total)
            PaymentRequest(
                id="P-CREATOR",
                user_id=vip_buyer.id,
                package_code="pkg_creator",
                minutes=200,
                recap_credits=30,
                amount_mmk=28500,
                status=PaymentStatus.APPROVED.value,
                created_at=today_start_utc,
                reviewed_at=today_start_utc + timedelta(minutes=5),
            ),
            PaymentRequest(
                id="P-STARTER",
                user_id=vip_buyer.id,
                package_code="pkg_starter",
                minutes=100,
                recap_credits=15,
                amount_mmk=14900,
                status=PaymentStatus.APPROVED.value,
                created_at=today_start_utc,
                reviewed_at=today_start_utc + timedelta(minutes=10),
            ),
            PaymentRequest(
                id="P-UNKNOWN-SMALL",
                user_id=vip_buyer.id,
                package_code="legacy_micro_pack",
                minutes=5,
                recap_credits=0,
                amount_mmk=1500,
                status=PaymentStatus.APPROVED.value,
                created_at=oct_created,
                reviewed_at=oct_created,
            ),
            # Excluded from all revenue: PENDING, REJECTED, and test-flagged account APPROVED
            PaymentRequest(
                id="P-PENDING-1",
                user_id=free_today.id,
                package_code="pkg_starter",
                minutes=100,
                recap_credits=15,
                amount_mmk=14900,
                status=PaymentStatus.PENDING.value,
                created_at=today_start_utc + timedelta(minutes=20),
            ),
            PaymentRequest(
                id="P-REJECTED-1",
                user_id=free_old.id,
                package_code="pkg_pro",
                minutes=500,
                recap_credits=60,
                amount_mmk=54900,
                status=PaymentStatus.REJECTED.value,
                created_at=today_start_utc,
                reviewed_at=today_start_utc + timedelta(minutes=15),
            ),
            PaymentRequest(
                id="P-TEST-ACCT",
                user_id=test_flagged.id,
                package_code="pkg_business",
                minutes=1000,
                recap_credits=180,
                amount_mmk=114900,
                status=PaymentStatus.APPROVED.value,
                created_at=today_start_utc,
                reviewed_at=today_start_utc + timedelta(minutes=25),
            ),
        ]
    )
    db_session.add(
        Job(
            id="job_real_u",
            user_id=free_old.id,
            status=JobStatus.SUCCESS.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            created_at=today_start_utc,
        )
    )
    await db_session.commit()

    ov = await api_mod.get_admin_overview(admin=admin, db=db_session)

    # Users & Grants
    assert ov["total_users"] == 6
    assert ov["free_users"] == 3  # free_old, free_today, banned_u
    assert ov["vip_users"] == 3  # admin, vip_buyer, test_flagged
    assert ov["new_users_today"] == 2  # free_today + vip_buyer (free_old 1s before midnight excluded)
    assert ov["active_grants_count"] == 2
    assert ov["pending_slips"] == 1
    assert ov["real_users"] == 3  # free_old (job), vip_buyer (approved pay), test_flagged (approved pay)

    # Month & Today revenue (strictly APPROVED, non-test, attributed by reviewed_at in Asia/Yangon)
    assert ov["month_num"] == 11
    assert ov["month_name_my"] == "နိုဝင်ဘာ"
    assert ov["month_name_en"] == "November"
    assert ov["income"]["today_mmk"] == 19800 + 28500 + 14900
    assert ov["income"]["today_count"] == 3
    assert ov["month_income_mmk"] == 35000 + 35000 + 19800 + 28500 + 14900
    assert ov["month_income_count"] == 5
    assert ov["income"]["all_time_mmk"] == 114900 + 70000 + 19800 + 28500 + 14900 + 1500
    assert ov["income"]["all_time_count"] == 7

    # Top 5 Plans (6th smallest 'legacy_micro_pack' dropped; DB custom name & Voice 200m mapped)
    top = ov["top_plans"]
    assert len(top) == 5
    assert [p["package_code"] for p in top] == [
        "pkg_business",
        "promo_tazaungdaing",
        "pkg_creator",
        "voice_200",
        "pkg_starter",
    ]
    assert top[1] == {
        "package_code": "promo_tazaungdaing",
        "name": "တန်ဆောင်တိုင် အထူး Plan",
        "count": 2,
        "amount_mmk": 70000,
    }
    assert top[3]["name"] == "Voice 200m"


# ── Part 5: Contrast & Layout CSS verification ───────────────────────────


def test_part5_wcag_contrast_and_layout_overrides():
    r4a_css = STYLE_CSS.split("ADMIN CONSOLE ROUND 4A (2026-11-29)", 1)[1]
    assert "backdrop-filter" not in r4a_css

    # Verify computed contrast >= 4.5:1 on every fixed surface
    assert _contrast_ratio("#1d4ed8", "#ffffff") >= 4.5
    assert _contrast_ratio("#0369a1", "#ffffff") >= 4.5
    assert _contrast_ratio("#0369a1", "#f8fafc") >= 4.5  # #cnt-active light
    assert _contrast_ratio("#38bdf8", "#0f172a") >= 4.5  # #cnt-active dark
    assert _contrast_ratio("#78350f", "#fef3c7") >= 4.5  # .badge-studio.gold light & dark

    assert "#tab-admin .gold-gradient-btn" in r4a_css
    assert "#tab-admin #cnt-active" in r4a_css
    assert "#tab-admin .badge-studio.gold" in r4a_css
    assert "font-size: 13px;" in r4a_css and "line-height: 1.5;" in r4a_css
    assert "#tab-admin .adm-user-sub" in r4a_css and "flex-wrap: wrap;" in r4a_css
    assert "grid-template-columns: repeat(6, minmax(0, 1fr));" in r4a_css
    assert "min-height: 44px;" in r4a_css

    # Overview dead blocks removed from #adm-screen-overview while ops strip stays
    ov_html = INDEX_HTML.split('id="adm-screen-overview"', 1)[1].split('id="adm-screen-payments"', 1)[0]
    assert 'id="admin-ops-card"' not in ov_html
    assert 'id="admin-recent-card"' not in ov_html
    assert 'id="admin-income-card"' not in ov_html
    assert 'id="adm-ov-tiles-grid"' in ov_html
    assert 'id="adm-top-plans-card"' in ov_html
    assert 'id="adm-ov-ops-strip"' in ov_html
    assert re.findall(r'class="adm-ov-tile"', ov_html) and len(re.findall(r'class="adm-ov-tile"', ov_html)) == 6
