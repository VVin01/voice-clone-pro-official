"""Regression tests for Security & Ledger Fix Round (2026-12-07).

Covers all four items in the brief:
1. POST /api/recap/estimate local-path containment, ownership, asyncio.to_thread,
   DB hold release, probe_duration -protocol_whitelist file,pipe, and RATE_LIMITS.
2. POST /api/admin/grants/{grant_id}/revoke locking, FOR UPDATE, unreserved-only
   deduction, sync_user_recap_balance, and MinuteLedgerEvent/RecapCreditLedgerEvent DEBITs.
3. BYOK encryption primary env key (BYOK_ENCRYPTION_KEY), legacy derivation fallback,
   best-effort lazy migration on read/route, and .env.example placeholder.
4. GET /api/recap/frame offloading extract_thumbnail_from_media via asyncio.to_thread.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from sqlalchemy import select, text

from app.config import settings
from app.models.schema import (
    AuditLog,
    MinuteBalance,
    MinuteLedgerEvent,
    RecapCreditLedgerEvent,
    User,
    WalletGrant,
    WalletTransaction,
)
from app.services import billing as billing_mod
from app.services import gemini_key_service as gks
from app.services.recap_engine import core as core_mod
from app.webapp import api as api_mod
from app.webapp import rate_limit as rl_mod


# ── Item 1: /api/recap/estimate & probe_duration & rate_limit ────────


@pytest.mark.asyncio
async def test_recap_estimate_rejects_outside_storage_and_other_users_file(
    db_session, tmp_path, monkeypatch
):
    storage_dir = tmp_path / "storage"
    uploads_dir = storage_dir / "temp" / "recap_uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage_dir)
    monkeypatch.setattr(settings, "admin_ids_raw", "")

    outside_file = tmp_path / "outside.mp4"
    outside_file.write_bytes(b"not-inside-storage")

    owner_file = uploads_dir / "user_a_video.mp4"
    owner_file.write_bytes(b"owned-by-user-a")

    user_a = User(id=700101, first_name="UserA")
    user_b = User(id=700102, first_name="UserB")
    db_session.add_all([user_a, user_b])
    await db_session.commit()

    monkeypatch.setitem(api_mod.UPLOADED_VIDEO_OWNERS, str(owner_file.resolve()), user_a.id)

    probed_calls: list[tuple[int, str]] = []

    def fake_probe(_ffp, p):
        probed_calls.append((threading.get_ident(), str(p)))
        return 123.0

    monkeypatch.setattr(core_mod, "probe_duration", fake_probe)
    monkeypatch.setattr(core_mod, "find_ffprobe", lambda: "ffprobe")

    # 1. File outside storage_root -> falls back cleanly to default estimate, never probed
    res_outside = await api_mod.estimate_recap_cost(
        api_mod.RecapEstimateRequest(url=str(outside_file), tts_engine="edge"),
        user=user_a,
        db=db_session,
    )
    assert res_outside["duration_seconds"] == 0.0
    assert probed_calls == []

    # 2. Another user's file inside storage_root -> falls back cleanly, never probed
    res_other = await api_mod.estimate_recap_cost(
        api_mod.RecapEstimateRequest(url=str(owner_file), tts_engine="edge"),
        user=user_b,
        db=db_session,
    )
    assert res_other["duration_seconds"] == 0.0
    assert probed_calls == []

    # 3. Owner's own file inside storage_root -> probed off the event-loop thread
    main_tid = threading.get_ident()
    res_owner = await api_mod.estimate_recap_cost(
        api_mod.RecapEstimateRequest(url=str(owner_file), tts_engine="edge"),
        user=user_a,
        db=db_session,
    )
    assert res_owner["duration_seconds"] == 123.0
    assert len(probed_calls) == 1
    assert probed_calls[0][0] != main_tid


def test_probe_duration_passes_protocol_whitelist_without_duplication(monkeypatch, tmp_path):
    captured: dict[str, list[str]] = {}

    class _Proc:
        returncode = 0
        stdout = "42.5\n"
        stderr = ""

    def fake_subproc_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return _Proc()

    monkeypatch.setattr(core_mod.subprocess, "run", fake_subproc_run)
    dur = core_mod.probe_duration("custom-probe-bin", tmp_path / "sample.mp4")
    assert dur == 42.5
    cmd = captured["cmd"]
    assert cmd.count("-protocol_whitelist") == 1
    assert cmd[cmd.index("-protocol_whitelist") + 1] == "file,pipe"


def test_rate_limit_includes_recap_estimate():
    assert "/api/recap/estimate" in rl_mod.RATE_LIMITS
    cap, window = rl_mod.RATE_LIMITS["/api/recap/estimate"]
    assert cap > 0 and window == 60


# ── Item 2: Admin grant revoke locking + unreserved deduction + ledgers ──


@pytest.mark.asyncio
async def test_revoke_admin_wallet_grant_syncs_seconds_respects_reserved_and_writes_ledgers(
    db_session, monkeypatch
):
    admin = User(id=700200, first_name="Admin")
    buyer = User(id=700201, first_name="Buyer")
    db_session.add_all([admin, buyer])
    await db_session.flush()

    billing_mod.sync_user_recap_balance(buyer, new_available_seconds=600, new_reserved_seconds=120)
    bal = MinuteBalance(
        user_id=buyer.id,
        purchased_seconds=600,
        reserved_purchased_seconds=200,
    )
    db_session.add(bal)
    grant = WalletGrant(
        user_id=buyer.id,
        source_type="ADMIN_GRANT",
        package_code="combo_test",
        initial_voice_seconds=500,
        remaining_voice_seconds=500,
        reserved_voice_seconds=200,
        initial_recap_seconds=500,
        remaining_recap_seconds=500,
        reserved_recap_seconds=100,
        status="ACTIVE",
    )
    db_session.add(grant)
    await db_session.commit()

    monkeypatch.setattr(settings, "admin_ids_raw", str(admin.id))

    resp = await api_mod.revoke_admin_wallet_grant(
        grant.id,
        api_mod.AdminRevokeGrantRequest(reason="Chargeback revoke"),
        admin=admin,
        db=db_session,
    )
    assert resp["success"] is True
    # Unreserved voice = 500 - 200 = 300s (free purchased = 600 - 200 = 400s -> ded_v = 300s = 5.0 min)
    # Unreserved recap = 500 - 100 = 400s (avail recap = 600s -> ded_r = 400s = 6.67 cr)
    assert resp["revoked_voice_minutes"] == 5.0
    assert resp["revoked_recap_credits"] == 6.67

    await db_session.refresh(buyer)
    await db_session.refresh(bal)
    await db_session.refresh(grant)

    # Recap balance seconds AND float are both synced; reserved untouched
    assert buyer.recap_credit_seconds == 200
    assert buyer.recap_credits == pytest.approx(billing_mod.seconds_to_credits(200), abs=1e-4)
    assert buyer.reserved_recap_seconds == 120
    assert billing_mod.get_recap_available_seconds(buyer) == 200

    # Voice balance reduced only by unreserved; reserved untouched
    assert bal.purchased_seconds == 300
    assert bal.reserved_purchased_seconds == 200

    # Grant reserved floors intact
    assert grant.status == "REVOKED"
    assert grant.remaining_voice_seconds == 200
    assert grant.reserved_voice_seconds == 200
    assert grant.remaining_recap_seconds == 100
    assert grant.reserved_recap_seconds == 100

    # Ledger DEBIT rows written in same txn
    m_events = (
        await db_session.execute(
            select(MinuteLedgerEvent).where(
                MinuteLedgerEvent.user_id == buyer.id,
                MinuteLedgerEvent.reference_id == f"REVOKE:{grant.id}",
            )
        )
    ).scalars().all()
    assert len(m_events) == 1
    assert m_events[0].direction == "DEBIT"
    assert m_events[0].source == "PURCHASE"
    assert m_events[0].seconds == 300

    r_events = (
        await db_session.execute(
            select(RecapCreditLedgerEvent).where(
                RecapCreditLedgerEvent.user_id == buyer.id,
                RecapCreditLedgerEvent.reference_id == f"REVOKE:{grant.id}",
            )
        )
    ).scalars().all()
    assert len(r_events) == 1
    assert r_events[0].direction == "DEBIT"
    assert r_events[0].seconds == 400

    # Existing WalletTransaction & AuditLog preserved
    txs = (
        await db_session.execute(
            select(WalletTransaction).where(WalletTransaction.reference_id == f"REVOKE:{grant.id}")
        )
    ).scalars().all()
    assert len(txs) == 1
    assert txs[0].tx_type == "ADMIN_ADJUST"
    assert txs[0].voice_seconds_delta == -300
    assert txs[0].recap_seconds_delta == -400

    audits = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.action == "grant.revoke",
                AuditLog.target_id == str(grant.id),
            )
        )
    ).scalars().all()
    assert len(audits) == 1


@pytest.mark.asyncio
async def test_revoke_admin_wallet_grant_never_dips_into_reserved_purchased_seconds(
    db_session, monkeypatch
):
    admin = User(id=700210, first_name="Admin")
    buyer = User(id=700211, first_name="Buyer")
    db_session.add_all([admin, buyer])
    await db_session.flush()

    bal = MinuteBalance(
        user_id=buyer.id,
        purchased_seconds=300,
        reserved_purchased_seconds=300,  # 100% reserved
    )
    db_session.add(bal)
    grant = WalletGrant(
        user_id=buyer.id,
        source_type="ADMIN_GRANT",
        package_code="voice_only",
        initial_voice_seconds=300,
        remaining_voice_seconds=300,
        reserved_voice_seconds=0,
        status="ACTIVE",
    )
    db_session.add(grant)
    await db_session.commit()

    monkeypatch.setattr(settings, "admin_ids_raw", str(admin.id))
    resp = await api_mod.revoke_admin_wallet_grant(
        grant.id,
        api_mod.AdminRevokeGrantRequest(reason="Revoke while reserved"),
        admin=admin,
        db=db_session,
    )
    assert resp["success"] is True
    assert resp["revoked_voice_minutes"] == 0.0
    await db_session.refresh(bal)
    assert bal.purchased_seconds == 300
    assert bal.reserved_purchased_seconds == 300


# ── Item 3: BYOK primary env key + legacy fallback + lazy migration ──


@pytest.mark.asyncio
async def test_byok_env_primary_legacy_fallback_and_lazy_migration(db_session, monkeypatch):
    secret = "AIzaSyByokMigrationTestKey987654"
    monkeypatch.delenv("BYOK_ENCRYPTION_KEY", raising=False)
    monkeypatch.setattr(settings, "bot_token", "legacy-prod-bot-token-001")

    user = User(id=700301, first_name="ByokUser")
    db_session.add(user)
    await db_session.flush()
    await gks.save_user_key(db_session, user, secret)
    await db_session.commit()

    raw_before = (
        await db_session.execute(
            text("SELECT gemini_api_key FROM users WHERE id = :uid"),
            {"uid": user.id},
        )
    ).scalar_one()
    assert raw_before.startswith("enc:v1:")
    assert secret not in raw_before

    # Now configure a dedicated primary BYOK_ENCRYPTION_KEY
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "dedicated-primary-byok-secret-v2")

    # Legacy ciphertext still decrypts via fallback and reports used_legacy=True
    pt, used_legacy = gks.decrypt_byok_secret_with_status(raw_before)
    assert pt == secret
    assert used_legacy is True

    # Reading through resolve_gemini_route returns the key and lazily re-encrypts in DB
    loaded = await db_session.get(User, user.id)
    assert loaded.gemini_api_key == secret
    ctx = await gks.resolve_gemini_route(db_session, loaded, is_admin=False)
    assert ctx.own_key == secret

    raw_after = (
        await db_session.execute(
            text("SELECT gemini_api_key FROM users WHERE id = :uid"),
            {"uid": user.id},
        )
    ).scalar_one()
    assert raw_after.startswith("enc:v1:")
    assert raw_after != raw_before

    # Migrated ciphertext decrypts directly under the primary key (used_legacy=False),
    # even if the legacy bot token is rotated away!
    monkeypatch.setattr(settings, "bot_token", "completely-rotated-bot-token-999")
    pt2, used_legacy2 = gks.decrypt_byok_secret_with_status(raw_after)
    assert pt2 == secret
    assert used_legacy2 is False


@pytest.mark.asyncio
async def test_byok_lazy_migration_failure_does_not_fail_request(db_session, monkeypatch):
    secret = "AIzaSyByokBestEffortKey123456"
    monkeypatch.delenv("BYOK_ENCRYPTION_KEY", raising=False)
    monkeypatch.setattr(settings, "bot_token", "legacy-bot-token-002")

    user = User(id=700302, first_name="ByokFailSafe")
    db_session.add(user)
    await db_session.flush()
    await gks.save_user_key(db_session, user, secret)
    await db_session.commit()

    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "dedicated-primary-byok-secret-v2")
    monkeypatch.setattr(
        gks,
        "encrypt_byok_secret",
        lambda _v: (_ for _ in ()).throw(RuntimeError("simulated re-encrypt boom")),
    )

    loaded = await db_session.get(User, user.id)
    ctx = await gks.resolve_gemini_route(db_session, loaded, is_admin=False)
    assert ctx.own_key == secret


def test_env_example_declares_empty_byok_encryption_key():
    env_example = Path(".env.example").read_text(encoding="utf-8")
    lines = [ln.strip() for ln in env_example.splitlines()]
    assert "BYOK_ENCRYPTION_KEY=" in lines


# ── Item 4: GET /api/recap/frame offloads thumbnail extraction ───────


@pytest.mark.asyncio
async def test_get_recap_frame_runs_thumbnail_extraction_in_worker_thread(
    db_session, tmp_path, monkeypatch
):
    storage_dir = tmp_path / "storage"
    uploads_dir = storage_dir / "temp" / "recap_uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    (storage_dir / "temp").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage_dir)
    monkeypatch.setattr(settings, "admin_ids_raw", "")

    vid = uploads_dir / "clip_thread_test.mp4"
    vid.write_bytes(b"fake-video-content")

    user = User(id=700401, first_name="FrameUser")
    db_session.add(user)
    await db_session.commit()
    monkeypatch.setitem(api_mod.UPLOADED_VIDEO_OWNERS, str(vid.resolve()), user.id)

    main_tid = threading.get_ident()
    observed: list[tuple[int, str, float]] = []

    def fake_extract(src_path: str, out_path: str, timestamp_sec: float = 1.0):
        observed.append((threading.get_ident(), src_path, timestamp_sec))
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"\xff\xd8\xff" + b"0" * 1024)
        return out_path

    import app.services.downloader as dl_mod

    monkeypatch.setattr(dl_mod, "extract_thumbnail_from_media", fake_extract)

    resp = await api_mod.get_recap_frame(
        path=str(vid),
        t=2.5,
        user=user,
        db=db_session,
    )
    assert resp.media_type == "image/jpeg"
    assert len(observed) == 1
    assert observed[0][0] != main_tid
    assert observed[0][2] == 2.5
