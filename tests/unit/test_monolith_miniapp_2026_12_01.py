"""Monolith Mini App Redesign (User App + Admin OS — 2026-12-01) test suite.

Covers §2 & §5 of the Monolith implementation brief:
1. Self-hosted Tailwind CLI v3 build pipeline (zero Antigravity dev CDN, compiled
   monolith.css shipped and served by GET / with deterministic cache busting).
2. All 9 user views render cleanly with Noir + Glass tokens, 5-tab pure Burmese
   bottom nav, pure Burmese Buy categories + payment-method chip, and zero demo
   fiction or GPU provider branding.
3. Live DB PricingPlan rendering: changing a PricingPlan row in DB moves the
   rendered Buy tab price cleanly.
4. Live bot_settings char limits (5,000 free / 30,000 paid for Voice Clone, TTS
   clamped at 15,000 by INFRASTRUCTURE_SAFETY_CHARACTER_LIMIT) + live /api/user/me
   balances.
5. Owner-only Admin OS access control (403 on admin APIs and hidden/blocked UI for
   non-admins; all 4 Admin OS dock views, telemetry tray, and pricing-edit sheet
   operational for admins).
6. Real PaymentRequest rows render in Admin slips list, and Pricing-Edit Sheet
   round-trips (sheet save -> POST /api/admin/pricing/{code} -> DB PricingPlan
   updated -> GET /api/vip/plans -> Buy renders updated MMK price).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import time
import urllib.parse
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.config import settings
from app.models.enums import AccountCategory, PaymentStatus
from app.models.schema import PaymentRequest, PricingPlan, WalletGrant
from app.services.billing import create_wallet_grant
from app.services.ledger import get_minute_balance, get_or_create_user
from app.services.payments import get_active_pricing_plans
from app.webapp import api as api_mod
from app.webapp.server import serve_index

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
MONOLITH_CSS = (STATIC / "css" / "monolith.css").read_text(encoding="utf-8")
APP_JS = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
ADMIN_JS = (STATIC / "js" / "admin.js").read_text(encoding="utf-8")
I18N_JS = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")


def _sign_tg_init_data(user_id: int, first_name: str, bot_token: str) -> str:
    params = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": user_id, "first_name": first_name}, separators=(",", ":")),
    }
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret_key, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(params)


# ── 1. Self-hosted Tailwind CSS build & Noir + Glass design system ───────────


def test_monolith_self_hosted_tailwind_build_no_dev_cdn():
    for src in (INDEX_HTML, APP_JS, ADMIN_JS, MONOLITH_CSS):
        assert "gstatic.com/antigravity/web/dev/tailwindcss" not in src
        assert "cdn.tailwindcss.com" not in src

    pkg = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    assert "tailwindcss" in pkg.get("devDependencies", {})
    assert "build:css" in pkg.get("scripts", {})
    assert (ROOT / "tailwind.config.js").is_file()
    assert (STATIC / "css" / "monolith.src.css").is_file()
    assert len(MONOLITH_CSS.strip()) > 2000

    for token in (
        "--st-bg",
        "--st-surface",
        "--st-text",
        "--st-bd",
        "--st-bezel",
        "--st-inv-bg",
        "--st-inv-text",
        "--st-phone-shadow",
    ):
        assert token in MONOLITH_CSS, f"Missing Monolith token: {token}"


@pytest.mark.asyncio
async def test_monolith_nine_user_views_and_served_css_link():
    resp = await serve_index()
    html = resp.body.decode("utf-8")

    assert "/static/css/monolith.css?m=" in html

    for pane_id in (
        'id="tab-home"',
        'id="tab-voice"',
        'id="tab-tts"',
        'id="tab-recap"',
        'id="tab-vip"',
        'id="tab-downloader"',
        'id="tab-history"',
        'id="tab-profile"',
        'id="tab-recap-job"',
    ):
        assert pane_id in html, f"Missing user view {pane_id}"

    nav_html = html.split('<nav class="bottom-nav">', 1)[1].split("</nav>", 1)[0]
    for label in ("ပင်မ", "အသံတု", "စာဖတ်", "ဗီဒီယို", "ဝယ်ရန်"):
        assert label in nav_html, f"Missing bottom nav label: {label}"

    vip_html = html.split('<section id="tab-vip"', 1)[1].split("</section>", 1)[0]
    assert "KBZPay · Wave" in vip_html
    for label in ("အစုံလိုက်", "အသံတု", "ဗီဒီယို"):
        assert label in vip_html, f"Missing Buy category label: {label}"

    assert 'class="header-more-item monolith-demo-only-hidden" id="btn-theme-toggle"' in html
    assert 'class="header-more-item monolith-demo-only-hidden" id="btn-lite-toggle"' in html

    for asset in (INDEX_HTML, APP_JS, ADMIN_JS, I18N_JS):
        assert "runpod" not in asset.lower()
        assert "gpu-vps-sg2" not in asset
        assert "Docking Scene" not in asset
        assert "Studio Max" not in asset


# ── 2. Live DB PricingPlan rendering & mutation ──────────────────────────────


@pytest.mark.asyncio
async def test_monolith_buy_prices_render_dynamically_from_db(db_session):
    user, _ = await get_or_create_user(db_session, telegram_id=881001, first_name="Aung")
    await get_active_pricing_plans(db_session)
    await db_session.commit()

    initial = await api_mod.get_vip_plans(user=user, db=db_session)
    starter = next(p for p in initial["plans"] if p["code"] == "pkg_starter")
    assert starter["price_mmk"] == 14900

    row = (await db_session.execute(select(PricingPlan).where(PricingPlan.code == "pkg_starter"))).scalar_one()
    row.price_mmk = 16200
    await db_session.commit()

    updated = await api_mod.get_vip_plans(user=user, db=db_session)
    starter_after = next(p for p in updated["plans"] if p["code"] == "pkg_starter")
    assert starter_after["price_mmk"] == 16200

    node_script = f"""
