import asyncio
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy import event

# Isolate the test suite from any gitignored `.env` present in the checkout root
# (e.g. VPS `/opt/vcp/.env` mounted at `/src/.env` in Gate 1 containers run
# without `--env-file`). `pydantic-settings` reads `ROOT / ".env"` by default,
# which otherwise leaks production `INSTANCE_PRIMARY=0`, `WORKER_TOKEN`,
# `MINI_APP_URL`, `HF_TOKENS`, `RECAP_GPU_*`, etc. into unit tests while leaving
# `os.environ` empty. Explicit `os.environ` / `monkeypatch.setenv(...)` still apply.
from app.config import settings as _app_settings
from app.config.settings import Settings as _AppSettings

_AppSettings.model_config["env_file"] = None
_clean_test_settings = _AppSettings(_env_file=None)
for _field_name in _AppSettings.model_fields:
    object.__setattr__(_app_settings, _field_name, getattr(_clean_test_settings, _field_name))

from app.db.base import Base
from app.services.i18n import load_locales

# In local dev environments without libraqm (e.g. Windows), allow subtitle tests to proceed
try:
    from PIL import features
    import app.services.recap_engine.png_subtitles as _png_subs
    if not features.check("raqm"):
        _png_subs._RAQM_OK = True
except Exception:
    pass


