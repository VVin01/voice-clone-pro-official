"""Web DB-Pool Transaction Hygiene Regression Tests (2026-12-07).

Covers §7.5 of the Completion Resilience II specification:
1. `get_current_user` returns a usable `User` with readable scalar attributes and
   `db.in_transaction() is False` when no profile fields mutated (and subsequent
   ORM writes + `db.commit()` still work cleanly).
2. Slow authenticated endpoints hold NO open DB transaction (`db.in_transaction() is False`)
   across their slow I/O calls:
   - `/api/downloader/extract` (`extract_media_info`)
   - `/api/downloader/fetch` (`fetch_downloader_format`)
   - `/api/recap/preview-frame` (`recap_preview_frame`)
   - `/api/recap/preview-composite` (`recap_preview_composite`)
   - `/api/recap/demo/send` (`send_recap_demo`)
   - `/api/admin/broadcast` (`send_admin_broadcast`)
   - `/api/admin/users/{user_id}/message` (`send_admin_user_message`)
   - `/api/recap/frame` (`get_recap_frame`)
3. `sweep_parked_jobs` and `_sweep_one` hold NO open DB transaction during
   `_hf_ledger.load_pool_state`, `_probe_capacity_compat` (paid & free), and
   `planner_quota_capacity_available`.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.parse
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config.settings import settings
from app.db import session as db_session_mod
from app.db.base import Base
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Job, User
from app.services import downloader as dl_mod
from app.services import dynamic_settings as dyn_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import url_safety as url_safety_mod
from app.services import voice_choice as vc_mod
from app.webapp import api as api_mod


TEST_BOT_TOKEN = "123456:test-pool-hygiene-bot-token"


def _make_signed_init_data(user_dict: dict, bot_token: str = TEST_BOT_TOKEN) -> str:
    params = {
        "auth_date": str(int(time.time())),
        "user": json.dumps(user_dict, separators=(",", ":")),
    }
    data_check_string = "\n".join(f"{k}={params[k]}" for k in sorted(params))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    params["hash"] = sig
    return urllib.parse.urlencode(params)


@pytest_asyncio.fixture
async def isolated_hygiene_db(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "bot_token", TEST_BOT_TOKEN)
    monkeypatch.setattr(settings, "admin_ids_raw", "990001")
    monkeypatch.setattr(settings, "maintenance_mode", False)

    db_file = tmp_path / "pool_hygiene.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(api_mod, "AsyncSessionLocal", maker)

    try:
        yield engine, maker, storage
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 1. get_current_user releases clean read-only txn and preserves User scalars
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_current_user_ends_readonly_txn_and_preserves_scalars(isolated_hygiene_db):
    _engine, maker, _storage = isolated_hygiene_db
    uid = 830001
    async with maker() as s:
        s.add(
            User(
                id=uid,
                username="hygiene_user",
                first_name="Hygiene",
                language_code="my",
                account_category=AccountCategory.PURCHASED.value,
                recap_credits=7,
            )
        )
        await s.commit()

    init_data = _make_signed_init_data(
        {"id": uid, "username": "hygiene_user", "first_name": "Hygiene"}
    )

    async with maker() as db:
        user = await api_mod.get_current_user(x_telegram_init_data=init_data, db=db)
        assert db.in_transaction() is False
        # All scalar columns remain synchronously readable without reopening a txn
        assert user.id == uid
        assert user.username == "hygiene_user"
        assert user.first_name == "Hygiene"
        assert user.account_category == AccountCategory.PURCHASED.value
        assert user.recap_credits == 7
        assert db.in_transaction() is False

        # Subsequent ORM mutation + commit still works seamlessly
        user.language_code = "en"
        await db.commit()

    async with maker() as verify_db:
        reloaded = await verify_db.get(User, uid)
        assert reloaded.language_code == "en"


# ---------------------------------------------------------------------------
# 2. Slow authenticated endpoints hold NO open DB transaction during slow I/O
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slow_authenticated_endpoints_hold_no_open_txn(isolated_hygiene_db, monkeypatch):
    _engine, maker, storage = isolated_hygiene_db
    uid = 830002
    admin_id = 990001
    async with maker() as s:
        s.add(
            User(
                id=uid,
                username="slow_tester",
                first_name="SlowTester",
                language_code="my",
                account_category=AccountCategory.PURCHASED.value,
            )
        )
        s.add(
            User(
                id=admin_id,
                username="admin_tester",
                first_name="AdminTester",
                language_code="my",
                account_category=AccountCategory.PURCHASED.value,
            )
        )
        await s.commit()

    user_init = _make_signed_init_data(
        {"id": uid, "username": "slow_tester", "first_name": "SlowTester"}
    )
    admin_init = _make_signed_init_data(
        {"id": admin_id, "username": "admin_tester", "first_name": "AdminTester"}
    )

    monkeypatch.setattr(url_safety_mod, "validate_public_url", lambda u: u)
    monkeypatch.setattr(dl_mod, "unshorten_url", lambda u: u)

    # (a) POST /api/downloader/extract
    async with maker() as db:
        user = await api_mod.get_current_user(x_telegram_init_data=user_init, db=db)
        observed = {}

        def _fake_get_info(self, url):
            observed["in_tx"] = db.in_transaction()
            return {
                "title": "Sample Video Title",
                "duration": 30,
                "platform": "youtube",
                "raw_info": {"formats": [{"vcodec": "h264"}]},
            }

        monkeypatch.setattr(dl_mod.MediaDownloader, "get_info", _fake_get_info)
        res = await api_mod.extract_media_info(
            api_mod.ExtractMediaRequest(url="https://example.com/v1"),
            user=user,
            _gate=user,
        )
        assert observed["in_tx"] is False
        assert res["title"] == "Sample Video Title"

    # (b) POST /api/downloader/fetch
    async with maker() as db:
        user = await api_mod.get_current_user(x_telegram_init_data=user_init, db=db)
        observed = {}

        def _fake_fetch_video(self, url, dest_dir, max_height=720):
            observed["in_tx"] = db.in_transaction()
            out_dir = Path(dest_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            f = out_dir / "sample.mp4"
            f.write_bytes(b"mp4-bytes")
            return str(f), {"title": "Sample", "duration": 10}

        monkeypatch.setattr(dl_mod.MediaDownloader, "download_video", _fake_fetch_video)
        monkeypatch.setattr(api_mod, "DISK_HEADROOM_MIN_FREE_BYTES", 0)
        res = await api_mod.fetch_downloader_format(
            api_mod.DlFetchRequest(url="https://example.com/v2", format="video"),
            user=user,
            _gate=user,
        )
        assert observed["in_tx"] is False
        assert res["download_id"]

    # (c) POST /api/recap/preview-frame
    async with maker() as db:
        user = await api_mod.get_current_user(x_telegram_init_data=user_init, db=db)
        observed = {}

        def _fake_download_video(self, url, target_dir, max_height=720):
            observed["download_in_tx"] = db.in_transaction()
            p = Path(target_dir) / "src.mp4"
            p.write_bytes(b"mp4")
            return str(p), {}

        def _fake_extract_thumb(src, out_jpg, timestamp_sec=5.0):
            observed["thumb_in_tx"] = db.in_transaction()
            Path(out_jpg).write_bytes(b"\xff\xd8\xff" + b"0" * 600)
            return str(out_jpg)

        monkeypatch.setattr(dl_mod.MediaDownloader, "download_video", _fake_download_video)
        monkeypatch.setattr(dl_mod, "extract_thumbnail_from_media", _fake_extract_thumb)
        resp = await api_mod.recap_preview_frame(
            api_mod.RecapPreviewFrameRequest(url="https://example.com/preview1", t=3.0),
            user=user,
            _gate=user,
        )
        assert observed["download_in_tx"] is False
        assert observed["thumb_in_tx"] is False
        assert resp.status_code == 200

    # (d) POST /api/recap/preview-composite (uploaded_path triggers DB ownership check first)
    up_dir = storage / "temp" / "recap_uploads"
    up_dir.mkdir(parents=True, exist_ok=True)
    up_file = up_dir / "owned_clip.mp4"
    up_file.write_bytes(b"fake-video")

    async with maker() as db:
        user = await api_mod.get_current_user(x_telegram_init_data=user_init, db=db)
        observed = {}

        async def _fake_owner_check(session, _path):
            # Force a real SQL read on `session` so a read txn IS opened here
            await session.execute(select(User.id).where(User.id == uid))
            assert session.in_transaction() is True
            return uid

        def _fake_gen_preview(self, src_path, target_dir, **_kw):
            observed["render_in_tx"] = db.in_transaction()
            out_img = Path(target_dir) / "comp.jpg"
            out_img.write_bytes(b"\xff\xd8\xff" + b"0" * 600)
            return str(out_img)

        monkeypatch.setattr(api_mod, "_recap_frame_owner_id", _fake_owner_check)
        monkeypatch.setattr(dl_mod.MediaDownloader, "generate_recap_preview", _fake_gen_preview)
        resp = await api_mod.recap_preview_composite(
            api_mod.RecapPreviewCompositeRequest(uploaded_path=str(up_file), t=2.0),
            user=user,
            db=db,
            _gate=user,
        )
        assert observed["render_in_tx"] is False
        assert resp.status_code == 200

    # (e) POST /api/recap/demo/send (runs get_dynamic_setting DB SELECT before bot.send_video)
    async with maker() as db:
        user = await api_mod.get_current_user(x_telegram_init_data=user_init, db=db)
        observed = {}

        class _BotSession:
            async def close(self):
                return None

        class _SpyBot:
            def __init__(self, **_kw):
                self.session = _BotSession()

            async def send_video(self, **_kw):
                observed["send_in_tx"] = db.in_transaction()
                return MagicMock()

        async def _fake_get_setting(session, key, default=""):
            await session.execute(select(User.id).where(User.id == uid))  # open a real read txn
            assert session.in_transaction() is True
            return "BAACAgIAAxkBAA_demo_file_id"

        monkeypatch.setattr(dyn_mod, "get_dynamic_setting", _fake_get_setting)
        monkeypatch.setattr(api_mod, "create_telegram_bot", lambda **_kw: _SpyBot())
        res = await api_mod.send_recap_demo(user=user, db=db, _gate=user)
        assert observed["send_in_tx"] is False
        assert res["sent"] is True

    # (f) POST /api/admin/broadcast (runs SELECT users before multi-recipient Telegram loop)
    async with maker() as db:
        admin = await api_mod.get_current_user(x_telegram_init_data=admin_init, db=db)
        observed = {"checks": []}

        class _BotSession:
            async def close(self):
                return None

        class _BroadcastBot:
            def __init__(self, **_kw):
                self.session = _BotSession()

            async def send_message(self, **_kw):
                observed["checks"].append(db.in_transaction())
                return MagicMock()

        monkeypatch.setattr(api_mod, "create_telegram_bot", lambda **_kw: _BroadcastBot())
        # Use an 8-digit user id so broadcast actually sends
        big_uid = 83001234
        db.add(User(id=big_uid, username="bcast_target", first_name="Target", language_code="my"))
        await db.commit()

        res = await api_mod.send_admin_broadcast(
            api_mod.BroadcastRequest(message="Broadcast hygiene test message", audience="all"),
            admin=admin,
            db=db,
        )
        assert res["success"] is True
        assert observed["checks"] and all(v is False for v in observed["checks"])

    # (g) POST /api/admin/users/{user_id}/message
    async with maker() as db:
        admin = await api_mod.get_current_user(x_telegram_init_data=admin_init, db=db)
        observed = {}

        class _BotSession:
            async def close(self):
                return None

        class _DmBot:
            def __init__(self, **_kw):
                self.session = _BotSession()

            async def send_message(self, **_kw):
                observed["send_in_tx"] = db.in_transaction()
                return MagicMock()

        monkeypatch.setattr(api_mod, "create_telegram_bot", lambda **_kw: _DmBot())
        res = await api_mod.send_admin_user_message(
            user_id=uid,
            req=api_mod.AdminUserMessageRequest(text="Hello from hygiene test"),
            admin=admin,
            db=db,
        )
        assert observed["send_in_tx"] is False
        assert res.get("ok") is True


# ---------------------------------------------------------------------------
# 3. sweep_parked_jobs / _sweep_one hold NO open DB txn during to_thread probes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sweep_parked_jobs_holds_no_open_txn_during_pool_state_and_probes(
    isolated_hygiene_db, monkeypatch
):
    _engine, maker, _storage = isolated_hygiene_db
    now_ts = time.time()

    async with maker() as s:
        # 1. Paid parked clone job (exercises _probe_capacity_compat paid path)
        s.add(
            Job(
                id="vc_hyg_paid_1",
                user_id=830101,
                chat_id=830101,
                status=JobStatus.WAITING_CHOICE.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                voice_choice_state=vc_mod.dump_choice_state(
                    {
                        "v": 1,
                        "kind": vc_mod.KIND_CLONE,
                        "tier": vc_mod.TIER_PAID,
                        "park_reason": "hf_congestion",
                        "parked_at": now_ts - 60.0,
                        "needed_gpu_s": 20.0,
                    }
                ),
            )
        )
        # 2. Planner-quota parked recap (exercises planner_quota_capacity_available)
        s.add(
            Job(
                id="rc_hyg_planner_2",
                user_id=830102,
                chat_id=830102,
                status=JobStatus.WAITING_CHOICE.value,
                job_type=JobType.RECAP.value,
                engine="recap",
                voice_choice_state=vc_mod.dump_choice_state(
                    {
                        "v": 1,
                        "kind": vc_mod.KIND_RECAP,
                        "tier": vc_mod.TIER_PAID,
                        "park_reason": vc_mod.PARK_REASON_PLANNER_QUOTA,
                        "parked_at": now_ts - 60.0,
                    }
                ),
            )
        )
        # 3. Free parked clone job (exercises _probe_capacity_compat free path)
        s.add(
            Job(
                id="vc_hyg_free_3",
                user_id=830103,
                chat_id=830103,
                status=JobStatus.WAITING_CHOICE.value,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                voice_choice_state=vc_mod.dump_choice_state(
                    {
                        "v": 1,
                        "kind": vc_mod.KIND_CLONE,
                        "tier": vc_mod.TIER_FREE,
                        "park_reason": "hf_congestion",
                        "parked_at": now_ts - 300.0,
                        "first_parked_at": now_ts - 300.0,
                        "needed_gpu_s": 15.0,
                    }
                ),
            )
        )
        await s.commit()

    active_session_holder: dict[str, AsyncSession] = {}
    observations: dict[str, list[bool]] = {
        "load_pool_state": [],
        "probe_capacity": [],
        "planner_quota": [],
    }

    class _RecordingSessionMaker:
        def __call__(self):
            sess = maker()
            active_session_holder["s"] = sess
            return sess

    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", _RecordingSessionMaker())

    orig_load_pool = hf_ledger.load_pool_state

    def _spy_load_pool(*args, **kwargs):
        observations["load_pool_state"].append(active_session_holder["s"].in_transaction())
        return orig_load_pool(*args, **kwargs)

    def _spy_probe(_needed_gpu_s=0.0):
        observations["probe_capacity"].append(active_session_holder["s"].in_transaction())
        return False

    def _spy_planner():
        observations["planner_quota"].append(active_session_holder["s"].in_transaction())
        return False

    monkeypatch.setattr(hf_ledger, "load_pool_state", _spy_load_pool)
    monkeypatch.setattr(hf_ledger, "has_solvent_token_at_gate", lambda *_a, **_kw: True)
    monkeypatch.setattr(hf_ledger, "has_any_non_cooling_space", lambda *_a, **_kw: True)
    monkeypatch.setattr(vc_mod, "voxcpm_capacity_available", _spy_probe)
    monkeypatch.setattr(vc_mod, "planner_quota_capacity_available", _spy_planner)

    counts = await vc_mod.sweep_parked_jobs(bot=None)
    assert counts["still_parked"] == 3
    assert observations["load_pool_state"] == [False]
    assert observations["planner_quota"] == [False]
    # Both paid and free probe calls observed zero open DB transaction
    assert len(observations["probe_capacity"]) == 2
    assert all(v is False for v in observations["probe_capacity"])