const fs = require("fs");
const vm = require("vm");
const grids = {{ combo: {{ innerHTML: "" }}, voice: {{ innerHTML: "" }}, recap: {{ innerHTML: "" }} }};
const ctx = {{
  window: {{}},
  _vipPlansCache: [],
  document: {{ getElementById: (id) => grids[id.replace("vip-grid-", "")] || null }},
  escapeHtml: (s) => String(s ?? ""),
  t: (k) => k,
  tf: (k, o) => `${{k}}:${{JSON.stringify(o)}}`,
}};
const appSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "app.js"))}, "utf8");
const start = appSrc.indexOf("function renderDynamicVipPlans(");
const end = appSrc.indexOf("function syncPlanPrices(", start);
vm.runInNewContext(appSrc.slice(start, end), ctx);
ctx.renderDynamicVipPlans({json.dumps(updated)});
console.log(JSON.stringify({{ comboHtml: grids.combo.innerHTML }}));
"""
    res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True)
    rendered = json.loads(res.stdout)["comboHtml"]
    assert ">16,200<" in rendered
    assert ">14,900<" not in rendered


# ── 3. Live bot_settings char limits (5,000 / 30,000) & live /api/user/me ───


@pytest.mark.asyncio
async def test_monolith_live_char_limits_and_user_me_balances(db_session, monkeypatch):
    monkeypatch.setattr(settings, "character_limit_free", 5000)
    monkeypatch.setattr(settings, "character_limit_purchased", 30000)
    monkeypatch.setattr(settings, "infrastructure_safety_character_limit", 15000)

    free_u, _ = await get_or_create_user(db_session, telegram_id=881002, first_name="Mya")
    paid_u, _ = await get_or_create_user(db_session, telegram_id=881003, first_name="Zaw")
    paid_u.account_category = AccountCategory.PURCHASED.value
    paid_u.recap_credits = 22.0
    paid_u.recap_credit_seconds = 22 * 60
    bal = await get_minute_balance(db_session, paid_u.id)
    bal.purchased_seconds = 5400
    await create_wallet_grant(
        db_session,
        paid_u.id,
        source_type="PACKAGE",
        voice_seconds=5400,
        recap_seconds=22 * 60,
        validity_days=30,
        package_code="pkg_creator",
        package_name="Creator",
    )
    await db_session.commit()

    me_free = await api_mod.get_user_profile(user=free_u, db=db_session)
    me_paid = await api_mod.get_user_profile(user=paid_u, db=db_session)

    assert me_free["character_limit"] == 5000
    assert me_free["character_limit_free"] == 5000
    assert me_free["character_limit_purchased"] == 30000

    assert me_paid["character_limit"] == 30000
    assert me_paid["available_voice_minutes"] == 90.0
    assert me_paid["available_recap_credits"] == 22.0

    # Paid TTS counter clamps to 15,000 safety ceiling while Voice Clone uses live 30,000
    node_script = f"""