@pytest_asyncio.fixture
async def db_session():
    """Create an isolated, in-memory SQLite database for testing."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        future=True,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    from app.config import settings
    from app.models.schema import DatabaseMetadata, utc_now

    async with session_maker() as session:
        session.add(DatabaseMetadata(key="db_identity", value=settings.expected_db_identity))
        session.add(DatabaseMetadata(key="schema_version", value="2.0.0"))
        session.add(DatabaseMetadata(key="created_at", value=utc_now().isoformat()))
        await session.commit()
        yield session

    await engine.dispose()


@pytest.fixture(autouse=True)
def setup_locales():
    load_locales()


@pytest.fixture(autouse=True)
def restore_settings():
    from app.config import settings
    orig_admin_ids = settings.admin_ids_raw
    orig_bot_token = settings.bot_token
    orig_welcome_bonus_seconds = settings.welcome_bonus_seconds
    orig_bot_mode = getattr(settings, "bot_mode", "polling")
    orig_webhook_secret = getattr(settings, "telegram_webhook_secret", "")
    orig_webhook_path = getattr(settings, "bot_webhook_path", "/telegram/webhook")
    orig_public_base_url = getattr(settings, "public_base_url", "")
    orig_instance_primary = getattr(settings, "instance_primary", True)
    orig_worker_token = getattr(settings, "worker_token", "")
    orig_mini_app_url = getattr(settings, "mini_app_url", "https://voice-clone-studio-c1er.onrender.com")
    orig_cf_origin_secret = getattr(settings, "cf_origin_secret", "")
    orig_recap_gpu_full_mode = getattr(settings, "recap_gpu_full_mode", "off")
    orig_recap_gpu_escalation = getattr(settings, "recap_gpu_escalation_enabled", False)
    orig_recap_gpu_daily_cap_s = getattr(settings, "recap_gpu_daily_cap_s", 7200)
    orig_gpu_tier_mode = getattr(settings, "gpu_tier_mode", "off")
    # Gate IDs too: several gate tests assign them directly on the
    # settings object, and without a restore the "configured" state
    # leaks into later test files (order-dependent failures once entry
    # points consult is_gate_configured()).
    orig_required_channel_id = settings.required_channel_id
    orig_required_group_id = settings.required_group_id
    orig_char_limit = settings.character_limit_free
    orig_purchased_limit = settings.character_limit_purchased
    orig_safety_limit = settings.infrastructure_safety_character_limit
    orig_free_daily_allowance = settings.free_daily_allowance_seconds
    orig_paid_gemini_taste = settings.paid_gemini_taste_minutes
    orig_free_gemini_taste = settings.free_gemini_taste_minutes
    orig_voice_daily_paid = settings.voice_daily_limit_minutes_paid
    orig_recap_on_queue = getattr(settings, "recap_on_queue", False)
    orig_prompt_profile = getattr(settings, "ai_prompt_profile", "v2")
    orig_prosody_p3 = getattr(settings, "clone_prosody_phase3_enabled", True)
    orig_chunk_bal_v2 = getattr(settings, "chunk_balancing_v2_enabled", True)
    settings.required_channel_id = ""
    settings.required_group_id = ""
    settings.character_limit_free = 3000
    settings.character_limit_purchased = 15000
    settings.infrastructure_safety_character_limit = 15000
    settings.free_daily_allowance_seconds = 180
    settings.paid_gemini_taste_minutes = 10
    settings.free_gemini_taste_minutes = 2
    settings.voice_daily_limit_minutes_paid = 0
    settings.recap_on_queue = False
    settings.ai_prompt_profile = "v2"
    settings.clone_prosody_phase3_enabled = True
    settings.chunk_balancing_v2_enabled = True
    try:
        from app.services.hf_pool_ledger import reset_ledger_for_tests
        from app.services.queue import reset_fairness_for_tests
        from app.services.voxcpm_engine import VoxCPMEngine

        reset_ledger_for_tests()
        reset_fairness_for_tests()
        VoxCPMEngine._token_cooldowns.clear()
        VoxCPMEngine._token_balances.clear()
        VoxCPMEngine._space_admission_prices.clear()
    except Exception:
        pass
    yield
    settings.admin_ids_raw = orig_admin_ids
    settings.bot_token = orig_bot_token
    settings.welcome_bonus_seconds = orig_welcome_bonus_seconds
    settings.required_channel_id = orig_required_channel_id
    settings.required_group_id = orig_required_group_id
    settings.character_limit_free = orig_char_limit
    settings.character_limit_purchased = orig_purchased_limit
    settings.infrastructure_safety_character_limit = orig_safety_limit
    settings.free_daily_allowance_seconds = orig_free_daily_allowance
    settings.paid_gemini_taste_minutes = orig_paid_gemini_taste
    settings.free_gemini_taste_minutes = orig_free_gemini_taste
    settings.voice_daily_limit_minutes_paid = orig_voice_daily_paid
    settings.recap_on_queue = orig_recap_on_queue
    settings.ai_prompt_profile = orig_prompt_profile
    settings.clone_prosody_phase3_enabled = orig_prosody_p3
    settings.chunk_balancing_v2_enabled = orig_chunk_bal_v2
    settings.bot_mode = orig_bot_mode
    settings.telegram_webhook_secret = orig_webhook_secret
    settings.bot_webhook_path = orig_webhook_path
    settings.public_base_url = orig_public_base_url
    settings.instance_primary = orig_instance_primary
    settings.worker_token = orig_worker_token
    settings.mini_app_url = orig_mini_app_url
    settings.cf_origin_secret = orig_cf_origin_secret
    settings.recap_gpu_full_mode = orig_recap_gpu_full_mode
    settings.recap_gpu_escalation_enabled = orig_recap_gpu_escalation
    settings.recap_gpu_daily_cap_s = orig_recap_gpu_daily_cap_s
    settings.gpu_tier_mode = orig_gpu_tier_mode
    try:
        from app.services.hf_pool_ledger import reset_ledger_for_tests
        from app.services.queue import reset_fairness_for_tests
        from app.services.voxcpm_engine import VoxCPMEngine

        reset_ledger_for_tests()
        reset_fairness_for_tests()
        VoxCPMEngine._token_cooldowns.clear()
        VoxCPMEngine._token_balances.clear()
        VoxCPMEngine._space_admission_prices.clear()
    except Exception:
        pass
    try:
        from app.webapp.telegram_webhook import attach_bot, recent_update_ids
        attach_bot(None, None)
        recent_update_ids.clear()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def fast_completion_retry_sleep():
    """Keep production retry backoff constants intact while avoiding real wall-clock
    sleeps inside worker completion/delivery retry loops during tests.

    Individual tests that want to inspect exact sleep durations can pass
    `sleep_fn=` or override `app.worker._completion_sleep_fn`.
    """
    import app.worker as _worker_mod

    orig_sleep = _worker_mod._completion_sleep_fn

    async def _noop_sleep(_delay: float) -> None:
        await asyncio.sleep(0)

    _worker_mod._completion_sleep_fn = _noop_sleep
    try:
        yield
    finally:
        _worker_mod._completion_sleep_fn = orig_sleep
