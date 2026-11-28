"""Unit tests for PUT /api/admin/payment-accounts/{account_id} (2026-11-27 spec / Round 4A Part 3a)."""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.config import settings
from app.models.enums import AccountCategory
from app.models.schema import AuditLog, User
from app.services.payments import list_payment_accounts, save_payment_accounts
from app.webapp import api as api_mod

ADMIN_ID = 994001


def _four_live_accounts() -> list[dict]:
    return [
        {
            "id": "kpay_primary",
            "provider": "KBZPay",
            "account_type": "mobile_wallet",
            "number": "09111111111",
            "name": "U Aung",
            "bank_branch": "",
            "note": "Primary KPay",
            "color": "#0047BA",
            "qr_url": "/api/payment-qr/kpay_primary?v=1",
            "is_active": True,
            "sort_order": 10,
        },
        {
            "id": "wave_primary",
            "provider": "WavePay",
            "account_type": "mobile_wallet",
            "number": "09222222222",
            "name": "Daw Mya",
            "bank_branch": "",
            "note": "Primary Wave",
            "color": "#EAB308",
            "qr_url": "",
            "is_active": True,
            "sort_order": 20,
        },
        {
            "id": "aya_bank",
            "provider": "AYA Bank",
            "account_type": "bank",
            "number": "001234567890",
            "name": "U Kyaw",
            "bank_branch": "Yangon Main",
            "note": "",
            "color": "#B91C1C",
            "qr_url": "/api/payment-qr/aya_bank?v=2",
            "is_active": True,
            "sort_order": 30,
        },
        {
            "id": "cb_bank",
            "provider": "CB Bank",
            "account_type": "bank",
            "number": "009876543210",
            "name": "Ma Su",
            "bank_branch": "Mandalay",
            "note": "Put Telegram ID",
            "color": "#0369A1",
            "qr_url": "",
            "is_active": True,
            "sort_order": 40,
        },
    ]


async def _seed_admin_and_banks(db_session, monkeypatch) -> User:
    monkeypatch.setattr(settings, "admin_ids_raw", str(ADMIN_ID))
    admin = User(id=ADMIN_ID, first_name="Owner", account_category=AccountCategory.PURCHASED.value)
    db_session.add(admin)
    await db_session.flush()
    await save_payment_accounts(db_session, _four_live_accounts(), admin_id=ADMIN_ID)
    await db_session.commit()
    return admin


def test_put_payment_account_route_registered_with_require_admin():
    matched = [
        r
        for r in api_mod.api_router.routes
        if getattr(r, "path", "") == "/api/admin/payment-accounts/{account_id}"
        and "PUT" in (getattr(r, "methods", None) or set())
    ]
    assert len(matched) == 1
    deps = [getattr(d, "call", None) for d in matched[0].dependant.dependencies]
    assert api_mod.require_admin in deps


@pytest.mark.asyncio
async def test_put_edit_one_account_preserves_other_three_and_writes_audit_log(
    db_session, monkeypatch
):
    admin = await _seed_admin_and_banks(db_session, monkeypatch)
    before = {a["id"]: dict(a) for a in await list_payment_accounts(db_session, include_inactive=True)}
    assert len(before) == 4

    res = await api_mod.update_admin_payment_account(
        "aya_bank",
        api_mod.AdminPaymentAccountPatchPayload(
            id="ignored_body_id",
            provider="AYA Bank",
            account_type="bank",
            number="005555666677",
            name="U Hla Tun",
            bank_branch="Bahan Branch",
            note="Updated note",
            color="#B91C1C",
            sort_order=30,
            is_active=True,
        ),
        admin=admin,
        db=db_session,
    )
    assert res["success"] is True
    assert res["message"] == "ငွေလွှဲ Bank / Wallet အကောင့်များ သိမ်းပြီးပါပြီ"
    after = {a["id"]: a for a in res["accounts"]}
    assert set(after.keys()) == {"kpay_primary", "wave_primary", "aya_bank", "cb_bank"}

    assert after["aya_bank"]["number"] == "005555666677"
    assert after["aya_bank"]["name"] == "U Hla Tun"
    assert after["aya_bank"]["bank_branch"] == "Bahan Branch"
    assert after["aya_bank"]["qr_url"] == "/api/payment-qr/aya_bank?v=2"

    for untouched_id in ("kpay_primary", "wave_primary", "cb_bank"):
        assert after[untouched_id] == before[untouched_id]

    logs = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.action == "settings.payment_accounts_update")
        )
    ).scalars().all()
    assert len(logs) == 1
    assert logs[0].admin_id == admin.id