const fs = require("fs");
const vm = require("vm");
const ttsCounter = {{ textContent: "", style: {{}} }};
const ttsInput = {{ value: "" }};
const ctx = {{
  window: {{}},
  state: {{ user: {json.dumps(me_paid)} }},
  document: {{
    getElementById: (id) => id === "tts-text-input" ? ttsInput : (id === "tts-char-count" ? ttsCounter : null),
  }},
  t: (k) => k === "char_counter_unit" ? "chars" : k,
  syncTtsExcessAndCost: () => {{}},
}};
const appSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "app.js"))}, "utf8");
const start = appSrc.indexOf("function updateTtsCharCount()");
const end = appSrc.indexOf("function insertTtsSampleText(", start);
vm.runInNewContext(appSrc.slice(start, end), ctx);
ctx.updateTtsCharCount();
console.log(JSON.stringify({{ ttsText: ttsCounter.textContent }}));
"""
    res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True)
    assert json.loads(res.stdout)["ttsText"] == "0 / 15000 chars"


# ── 4. Admin OS access control, live slips & pricing-edit sheet round-trip ───


@pytest.mark.asyncio
async def test_monolith_admin_os_access_control_and_ui_gating(db_session, monkeypatch):
    bot_token = "123456:TEST_MONOLITH_SECRET_TOKEN"
    monkeypatch.setattr(settings, "bot_token", bot_token)

    non_admin, _ = await get_or_create_user(db_session, telegram_id=881010, first_name="Regular")
    admin, _ = await get_or_create_user(db_session, telegram_id=881011, first_name="Owner")
    monkeypatch.setattr(settings, "admin_ids_raw", str(admin.id))

    non_admin_hdr = _sign_tg_init_data(non_admin.id, "Regular", bot_token)
    admin_hdr = _sign_tg_init_data(admin.id, "Owner", bot_token)

    with pytest.raises(HTTPException) as exc:
        api_mod.require_admin(x_telegram_init_data=non_admin_hdr, user=non_admin)
    assert exc.value.status_code == 403

    assert api_mod.require_admin(x_telegram_init_data=admin_hdr, user=admin).id == admin.id

    assert 'class="monolith-hdr-btn hidden" id="btn-monolith-admin-mode"' in INDEX_HTML
    assert 'id="monolith-adm-dock"' in INDEX_HTML
    for dock_key in ("today", "slips", "ops", "system"):
        assert f'data-monolith-adm="{dock_key}"' in INDEX_HTML
    assert 'id="monolith-adm-telemetry-tray"' in INDEX_HTML
    assert 'id="monolith-pricing-sheet"' in INDEX_HTML
    assert 'id="monolith-adm-ops-rail"' in INDEX_HTML

    node_script = f"""
const fs = require("fs");
const vm = require("vm");
let switched = null;
const ctx = {{
  window: {{}},
  state: {{ user: {{ is_admin: false }} }},
  haptic: () => {{}},
  switchTab: (id) => {{ switched = id; }},
}};
const appSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "app.js"))}, "utf8");
const start = appSrc.indexOf("function enterMonolithAdminMode()");
const end = appSrc.indexOf("function exitMonolithAdminMode()", start);
vm.runInNewContext(appSrc.slice(start, end), ctx);
ctx.enterMonolithAdminMode();
const nonAdminSwitched = switched;
ctx.state.user.is_admin = true;
ctx.enterMonolithAdminMode();
console.log(JSON.stringify({{ nonAdminSwitched, adminSwitched: switched }}));
"""
    res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True)
    out = json.loads(res.stdout)
    assert out["nonAdminSwitched"] is None
    assert out["adminSwitched"] == "tab-admin"


@pytest.mark.asyncio
async def test_monolith_admin_slips_live_rows_and_pricing_sheet_roundtrip(db_session, monkeypatch):
    admin, _ = await get_or_create_user(db_session, telegram_id=881020, first_name="Owner")
    buyer, _ = await get_or_create_user(db_session, telegram_id=881021, first_name="Thinzar")
    monkeypatch.setattr(settings, "admin_ids_raw", str(admin.id))

    await get_active_pricing_plans(db_session)
    pr = PaymentRequest(
        user_id=buyer.id,
        package_code="pkg_starter",
        amount_mmk=14900,
        minutes=100,
        recap_credits=15,
        validity_days=30,
        payment_reference="TXN-LIVE-7741",
        status=PaymentStatus.PENDING.value,
    )
    db_session.add(pr)
    await db_session.commit()

    slips = await api_mod.get_pending_payment_slips(admin=admin, db=db_session)
    assert any(s["payment_reference"] == "TXN-LIVE-7741" and s["amount_mmk"] == 14900 for s in slips)

    req = api_mod.AdminPricingUpdateRequest(
        price_mmk=17400,
        minutes=100,
        recap_credits=15,
        validity_days=30,
        is_active=True,
    )
    save_res = await api_mod.update_admin_pricing(
        code="pkg_starter",
        req=req,
        admin=admin,
        db=db_session,
    )
    assert save_res["success"] is True

    db_row = (await db_session.execute(select(PricingPlan).where(PricingPlan.code == "pkg_starter"))).scalar_one()
    assert db_row.price_mmk == 17400

    buy_resp = await api_mod.get_vip_plans(user=buyer, db=db_session)
    starter_buy = next(p for p in buy_resp["plans"] if p["code"] == "pkg_starter")
    assert starter_buy["price_mmk"] == 17400