@pytest.mark.asyncio
async def test_put_toggle_is_active_off_and_back_on(db_session, monkeypatch):
    admin = await _seed_admin_and_banks(db_session, monkeypatch)

    off_res = await api_mod.update_admin_payment_account(
        "cb_bank",
        api_mod.AdminPaymentAccountPatchPayload(is_active=False),
        admin=admin,
        db=db_session,
    )
    assert off_res["success"] is True
    by_id_off = {a["id"]: a for a in off_res["accounts"]}
    assert len(by_id_off) == 4
    assert by_id_off["cb_bank"]["is_active"] is False
    assert by_id_off["cb_bank"]["number"] == "009876543210"
    # Active-only customer view now shows 3 accounts
    public_list = await list_payment_accounts(db_session, include_inactive=False)
    assert len(public_list) == 3 and "cb_bank" not in {a["id"] for a in public_list}

    on_res = await api_mod.update_admin_payment_account(
        "cb_bank",
        api_mod.AdminPaymentAccountPatchPayload(is_active=True),
        admin=admin,
        db=db_session,
    )
    assert on_res["success"] is True
    by_id_on = {a["id"]: a for a in on_res["accounts"]}
    assert by_id_on["cb_bank"]["is_active"] is True
    assert len(await list_payment_accounts(db_session, include_inactive=False)) == 4


@pytest.mark.asyncio
async def test_put_missing_account_id_returns_404(db_session, monkeypatch):
    admin = await _seed_admin_and_banks(db_session, monkeypatch)
    with pytest.raises(HTTPException) as ei:
        await api_mod.update_admin_payment_account(
            "nonexistent_bank_99",
            api_mod.AdminPaymentAccountPatchPayload(is_active=False),
            admin=admin,
            db=db_session,
        )
    assert ei.value.status_code == 404


@pytest.mark.asyncio
async def test_put_edit_leaving_zero_active_accounts_returns_400(db_session, monkeypatch):
    admin = await _seed_admin_and_banks(db_session, monkeypatch)
    # Disable 3 of the 4 accounts first so kpay_primary is the sole active account
    for aid in ("wave_primary", "aya_bank", "cb_bank"):
        await api_mod.update_admin_payment_account(
            aid,
            api_mod.AdminPaymentAccountPatchPayload(is_active=False),
            admin=admin,
            db=db_session,
        )

    with pytest.raises(HTTPException) as ei:
        await api_mod.update_admin_payment_account(
            "kpay_primary",
            api_mod.AdminPaymentAccountPatchPayload(
                provider="KBZPay",
                account_type="mobile_wallet",
                number="09111111111",
                name="U Aung",
                is_active=False,
            ),
            admin=admin,
            db=db_session,
        )
    assert ei.value.status_code == 400
    assert "Active" in str(ei.value.detail)

    still_active = await list_payment_accounts(db_session, include_inactive=False)
    assert [a["id"] for a in still_active] == ["kpay_primary"]


@pytest.mark.asyncio
async def test_put_toggle_off_only_active_account_returns_400(db_session, monkeypatch):
    admin = await _seed_admin_and_banks(db_session, monkeypatch)
    for aid in ("kpay_primary", "aya_bank", "cb_bank"):
        await api_mod.update_admin_payment_account(
            aid,
            api_mod.AdminPaymentAccountPatchPayload(is_active=False),
            admin=admin,
            db=db_session,
        )

    with pytest.raises(HTTPException) as ei:
        await api_mod.update_admin_payment_account(
            "wave_primary",
            api_mod.AdminPaymentAccountPatchPayload(is_active=False),
            admin=admin,
            db=db_session,
        )
    assert ei.value.status_code == 400
    still_active = await list_payment_accounts(db_session, include_inactive=False)
    assert [a["id"] for a in still_active] == ["wave_primary"]
