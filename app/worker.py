from __future__ import annotations

import asyncio
import html
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any
import wave
from aiogram import Bot
from aiogram.types import FSInputFile
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.session import AsyncSessionLocal
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import AuditLog, Job, User, VoiceModel, utc_now
from app.services.audio import (
    GENDER_PITCH_MAP,
    concat_wav_files,
    generate_edge_tts,
    get_output_filename,
    get_wav_duration_seconds,
    is_wav_edge_clipped,
    normalize_audio_to_wav,
)
from app.services.download_names import (
    branded_download_filename,
    resolve_job_custom_voice_name,
    short_job_code,
    voice_filename_label,
)
from app.services.i18n import t
from app.services.billing import (
    record_cost_telemetry,
    refund_or_release_job,
    release_job_reservation,
    settle_job_reservation,
)
from app.services.ledger import consume_seconds, get_minute_balance
from app.services.models import get_authorized_model
from app.services.progress import JobProgressTracker, render_stepper_progress, safe_edit_status
from app.services import hf_pool_ledger as _hf_ledger
from app.services import voice_choice as _vc
from app.services.speed import DEFAULT_SPEED, DEFAULT_TEMPO, resolve_speed_tempo
from app.services.voice_chunking import (
    is_clone_session_slices_enabled,
    plan_session_slices,
    plan_text_chunks,
)

logger = logging.getLogger(__name__)

# Telegram Bot API refuses bot uploads above 50 MB on official api.telegram.org,
# and lifts that cap to 2,000 MB when TELEGRAM_BOT_API_URL (Local Bot API) is
# active. Voice WAVs run ~5.8 MB/min, so delivery checks the live limit before
# sending (hunt #3 B1).
_DEFAULT_TELEGRAM_SEND_LIMIT_BYTES = 50 * 1024 * 1024
TELEGRAM_SEND_LIMIT_BYTES = _DEFAULT_TELEGRAM_SEND_LIMIT_BYTES


def _effective_telegram_send_limit_bytes() -> int:
    if TELEGRAM_SEND_LIMIT_BYTES != _DEFAULT_TELEGRAM_SEND_LIMIT_BYTES:
        return TELEGRAM_SEND_LIMIT_BYTES
    from app.services.telegram_bot_factory import get_telegram_max_upload_bytes

    return get_telegram_max_upload_bytes()


def _implausible_audio_reason(text: str, duration_seconds: int, speed_preset) -> str | None:
    """User-facing reason when produced audio is too short for its text.

    Production-measured Burmese narration pace: the primary engine
    runs ≈17.6 chars/s, scaled proportionally by the unified speed tempo
    (1.12x default → 35.0 chars/s threshold; 0.94x slow → 29.4;
    1.20x fast → 37.5; 1.25x ultra → 39.1). Short texts are exempt:
    duration rounding (whole seconds) dominates there.
    """
    chars = len((text or "").strip())
    if chars < 300 or not duration_seconds or duration_seconds <= 0:
        return None
    tempo = resolve_speed_tempo(speed_preset)
    max_rate = 35.0 * (tempo / DEFAULT_TEMPO)
    if duration_seconds < chars / max_rate:
        return (
            "ထုတ်လုပ်လိုက်သော အသံသည် စာသားအားလုံးကို မပါဝင်နိုင်လောက်အောင် "
            f"တိုလွန်းနေပါသည် (စာလုံး {chars} လုံး အတွက် {duration_seconds} စက္ကန့်သာ ရှိပါသည်)။ "
            "ခဏစောင့်ပြီး ပြန်စမ်းကြည့်ပါ ခင်ဗျာ။"
        )
    return None


DURATION_BLOAT_MIN_UNIT_CHARS = 80
DURATION_BLOAT_MIN_CHARS_PER_SEC = 4.5


def _probe_wav_duration_float(wav_path: Path) -> float:
    """Zero-API-cost local WAV duration probe (float seconds) for unit bloat guard."""
    try:
        with wave.open(str(wav_path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate > 0 and frames > 0:
                return frames / float(rate)
    except Exception:
        pass
    return 0.0


def _unit_duration_bloat_rate(text: str, duration_seconds: float) -> float | None:
    """Return rendered chars/s when a >=80-char synthesis unit renders slower than 4.5 chars/s, else None."""
    chars = len((text or "").strip())
    if chars < DURATION_BLOAT_MIN_UNIT_CHARS or not duration_seconds or duration_seconds <= 0:
        return None
    rate = chars / float(duration_seconds)
    if rate < DURATION_BLOAT_MIN_CHARS_PER_SEC:
        return round(rate, 3)
    return None


def _voice_retention_hours() -> int:
    return max(1, int(getattr(settings, "media_retention_days", 1) or 1)) * 24


def _format_voice_delivery_duration(seconds: float | int | None) -> str:
    try:
        total = int(round(float(seconds or 0)))
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        return "—"
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _format_voice_retention_hours(hours: int, lang: str) -> str:
    raw = str(int(hours))
    if (lang or "my").strip().lower().startswith("my"):
        return raw.translate(str.maketrans("0123456789", "၀၁၂၃၄၅၆၇၈၉"))
    return raw


def build_voice_completion_message(
    lang: str,
    *,
    model_name: str,
    duration_seconds: float | int | None,
    job_id: str,
    retention_hours: int = 24,
    used_fallback: bool = False,
    reference_trimmed: bool = False,
) -> str:
    """Build the compact Voice Clone completion notification text (Part F)."""
    text = t(
        "worker_notify_audio_text",
        lang,
        model_name=html.escape(str(model_name or "")),
        duration=_format_voice_delivery_duration(duration_seconds),
        job_id=short_job_code(job_id),
        retention_hours=_format_voice_retention_hours(retention_hours, lang),
    )
    if used_fallback:
        text += t("worker_fallback_note", lang)
    if reference_trimmed:
        text += t("worker_ref_trim_note", lang)
    return text


def build_voice_direct_caption(
    lang: str,
    *,
    model_name: str,
    duration_seconds: float | int | None,
    job_id: str,
    retention_hours: int = 24,
    used_fallback: bool = False,
    reference_trimmed: bool = False,
) -> str:
    """Build the compact direct-delivery Voice Clone audio caption (Part F)."""
    text = t(
        "status_completed_caption",
        lang,
        model_name=html.escape(str(model_name or "")),
        duration=_format_voice_delivery_duration(duration_seconds),
        job_id=short_job_code(job_id),
        retention_hours=_format_voice_retention_hours(retention_hours, lang),
    )
    if used_fallback:
        text += t("worker_fallback_note", lang)
    if reference_trimmed:
        text += t("worker_ref_trim_note", lang)
    return text


def build_voice_completion_keyboard(lang: str, *, job_id: str, app_url: str):
    """Build the 1-button-per-full-width-row Voice Clone keyboard (Part F)."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=t("clone_btn_send_audio", lang),
                callback_data=f"send_audio_{job_id}",
            )
        ],
        [
            InlineKeyboardButton(
                text=t("clone_btn_miniapp_listen", lang),
                web_app=WebAppInfo(url=f"{app_url}?tab=tab-voice"),
            )
        ],
    ])


def build_voice_failure_message(
    lang: str,
    *,
    job_id: str,
    reason: str,
    refunded: bool = True,
) -> str:
    """Build the compact Voice Clone failure message (Part F)."""
    key = "worker_failure_notify_refunded_text" if refunded else "worker_failure_notify_text"
    return t(
        key,
        lang,
        job_id=short_job_code(job_id),
        reason=html.escape(str(reason or "").strip()),
    )


_INSUFFICIENT_BALANCE_RE = re.compile(
    r"insufficient balance: requested (\d+)s, available (\d+)s", re.IGNORECASE
)


def _format_free_balance_label(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    if sec >= 60 and sec % 60 == 0:
        return f"{sec // 60}m"
    if sec >= 60:
        return f"{sec // 60}m {sec % 60}s"
    return f"{sec}s"


def _user_facing_worker_error(exc: BaseException, lang: str = "my") -> str:
    """Map a raw worker exception to the curated user-facing message.

    job.error_message is surfaced verbatim by the Mini App, and the
    failure path quotes it on the user's Telegram status card — so
    raw str(exc) (provider internals, local file paths, English
    library text like the ledger's "Insufficient balance: requested
    197s, available 180s") must never be stored there (audit fix
    2026-11-03, mirroring _voice_job_error_detail in the webapp).
    The raw text stays in the logs; the caller logs the exception
    before calling this. Messages that are ALREADY curated user copy
    (the truncation gate's Burmese reason or quota fail-fast card) pass
    through untouched.
    """
    raw = str(exc or "")
    # Already-curated copy: the implausible-audio gate or quota fail-fast card
    if "တိုလွန်းနေပါသည်" in raw or raw.startswith("⏸️"):
        return raw
    m = _INSUFFICIENT_BALANCE_RE.search(raw)
    if m:
        return t(
            "worker_error_insufficient_balance", lang,
            needed=m.group(1), available=m.group(2),
        )
    low = raw.lower()
    if "legacy trained voice model" in low:
        return t("queue_failed_legacy_model", lang)
    if "model is missing" in low or "not authorized" in low:
        return t("queue_failed_model_not_authorized", lang)
    if (
        isinstance(exc, FileNotFoundError)
        or "reference audio" in low
        or "corrupt" in low
        or "unreadable" in low
        or "cannot read" in low
        or "soundfile" in low
    ):
        return t("worker_error_clone_corrupt_ref", lang)
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timed out" in low or "timeout" in low:
        return t("worker_error_timeout", lang)
    if any(
        needle in low
        for needle in (
            "500", "502", "503", "504", "5xx",
            "bad gateway", "service unavailable", "internal server error",
        )
    ):
        return t("worker_error_clone_server_5xx", lang)
    if any(
        needle in low
        for needle in (
            "voxcpm", "synthes", "edge tts", "tts", "provider",
            "huggingface", "hugging face", "gradio", "upstream",
        )
    ):
        return t("worker_error_engine_failure", lang)
    return t("worker_error_generic", lang)


async def sync_output_to_cloud(job_id: str, file_path: Path) -> bool:
    """Upload generated output file from Local Worker to Render Cloud so Mini App & Bot can serve it."""
    import os
    # Primary web/worker runs co-located on shared persistent storage: no remote upload needed.
    if getattr(settings, "instance_primary", True):
        return True
    # Hardening (hunt F8): without a dedicated WORKER_TOKEN there is
    # no remote worker to sync for — the co-located worker writes
    # straight into shared storage, so this is a no-op. The bot
    # token is never used as an upload credential anymore.
    worker_token = (getattr(settings, "worker_token", "") or "").strip()
    if not worker_token:
        return True
    cloud_url = (
        os.getenv("RENDER_EXTERNAL_URL", "").strip()
        or os.getenv("MINI_APP_URL", "").strip()
        or (getattr(settings, "mini_app_url", "") or "").strip()
        or "https://voice-clone-studio-c1er.onrender.com"
    ).rstrip("/")
    if not file_path or not file_path.is_file():
        return False
    is_mp4 = file_path.suffix.lower() == ".mp4"
    mime_type = "video/mp4" if is_mp4 else "audio/wav"
    upload_timeout = 300.0 if is_mp4 else 90.0
    try:
        import httpx
        async with httpx.AsyncClient(timeout=upload_timeout) as client:
            with open(file_path, "rb") as f:
                files = {"file": (file_path.name, f, mime_type)}
                headers = {
                    "X-Worker-Token": worker_token,
                    "X-Worker-Defer-Status": "1",
                }
                cf_secret = (getattr(settings, "cf_origin_secret", "") or "").strip()
                if cf_secret:
                    headers["X-Origin-Secret"] = cf_secret
                url = f"{cloud_url}/api/internal/worker/upload-result/{job_id}"
                resp = await client.post(url, files=files, headers=headers)
                if resp.is_success:
                    logger.info("✅ Result for job %s successfully uploaded to Render Cloud server!", job_id)
                    return True
                logger.warning("Cloud upload for job %s returned status %s: %s", job_id, resp.status_code, resp.text)
                return False
    except Exception as e:
        logger.warning("Failed to sync output to cloud for job %s: %s", job_id, e)
        return False


_RECAP_BUNDLE_SKIP_DIRS = frozenset({"work", "tts_parts", "tts_parts_short", "video_parts"})
_RECAP_METADATA_MAX_BYTES = 5 * 1024 * 1024
_RECAP_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".srt": "text/plain; charset=utf-8",
    ".ass": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".json": "application/json",
}


def collect_recap_bundle_files(
    job_dir: Path,
    *,
    video_path: str | Path | None = None,
    audio_path: str | Path | None = None,
    srt_path: str | Path | None = None,
    ass_path: str | Path | None = None,
    script_path: str | Path | None = None,
    part_paths: list[str | Path] | None = None,
) -> list[tuple[str, Path, str]]:
    """Collect the deliverable files under ``job_dir`` for a finished recap job.

    Returns a deduplicated list of ``(rel_posix_path, abs_path, role)`` strictly
    inside ``job_dir``, omitting intermediate scratch/work directories and raw
    downloaded source media.
    """
    base_dir = Path(job_dir).resolve()
    if not base_dir.is_dir():
        return []

    items: list[tuple[str, Path, str]] = []
    seen_paths: set[Path] = set()

    def _add(candidate: str | Path | None, role: str) -> None:
        if not candidate:
            return
        try:
            p = Path(candidate).resolve()
        except OSError:
            return
        if not p.is_file() or p in seen_paths:
            return
        try:
            rel = p.relative_to(base_dir)
        except ValueError:
            logger.warning("Skipping recap bundle file outside job_dir %s: %s", base_dir, p)
            return
        if any(part.lower() in _RECAP_BUNDLE_SKIP_DIRS for part in rel.parts[:-1]):
            return
        seen_paths.add(p)
        items.append((rel.as_posix(), p, role))

    def _in_work_tree(p: Path) -> bool:
        try:
            rel = p.resolve().relative_to(base_dir)
        except (OSError, ValueError):
            return True
        return any(part.lower() in _RECAP_BUNDLE_SKIP_DIRS for part in rel.parts[:-1])

    _add(video_path, "video")
    _add(audio_path, "audio")
    _add(srt_path, "srt")
    for srt_name in ("final_edge_tts_smart_sync.srt", "recap_myanmar_synced.srt"):
        for cand in sorted(base_dir.rglob(srt_name)):
            if not _in_work_tree(cand):
                _add(cand, "srt")
    _add(ass_path, "ass")
    for ass_name in ("final_edge_tts_smart_sync.ass", "recap_myanmar_synced.ass"):
        for cand in sorted(base_dir.rglob(ass_name)):
            if not _in_work_tree(cand):
                _add(cand, "ass")
    _add(script_path, "script")
    for p_item in (part_paths or []):
        _add(p_item, "part")
    parts_dir = base_dir / "parts"
    if parts_dir.is_dir():
        for pf in sorted(parts_dir.glob("recap_part_*.mp4")):
            _add(pf, "part")
    for plan_cand in sorted(base_dir.rglob("smart_sync_plan_edge_tts.json")):
        if _in_work_tree(plan_cand):
            continue
        try:
            if plan_cand.stat().st_size <= _RECAP_METADATA_MAX_BYTES:
                _add(plan_cand, "metadata")
        except OSError:
            continue
    return items


async def sync_recap_bundle_to_cloud(
    job_id: str,
    job_dir: Path,
    bundle_files: list[tuple[str, Path, str]],
    *,
    max_attempts: int = 3,
    retry_delay: float = 1.5,
) -> dict[str, Any]:
    """Upload a finished recap job's deliverable bundle from a fleet worker to the web service.

    Uses the exact same primary/token gate as ``sync_output_to_cloud`` so
    single-process web runs perform zero HTTP uploads. Returns a structured
    status dict including ``synced`` (bool), ``skipped`` (bool), and
    ``remote_paths`` (role -> web-canonical saved path).
    """
    if getattr(settings, "instance_primary", True):
        return {"synced": True, "skipped": True, "uploaded": [], "remote_paths": {}, "remote_paths_by_rel": {}}
    worker_token = (getattr(settings, "worker_token", "") or "").strip()
    if not worker_token:
        return {"synced": True, "skipped": True, "uploaded": [], "remote_paths": {}, "remote_paths_by_rel": {}}

    cloud_url = (
        os.getenv("RENDER_EXTERNAL_URL", "").strip()
        or os.getenv("MINI_APP_URL", "").strip()
        or (getattr(settings, "mini_app_url", "") or "").strip()
        or "https://voice-clone-studio-c1er.onrender.com"
    ).rstrip("/")

    if not bundle_files:
        msg = f"No deliverable files found in {job_dir} for recap job {job_id}"
        logger.error("Recap cloud sync aborted for %s: %s", job_id, msg)
        return {"synced": False, "skipped": False, "uploaded": [], "error": msg, "remote_paths": {}, "remote_paths_by_rel": {}}

    headers: dict[str, str] = {"X-Worker-Token": worker_token}
    cf_secret = (getattr(settings, "cf_origin_secret", "") or "").strip()
    if cf_secret:
        headers["X-Origin-Secret"] = cf_secret

    attempts = max(1, int(max_attempts))
    uploaded: list[str] = []
    remote_paths: dict[str, str] = {}
    remote_paths_by_rel: dict[str, str] = {}

    import httpx

    url = f"{cloud_url}/api/internal/worker/upload-recap-file/{job_id}"
    for rel_path, local_path, role in bundle_files:
        if not local_path.is_file():
            err_msg = f"Missing recap deliverable file for upload: {local_path}"
            logger.error("Recap cloud sync failed for %s: %s", job_id, err_msg)
            return {
                "synced": False,
                "skipped": False,
                "uploaded": uploaded,
                "failed_file": rel_path,
                "error": err_msg,
                "remote_paths": remote_paths,
                "remote_paths_by_rel": remote_paths_by_rel,
            }

        ext = local_path.suffix.lower()
        mime_type = _RECAP_MIME_TYPES.get(ext, "application/octet-stream")
        upload_timeout = 300.0 if ext == ".mp4" else 90.0
        last_err = ""
        file_ok = False

        for attempt in range(1, attempts + 1):
            try:
                async with httpx.AsyncClient(timeout=upload_timeout) as client:
                    with open(local_path, "rb") as fh:
                        resp = await client.post(
                            url,
                            files={"file": (local_path.name, fh, mime_type)},
                            data={"rel_path": rel_path, "role": role},
                            headers=headers,
                        )
                if resp.is_success:
                    try:
                        payload = resp.json()
                    except Exception:
                        payload = {}
                    saved_path = str(payload.get("saved_path") or "").strip()
                    if saved_path:
                        remote_paths_by_rel[rel_path] = saved_path
                        if role and role not in remote_paths:
                            remote_paths[role] = saved_path
                    uploaded.append(rel_path)
                    file_ok = True
                    break
                last_err = f"HTTP {resp.status_code}: {(resp.text or '')[:300]}"
                if resp.status_code in (400, 403, 404, 409, 413):
                    logger.error(
                        "Recap cloud upload rejected permanently for job %s (%s): %s",
                        job_id, rel_path, last_err,
                    )
                    break
                logger.warning(
                    "Recap cloud upload attempt %d/%d failed for job %s (%s): %s",
                    attempt, attempts, job_id, rel_path, last_err,
                )
            except Exception as exc:
                last_err = str(exc) or exc.__class__.__name__
                logger.warning(
                    "Recap cloud upload attempt %d/%d error for job %s (%s): %s",
                    attempt, attempts, job_id, rel_path, last_err,
                )

            if attempt < attempts and retry_delay > 0:
                await asyncio.sleep(float(retry_delay) * attempt)

        if not file_ok:
            logger.error(
                "Recap cloud upload FAILED after %d attempt(s) for job %s (%s): %s",
                attempts, job_id, rel_path, last_err,
            )
            return {
                "synced": False,
                "skipped": False,
                "uploaded": uploaded,
                "failed_file": rel_path,
                "error": last_err or "upload_failed",
                "remote_paths": remote_paths,
                "remote_paths_by_rel": remote_paths_by_rel,
            }

    logger.info(
        "✅ Recap bundle for job %s uploaded to web (%d files: %s)",
        job_id, len(uploaded), ", ".join(uploaded),
    )
    return {
        "synced": True,
        "skipped": False,
        "uploaded": uploaded,
        "remote_paths": remote_paths,
        "remote_paths_by_rel": remote_paths_by_rel,
    }


# Clone Completion Resilience (2026-12-07): bounded retry + park parameters.
# DB/cloud-sync completion retries: 5 attempts total (0s + 5s + 15s + 30s + 60s = 110s, ~2 min).
COMPLETION_RETRY_MAX_ATTEMPTS = 5
COMPLETION_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (5.0, 15.0, 30.0, 60.0)
# Best-effort Telegram delivery retries (after DB SUCCESS is already committed):
# 3 attempts total (0s + 1s + 3s = 4s).
DELIVERY_RETRY_MAX_ATTEMPTS = 3
DELIVERY_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (1.0, 3.0)
# Injectable async sleep hook for completion/delivery retry loops.
# Production leaves this None (uses real `asyncio.sleep` with the full 5/15/30/60s ladder).
_completion_sleep_fn: Any = None


def _resolve_retry_backoffs(
    default_backoffs: tuple[float, ...],
    *,
    override: tuple[float, ...] | list[float] | None = None,
    env_var: str = "",
) -> tuple[float, ...]:
    """Return effective retry backoff ladder, honoring explicit injection or env override.

    Production leaves `override=None` and `env_var` unset, preserving the exact
    production defaults (`(5.0, 15.0, 30.0, 60.0)` and `(1.0, 3.0)`).
    """
    if override is not None:
        return tuple(max(0.0, float(x)) for x in override)
    if env_var:
        raw = (os.getenv(env_var, "") or "").strip()
        if raw:
            try:
                parsed = tuple(
                    max(0.0, float(tok.strip()))
                    for tok in raw.split(",")
                    if tok.strip()
                )
                if parsed:
                    return parsed
            except ValueError:
                pass
    return tuple(default_backoffs)


def _safe_orm_attr(obj: Any, attr: str, default: Any = None) -> Any:
    """Read an attribute from an ORM instance without EVER triggering a lazy load.

    On an expired SQLAlchemy ORM instance inside an async context, a normal
    `getattr(obj, attr)` attempts synchronous DB IO outside `greenlet_spawn`
    and raises `MissingGreenlet`. This helper inspects `state.dict`,
    `state.identity`, and `state.committed_state` directly.
    """
    if obj is None:
        return default
    try:
        from sqlalchemy import inspect as sa_inspect
        from sqlalchemy.orm.base import NO_VALUE

        st = sa_inspect(obj)
        if attr in st.dict:
            return st.dict[attr]
        if attr == "id" and getattr(st, "identity", None):
            return st.identity[0]
        if attr in st.committed_state:
            val = st.committed_state[attr]
            if val is not NO_VALUE:
                return val
        return default
    except Exception:
        return getattr(obj, attr, default)


def _sync_job_scalars(job: Any, values: dict[str, Any]) -> None:
    """Apply committed column values onto an in-memory Job instance without dirtying
    the session or triggering lazy loads."""
    if job is None or not values:
        return
    try:
        from sqlalchemy import inspect as sa_inspect
        from sqlalchemy.orm.attributes import set_committed_value

        st = sa_inspect(job)
        col_keys = {a.key for a in st.mapper.column_attrs}
        for key, val in values.items():
            if key in col_keys:
                set_committed_value(job, key, val)
            else:
                setattr(job, key, val)
    except Exception:
        for key, val in values.items():
            try:
                setattr(job, key, val)
            except Exception:
                pass


def _snapshot_session_scalars(session: Any) -> list[tuple[Any, dict[str, Any]]]:
    """Capture committed/loaded scalar column values for all identity-map objects."""
    snapshots: list[tuple[Any, dict[str, Any]]] = []
    if not isinstance(session, AsyncSession):
        return snapshots
    try:
        from sqlalchemy import inspect as sa_inspect
        from sqlalchemy.orm.base import NO_VALUE

        sync_sess = getattr(session, "sync_session", None)
        if sync_sess is None:
            return snapshots
        for obj in list(sync_sess.identity_map.values()):
            st = sa_inspect(obj)
            if not getattr(st, "has_identity", False):
                continue
            cols: dict[str, Any] = {}
            for attr in st.mapper.column_attrs:
                key = attr.key
                if key in st.committed_state:
                    val = st.committed_state[key]
                    if val is not NO_VALUE:
                        cols[key] = val
                elif key in st.dict:
                    cols[key] = st.dict[key]
            if cols:
                snapshots.append((obj, cols))
    except Exception:
        return []
    return snapshots


def _restore_session_scalars(snapshots: list[tuple[Any, dict[str, Any]]]) -> None:
    """Restore previously snapshotted scalar columns via `set_committed_value`."""
    if not snapshots:
        return
    try:
        from sqlalchemy.orm.attributes import set_committed_value

        for obj, cols in snapshots:
            for col_key, col_val in cols.items():
                try:
                    set_committed_value(obj, col_key, col_val)
                except Exception:
                    pass
    except Exception:
        pass


async def _rollback_preserving_scalars_worker(session: Any) -> None:
    """Roll back `session` (swallowing dead-connection rollback errors) while always
    restoring committed scalar columns so attached ORM instances never stay expired."""
    snapshots = _snapshot_session_scalars(session)
    try:
        rollback_fn = getattr(session, "rollback", None)
        if callable(rollback_fn):
            await rollback_fn()
    except Exception:
        pass
    finally:
        _restore_session_scalars(snapshots)


async def _end_clean_readonly_txn(session: Any) -> None:
    """End a clean read-only autobegin transaction without expiring loaded ORM attributes."""
    if not isinstance(session, AsyncSession):
        return
    if session.new or session.dirty or session.deleted:
        return
    in_tx_fn = getattr(session, "in_transaction", None)
    if callable(in_tx_fn) and not in_tx_fn():
        return
    snapshots = _snapshot_session_scalars(session)
    try:
        await session.rollback()
    except Exception:
        pass
    finally:
        _restore_session_scalars(snapshots)


async def _voice_job_cancelled(
    session: AsyncSession,
    job: Job,
    *,
    job_id: str | None = None,
    raise_on_error: bool = False,
) -> bool:
    """Batch AJ (H5): re-read the job's status from the DB via a pure async scalar SELECT.

    Root fix for MissingGreenlet (2026-12-07): previously this called
    `await session.refresh(job)` inside `try/except Exception: return False`.
    SQLAlchemy's `Session.refresh` expires every attribute on `job` BEFORE
    borrowing a connection; under DB pool saturation (`QueuePool` timeout),
    the SELECT failed and the swallowed exception left `job` expired, causing
    the very next synchronous `job.id`/`job.user_id` read to trigger lazy IO
    outside `greenlet_spawn`. Querying `select(Job.status)` never mutates or
    expires the ORM instance, even on DB timeout.
    """
    jid = str(job_id) if job_id is not None else str(_safe_orm_attr(job, "id", "") or "")
    if not jid:
        return False
    try:
        status_val = (
            await session.execute(select(Job.status).where(Job.id == jid))
        ).scalar_one_or_none()
    except Exception:
        if raise_on_error:
            raise
        return False
    return status_val == JobStatus.CANCELLED.value


def _completion_stage_dir(job_id: str) -> Path:
    return settings.storage_root / "dp_refs" / str(job_id)


def _completion_meta_path(job_id: str) -> Path:
    return _completion_stage_dir(job_id) / "completion_meta.json"


def _completion_staged_wav_path(job_id: str) -> Path:
    return _completion_stage_dir(job_id) / "completed_output.wav"


def _save_staged_clone_completion(job_id: str, meta: dict[str, Any]) -> None:
    stage_dir = _completion_stage_dir(job_id)
    stage_dir.mkdir(parents=True, exist_ok=True)
    meta_path = _completion_meta_path(job_id)
    tmp_path = stage_dir / "completion_meta.json.tmp"
    tmp_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, meta_path)


def _stage_clone_completion(
    *,
    job_id: str,
    user_id: int,
    converted_wav_path: Path,
    out_filename: str,
    duration_seconds: int,
    used_fallback: bool,
    reference_trimmed: bool,
    is_nara: bool,
    use_gpu_route: bool,
    vox_runtime_seconds: float,
    gpu_cost_usd_final: float | None,
    gpu_reported_s_final: float,
    gpu_calls_final: int,
    model_name: str,
    display_name: str,
    lang: str,
    preset_voice: str | None,
    source_audio_path: str | None,
    model_id: int | None,
    engine_value: str | None,
    auto_deliver: bool,
    is_paid: bool,
    target_chat_id: int | None,
    target_msg_id: int | None,
) -> dict[str, Any]:
    """Durably preserve validated synthesized audio + completion metadata outside `temp_dir`."""
    stage_dir = _completion_stage_dir(job_id)
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged_wav = _completion_staged_wav_path(job_id)
    if converted_wav_path.is_file():
        tmp_wav = stage_dir / "completed_output.wav.tmp"
        shutil.copy2(converted_wav_path, tmp_wav)
        os.replace(tmp_wav, staged_wav)
    meta: dict[str, Any] = {
        "v": 1,
        "job_id": str(job_id),
        "user_id": int(user_id),
        "staged_wav_path": str(staged_wav),
        "out_filename": str(out_filename),
        "duration_seconds": int(duration_seconds or 0),
        "used_fallback": bool(used_fallback),
        "reference_trimmed": bool(reference_trimmed),
        "is_nara": bool(is_nara),
        "use_gpu_route": bool(use_gpu_route),
        "vox_runtime_seconds": float(vox_runtime_seconds or 0.0),
        "gpu_cost_usd_final": float(gpu_cost_usd_final) if gpu_cost_usd_final is not None else None,
        "gpu_reported_s_final": float(gpu_reported_s_final or 0.0),
        "gpu_calls_final": int(gpu_calls_final or 0),
        "model_name": str(model_name or "Standard"),
        "display_name": str(display_name or model_name or "Standard"),
        "lang": str(lang or "my"),
        "preset_voice": preset_voice,
        "source_audio_path": source_audio_path,
        "model_id": model_id,
        "engine_value": engine_value,
        "auto_deliver": bool(auto_deliver),
        "is_paid": bool(is_paid),
        "target_chat_id": target_chat_id,
        "target_msg_id": target_msg_id,
        "custom_voice_label": None,
        "cloud_sync_done": False,
        "cloud_synced": False,
        "billed": False,
        "success_committed": False,
        "settled_voice_sec": 0,
        "permanent_wav_path": None,
        "delivered": False,
        "created_at": time.time(),
    }
    _save_staged_clone_completion(job_id, meta)
    return meta


def _load_staged_clone_completion(job_id: str) -> dict[str, Any] | None:
    """Return staged completion metadata iff valid metadata + non-empty audio file exist on disk."""
    meta_path = _completion_meta_path(job_id)
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(meta, dict) or str(meta.get("job_id") or "") != str(job_id):
        return None
    staged_p = Path(str(meta.get("staged_wav_path") or _completion_staged_wav_path(job_id)))
    perm_raw = meta.get("permanent_wav_path")
    perm_p = Path(str(perm_raw)) if perm_raw else None
    has_staged = staged_p.is_file() and staged_p.stat().st_size > 0
    has_perm = perm_p is not None and perm_p.is_file() and perm_p.stat().st_size > 0
    if not (has_staged or has_perm):
        return None
    meta["staged_wav_path"] = str(staged_p if has_staged else perm_p)
    return meta


def has_staged_clone_completion(job_id: str) -> bool:
    """True when `job_id` has validated synthesized audio staged on disk awaiting completion."""
    return _load_staged_clone_completion(job_id) is not None


def _cleanup_staged_clone_completion(job_id: str) -> None:
    for p in (
        _completion_meta_path(job_id),
        _completion_staged_wav_path(job_id),
        _completion_stage_dir(job_id) / "completion_meta.json.tmp",
        _completion_stage_dir(job_id) / "completed_output.wav.tmp",
    ):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def _is_non_retryable_billing_error(exc: BaseException) -> bool:
    """Deterministic business-rule billing rejections (insufficient balance) are NOT transient DB outages."""
    if not isinstance(exc, ValueError):
        return False
    msg = str(exc or "")
    return bool(_INSUFFICIENT_BALANCE_RE.search(msg) or "insufficient" in msg.lower())


def _is_permanent_telegram_delivery_error(exc: BaseException) -> bool:
    low = f"{type(exc).__name__}: {exc}".lower()
    return any(
        tok in low
        for tok in (
            "forbidden",
            "blocked by the user",
            "user is deactivated",
            "chat not found",
            "bot can't initiate conversation",
            "have no rights to send",
        )
    )


async def _park_completion_pending_job(
    *,
    session: AsyncSession,
    job: Job,
    job_id: str,
    user_id: int,
    meta: dict[str, Any],
    prior_dp_choice_state: dict[str, Any] | None,
    attempts: int,
    last_error: Exception,
) -> bool:
    """Park a job with validated synthesized audio in a non-terminal, resumable state
    (`WAITING_CHOICE` with `completion_pending=True`) when DB completion retries are exhausted.
    NEVER marks FAILED, NEVER refunds, and preserves the staged audio on disk."""
    now_ts = time.time()
    park_state: dict[str, Any] = (
        dict(prior_dp_choice_state) if isinstance(prior_dp_choice_state, dict) else {}
    )
    park_state.setdefault("v", 1)
    park_state["kind"] = _vc.KIND_CLONE
    park_state["park_reason"] = _vc.PARK_REASON_COMPLETION_PENDING
    park_state["completion_pending"] = True
    park_state.setdefault("first_parked_at", now_ts)
    park_state["parked_at"] = now_ts
    park_state.pop("resumed_at", None)
    park_state["worker_host"] = _vc.current_worker_host()
    park_state["staged_wav_path"] = str(meta.get("staged_wav_path") or "")
    park_state["completion_meta_path"] = str(_completion_meta_path(job_id))
    park_state["completion_attempts"] = int(attempts)
    park_state["last_error"] = f"{type(last_error).__name__}: {last_error}"[:240]
    park_state["tier"] = _vc.TIER_PAID if meta.get("is_paid") else _vc.TIER_FREE

    meta["last_error"] = park_state["last_error"]
    meta["parked_at"] = now_ts
    try:
        _save_staged_clone_completion(job_id, meta)
    except Exception:
        pass

    db_parked = False
    try:
        await _rollback_preserving_scalars_worker(session)
        park_json = _vc.dump_choice_state(park_state)
        res = await session.execute(
            update(Job)
            .where(
                Job.id == job_id,
                Job.status.in_(
                    [
                        JobStatus.RUNNING.value,
                        JobStatus.QUEUED.value,
                        JobStatus.WAITING_CHOICE.value,
                        JobStatus.PENDING.value,
                    ]
                ),
            )
            .values(
                status=JobStatus.WAITING_CHOICE.value,
                voice_choice_state=park_json,
            )
            .execution_options(synchronize_session=False)
        )
        if res.rowcount:
            session.add(
                AuditLog(
                    admin_id=0,
                    action="job.completion_parked",
                    target_type="job",
                    target_id=job_id,
                    details_json=json.dumps(
                        {
                            "user_id": user_id,
                            "attempts": int(attempts),
                            "staged_wav_path": str(meta.get("staged_wav_path") or ""),
                            "last_error": park_state["last_error"],
                        },
                        ensure_ascii=False,
                    ),
                )
            )
            await session.commit()
            _sync_job_scalars(
                job,
                {
                    "status": JobStatus.WAITING_CHOICE.value,
                    "voice_choice_state": park_json,
                },
            )
            db_parked = True
        else:
            await _rollback_preserving_scalars_worker(session)
    except Exception as park_err:
        await _rollback_preserving_scalars_worker(session)
        logger.error(
            "clone_completion_park_db_write_failed job=%s user=%s park_err=%s: %s",
            job_id,
            user_id,
            type(park_err).__name__,
            park_err,
        )

    logger.error(
        "clone_completion_parked job=%s user=%s db_parked=%s status=%s attempts=%d staged_wav=%s last_error=%s",
        job_id,
        user_id,
        db_parked,
        JobStatus.WAITING_CHOICE.value if db_parked else "UNCHANGED_NON_TERMINAL",
        attempts,
        meta.get("staged_wav_path"),
        park_state["last_error"],
    )
    return db_parked


async def _deliver_completed_voice_job(
    *,
    bot: Bot | None,
    job_id: str,
    target_chat_id: int | None,
    target_msg_id: int | None,
    audio_source_path: Path,
    meta: dict[str, Any],
    max_attempts: int | None = None,
    backoff_seconds: tuple[float, ...] | list[float] | None = None,
    sleep_fn: Any = None,
) -> bool:
    """Deliver a completed voice job to Telegram with bounded retry and ZERO DB IO."""
    if not (bot and target_chat_id):
        return False
    if meta.get("delivered"):
        return True

    lang = str(meta.get("lang") or "my")
    duration_seconds = int(meta.get("duration_seconds") or 0)
    used_fallback = bool(meta.get("used_fallback"))
    reference_trimmed = bool(meta.get("reference_trimmed"))
    caption_model_name = str(meta.get("display_name") or meta.get("model_name") or "Standard")
    auto_deliver = bool(meta.get("auto_deliver"))
    preset_voice = meta.get("preset_voice")
    custom_voice_label = str(meta.get("custom_voice_label") or "").strip() or None
    fallback_note = t("worker_fallback_note", lang) if used_fallback else ""
    trim_note = t("worker_ref_trim_note", lang) if reference_trimmed else ""

    eff_max_attempts = max(
        1, int(DELIVERY_RETRY_MAX_ATTEMPTS if max_attempts is None else max_attempts)
    )
    backoffs = _resolve_retry_backoffs(
        DELIVERY_RETRY_BACKOFF_SECONDS,
        override=backoff_seconds,
        env_var="VCP_DELIVERY_RETRY_BACKOFF_SECONDS",
    )
    _sleep = sleep_fn if sleep_fn is not None else (_completion_sleep_fn or asyncio.sleep)
    delivered = False

    if auto_deliver:
        for attempt in range(1, eff_max_attempts + 1):
            try:
                if audio_source_path.stat().st_size > _effective_telegram_send_limit_bytes():
                    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

                    app_url = settings.mini_app_url
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text=t("clone_btn_miniapp_listen", lang),
                                    web_app=WebAppInfo(url=f"{app_url}?tab=tab-voice"),
                                )
                            ]
                        ]
                    )
                    await bot.send_message(
                        chat_id=target_chat_id,
                        text=t("clone_audio_too_large_text", lang, job_id=short_job_code(job_id)) + fallback_note + trim_note,
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
                else:
                    audio_file = FSInputFile(
                        str(audio_source_path),
                        filename=branded_download_filename(
                            "Voice",
                            Path(audio_source_path).suffix.lstrip(".") or "wav",
                            title=voice_filename_label(
                                preset_voice,
                                custom_voice_name=custom_voice_label,
                            ),
                            job_id=job_id,
                        ),
                    )
                    caption = build_voice_direct_caption(
                        lang,
                        model_name=caption_model_name,
                        duration_seconds=duration_seconds,
                        job_id=job_id,
                        retention_hours=_voice_retention_hours(),
                        used_fallback=used_fallback,
                        reference_trimmed=reference_trimmed,
                    )
                    await bot.send_audio(
                        chat_id=target_chat_id,
                        audio=audio_file,
                        caption=caption,
                        parse_mode="HTML",
                    )
                delivered = True
                meta["delivered"] = True
                try:
                    _save_staged_clone_completion(job_id, meta)
                except Exception:
                    pass
                if target_msg_id:
                    await safe_edit_status(bot, target_chat_id, target_msg_id, t("status_completed", lang))
                break
            except Exception as send_err:
                if _is_permanent_telegram_delivery_error(send_err) or attempt >= eff_max_attempts:
                    logger.warning("Failed to deliver audio via Telegram for job %s: %s", job_id, send_err)
                    break
                delay_s = float(backoffs[min(attempt - 1, len(backoffs) - 1)]) if backoffs else 0.0
                logger.warning(
                    "Transient Telegram audio delivery failure for job %s (attempt %d/%d, retry in %.1fs): %s",
                    job_id,
                    attempt,
                    eff_max_attempts,
                    delay_s,
                    send_err,
                )
                if delay_s > 0:
                    await _sleep(delay_s)
    else:
        for attempt in range(1, eff_max_attempts + 1):
            try:
                app_url = settings.mini_app_url
                kb = build_voice_completion_keyboard(lang, job_id=job_id, app_url=app_url)
                notify_text = build_voice_completion_message(
                    lang,
                    model_name=caption_model_name,
                    duration_seconds=duration_seconds,
                    job_id=job_id,
                    retention_hours=_voice_retention_hours(),
                    used_fallback=used_fallback,
                    reference_trimmed=reference_trimmed,
                )
                await bot.send_message(
                    chat_id=target_chat_id,
                    text=notify_text,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                delivered = True
                meta["delivered"] = True
                try:
                    _save_staged_clone_completion(job_id, meta)
                except Exception:
                    pass
                break
            except Exception as notify_err:
                if _is_permanent_telegram_delivery_error(notify_err) or attempt >= eff_max_attempts:
                    logger.warning("Could not send completion alert to user %s: %s", target_chat_id, notify_err)
                    break
                delay_s = float(backoffs[min(attempt - 1, len(backoffs) - 1)]) if backoffs else 0.0
                logger.warning(
                    "Transient Telegram alert failure for job %s (attempt %d/%d, retry in %.1fs): %s",
                    job_id,
                    attempt,
                    eff_max_attempts,
                    delay_s,
                    notify_err,
                )
                if delay_s > 0:
                    await _sleep(delay_s)
        if target_msg_id:
            await safe_edit_status(bot, target_chat_id, target_msg_id, t("status_completed", lang))

    return delivered


async def _complete_synthesized_voice_job(
    *,
    session: AsyncSession,
    job: Job,
    bot: Bot | None,
    job_id: str,
    user_id: int,
    target_chat_id: int | None,
    target_msg_id: int | None,
    meta: dict[str, Any],
    prior_dp_choice_state: dict[str, Any] | None,
    max_attempts: int | None = None,
    backoff_seconds: tuple[float, ...] | list[float] | None = None,
    sleep_fn: Any = None,
) -> tuple[bool, bool]:
    """Resilient completion sequence after synthesis has written & validated the output audio.

    Sequence:
      1. Cancel/already-SUCCESS check via pure async scalar SELECT (never `session.refresh`).
      2. Cloud sync (secondary workers only) with zero open DB transaction.
      3. Single atomic DB transaction: idempotent debit -> telemetry -> outputs/ copy ->
         conditional UPDATE `status = SUCCESS`.
      4. Bounded retry (`COMPLETION_RETRY_MAX_ATTEMPTS`, `COMPLETION_RETRY_BACKOFF_SECONDS`)
         on transient DB / cloud-sync errors.
      5. If retries are exhausted, park in non-terminal resumable `WAITING_CHOICE`
         (`completion_pending=True`) with staged audio preserved and admin-visible log/AuditLog —
         NEVER `FAILED`.
      6. Deliver via Telegram with bounded retry and zero open DB transaction.

    Returns `(completed_ok, completion_parked)`.
    """
    from types import SimpleNamespace

    eff_max_attempts = max(
        1, int(COMPLETION_RETRY_MAX_ATTEMPTS if max_attempts is None else max_attempts)
    )
    backoffs = _resolve_retry_backoffs(
        COMPLETION_RETRY_BACKOFF_SECONDS,
        override=backoff_seconds,
        env_var="VCP_COMPLETION_RETRY_BACKOFF_SECONDS",
    )
    _sleep = sleep_fn if sleep_fn is not None else (_completion_sleep_fn or asyncio.sleep)
    duration_seconds = int(meta.get("duration_seconds") or 0)
    used_fallback = bool(meta.get("used_fallback"))
    reference_trimmed = bool(meta.get("reference_trimmed"))
    is_nara = bool(meta.get("is_nara"))
    use_gpu_route = bool(meta.get("use_gpu_route"))
    vox_runtime_seconds = float(meta.get("vox_runtime_seconds") or 0.0)
    gpu_cost_usd_final = meta.get("gpu_cost_usd_final")
    gpu_reported_s_final = float(meta.get("gpu_reported_s_final") or 0.0)
    gpu_calls_final = int(meta.get("gpu_calls_final") or 0)
    model_name = str(meta.get("model_name") or "Standard")
    out_filename = str(meta.get("out_filename") or f"{job_id}.wav")
    preset_voice = meta.get("preset_voice")
    auto_deliver = bool(meta.get("auto_deliver", False))
    staged_wav = Path(str(meta.get("staged_wav_path") or _completion_staged_wav_path(job_id)))

    permanent_wav_path: Path | None = (
        Path(str(meta["permanent_wav_path"])) if meta.get("permanent_wav_path") else None
    )

    for attempt in range(1, eff_max_attempts + 1):
        try:
            # 1. Pure async scalar SELECT — never expires `job` on DB timeout.
            db_row = (
                await session.execute(
                    select(Job.status, Job.result_path, Job.seconds_consumed).where(Job.id == job_id)
                )
            ).first()
            db_status = db_row[0] if db_row is not None else None
            db_result_path = db_row[1] if db_row is not None else None
            db_seconds_consumed = int(db_row[2] or 0) if db_row is not None else 0

            if db_status == JobStatus.CANCELLED.value:
                logger.info("Voice job %s was cancelled before billing; not charging or delivering.", job_id)
                if not settings.is_admin(user_id):
                    res_ref = await refund_or_release_job(
                        session,
                        user_id,
                        job_id,
                        reason="USER_CANCELLED",
                        note="Voice job cancelled before billing",
                    )
                    if not res_ref.get("found"):
                        from app.services.ledger import refund_job_seconds
                        await refund_job_seconds(session, user_id, job_id)
                await session.commit()
                _sync_job_scalars(job, {"status": JobStatus.CANCELLED.value})
                _cleanup_staged_clone_completion(job_id)
                return False, False

            if db_status == JobStatus.FAILED.value:
                logger.warning(
                    "clone_worker_aborted job=%s reason=already_failed_before_completion db_status=FAILED slice=0/0",
                    job_id,
                )
                await _end_clean_readonly_txn(session)
                _sync_job_scalars(job, {"status": JobStatus.FAILED.value})
                _cleanup_staged_clone_completion(job_id)
                return False, False

            if db_status == JobStatus.SUCCESS.value:
                meta["billed"] = True
                meta["success_committed"] = True
                if db_result_path:
                    permanent_wav_path = Path(str(db_result_path))
                    meta["permanent_wav_path"] = str(permanent_wav_path)
                if db_seconds_consumed:
                    meta["settled_voice_sec"] = db_seconds_consumed
                try:
                    _save_staged_clone_completion(job_id, meta)
                except Exception:
                    pass
                await _end_clean_readonly_txn(session)
                _sync_job_scalars(
                    job,
                    {
                        "status": JobStatus.SUCCESS.value,
                        **({"result_path": str(db_result_path)} if db_result_path else {}),
                    },
                )
                break

            # 2. Cloud sync with zero open DB transaction (no-op on primary).
            if not meta.get("cloud_sync_done"):
                await _end_clean_readonly_txn(session)
                synced = await sync_output_to_cloud(job_id, staged_wav)

                # Batch AJ (H5): re-check cancel after cloud sync BEFORE raising on sync failure
                # or billing, so a job cancelled during upload exits immediately without retries.
                post_sync_status = (
                    await session.execute(select(Job.status).where(Job.id == job_id))
                ).scalar_one_or_none()
                if post_sync_status == JobStatus.CANCELLED.value:
                    logger.info(
                        "Voice job %s was cancelled during cloud sync; not charging or delivering.",
                        job_id,
                    )
                    if not settings.is_admin(user_id):
                        res_ref = await refund_or_release_job(
                            session,
                            user_id,
                            job_id,
                            reason="USER_CANCELLED",
                            note="Voice job cancelled during cloud sync",
                        )
                        if not res_ref.get("found"):
                            from app.services.ledger import refund_job_seconds
                            await refund_job_seconds(session, user_id, job_id)
                    await session.commit()
                    _sync_job_scalars(job, {"status": JobStatus.CANCELLED.value})
                    _cleanup_staged_clone_completion(job_id)
                    return False, False

                if post_sync_status == JobStatus.FAILED.value:
                    logger.warning(
                        "clone_worker_aborted job=%s reason=already_failed_after_sync db_status=FAILED slice=0/0",
                        job_id,
                    )
                    await _end_clean_readonly_txn(session)
                    _sync_job_scalars(job, {"status": JobStatus.FAILED.value})
                    _cleanup_staged_clone_completion(job_id)
                    return False, False

                if (
                    not synced
                    and not getattr(settings, "instance_primary", True)
                    and (getattr(settings, "worker_token", "") or "").strip()
                ):
                    raise RuntimeError("Failed to upload rendered output to cloud server")
                meta["cloud_sync_done"] = True
                meta["cloud_synced"] = bool(synced)
                try:
                    _save_staged_clone_completion(job_id, meta)
                except Exception:
                    pass

            # 3. Single atomic DB transaction: custom voice label -> debit (idempotent) ->
            #    telemetry -> outputs/ copy -> conditional status=SUCCESS commit.
            if auto_deliver and not preset_voice and meta.get("custom_voice_label") is None:
                _job_probe = SimpleNamespace(
                    preset_voice=preset_voice,
                    source_audio_path=meta.get("source_audio_path"),
                    user_id=user_id,
                    model_id=meta.get("model_id"),
                )
                meta["custom_voice_label"] = (
                    await resolve_job_custom_voice_name(session, _job_probe) or ""
                )

            settled_voice_sec = 0 if used_fallback else duration_seconds
            if not settings.is_admin(user_id):
                if used_fallback:
                    logger.info(
                        "Voice job %s delivered via Edge fallback; "
                        "releasing reserve with zero voice-balance deduction (Batch CH).",
                        job_id,
                    )
                    await release_job_reservation(
                        session,
                        user_id,
                        job_id,
                        reason="EDGE_FALLBACK",
                        note="Delivered via Edge fallback (no voice deduction)",
                    )
                else:
                    settle_res = await settle_job_reservation(
                        session,
                        user_id=user_id,
                        job_id=job_id,
                        actual_recap_seconds=0,
                        actual_voice_seconds=duration_seconds,
                        raise_on_voice_shortfall=True,
                        note=f"Voice clone generation ({model_name}, {duration_seconds}s)",
                    )
                    if settle_res.get("found"):
                        settled_voice_sec = int(settle_res.get("settled_voice_seconds") or 0)
                    else:
                        await consume_seconds(
                            session=session,
                            user_id=user_id,
                            seconds_to_consume=duration_seconds,
                            job_id=job_id,
                            note=f"Voice clone generation ({model_name}, {duration_seconds}s)",
                        )
            else:
                logger.info(
                    "Admin voice job %s completed (%ss); skipping balance deduction.",
                    job_id,
                    duration_seconds,
                )
                session.add(
                    AuditLog(
                        admin_id=user_id,
                        action="admin.voice_clone",
                        target_type="job",
                        target_id=job_id,
                        details_json=json.dumps(
                            {
                                "model": model_name,
                                "duration_seconds": duration_seconds,
                            },
                            ensure_ascii=False,
                        ),
                    )
                )

            if is_nara and not used_fallback:
                await record_cost_telemetry(
                    session,
                    job_id=job_id,
                    user_id=user_id,
                    provider="nara_cpu",
                    model_name=str(preset_voice or "nara_cpu"),
                    requests_count=1,
                    audio_seconds=float(duration_seconds or 0.0),
                    runtime_seconds=vox_runtime_seconds,
                    usd_override=0.0,
                    cost_basis="local_cpu",
                )
            elif use_gpu_route and not used_fallback:
                await record_cost_telemetry(
                    session,
                    job_id=job_id,
                    user_id=user_id,
                    provider="runpod",
                    model_name=model_name or "VoxCPM",
                    requests_count=max(1, gpu_calls_final or 1),
                    audio_seconds=float(duration_seconds or 0.0),
                    runtime_seconds=gpu_reported_s_final,
                    usd_override=float(gpu_cost_usd_final or 0.0),
                    cost_basis="runpod_reconciled",
                )
            else:
                await record_cost_telemetry(
                    session,
                    job_id=job_id,
                    user_id=user_id,
                    provider="edge_tts" if used_fallback else "voxcpm",
                    model_name=model_name or "VoxCPM",
                    requests_count=1,
                    audio_seconds=float(duration_seconds or 0.0),
                    runtime_seconds=0.0 if used_fallback else vox_runtime_seconds,
                )

            # Batch AJ (H7): copy into outputs/ only AFTER billing succeeded.
            outputs_dir = settings.storage_root / "outputs"
            outputs_dir.mkdir(parents=True, exist_ok=True)
            permanent_wav_path = outputs_dir / f"{job_id}_{out_filename}"
            if staged_wav.is_file():
                if (not permanent_wav_path.is_file()) or permanent_wav_path.stat().st_size == 0:
                    if staged_wav.resolve() != permanent_wav_path.resolve():
                        shutil.copy2(staged_wav, permanent_wav_path)
            out_bytes = int(permanent_wav_path.stat().st_size) if permanent_wav_path.is_file() else 0

            if meta.get("cloud_synced") and out_bytes > 0:
                await record_cost_telemetry(
                    session,
                    job_id=job_id,
                    user_id=user_id,
                    provider="bandwidth",
                    bytes_transferred=out_bytes,
                )

            finished_ts = utc_now()
            update_values: dict[str, Any] = {
                "status": JobStatus.SUCCESS.value,
                "finished_at": finished_ts,
                "seconds_consumed": 0 if used_fallback else settled_voice_sec,
                "voice_audio_seconds": 0 if used_fallback else int(duration_seconds or 0),
                "output_duration_seconds": int(duration_seconds or 0),
                "result_path": str(permanent_wav_path),
                "output_size_bytes": out_bytes,
                "error_message": None,
            }
            if used_fallback:
                update_values["engine"] = "edge_fallback"
            elif meta.get("engine_value"):
                update_values["engine"] = str(meta["engine_value"])
            if preset_voice is not None:
                update_values["preset_voice"] = preset_voice
            if reference_trimmed:
                update_values["reference_trimmed"] = True
            if _vc.is_completion_pending_state(prior_dp_choice_state):
                # Clear the completion_pending marker once SUCCESS commits.
                if prior_dp_choice_state and prior_dp_choice_state.get("prompt_message_id"):
                    cleaned_vc = dict(prior_dp_choice_state)
                    cleaned_vc.pop("completion_pending", None)
                    if cleaned_vc.get("park_reason") == _vc.PARK_REASON_COMPLETION_PENDING:
                        cleaned_vc.pop("park_reason", None)
                    update_values["voice_choice_state"] = _vc.dump_choice_state(cleaned_vc)
                else:
                    update_values["voice_choice_state"] = None

            # Batch AJ (H5): conditional SUCCESS write — never overwrite CANCELLED.
            succ_res = await session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.status.in_(
                        [
                            JobStatus.RUNNING.value,
                            JobStatus.QUEUED.value,
                            JobStatus.WAITING_CHOICE.value,
                            JobStatus.PENDING.value,
                        ]
                    ),
                )
                .values(**update_values)
                .execution_options(synchronize_session=False)
            )
            if not succ_res.rowcount:
                await _rollback_preserving_scalars_worker(session)
                cur_st = (
                    await session.execute(select(Job.status).where(Job.id == job_id))
                ).scalar_one_or_none()
                if cur_st == JobStatus.CANCELLED.value:
                    logger.info(
                        "Voice job %s was cancelled during billing; keeping CANCELLED.",
                        job_id,
                    )
                    if not settings.is_admin(user_id):
                        res_ref = await refund_or_release_job(
                            session, user_id, job_id, reason="USER_CANCELLED"
                        )
                        if not res_ref.get("found"):
                            from app.services.ledger import refund_job_seconds
                            await refund_job_seconds(session, user_id, job_id)
                    await session.commit()
                    try:
                        permanent_wav_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    _sync_job_scalars(job, {"status": JobStatus.CANCELLED.value, "result_path": None})
                    _cleanup_staged_clone_completion(job_id)
                    return False, False
                if cur_st == JobStatus.SUCCESS.value:
                    await _end_clean_readonly_txn(session)
                    _sync_job_scalars(job, {"status": JobStatus.SUCCESS.value})
                    meta["billed"] = True
                    meta["success_committed"] = True
                    meta["permanent_wav_path"] = str(permanent_wav_path)
                    try:
                        _save_staged_clone_completion(job_id, meta)
                    except Exception:
                        pass
                    break
                raise RuntimeError(
                    f"Unexpected non-active status {cur_st!r} during voice job {job_id} completion"
                )

            await session.commit()
            _sync_job_scalars(job, update_values)
            if reference_trimmed:
                job.reference_trimmed = True
            meta["billed"] = True
            meta["success_committed"] = True
            meta["settled_voice_sec"] = settled_voice_sec
            meta["permanent_wav_path"] = str(permanent_wav_path)
            try:
                _save_staged_clone_completion(job_id, meta)
            except Exception:
                pass
            break

        except Exception as comp_exc:
            if _is_non_retryable_billing_error(comp_exc):
                await _rollback_preserving_scalars_worker(session)
                _cleanup_staged_clone_completion(job_id)
                raise
            await _rollback_preserving_scalars_worker(session)
            if attempt < eff_max_attempts:
                delay_s = float(backoffs[min(attempt - 1, len(backoffs) - 1)]) if backoffs else 0.0
                logger.warning(
                    "clone_completion_retry job=%s user=%s attempt=%d/%d delay_s=%.1f err=%s: %s",
                    job_id,
                    user_id,
                    attempt,
                    eff_max_attempts,
                    delay_s,
                    type(comp_exc).__name__,
                    comp_exc,
                )
                if delay_s > 0:
                    await _sleep(delay_s)
                continue
            await _park_completion_pending_job(
                session=session,
                job=job,
                job_id=job_id,
                user_id=user_id,
                meta=meta,
                prior_dp_choice_state=prior_dp_choice_state,
                attempts=attempt,
                last_error=comp_exc,
            )
            return False, True

    # Ensure permanent file exists (e.g. if a previous commit succeeded before ACK drop)
    if permanent_wav_path is None:
        permanent_wav_path = settings.storage_root / "outputs" / f"{job_id}_{out_filename}"
    if (not permanent_wav_path.is_file() or permanent_wav_path.stat().st_size == 0) and staged_wav.is_file():
        try:
            permanent_wav_path.parent.mkdir(parents=True, exist_ok=True)
            if staged_wav.resolve() != permanent_wav_path.resolve():
                shutil.copy2(staged_wav, permanent_wav_path)
        except Exception:
            pass

    # Guarantee zero open DB transaction during Telegram upload/send.
    await _end_clean_readonly_txn(session)

    audio_source_path = permanent_wav_path if permanent_wav_path.is_file() else staged_wav
    await _deliver_completed_voice_job(
        bot=bot,
        job_id=job_id,
        target_chat_id=target_chat_id,
        target_msg_id=target_msg_id,
        audio_source_path=audio_source_path,
        meta=meta,
        sleep_fn=sleep_fn,
    )

    # Batch DP: a resumed congestion-parked job that has now completed — retire its choice buttons.
    if prior_dp_choice_state is not None:
        if bot is not None and prior_dp_choice_state.get("prompt_message_id"):
            _prompt_job = SimpleNamespace(
                id=job_id,
                voice_choice_state=_vc.dump_choice_state(prior_dp_choice_state),
            )
            await _vc.clear_prompt_for_job(bot, _prompt_job)
        if not _vc.is_completion_pending_state(prior_dp_choice_state):
            _done_tier = (
                _vc.TIER_FREE
                if _vc.is_free_choice_state(prior_dp_choice_state)
                else _vc.TIER_PAID
            )
            logger.info(
                "dp_park_event action=completed_after_park tier=%s kind=clone job=%s user=%s audio_s=%d",
                _done_tier,
                job_id,
                user_id,
                int(duration_seconds or 0),
            )

    _cleanup_staged_clone_completion(job_id)
    logger.info("Successfully completed voice job %s (duration=%ss)", job_id, duration_seconds)
    return True, False


CLONE_STALE_INACTIVITY_S: float = 600.0
CLONE_SLICE_INACTIVITY_S: float = 600.0
_CLONE_ABORT_CLEANUP_GRACE_S: float = 5.0
_TERMINAL_JOB_STATUSES = frozenset(
    {
        JobStatus.CANCELLED.value,
        JobStatus.FAILED.value,
        JobStatus.SUCCESS.value,
    }
)

_ACTIVE_CLONE_LOCK = threading.Lock()
_ACTIVE_CLONE_LEASES: dict[str, float] = {}


class _CloneSliceInactivityTimeoutError(RuntimeError):
    """Raised when a clone job makes zero slice progress past ``CLONE_SLICE_INACTIVITY_S``.

    Deliberately NOT a ``TimeoutError`` so it cannot be confused with HF ZeroGPU
    ``TimeoutError`` congestion exceptions (in Python 3.11+, ``asyncio.TimeoutError is TimeoutError``).
    """


class _CloneEscalateToGpuSignal(RuntimeError):
    """Phase C1 Trigger 2: raised inside `_synthesize_voxcpm_voice_job` when a Paid
    HF clone job hits a degradation streak (2 consecutive legacy-fallback slices, or
    >=8 quota refusals / >=45 s refusal wall on a single slice) with slices remaining.
    """

    def __init__(
        self,
        reason: str,
        *,
        completed_slices: int = 0,
        total_slices: int = 0,
    ) -> None:
        self.reason = str(reason or "degradation_streak")
        self.completed_slices = int(completed_slices or 0)
        self.total_slices = int(total_slices or 0)
        super().__init__(f"clone_escalate_gpu[{self.reason}]")


class _CloneJobAbortedError(RuntimeError):
    """Raised inside ``_synthesize_voxcpm_voice_job`` when the job is aborted
    (deadline ``abort_event`` or terminal DB status ``CANCELLED`` / ``FAILED`` / ``SUCCESS``).

    Deliberately NOT a ``TimeoutError`` and contains zero HF congestion markers.
    """

    def __init__(
        self,
        reason: str,
        *,
        db_status: str | None = None,
        slice_idx: int = 0,
        slices_total: int = 0,
    ) -> None:
        self.reason = str(reason or "aborted")
        self.db_status = str(db_status) if db_status else None
        self.slice_idx = int(slice_idx or 0)
        self.slices_total = int(slices_total or 0)
        super().__init__(f"clone_worker_aborted[{self.reason}]")


def register_active_clone_job(job_id: str, *, now_ts: float | None = None) -> None:
    ts = time.time() if now_ts is None else float(now_ts)
    with _ACTIVE_CLONE_LOCK:
        _ACTIVE_CLONE_LEASES[str(job_id)] = ts


def touch_active_clone_job(job_id: str, *, now_ts: float | None = None) -> None:
    ts = time.time() if now_ts is None else float(now_ts)
    with _ACTIVE_CLONE_LOCK:
        if str(job_id) in _ACTIVE_CLONE_LEASES:
            _ACTIVE_CLONE_LEASES[str(job_id)] = ts


def unregister_active_clone_job(job_id: str) -> None:
    with _ACTIVE_CLONE_LOCK:
        _ACTIVE_CLONE_LEASES.pop(str(job_id), None)


def is_clone_executor_alive(
    job_id: str,
    *,
    now_ts: float | None = None,
    inactivity_seconds: float = CLONE_STALE_INACTIVITY_S,
) -> bool:
    """True when ``job_id`` has positive clone liveness evidence: an active
    in-process worker lease OR a ``dp_refs/<job_id>/manifest.json`` modified
    within ``inactivity_seconds`` (mirroring Recap's ``_is_recap_executor_alive``)."""
    now = time.time() if now_ts is None else float(now_ts)
    inact = max(1.0, float(inactivity_seconds))
    jid = str(job_id)
    with _ACTIVE_CLONE_LOCK:
        lease_ts = _ACTIVE_CLONE_LEASES.get(jid)
    if lease_ts is not None and (now - lease_ts) < inact:
        return True
    try:
        manifest_path = settings.storage_root / "dp_refs" / jid / "manifest.json"
        if manifest_path.is_file():
            mt = float(manifest_path.stat().st_mtime)
            if (now - mt) < inact:
                return True
    except OSError:
        pass
    return False


async def _probe_job_status_fresh(job_id: str) -> str | None:
    try:
        async with AsyncSessionLocal() as s_chk:
            st = (
                await s_chk.execute(select(Job.status).where(Job.id == str(job_id)))
            ).scalar_one_or_none()
            return str(st) if st is not None else None
    except Exception:
        return None


async def _probe_job_cancelled_fresh(job_id: str) -> bool:
    st = await _probe_job_status_fresh(job_id)
    return st == JobStatus.CANCELLED.value


def _make_clone_terminal_checker(
    loop: asyncio.AbstractEventLoop,
    job_id: str,
    *,
    min_interval_s: float = 0.0,
):
    """Thread-safe DB status probe returning a terminal status string
    (``CANCELLED`` | ``FAILED`` | ``SUCCESS``) or ``None`` while active/unknown."""
    last_probe = [0.0]

    def _chk() -> str | None:
        if min_interval_s > 0.0:
            now_m = time.monotonic()
            if (now_m - last_probe[0]) < min_interval_s:
                return None
            last_probe[0] = now_m
        try:
            fut = asyncio.run_coroutine_threadsafe(_probe_job_status_fresh(str(job_id)), loop)
            st = fut.result(timeout=2.0)
            if st in _TERMINAL_JOB_STATUSES:
                return st
            return None
        except Exception:
            return None

    return _chk


def _make_gpu_cancel_checker(
    loop: asyncio.AbstractEventLoop,
    job_id: str,
    *,
    abort_event: threading.Event | None = None,
):
    """Thread-safe throttled terminal check so an in-flight RunPod slice calls /cancel
    on ``CANCELLED``, ``FAILED``, ``SUCCESS``, or ``abort_event``."""
    term_chk = _make_clone_terminal_checker(loop, job_id, min_interval_s=5.0)

    def _chk() -> bool:
        if abort_event is not None and abort_event.is_set():
            return True
        return term_chk() is not None

    return _chk


def _synthesize_voxcpm_voice_job(
    engine,
    *,
    job_id: str,
    text: str,
    output_wav: Path,
    reference_wav,
    control_instruction,
    preset_voice,
    speed,
    progress_cb,
    reference_transcript: str = "",
    reference_seconds: float = 0.0,
    tier: str = "free",
    allow_fallback: bool = False,
    gender_preset: str = "",
    checkpoint_dir: Path | None = None,
    checkpoint_progress: dict[str, Any] | None = None,
    route: str | None = None,
    gpu_route_ctx: dict[str, Any] | None = None,
    user_id: int | None = None,
    abort_event: threading.Event | None = None,
    terminal_status_check: Any = None,
    progress_heartbeat: Any = None,
    allow_hf_gpu_reescalation: bool = False,
) -> Path:
    """Batch CH + Prosody Phase 1 + HF Pool Phase 1: VoxCPM synthesis for a voice-clone job.

    - Unconditional no-fallback (`allow_fallback=False`) on every chunk and tier (Part 2 #1).
    - Bounded retry: 0 extra walks on quota/congestion; at most 1 retry after 5 s backoff
      on transient transport/5xx while solvent tokens remain (Part 2 #3c).
    - Standalone Paid chunk checkpointing (`storage/dp_refs/<job_id>/`) so resume reuses
      completed `chunk01..chunk(N-1).wav`, `active_ref.wav`, `reference_transcript`, and
      `pinned_space` without re-synthesis (Part 3 #2).
    - Watermark Conservation (`<= 40%`): skips optional GPU re-generations (edge-clip
      re-gens and prosody-outlier retries drop to 0) while local rubberband still runs (Part 7).
    """
    import inspect as _inspect
    import statistics as _statistics
    from app.services import clone_prosody as _cp
    from app.services import gpu_runpod as _gpu_mod
    from app.services import voxcpm_engine as _vx_mod
    from app.services.voxcpm_engine import (
        DEFAULT_CLONE_FIDELITY_CONTROL,
        VoxCPMQuotaExhaustedError,
        has_solvent_voxcpm_tokens,
        is_voxcpm_capacity_or_congestion_error,
        master_voxcpm_audio,
    )

    _is_gpu_route = str(route or "").strip().lower() == "gpu"
    if _is_gpu_route and str(tier or "free").strip().lower() != "paid":
        raise ValueError("VoxCPM GPU route is forbidden for non-paid tiers.")

    if _is_gpu_route:
        # Trap #7: GPU optional regens are bounded by the per-job GPU slice-call cap,
        # never by the HF pool watermark (`compute_pool_metrics`).
        _allow_optional_regen = True
        _max_prosody_retries = 0
    else:
        _pool_metrics = _hf_ledger.compute_pool_metrics()
        _allow_optional_regen = bool(_pool_metrics.allow_optional_gpu_regen)
        _max_prosody_retries = _cp.MAX_PROSODY_RETRIES_PER_JOB if _allow_optional_regen else 0

    # §3.1 Deterministic seed (dark unless voxcpm_deterministic_seed_enabled=True)
    if hasattr(engine, "seed") and getattr(engine, "seed", None) is None:
        try:
            engine.seed = _vx_mod.deterministic_job_seed(job_id)
        except Exception:
            pass

    # §4.1 Lazy FCFS home-key assignment at execution start (NOT at submit so
    # cancelled queued jobs never burn a key) + §4.2 Space-pin carry-over.
    _hk_active = (
        str(tier or "free").strip().lower() == "free"
        and not _is_gpu_route
        and user_id is not None
        and _hf_ledger.is_hf_home_key_active_for_user(user_id)
    )
    if _hk_active and user_id is not None:
        try:
            _hk_info = _hf_ledger.assign_home_key_for_user(
                user_id,
                getattr(engine, "hf_tokens", None) or [],
            )
            if _hk_info:
                if _hk_info.get("token") and hasattr(engine, "preferred_token"):
                    engine.preferred_token = _hk_info["token"]
                if _hk_info.get("pinned_space") and not getattr(engine, "pinned_space", None):
                    try:
                        engine.pinned_space = str(_hk_info["pinned_space"])
                    except Exception:
                        pass
        except Exception:
            logger.debug("Home-key lazy assignment skipped for user %s", user_id, exc_info=True)

    def _sync_home_key_state() -> None:
        if not (_hk_active and user_id is not None):
            return
        try:
            if bool(getattr(engine, "preferred_token_refused", False)):
                _hf_ledger.retire_user_home_key(user_id)
            elif getattr(engine, "pinned_space", None):
                _hf_ledger.update_home_key_pinned_space(user_id, str(engine.pinned_space))
        except Exception:
            pass

    try:
        _synth_sig = _inspect.signature(engine.synthesize)
        _accepts_var_kw = any(
            p.kind == _inspect.Parameter.VAR_KEYWORD for p in _synth_sig.parameters.values()
        )
        _accepts_allow_fb = _accepts_var_kw or ("allow_fallback" in _synth_sig.parameters)
        _accepts_tier = _accepts_var_kw or ("tier" in _synth_sig.parameters)
        _accepts_session = _accepts_var_kw or ("session_mode" in _synth_sig.parameters)
        _accepts_pin_override = _accepts_var_kw or ("pin_space_override" in _synth_sig.parameters)
        _accepts_route = _accepts_var_kw or ("route" in _synth_sig.parameters)
    except Exception:
        _accepts_var_kw = True
        _accepts_allow_fb = True
        _accepts_tier = True
        _accepts_session = True
        _accepts_pin_override = True
        _accepts_route = True

    _dp_kwargs: dict = {}
    if (tier != "free" or _is_gpu_route) and _accepts_tier:
        _dp_kwargs["tier"] = tier
    if _accepts_allow_fb:
        # Part 2 (#1): Edge/persona fallback is unconditionally forbidden on clone paths.
        _dp_kwargs["allow_fallback"] = False
    if abort_event is not None and _accepts_var_kw:
        _dp_kwargs["abort_event"] = abort_event
    if _is_gpu_route and _accepts_route:
        _dp_kwargs["route"] = "gpu"
        if gpu_route_ctx is not None and _accepts_var_kw:
            _dp_kwargs["gpu_route_ctx"] = gpu_route_ctx
            if callable(gpu_route_ctx.get("cancel_check")):
                _dp_kwargs["gpu_cancel_check"] = gpu_route_ctx["cancel_check"]

    _vox_aborted_cls = getattr(_vx_mod, "VoxCPMAbortedError", None)

    def _check_abort_or_terminal(slice_idx: int, total_slices: int) -> None:
        if abort_event is not None and abort_event.is_set():
            logger.warning(
                "clone_worker_aborted job=%s reason=abort_event db_status=unknown slice=%d/%d",
                job_id,
                slice_idx,
                total_slices,
            )
            raise _CloneJobAbortedError(
                "abort_event",
                db_status=None,
                slice_idx=slice_idx,
                slices_total=total_slices,
            )
        if callable(terminal_status_check):
            term_st = terminal_status_check()
            if term_st:
                logger.warning(
                    "clone_worker_aborted job=%s reason=db_terminal db_status=%s slice=%d/%d",
                    job_id,
                    term_st,
                    slice_idx,
                    total_slices,
                )
                raise _CloneJobAbortedError(
                    "db_terminal",
                    db_status=str(term_st),
                    slice_idx=slice_idx,
                    slices_total=total_slices,
                )

    def _is_abort_exc(exc: BaseException) -> bool:
        if isinstance(exc, _CloneJobAbortedError):
            return True
        if _vox_aborted_cls is not None and isinstance(exc, _vox_aborted_cls):
            return True
        return False

    def _call_unit_with_bounded_retry(
        call_kw: dict[str, Any], *, req_gate_s: float | None = None
    ) -> Any:
        # Trap #3: GPU errors bypass the HF-token-solvency bounded retry.
        if _is_gpu_route:
            return engine.synthesize(**call_kw)
        try:
            res = engine.synthesize(**call_kw)
            _sync_home_key_state()
            return res
        except Exception as exc:
            _sync_home_key_state()
            if _is_abort_exc(exc):
                raise
            if checkpoint_progress is not None:
                checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)
            if (
                isinstance(exc, (VoxCPMQuotaExhaustedError, FileNotFoundError, ValueError, TypeError))
                or is_voxcpm_capacity_or_congestion_error(exc)
            ):
                raise
            if not getattr(engine, "hf_tokens", None):
                raise
            try:
                _has_solvent = (
                    has_solvent_voxcpm_tokens(engine, gate_s=req_gate_s)
                    if req_gate_s is not None
                    else has_solvent_voxcpm_tokens(engine)
                )
            except TypeError:
                _has_solvent = has_solvent_voxcpm_tokens(engine)
            if not _has_solvent:
                raise
            backoff_s = float(getattr(_vx_mod, "TRANSIENT_RETRY_BACKOFF_SECONDS", 5.0) or 0.0)
            if backoff_s > 0:
                if abort_event is not None:
                    if abort_event.wait(timeout=backoff_s):
                        raise _CloneJobAbortedError("abort_event")
                else:
                    time.sleep(backoff_s)
            try:
                res_retry = engine.synthesize(**call_kw)
                return res_retry
            finally:
                _sync_home_key_state()

    def _maybe_retry_duration_bloated_unit(
        unit_label: str,
        unit_text: str,
        unit_wav: Path,
        unit_kw: dict[str, Any],
    ) -> None:
        """Part 5 (B3): >=80-char unit rendering slower than 4.5 chars/s logs a warning
        and retries once (zero API cost; telemetry only beyond that)."""
        chars_n = len((unit_text or "").strip())
        if chars_n < DURATION_BLOAT_MIN_UNIT_CHARS or not unit_wav.is_file():
            return
        dur_s = _probe_wav_duration_float(unit_wav)
        bloat_rate = _unit_duration_bloat_rate(unit_text, dur_s)
        if bloat_rate is None:
            return
        logger.warning(
            "VoxCPM duration bloat detected on %s for job %s "
            "(chars=%d, duration=%.2fs, rate=%.2f chars/s < %.1f); retrying unit once",
            unit_label,
            job_id,
            chars_n,
            dur_s,
            bloat_rate,
            DURATION_BLOAT_MIN_CHARS_PER_SEC,
        )
        backup_wav = unit_wav.parent / f"{unit_wav.name}.pre_bloat_retry.bak"
        try:
            shutil.copy2(unit_wav, backup_wav)
        except Exception:
            backup_wav = None
        try:
            engine.synthesize(**unit_kw)
        except (_gpu_mod.GpuUnavailableError, _gpu_mod.GpuJobError):
            if backup_wav is not None and backup_wav.is_file():
                try:
                    shutil.copy2(backup_wav, unit_wav)
                except Exception:
                    pass
            raise
        except Exception as exc_bloat:
            if backup_wav is not None and backup_wav.is_file():
                try:
                    shutil.copy2(backup_wav, unit_wav)
                except Exception:
                    pass
            logger.warning(
                "VoxCPM duration-bloat retry failed on %s for job %s (%s); keeping existing output",
                unit_label,
                job_id,
                exc_bloat,
            )
            return
        finally:
            if backup_wav is not None:
                backup_wav.unlink(missing_ok=True)

        if unit_wav.is_file():
            dur_after = _probe_wav_duration_float(unit_wav)
            rate_after = _unit_duration_bloat_rate(unit_text, dur_after)
            if rate_after is not None:
                logger.warning(
                    "VoxCPM duration bloat persisted after 1 retry on %s for job %s "
                    "(chars=%d, duration=%.2fs, rate=%.2f chars/s < %.1f); keeping output (telemetry only)",
                    unit_label,
                    job_id,
                    chars_n,
                    dur_after,
                    rate_after,
                    DURATION_BLOAT_MIN_CHARS_PER_SEC,
                )

    norm_gender = str(gender_preset or "").strip().lower()
    is_gender_flip = norm_gender in ("m2f", "f2m")
    is_custom_clone = bool(reference_wav is not None and not preset_voice)
    _ref_only_global = _vx_mod.is_voxcpm_reference_only_mode_enabled()
    manifest: dict[str, Any] = {}
    if checkpoint_dir is not None and (checkpoint_dir / "manifest.json").is_file():
        try:
            manifest = json.loads((checkpoint_dir / "manifest.json").read_text(encoding="utf-8"))
        except Exception:
            manifest = {}

    _engine_pin_eligible = (
        getattr(engine, "token_bind_index", None) is None
        and bool(getattr(engine, "pin_space_enabled", True))
    )
    # D6 / trap #5: GPU route forces slice mode ON regardless of clone_session_slices_enabled;
    # a job resuming an already-checkpointed session manifest also stays in slice mode.
    use_session_mode = bool(
        _is_gpu_route
        or (
            (is_clone_session_slices_enabled() or manifest.get("session_mode") is True)
            and _engine_pin_eligible
        )
    )

    if manifest.get("pinned_space") and getattr(engine, "pinned_space", None) is None:
        try:
            engine.pinned_space = str(manifest["pinned_space"])
        except Exception:
            pass
    if manifest.get("space_family_switched"):
        try:
            engine.space_family_switched = True
        except Exception:
            pass

    active_ref_wav = Path(reference_wav) if reference_wav is not None else None
    active_ref_secs = float(reference_seconds or 0.0)
    ref_prosody: _cp.ProsodyStats | None = None
    if is_custom_clone or _ref_only_global:
        reference_transcript = ""

    ckpt_ref_file = (checkpoint_dir / "active_ref.wav") if checkpoint_dir is not None else None
    if ckpt_ref_file is not None and ckpt_ref_file.is_file() and ckpt_ref_file.stat().st_size > 0:
        active_ref_wav = ckpt_ref_file
        active_ref_secs = float(manifest.get("active_ref_secs") or active_ref_secs or 0.0)
        if (
            not is_custom_clone
            and not _ref_only_global
            and not reference_transcript
            and manifest.get("reference_transcript")
        ):
            reference_transcript = str(manifest["reference_transcript"])
        if is_custom_clone and not is_gender_flip and not control_instruction:
            control_instruction = DEFAULT_CLONE_FIDELITY_CONTROL
        if not use_session_mode:
            ref_prosody = _cp.measure_prosody(active_ref_wav, text=reference_transcript)
    elif is_custom_clone and active_ref_wav is not None and active_ref_wav.is_file():
        active_ref_wav, sliced_secs, ref_prosody = _cp.select_steady_reference_slice(
            active_ref_wav,
            output_wav.parent,
            target_sec=_cp.REFERENCE_SLICE_SECONDS,
        )
        if sliced_secs > 0:
            active_ref_secs = sliced_secs
        elif active_ref_secs <= 0:
            active_ref_secs = ref_prosody.duration_sec

        # Part 5 (B4): custom uploads switch to reference-only mode (use_prompt_text=False);
        # stop calling transcribe_reference_slice_checked (saves 1 Gemini call/job).
        reference_transcript = ""
        if not is_gender_flip and not control_instruction:
            control_instruction = DEFAULT_CLONE_FIDELITY_CONTROL
    elif (not use_session_mode) and active_ref_wav is not None and active_ref_wav.is_file():
        ref_prosody = _cp.measure_prosody(active_ref_wav, text=reference_transcript)

    effective_ref_arg = active_ref_wav if active_ref_wav is not None else reference_wav

    # Locked-timbre clones (ref + ref_transcript) ignore control_instruction;
    # avoid subtracting phantom control tokens from chunk capacity.
    effective_planning_control = (
        "" if (effective_ref_arg and reference_transcript) else (control_instruction or "")
    )

    if use_session_mode:
        from app.services.speed import resolve_speed_tempo

        if (
            manifest.get("text") == text
            and manifest.get("session_mode") is True
            and isinstance(manifest.get("session_slices"), list)
            and len(manifest["session_slices"]) >= 1
        ):
            slices = [str(s) for s in manifest["session_slices"]]
            session_fallback_used = bool(manifest.get("session_fallback_used", False))
            saved_slice_status: dict[int, dict[str, Any]] = {
                int(item["index"]): dict(item)
                for item in (manifest.get("slice_status") or [])
                if isinstance(item, dict) and "index" in item
            }
        else:
            slices = plan_session_slices(text)
            session_fallback_used = False
            saved_slice_status = {}

        slice_status_map: dict[int, dict[str, Any]] = dict(saved_slice_status)
        if _is_gpu_route and getattr(engine, "gpu_slice_call_cap", None) is None:
            try:
                _prior_gpu_calls_cap = max(
                    0, int((gpu_route_ctx or {}).get("cum_gpu_calls") or 0)
                )
                engine.gpu_slice_call_cap = max(
                    0, _gpu_mod.slice_call_cap(len(slices)) - _prior_gpu_calls_cap
                )
            except Exception:
                pass

        def _rem_session_gpu_s(done_slices: int) -> float:
            rem_sl = slices[max(0, int(done_slices)) :]
            if not rem_sl:
                return 0.0
            raw_sum = sum(_hf_ledger.session_call_gate_s(len(s)) for s in rem_sl)
            return round(raw_sum * _hf_ledger.PRE_JOB_SAFETY_MULTIPLIER, 2)

        def _persist_session_checkpoint(done_slices: int) -> None:
            if checkpoint_dir is None:
                return
            try:
                checkpoint_dir.mkdir(parents=True, exist_ok=True)
                if (
                    active_ref_wav is not None
                    and active_ref_wav.is_file()
                    and ckpt_ref_file is not None
                    and active_ref_wav.resolve() != ckpt_ref_file.resolve()
                ):
                    shutil.copy2(active_ref_wav, ckpt_ref_file)
                ordered_status = [
                    slice_status_map.get(
                        i,
                        {"index": i, "completed": False, "fell_back": False, "sub_chunks": []},
                    )
                    for i in range(1, len(slices) + 1)
                ]
                payload = {
                    "job_id": job_id,
                    "text": text,
                    "session_mode": True,
                    "session_slices": slices,
                    "slice_status": ordered_status,
                    "completed_units": int(done_slices),
                    "total_units": max(1, len(slices)),
                    "session_fallback_used": bool(session_fallback_used),
                    "pinned_space": getattr(engine, "pinned_space", None),
                    "space_family_switched": bool(getattr(engine, "space_family_switched", False)),
                    "reference_transcript": reference_transcript,
                    "active_ref_secs": round(float(active_ref_secs or 0.0), 3),
                }
                (checkpoint_dir / "manifest.json").write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )
            except Exception as ck_exc:
                logger.debug("Could not persist session clone checkpoint for %s: %s", job_id, ck_exc)

        extra_prompt_kw_sess: dict[str, Any] = {}
        if is_custom_clone or _ref_only_global:
            if not is_gender_flip:
                extra_prompt_kw_sess["prompt_text"] = ""
        elif reference_transcript:
            extra_prompt_kw_sess["prompt_text"] = reference_transcript

        if checkpoint_progress is not None:
            checkpoint_progress["completed_units"] = 0
            checkpoint_progress["total_units"] = max(1, len(slices))
            checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)
            checkpoint_progress["session_fallback_used"] = bool(session_fallback_used)
            checkpoint_progress["remaining_gpu_s"] = _rem_session_gpu_s(0)

        logger.info(
            "Voice clone session-slice synthesis: job=%s slices=%d", job_id, len(slices)
        )

        assembled_parts: list[Path] = []
        assembled_texts: list[str] = []
        corr_dir_sess = output_wav.parent / f"{output_wav.stem}_prosody_corr"
        stitched_wav_sess = output_wav.parent / f"{output_wav.stem}.stitched_raw.wav"
        completed_slices = 0
        consec_fallback_slices = 0
        _cur_engine_origin = "gpu" if _is_gpu_route else "hf"
        _manifest_had_gpu_reroute = bool((manifest or {}).get("gpu_rerouted"))
        _prior_restored_slices = 0

        try:
            for idx, slice_text in enumerate(slices, 1):
                _check_abort_or_terminal(idx, len(slices))
                saved_st = saved_slice_status.get(idx)
                if checkpoint_dir is not None:
                    ckpt_slice_file = checkpoint_dir / f"slice{idx:02d}.wav"
                    if (
                        (saved_st is not None and saved_st.get("completed") and not saved_st.get("fell_back"))
                        or (saved_st is None and ckpt_slice_file.is_file() and ckpt_slice_file.stat().st_size > 0)
                    ) and ckpt_slice_file.is_file() and ckpt_slice_file.stat().st_size > 0:
                        part_s = output_wav.parent / f"{output_wav.stem}.slice{idx:02d}.wav"
                        shutil.copy2(ckpt_slice_file, part_s)
                        assembled_parts.append(part_s)
                        assembled_texts.append(slice_text)
                        _restored_origin = (
                            saved_st.get("engine_origin")
                            if isinstance(saved_st, dict) and saved_st.get("engine_origin")
                            else ("gpu" if _manifest_had_gpu_reroute else None)
                        )
                        slice_status_map[idx] = {
                            "index": idx,
                            "completed": True,
                            "fell_back": False,
                            "sub_chunks": [],
                            **({"engine_origin": _restored_origin} if _restored_origin else {}),
                        }
                        _prior_restored_slices += 1
                        completed_slices = idx
                        if checkpoint_progress is not None:
                            checkpoint_progress["completed_units"] = idx
                            checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)
                            checkpoint_progress["session_fallback_used"] = bool(session_fallback_used)
                            checkpoint_progress["remaining_gpu_s"] = _rem_session_gpu_s(idx)
                        logger.info(
                            "Reused checkpointed session slice %d/%d for voice job %s without re-synthesis",
                            idx,
                            len(slices),
                            job_id,
                        )
                        continue

                    if saved_st is not None and saved_st.get("completed") and saved_st.get("fell_back"):
                        sub_list = [str(x) for x in (saved_st.get("sub_chunks") or [])]
                        ckpt_fb_files = [
                            checkpoint_dir / f"slice{idx:02d}_fb{fb_i:02d}.wav"
                            for fb_i in range(1, len(sub_list) + 1)
                        ]
                        if sub_list and all(f.is_file() and f.stat().st_size > 0 for f in ckpt_fb_files):
                            for fb_i, (ckpt_fb, sub_txt) in enumerate(zip(ckpt_fb_files, sub_list), 1):
                                part_fb = output_wav.parent / f"{output_wav.stem}.slice{idx:02d}.fb{fb_i:02d}.wav"
                                shutil.copy2(ckpt_fb, part_fb)
                                assembled_parts.append(part_fb)
                                assembled_texts.append(sub_txt)
                            session_fallback_used = True
                            slice_status_map[idx] = dict(saved_st)
                            completed_slices = idx
                            if checkpoint_progress is not None:
                                checkpoint_progress["completed_units"] = idx
                                checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)
                                checkpoint_progress["session_fallback_used"] = True
                                checkpoint_progress["remaining_gpu_s"] = _rem_session_gpu_s(idx)
                            logger.info(
                                "Reused checkpointed fallback sub-chunks for session slice %d/%d on voice job %s",
                                idx,
                                len(slices),
                                job_id,
                            )
                            continue

                part_s = output_wav.parent / f"{output_wav.stem}.slice{idx:02d}.wav"
                _pre_q_ref = int(getattr(engine, "quota_refusals", 0) or 0)
                _pre_ref_wall = float(getattr(engine, "refusal_wall_s", 0.0) or 0.0)
                slice_gate_s = (
                    None
                    if _is_gpu_route
                    else _hf_ledger.effective_session_admission_gate_s(
                        len(slice_text), getattr(engine, "pinned_space", None)
                    )
                )
                sess_kw: dict[str, Any] = {
                    "text": slice_text,
                    "output_wav": part_s,
                    "reference_wav": effective_ref_arg,
                    "control_instruction": control_instruction,
                    "preset_voice": preset_voice,
                    "speed": speed,
                    "progress_cb": progress_cb,
                    "skip_mastering": True,
                    **extra_prompt_kw_sess,
                    **_dp_kwargs,
                    **({"session_mode": True} if _accepts_session else {}),
                    **({"gpu_slice_ordinal": idx} if (_is_gpu_route and _accepts_var_kw) else {}),
                }
                try:
                    _call_unit_with_bounded_retry(sess_kw, req_gate_s=slice_gate_s)
                    _can_opt_regen = (
                        (
                            getattr(engine, "gpu_slice_call_cap", None) is None
                            or int(getattr(engine, "gpu_slice_calls_made", 0) or 0)
                            < int(engine.gpu_slice_call_cap)
                        )
                        if _is_gpu_route
                        else _allow_optional_regen
                    )
                    if _can_opt_regen and is_wav_edge_clipped(part_s):
                        logger.warning(
                            "VoxCPM session slice %d/%d clipped at edge for job %s; regenerating once",
                            idx,
                            len(slices),
                            job_id,
                        )
                        try:
                            engine.synthesize(**sess_kw)
                        except (_gpu_mod.GpuUnavailableError, _gpu_mod.GpuJobError):
                            raise
                        except Exception as e_regen:
                            logger.warning(
                                "VoxCPM session slice %d retry failed (%s); keeping existing slice",
                                idx,
                                e_regen,
                            )
                    _maybe_retry_duration_bloated_unit(
                        f"session slice {idx}/{len(slices)}",
                        slice_text,
                        part_s,
                        sess_kw,
                    )
                    if checkpoint_dir is not None and part_s.is_file():
                        try:
                            checkpoint_dir.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(part_s, checkpoint_dir / f"slice{idx:02d}.wav")
                        except Exception:
                            pass
                    slice_status_map[idx] = {
                        "index": idx,
                        "completed": True,
                        "fell_back": False,
                        "sub_chunks": [],
                        "engine_origin": _cur_engine_origin,
                    }
                    assembled_parts.append(part_s)
                    assembled_texts.append(slice_text)
                    consec_fallback_slices = 0
                except Exception as exc_sess:
                    part_s.unlink(missing_ok=True)
                    if _is_abort_exc(exc_sess):
                        if not isinstance(exc_sess, _CloneJobAbortedError):
                            logger.warning(
                                "clone_worker_aborted job=%s reason=%s db_status=unknown slice=%d/%d",
                                job_id,
                                getattr(exc_sess, "reason", "abort_event"),
                                idx,
                                len(slices),
                            )
                            raise _CloneJobAbortedError(
                                getattr(exc_sess, "reason", "abort_event"),
                                slice_idx=idx,
                                slices_total=len(slices),
                            ) from None
                        raise
                    # Trap #4: disable <=385-char legacy-chunk slice fallback on the GPU route
                    # so a failing endpoint never amplifies billing; go straight to re-route.
                    if _is_gpu_route or isinstance(
                        exc_sess, (_gpu_mod.GpuUnavailableError, _gpu_mod.GpuJobError)
                    ):
                        _persist_session_checkpoint(completed_slices)
                        if checkpoint_progress is not None:
                            checkpoint_progress["completed_units"] = completed_slices
                            checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)
                            checkpoint_progress["session_fallback_used"] = bool(session_fallback_used)
                            checkpoint_progress["remaining_gpu_s"] = _rem_session_gpu_s(completed_slices)
                        raise
                    logger.warning(
                        "Session slice %d/%d exhausted retries for job %s (%s); "
                        "re-synthesizing slice via <=385-char legacy /generate chunks",
                        idx,
                        len(slices),
                        job_id,
                        exc_sess,
                    )
                    fb_chunks = plan_text_chunks(
                        slice_text,
                        reference_transcript=reference_transcript,
                        control_instruction=effective_planning_control,
                        reference_seconds=active_ref_secs,
                        max_chunk_chars=385,
                    )
                    fb_parts_for_slice: list[Path] = []
                    try:
                        for fb_i, fb_txt in enumerate(fb_chunks, 1):
                            _check_abort_or_terminal(idx, len(slices))
                            part_fb = output_wav.parent / f"{output_wav.stem}.slice{idx:02d}.fb{fb_i:02d}.wav"
                            fb_kw: dict[str, Any] = {
                                "text": fb_txt,
                                "output_wav": part_fb,
                                "reference_wav": effective_ref_arg,
                                "control_instruction": control_instruction,
                                "preset_voice": preset_voice,
                                "speed": speed,
                                "progress_cb": progress_cb,
                                "skip_mastering": True,
                                **extra_prompt_kw_sess,
                                **_dp_kwargs,
                                **({"session_mode": False} if _accepts_session else {}),
                                **({"pin_space_override": False} if _accepts_pin_override else {}),
                            }
                            _call_unit_with_bounded_retry(fb_kw)
                            if _allow_optional_regen and is_wav_edge_clipped(part_fb):
                                try:
                                    engine.synthesize(**fb_kw)
                                except Exception:
                                    pass
                            _maybe_retry_duration_bloated_unit(
                                f"session slice {idx}/{len(slices)} fallback chunk {fb_i}/{len(fb_chunks)}",
                                fb_txt,
                                part_fb,
                                fb_kw,
                            )
                            fb_parts_for_slice.append(part_fb)
                    except Exception as exc_fb:
                        for p_tmp in fb_parts_for_slice:
                            p_tmp.unlink(missing_ok=True)
                        if _is_abort_exc(exc_fb):
                            if not isinstance(exc_fb, _CloneJobAbortedError):
                                logger.warning(
                                    "clone_worker_aborted job=%s reason=%s db_status=unknown slice=%d/%d",
                                    job_id,
                                    getattr(exc_fb, "reason", "abort_event"),
                                    idx,
                                    len(slices),
                                )
                                raise _CloneJobAbortedError(
                                    getattr(exc_fb, "reason", "abort_event"),
                                    slice_idx=idx,
                                    slices_total=len(slices),
                                ) from None
                            raise
                        _persist_session_checkpoint(completed_slices)
                        if checkpoint_progress is not None:
                            checkpoint_progress["completed_units"] = completed_slices
                            checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)
                            checkpoint_progress["session_fallback_used"] = bool(session_fallback_used)
                            checkpoint_progress["remaining_gpu_s"] = _rem_session_gpu_s(completed_slices)
                        raise

                    session_fallback_used = True

                    if checkpoint_dir is not None:
                        try:
                            checkpoint_dir.mkdir(parents=True, exist_ok=True)
                            for fb_i, p_fb in enumerate(fb_parts_for_slice, 1):
                                if p_fb.is_file():
                                    shutil.copy2(p_fb, checkpoint_dir / f"slice{idx:02d}_fb{fb_i:02d}.wav")
                        except Exception:
                            pass
                    slice_status_map[idx] = {
                        "index": idx,
                        "completed": True,
                        "fell_back": True,
                        "sub_chunks": list(fb_chunks),
                        "engine_origin": _cur_engine_origin,
                    }
                    consec_fallback_slices += 1
                    assembled_parts.extend(fb_parts_for_slice)
                    assembled_texts.extend(fb_chunks)

                completed_slices = idx
                _persist_session_checkpoint(completed_slices)
                if callable(progress_heartbeat):
                    try:
                        progress_heartbeat()
                    except Exception:
                        pass
                if checkpoint_progress is not None:
                    checkpoint_progress["completed_units"] = idx
                    checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)
                    checkpoint_progress["session_fallback_used"] = bool(session_fallback_used)
                    checkpoint_progress["remaining_gpu_s"] = _rem_session_gpu_s(idx)

                # Phase C1 Trigger 2 (F3): runtime HF degradation streak -> checkpoint &
                # signal Paid worker to re-escalate remaining slices onto RunPod GPU.
                if (
                    allow_hf_gpu_reescalation
                    and (not _is_gpu_route)
                    and str(tier or "free").strip().lower() == "paid"
                    and idx < len(slices)
                ):
                    _delta_q_ref = int(getattr(engine, "quota_refusals", 0) or 0) - _pre_q_ref
                    _delta_ref_wall = (
                        float(getattr(engine, "refusal_wall_s", 0.0) or 0.0) - _pre_ref_wall
                    )
                    if consec_fallback_slices >= 2:
                        raise _CloneEscalateToGpuSignal(
                            "fallback_streak",
                            completed_slices=idx,
                            total_slices=len(slices),
                        )
                    if _delta_q_ref >= 8:
                        raise _CloneEscalateToGpuSignal(
                            "quota_refusal_spike",
                            completed_slices=idx,
                            total_slices=len(slices),
                        )
                    if _delta_ref_wall >= 45.0:
                        raise _CloneEscalateToGpuSignal(
                            "refusal_wall_spike",
                            completed_slices=idx,
                            total_slices=len(slices),
                        )

            _check_abort_or_terminal(len(slices), len(slices))
            pinned_sp_str = str(getattr(engine, "pinned_space", None) or "none")
            space_fam_switched = bool(getattr(engine, "space_family_switched", False))
            speed_tempo = resolve_speed_tempo(speed)
            _slice_origins = {
                str(st_item.get("engine_origin"))
                for st_item in slice_status_map.values()
                if isinstance(st_item, dict) and st_item.get("engine_origin")
            }
            engine_switched = (
                len(_slice_origins) > 1
                or (
                    _manifest_had_gpu_reroute
                    and (not _is_gpu_route)
                    and _prior_restored_slices > 0
                )
                or bool((gpu_route_ctx or {}).get("engine_switched"))
            )

            if not (session_fallback_used or engine_switched):
                # Part 5: NO slice fell back -> SKIP Phase 2 prosody pass entirely (mastering only).
                if len(assembled_parts) == 1:
                    master_voxcpm_audio(
                        assembled_parts[0],
                        output_wav,
                        speed=speed,
                        preset_voice=preset_voice,
                    )
                else:
                    b_specs = _cp.classify_chunk_boundaries(
                        text, assembled_texts, speed_tempo=speed_tempo
                    )
                    slice_pauses = [b.pause_sec for b in b_specs]
                    try:
                        concat_wav_files(
                            assembled_parts,
                            stitched_wav_sess,
                            boundary_pause_sec=_cp.CLONE_BOUNDARY_PAUSE_SEC,
                            boundary_pauses_sec=slice_pauses,
                        )
                    except TypeError as te:
                        if (
                            "boundary_pause" not in str(te)
                            and "unexpected keyword" not in str(te)
                            and "positional" not in str(te)
                        ):
                            raise
                        concat_wav_files(assembled_parts, stitched_wav_sess)
                    master_voxcpm_audio(
                        stitched_wav_sess,
                        output_wav,
                        speed=speed,
                        preset_voice=preset_voice,
                    )

                logger.info(
                    "clone_prosody_summary job=%s chunks=%d retries_used=%d corrections=%d "
                    "desag_corrections=%d tilt_eq_corrections=%d "
                    "envelope_corrections=%d edge_fallbacks=%d anchor_source=%s f0_anchor_hz=%s "
                    "f0_hz=%s syl_rate=%s boundary_steps=%s space_family_switched=%s "
                    "session_mode=%s session_slices=%d session_fallback_used=%s pinned_space=%s "
                    "space_timeouts=%s quota_refusals=%d refusal_wall_s=%.2f ceiling_skips=%d max_fit_jumps=%d "
                    "sub_gate_skips=%d adm_gates_s=%s observed_doors_s=%s refused_tokens=%d refusals_by_space=%s "
                    "refusal_drift_deltas_s=%s truth_skip_debits=%d",
                    job_id,
                    len(assembled_parts),
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    "skipped",
                    None,
                    [],
                    [],
                    [],
                    space_fam_switched,
                    True,
                    len(slices),
                    False,
                    pinned_sp_str,
                    dict(getattr(engine, "space_timeouts", None) or {}),
                    int(getattr(engine, "quota_refusals", 0) or 0),
                    float(getattr(engine, "refusal_wall_s", 0.0) or 0.0),
                    int(getattr(engine, "ceiling_skips", 0) or 0),
                    int(getattr(engine, "max_fit_jumps", 0) or 0),
                    int(getattr(engine, "sub_gate_skips", 0) or 0),
                    list(getattr(engine, "adm_gates_s", None) or []),
                    list(getattr(engine, "observed_doors_s", None) or []),
                    int(getattr(engine, "refused_tokens", 0) or 0),
                    dict(getattr(engine, "refusals_by_space", None) or {}),
                    list(getattr(engine, "refusal_drift_deltas_s", None) or []),
                    int(getattr(engine, "truth_skip_debits", 0) or 0),
                )
            else:
                # Part 5: ANY slice fell back -> run prosody pass over assembled audio as legacy path does today.
                if ref_prosody is None and active_ref_wav is not None and active_ref_wav.is_file():
                    ref_prosody = _cp.measure_prosody(active_ref_wav, text=reference_transcript)
                sess_analyses = [
                    _cp.analyze_chunk_prosody(p_item, text=t_item)
                    for p_item, t_item in zip(assembled_parts, assembled_texts)
                ]
                prosody_res = _cp.run_post_loop_prosody_pass(
                    assembled_parts,
                    assembled_texts,
                    full_text=text,
                    out_dir=corr_dir_sess,
                    ref_prosody=ref_prosody,
                    is_custom_clone=is_custom_clone,
                    is_gender_flip=is_gender_flip,
                    preset_voice=preset_voice,
                    speed_tempo=speed_tempo,
                    cached_analyses=sess_analyses,
                    space_family_switched=space_fam_switched,
                )
                try:
                    concat_wav_files(
                        prosody_res.corrected_parts,
                        stitched_wav_sess,
                        boundary_pause_sec=_cp.CLONE_BOUNDARY_PAUSE_SEC,
                        boundary_pauses_sec=prosody_res.pauses_sec,
                    )
                except TypeError as te:
                    if (
                        "boundary_pause" not in str(te)
                        and "unexpected keyword" not in str(te)
                        and "positional" not in str(te)
                    ):
                        raise
                    concat_wav_files(prosody_res.corrected_parts, stitched_wav_sess)

                master_voxcpm_audio(
                    stitched_wav_sess,
                    output_wav,
                    speed=speed,
                    preset_voice=preset_voice,
                )
                post_f0_log = [st.f0_median_hz for st in prosody_res.post_stats]
                post_rate_log = [st.syllable_rate for st in prosody_res.post_stats]
                logger.info(
                    "clone_prosody_summary job=%s chunks=%d retries_used=%d corrections=%d "
                    "desag_corrections=%d tilt_eq_corrections=%d "
                    "envelope_corrections=%d edge_fallbacks=%d anchor_source=%s f0_anchor_hz=%s "
                    "f0_hz=%s syl_rate=%s boundary_steps=%s space_family_switched=%s "
                    "session_mode=%s session_slices=%d session_fallback_used=%s pinned_space=%s "
                    "space_timeouts=%s quota_refusals=%d refusal_wall_s=%.2f ceiling_skips=%d max_fit_jumps=%d "
                    "sub_gate_skips=%d adm_gates_s=%s observed_doors_s=%s refused_tokens=%d refusals_by_space=%s "
                    "refusal_drift_deltas_s=%s truth_skip_debits=%d",
                    job_id,
                    len(assembled_parts),
                    0,
                    prosody_res.corrections_applied,
                    prosody_res.desag_corrections,
                    prosody_res.tilt_eq_corrections,
                    prosody_res.envelope_corrections,
                    prosody_res.edge_fallbacks,
                    prosody_res.anchor.anchor_source,
                    prosody_res.anchor.f0_anchor_hz,
                    post_f0_log,
                    post_rate_log,
                    prosody_res.boundary_steps,
                    prosody_res.space_family_switched,
                    True,
                    len(slices),
                    bool(session_fallback_used),
                    pinned_sp_str,
                    dict(getattr(engine, "space_timeouts", None) or {}),
                    int(getattr(engine, "quota_refusals", 0) or 0),
                    float(getattr(engine, "refusal_wall_s", 0.0) or 0.0),
                    int(getattr(engine, "ceiling_skips", 0) or 0),
                    int(getattr(engine, "max_fit_jumps", 0) or 0),
                    int(getattr(engine, "sub_gate_skips", 0) or 0),
                    list(getattr(engine, "adm_gates_s", None) or []),
                    list(getattr(engine, "observed_doors_s", None) or []),
                    int(getattr(engine, "refused_tokens", 0) or 0),
                    dict(getattr(engine, "refusals_by_space", None) or {}),
                    list(getattr(engine, "refusal_drift_deltas_s", None) or []),
                    int(getattr(engine, "truth_skip_debits", 0) or 0),
                )
        finally:
            stitched_wav_sess.unlink(missing_ok=True)
            shutil.rmtree(corr_dir_sess, ignore_errors=True)
            for p_clean in assembled_parts:
                try:
                    p_clean.unlink(missing_ok=True)
                except Exception:
                    pass
        return output_wav
    if (
        manifest.get("text") == text
        and isinstance(manifest.get("chunks"), list)
        and len(manifest["chunks"]) >= 1
    ):
        chunks = [str(c) for c in manifest["chunks"]]
    else:
        chunks = plan_text_chunks(
            text,
            reference_transcript=reference_transcript,
            control_instruction=effective_planning_control,
            reference_seconds=active_ref_secs,
        )

    def _persist_checkpoint(done_units: int) -> None:
        if checkpoint_dir is None:
            return
        try:
            checkpoint_dir.mkdir(parents=True, exist_ok=True)
            if (
                active_ref_wav is not None
                and active_ref_wav.is_file()
                and ckpt_ref_file is not None
                and active_ref_wav.resolve() != ckpt_ref_file.resolve()
            ):
                shutil.copy2(active_ref_wav, ckpt_ref_file)
            payload = {
                "job_id": job_id,
                "text": text,
                "chunks": chunks,
                "completed_units": int(done_units),
                "total_units": max(1, len(chunks)),
                "pinned_space": getattr(engine, "pinned_space", None),
                "space_family_switched": bool(getattr(engine, "space_family_switched", False)),
                "reference_transcript": reference_transcript,
                "active_ref_secs": round(float(active_ref_secs or 0.0), 3),
            }
            (checkpoint_dir / "manifest.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        except Exception as ck_exc:
            logger.debug("Could not persist standalone clone checkpoint for %s: %s", job_id, ck_exc)

    if checkpoint_progress is not None:
        checkpoint_progress["completed_units"] = 0
        checkpoint_progress["total_units"] = max(1, len(chunks))
        checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)

    extra_prompt_kw: dict = {}
    if is_custom_clone or _ref_only_global:
        if not is_gender_flip:
            extra_prompt_kw["prompt_text"] = ""
    elif reference_transcript:
        extra_prompt_kw["prompt_text"] = reference_transcript

    if len(chunks) <= 1:
        _check_abort_or_terminal(1, 1)
        single_kw = {
            "text": text,
            "output_wav": output_wav,
            "reference_wav": effective_ref_arg,
            "control_instruction": control_instruction,
            "preset_voice": preset_voice,
            "speed": speed,
            "progress_cb": progress_cb,
            **extra_prompt_kw,
            **_dp_kwargs,
        }
        try:
            _call_unit_with_bounded_retry(single_kw)
        except Exception:
            _persist_checkpoint(0)
            raise
        if _allow_optional_regen and is_wav_edge_clipped(output_wav):
            logger.warning(
                "VoxCPM single-call output clipped at edge for job %s; regenerating once",
                job_id,
            )
            try:
                engine.synthesize(**single_kw)
            except Exception as e_regen:
                logger.warning(
                    "VoxCPM single-call retry failed (%s); keeping existing output",
                    e_regen,
                )
        _maybe_retry_duration_bloated_unit(
            "single-call unit 1/1",
            text,
            output_wav,
            single_kw,
        )
        if checkpoint_progress is not None:
            checkpoint_progress["completed_units"] = 1
            checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)
        _single_sp_tos = dict(getattr(engine, "space_timeouts", None) or {})
        if _single_sp_tos:
            logger.info("clone_space_timeouts job=%s space_timeouts=%s", job_id, _single_sp_tos)
        return output_wav

    logger.info(
        "Voice clone chunked synthesis: job=%s chunks=%d", job_id, len(chunks)
    )
    from app.services.speed import resolve_speed_tempo

    parts: list[Path] = []
    corr_dir = output_wav.parent / f"{output_wav.stem}_prosody_corr"
    stitched_wav = output_wav.parent / f"{output_wav.stem}.stitched_raw.wav"
    job_prosody_retries = 0
    analyses: list[_cp.ChunkProsodyAnalysis] = []
    completed_so_far = 0

    try:
        for idx, chunk in enumerate(chunks, 1):
            _check_abort_or_terminal(idx, len(chunks))
            part = output_wav.parent / f"{output_wav.stem}.chunk{idx:02d}.wav"
            ckpt_chunk_file = (
                checkpoint_dir / f"chunk{idx:02d}.wav" if checkpoint_dir is not None else None
            )
            if (
                ckpt_chunk_file is not None
                and ckpt_chunk_file.is_file()
                and ckpt_chunk_file.stat().st_size > 0
            ):
                # Part 1 (#1 & #3): checkpointed chunks are RAW (pre-rubberband),
                # so resuming re-derives the post-loop contour pass cleanly with zero double-processing.
                shutil.copy2(ckpt_chunk_file, part)
                analyses.append(_cp.analyze_chunk_prosody(part, text=chunk))
                parts.append(part)
                completed_so_far = idx
                if checkpoint_progress is not None:
                    checkpoint_progress["completed_units"] = idx
                    checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)
                logger.info(
                    "Reused checkpointed raw chunk %d/%d for voice job %s without re-synthesis",
                    idx,
                    len(chunks),
                    job_id,
                )
                continue

            chunk_kw = {
                "text": chunk,
                "output_wav": part,
                "reference_wav": effective_ref_arg,
                "control_instruction": control_instruction,
                "preset_voice": preset_voice,
                "speed": speed,
                "progress_cb": progress_cb,
                "allow_fallback": False,
                "skip_mastering": True,
                **extra_prompt_kw,
                **({"tier": tier} if (tier != "free" and _accepts_tier) else {}),
            }
            try:
                _call_unit_with_bounded_retry(chunk_kw)
            except Exception:
                _persist_checkpoint(completed_so_far)
                if checkpoint_progress is not None:
                    checkpoint_progress["completed_units"] = completed_so_far
                    checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)
                raise

            if _allow_optional_regen and is_wav_edge_clipped(part):
                logger.warning(
                    "VoxCPM segment %d/%d output clipped at edge for job %s; regenerating once",
                    idx,
                    len(chunks),
                    job_id,
                )
                try:
                    engine.synthesize(**chunk_kw)
                except Exception as e_regen:
                    logger.warning(
                        "VoxCPM segment %d retry failed (%s); keeping existing part",
                        idx,
                        e_regen,
                    )
            _maybe_retry_duration_bloated_unit(
                f"chunk {idx}/{len(chunks)}",
                chunk,
                part,
                chunk_kw,
            )

            # Part 1 (#1) + Part 4 (#3): analyze raw chunk ONCE (caching YIN contour) and
            # persist the RAW chunk in dp_refs before any rubberband pass runs.
            analyses.append(_cp.analyze_chunk_prosody(part, text=chunk))
            if ckpt_chunk_file is not None and part.is_file():
                try:
                    checkpoint_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(part, ckpt_chunk_file)
                except Exception:
                    pass
            completed_so_far = idx
            _persist_checkpoint(completed_so_far)
            if callable(progress_heartbeat):
                try:
                    progress_heartbeat()
                except Exception:
                    pass
            if checkpoint_progress is not None:
                checkpoint_progress["completed_units"] = idx
                checkpoint_progress["pinned_space"] = getattr(engine, "pinned_space", None)
            parts.append(part)

        _check_abort_or_terminal(len(chunks), len(chunks))

        # Part 6: Re-scored retry pass across raw chunks (<=2/job, <=1/chunk, Normal band >40% only),
        # ranked worst-scoring first against the global job/reference anchor.
        if _max_prosody_retries > 0 and parts:
            init_anchor = _cp.compute_global_prosody_anchor(
                analyses,
                ref_prosody=ref_prosody,
                is_custom_clone=is_custom_clone,
                is_gender_flip=is_gender_flip,
                preset_voice=preset_voice,
            )
            outlier_ranked: list[tuple[float, int]] = []
            for c_idx, ana in enumerate(analyses):
                tilt_delta = (
                    (ana.voiced_tilt_db - init_anchor.voiced_tilt_anchor_db)
                    if (init_anchor.voiced_tilt_anchor_db is not None and ana.stats.voiced_sec >= 0.15)
                    else 0.0
                )
                sag_for_score = ana.linear_sag_st if (ana.sentence_count >= 2 and ana.stats.duration_sec >= 8.0) else 0.0
                is_out, _df0, _rr = _cp.is_prosody_outlier(
                    ana.stats,
                    anchor_f0_hz=init_anchor.f0_anchor_hz,
                    anchor_rate=init_anchor.rate_anchor,
                    internal_span_st=ana.internal_span_st,
                    voiced_tilt_delta_db=tilt_delta,
                    linear_sag_st=sag_for_score,
                )
                if is_out:
                    sc = _cp.score_prosody_candidate(
                        ana.stats,
                        anchor_f0_hz=init_anchor.f0_anchor_hz,
                        anchor_rate=init_anchor.rate_anchor,
                        internal_span_st=ana.internal_span_st,
                        voiced_tilt_delta_db=tilt_delta,
                        linear_sag_st=sag_for_score,
                    )
                    outlier_ranked.append((round(sc, 6), c_idx))

            outlier_ranked.sort(key=lambda item: (-item[0], item[1]))
            for _orig_score, c_idx in outlier_ranked:
                if job_prosody_retries >= _max_prosody_retries:
                    break
                part = parts[c_idx]
                chunk_text = chunks[c_idx]
                retry_part = output_wav.parent / f"{output_wav.stem}.chunk{c_idx + 1:02d}.retry.wav"
                job_prosody_retries += 1
                try:
                    retry_kw = {
                        "text": chunk_text,
                        "output_wav": retry_part,
                        "reference_wav": effective_ref_arg,
                        "control_instruction": control_instruction,
                        "preset_voice": preset_voice,
                        "speed": speed,
                        "progress_cb": progress_cb,
                        "allow_fallback": False,
                        "skip_mastering": True,
                        **extra_prompt_kw,
                        **({"tier": tier} if (tier != "free" and _accepts_tier) else {}),
                    }
                    engine.synthesize(**retry_kw)
                    if retry_part.is_file():
                        retry_ana = _cp.analyze_chunk_prosody(retry_part, text=chunk_text)
                        orig_ana = analyses[c_idx]
                        o_tilt_d = (
                            (orig_ana.voiced_tilt_db - init_anchor.voiced_tilt_anchor_db)
                            if (init_anchor.voiced_tilt_anchor_db is not None and orig_ana.stats.voiced_sec >= 0.15)
                            else 0.0
                        )
                        r_tilt_d = (
                            (retry_ana.voiced_tilt_db - init_anchor.voiced_tilt_anchor_db)
                            if (init_anchor.voiced_tilt_anchor_db is not None and retry_ana.stats.voiced_sec >= 0.15)
                            else 0.0
                        )
                        o_sag = orig_ana.linear_sag_st if (orig_ana.sentence_count >= 2 and orig_ana.stats.duration_sec >= 8.0) else 0.0
                        r_sag = retry_ana.linear_sag_st if (retry_ana.sentence_count >= 2 and retry_ana.stats.duration_sec >= 8.0) else 0.0
                        s_orig = _cp.score_prosody_candidate(
                            orig_ana.stats,
                            anchor_f0_hz=init_anchor.f0_anchor_hz,
                            anchor_rate=init_anchor.rate_anchor,
                            internal_span_st=orig_ana.internal_span_st,
                            voiced_tilt_delta_db=o_tilt_d,
                            linear_sag_st=o_sag,
                        )
                        s_retry = _cp.score_prosody_candidate(
                            retry_ana.stats,
                            anchor_f0_hz=init_anchor.f0_anchor_hz,
                            anchor_rate=init_anchor.rate_anchor,
                            internal_span_st=retry_ana.internal_span_st,
                            voiced_tilt_delta_db=r_tilt_d,
                            linear_sag_st=r_sag,
                        )
                        if s_retry < s_orig:
                            shutil.move(str(retry_part), str(part))
                            retry_ana.wav_path = part
                            analyses[c_idx] = retry_ana
                            if checkpoint_dir is not None:
                                try:
                                    shutil.copy2(part, checkpoint_dir / f"chunk{c_idx + 1:02d}.wav")
                                except Exception:
                                    pass
                except Exception as e_prosody:
                    logger.warning(
                        "VoxCPM prosody outlier retry failed on chunk %d (%s); keeping original",
                        c_idx + 1,
                        e_prosody,
                    )
                finally:
                    retry_part.unlink(missing_ok=True)

        # Parts 1-8: ONE post-loop contour + de-sag + seam + voiced-tilt EQ + tempo pass
        speed_tempo = resolve_speed_tempo(speed)
        space_fam_switched = bool(getattr(engine, "space_family_switched", False))
        prosody_res = _cp.run_post_loop_prosody_pass(
            parts,
            chunks,
            full_text=text,
            out_dir=corr_dir,
            ref_prosody=ref_prosody,
            is_custom_clone=is_custom_clone,
            is_gender_flip=is_gender_flip,
            preset_voice=preset_voice,
            speed_tempo=speed_tempo,
            cached_analyses=analyses,
            space_family_switched=space_fam_switched,
        )

        # Stitch corrected chunks with Part 5 boundary-class adaptive pauses
        # (graceful fallback for legacy 2-arg test stubs)
        try:
            concat_wav_files(
                prosody_res.corrected_parts,
                stitched_wav,
                boundary_pause_sec=_cp.CLONE_BOUNDARY_PAUSE_SEC,
                boundary_pauses_sec=prosody_res.pauses_sec,
            )
        except TypeError as te:
            if (
                "boundary_pause" not in str(te)
                and "unexpected keyword" not in str(te)
                and "positional" not in str(te)
            ):
                raise
            concat_wav_files(prosody_res.corrected_parts, stitched_wav)

        # Apply ONE post-stitch mastering + speed_preset pass
        master_voxcpm_audio(
            stitched_wav,
            output_wav,
            speed=speed,
            preset_voice=preset_voice,
        )

        post_f0_log = [st.f0_median_hz for st in prosody_res.post_stats]
        post_rate_log = [st.syllable_rate for st in prosody_res.post_stats]
        legacy_pinned_sp = str(getattr(engine, "pinned_space", None) or "none")
        logger.info(
            "clone_prosody_summary job=%s chunks=%d retries_used=%d corrections=%d "
            "desag_corrections=%d tilt_eq_corrections=%d "
            "envelope_corrections=%d edge_fallbacks=%d anchor_source=%s f0_anchor_hz=%s "
            "f0_hz=%s syl_rate=%s boundary_steps=%s space_family_switched=%s "
            "session_mode=%s session_slices=%d session_fallback_used=%s pinned_space=%s "
            "space_timeouts=%s quota_refusals=%d refusal_wall_s=%.2f ceiling_skips=%d max_fit_jumps=%d "
            "sub_gate_skips=%d adm_gates_s=%s observed_doors_s=%s refused_tokens=%d refusals_by_space=%s "
            "refusal_drift_deltas_s=%s truth_skip_debits=%d",
            job_id,
            len(chunks),
            job_prosody_retries,
            prosody_res.corrections_applied,
            prosody_res.desag_corrections,
            prosody_res.tilt_eq_corrections,
            prosody_res.envelope_corrections,
            prosody_res.edge_fallbacks,
            prosody_res.anchor.anchor_source,
            prosody_res.anchor.f0_anchor_hz,
            post_f0_log,
            post_rate_log,
            prosody_res.boundary_steps,
            prosody_res.space_family_switched,
            False,
            0,
            False,
            legacy_pinned_sp,
            dict(getattr(engine, "space_timeouts", None) or {}),
            int(getattr(engine, "quota_refusals", 0) or 0),
            float(getattr(engine, "refusal_wall_s", 0.0) or 0.0),
            int(getattr(engine, "ceiling_skips", 0) or 0),
            int(getattr(engine, "max_fit_jumps", 0) or 0),
            int(getattr(engine, "sub_gate_skips", 0) or 0),
            list(getattr(engine, "adm_gates_s", None) or []),
            list(getattr(engine, "observed_doors_s", None) or []),
            int(getattr(engine, "refused_tokens", 0) or 0),
            dict(getattr(engine, "refusals_by_space", None) or {}),
            list(getattr(engine, "refusal_drift_deltas_s", None) or []),
            int(getattr(engine, "truth_skip_debits", 0) or 0),
        )
    finally:
        stitched_wav.unlink(missing_ok=True)
        shutil.rmtree(corr_dir, ignore_errors=True)
        for part in parts:
            try:
                part.unlink(missing_ok=True)
            except Exception:
                pass
    return output_wav


async def process_recap_job(
    session: AsyncSession,
    job: Job,
    bot: Bot | None = None,
) -> bool:
    """Execute a claimed recap job on the worker (primary or VPS).

    Invokes the full recap pipeline (source fetch -> planner -> narration -> render -> delivery)
    using the persisted config and credit contract on the Job row.
    """
    from app.models.schema import User
    from app.webapp.api import (
        RECAP_JOBS_REGISTRY,
        _execute_recap_background_job,
        _load_persisted_recap_state,
        _recap_redispatch_plan,
        _reconcile_recap_registry_with_db_job,
        _restore_script_ready_from_db,
        has_staged_recap_completion,
    )

    jid = str(_safe_orm_attr(job, "id", "") or job.id)
    user_id = int(_safe_orm_attr(job, "user_id", 0) or job.user_id)
    job_chat_id = _safe_orm_attr(job, "chat_id", None) or user_id
    logger.info("Starting worker recap pipeline for job %s...", jid)

    user = await session.get(User, user_id)
    persisted_state = _load_persisted_recap_state(job)
    if persisted_state is not None and persisted_state.get("script_ready"):
        restored = _restore_script_ready_from_db(job)
        if restored:
            RECAP_JOBS_REGISTRY[jid] = restored
            logger.info("Restored parked SCRIPT_READY recap job %s on worker (no re-run)", jid)
            return True

    try:
        plan = _recap_redispatch_plan(job, user)
    except Exception as plan_err:
        logger.error("Could not build recap execution plan for job %s: %s", jid, plan_err, exc_info=True)
        from app.webapp.api import _fail_stranded_recap_job
        await _fail_stranded_recap_job(jid, user_id, persisted_state or {})
        await _rollback_preserving_scalars_worker(session)
        cur_status = (
            await session.execute(select(Job.status).where(Job.id == jid))
        ).scalar_one_or_none()
        if cur_status != JobStatus.FAILED.value:
            fail_ts = utc_now()
            err_txt = f"Failed to build recap execution plan: {plan_err}"
            await session.execute(
                update(Job)
                .where(Job.id == jid)
                .values(status=JobStatus.FAILED.value, error_message=err_txt, finished_at=fail_ts)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            _sync_job_scalars(
                job,
                {"status": JobStatus.FAILED.value, "error_message": err_txt, "finished_at": fail_ts},
            )
        _reconcile_recap_registry_with_db_job(jid, job)
        return False

    RECAP_JOBS_REGISTRY[jid] = plan["entry"]
    # Release the pooled connection's read transaction before the minutes-long
    # recap pipeline runs (mirroring process_single_job's voice commit).
    await session.commit()

    try:
        await _execute_recap_background_job(
            jid,
            plan["cfg"],
            user_id,
            job_chat_id,
            is_vip=plan["is_vip"],
            credit_deducted=plan["credit_deducted"],
            phase=plan["phase"],
            voice_choice_mode=plan.get("voice_choice_mode"),
            dp_resume=plan.get("dp_resume", False),
        )
    except Exception as exec_err:
        logger.error("Recap execution error for job %s: %s", jid, exec_err, exc_info=True)
        await _rollback_preserving_scalars_worker(session)
        # Owner rule (2026-12-07): NEVER overwrite a parked (WAITING_CHOICE) or
        # staged-completion recap job to FAILED.
        if has_staged_recap_completion(jid):
            logger.warning(
                "Worker recap job %s raised after output was staged; preserving non-terminal state.",
                jid,
            )
            return False
        cur_status = None
        try:
            cur_status = (
                await session.execute(select(Job.status).where(Job.id == jid))
            ).scalar_one_or_none()
        except Exception:
            cur_status = _safe_orm_attr(job, "status", None)
        if cur_status not in (
            JobStatus.SUCCESS.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
            JobStatus.WAITING_CHOICE.value,
        ):
            fail_ts = utc_now()
            err_txt = _safe_orm_attr(job, "error_message", None) or f"Recap execution failed: {exec_err}"[:500]
            await session.execute(
                update(Job)
                .where(
                    Job.id == jid,
                    Job.status.notin_(
                        [
                            JobStatus.SUCCESS.value,
                            JobStatus.FAILED.value,
                            JobStatus.CANCELLED.value,
                            JobStatus.WAITING_CHOICE.value,
                        ]
                    ),
                )
                .values(status=JobStatus.FAILED.value, error_message=err_txt, finished_at=fail_ts)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            _sync_job_scalars(
                job,
                {"status": JobStatus.FAILED.value, "error_message": err_txt, "finished_at": fail_ts},
            )

    try:
        fresh_row = (
            await session.execute(select(Job).where(Job.id == jid).execution_options(populate_existing=True))
        ).scalar_one_or_none()
        if fresh_row is not None:
            _reconcile_recap_registry_with_db_job(jid, fresh_row)
            return fresh_row.status == JobStatus.SUCCESS.value
    except Exception as rec_err:
        logger.warning("Post-recap DB reconcile read skipped for %s: %s", jid, rec_err)
    entry_now = RECAP_JOBS_REGISTRY.get(jid)
    return bool(entry_now and entry_now.get("status") == JobStatus.SUCCESS.value)


async def process_single_job(
    session: AsyncSession,
    job: Job,
    bot: Bot | None = None,
    chat_id: int | None = None,
    status_msg_id: int | None = None,
) -> bool:
    """Execute complete voice clone or recap job lifecycle with safe temp cleanup and idempotency."""
    # Terminal state check: never re-run completed or failed jobs
    if job.status in (JobStatus.SUCCESS.value, JobStatus.FAILED.value, JobStatus.CANCELLED.value):
        logger.warning("Job %s is already in terminal state %s; skipping.", job.id, job.status)
        return False

    is_recap = (
        job.job_type == JobType.RECAP.value
        or job.engine == "recap"
        or str(job.id).startswith("rc_")
    )
    if is_recap:
        return await process_recap_job(session, job, bot=bot)

    job_id = str(_safe_orm_attr(job, "id", "") or job.id)
    user_id = int(_safe_orm_attr(job, "user_id", 0) or job.user_id)
    job_chat_id = _safe_orm_attr(job, "chat_id", None)
    job_status_msg_id = _safe_orm_attr(job, "status_message_id", None)
    job_speed_preset = _safe_orm_attr(job, "speed_preset", None)
    job_auto_deliver = bool(getattr(job, "auto_deliver", False))
    job_source_audio_path = _safe_orm_attr(job, "source_audio_path", None)
    job_model_id = _safe_orm_attr(job, "model_id", None)
    job_preset_voice = _safe_orm_attr(job, "preset_voice", None)
    job_engine = _safe_orm_attr(job, "engine", None)
    _dp_choice_state = _vc.parse_choice_state(
        _safe_orm_attr(job, "voice_choice_state", None)
    )
    target_chat_id = chat_id or job_chat_id or user_id
    target_msg_id = status_msg_id or job_status_msg_id

    # Clone Completion Resilience (2026-12-07): if a prior worker pass already
    # synthesized and validated the output audio and parked on DB persistence,
    # resume directly into the completion sequence with ZERO re-synthesis.
    _resumed_meta = _load_staged_clone_completion(job_id)
    if _resumed_meta is not None:
        logger.info(
            "Resuming staged completion for voice job %s without re-synthesis.",
            job_id,
        )
        _resumed_chat_id = target_chat_id or _resumed_meta.get("target_chat_id") or user_id
        _resumed_msg_id = target_msg_id or _resumed_meta.get("target_msg_id")
        if job_auto_deliver and not _resumed_meta.get("auto_deliver"):
            _resumed_meta["auto_deliver"] = True
        _res_ok = False
        _res_parked = False
        try:
            _res_ok, _res_parked = await _complete_synthesized_voice_job(
                session=session,
                job=job,
                bot=bot,
                job_id=job_id,
                user_id=user_id,
                target_chat_id=_resumed_chat_id,
                target_msg_id=_resumed_msg_id,
                meta=_resumed_meta,
                prior_dp_choice_state=_dp_choice_state,
            )
            return _res_ok
        except Exception as _res_exc:
            if _is_non_retryable_billing_error(_res_exc):
                await _rollback_preserving_scalars_worker(session)
                _res_lang = str(_resumed_meta.get("lang") or "my")
                user_error = _user_facing_worker_error(_res_exc, _res_lang)
                fail_ts = utc_now()
                await session.execute(
                    update(Job)
                    .where(Job.id == job_id, Job.status != JobStatus.CANCELLED.value)
                    .values(
                        status=JobStatus.FAILED.value,
                        error_message=user_error,
                        finished_at=fail_ts,
                    )
                    .execution_options(synchronize_session=False)
                )
                if not settings.is_admin(user_id):
                    res_ref = await refund_or_release_job(
                        session, user_id, job_id, reason="JOB_FAILED"
                    )
                    if not res_ref.get("found"):
                        from app.services.ledger import refund_job_seconds
                        await refund_job_seconds(session, user_id, job_id)
                await session.commit()
                _sync_job_scalars(
                    job,
                    {
                        "status": JobStatus.FAILED.value,
                        "error_message": user_error,
                        "finished_at": fail_ts,
                    },
                )
                fail_msg = build_voice_failure_message(
                    _res_lang,
                    job_id=job_id,
                    reason=user_error,
                    refunded=not settings.is_admin(user_id),
                )
                await safe_edit_status(bot, _resumed_chat_id, _resumed_msg_id, fail_msg)
                return False
            await _park_completion_pending_job(
                session=session,
                job=job,
                job_id=job_id,
                user_id=user_id,
                meta=_resumed_meta,
                prior_dp_choice_state=_dp_choice_state,
                attempts=1,
                last_error=_res_exc,
            )
            _res_parked = True
            return False
        finally:
            if not _res_parked:
                try:
                    from app.services import gpu_runpod as _gpu_cleanup_res
                    _gpu_cleanup_res.clear_job_rerouted(job_id)
                except Exception:
                    pass
                _vc.cleanup_clone_park_artifacts(job_id, job_source_audio_path)

    temp_dir = settings.storage_root / "temp" / job_id
    temp_dir.mkdir(parents=True, exist_ok=True)

    user = await session.get(User, user_id)
    lang = user.language_code if user else "my"

    # Batch DP: park-and-ask state for THIS run. ``parked`` tells the
    # finally block to preserve the job's reference audio (a parked
    # job resumes later; its inputs must survive). ``_dp_paid`` is
    # the tier: PURCHASED or admin. ``_dp_choice_state`` is the
    # owner's previously recorded choice when this run IS a resume.
    parked = False
    gpu_rerouted = False
    completion_parked = False
    synthesis_completed = False
    _staged_meta: dict[str, Any] | None = None
    _hf_in_flight_acquired = False
    _use_gpu_route = False
    _was_gpu_rerouted = False
    _prior_reroute_reason: str | None = None
    _gpu_cost_usd_final: float | None = None
    _gpu_reported_s_final: float = 0.0
    _gpu_calls_final: int = 0
    _abort_event = threading.Event()
    _synth_exec_fut: asyncio.Future[Any] | None = None
    _clone_lease_registered = False
    _dp_is_admin = settings.is_admin(user_id)
    _dp_paid = bool(
        _dp_is_admin
        or (
            user is not None
            and user.account_category in (AccountCategory.PURCHASED.value, "VIP")
        )
    )

    tracker: JobProgressTracker | None = None
    try:
        # Stage 1: Validation
        raw_engine = str(getattr(job, "engine", "") or "").strip().lower()
        p_info_meta = None
        if getattr(job, "preset_voice", None):
            try:
                from app.services.curated_voices import get_curated_voice
                p_info_meta = get_curated_voice(job.preset_voice)
            except Exception:
                p_info_meta = None

        is_nara = (
            raw_engine == "nara"
            or (
                raw_engine in ("", None)
                and p_info_meta is not None
                and p_info_meta.get("engine") == "nara"
                and not getattr(job, "source_audio_path", None)
            )
        )
        is_voxcpm = (
            (not is_nara)
            and (
                raw_engine == "voxcpm"
                or getattr(job, "preset_voice", None) is not None
            )
        )

        model = None
        if job.model_id is not None:
            model = await get_authorized_model(session, job.user_id, job.model_id)
            if not model:
                model = await session.get(VoiceModel, job.model_id)

        if not model and (is_voxcpm or is_nara):
            stmt_v = select(VoiceModel).where(VoiceModel.slug == "voxcpm-cloud-ai")
            res_v = await session.execute(stmt_v)
            model = res_v.scalar_one_or_none()

        if not model:
            if is_voxcpm or is_nara:
                from app.models.enums import VoiceModelStatus, VoiceModelType
                model = VoiceModel(
                    name="🎙️ VoxCPM (Cloud AI)",
                    slug="voxcpm-cloud-ai",
                    type=VoiceModelType.SYSTEM.value,
                    status=VoiceModelStatus.ACTIVE.value,
                    allowed_for_free=True,
                    allowed_for_purchased=True,
                    is_default_free=True,
                    pth_path="voxcpm",
                    model_dir="cloud",
                )
                session.add(model)
                await session.flush()
            else:
                model = await session.get(VoiceModel, job.model_id) if job.model_id else None
                if not model:
                    raise RuntimeError("Model is missing or not authorized")

        if not is_voxcpm and not is_nara:
            is_voxcpm = (
                getattr(model, "pth_path", "") == "voxcpm"
                or "voxcpm" in getattr(model, "slug", "").lower()
            )
        if not is_voxcpm and not is_nara:
            raise RuntimeError(
                "Legacy trained voice model is no longer supported. "
                "Please re-clone the voice with a short reference audio using VoxCPM2."
            )

        display_name = model.name or "Standard"
        if getattr(job, "preset_voice", None):
            try:
                from app.services.curated_voices import get_curated_voice
                p_info = p_info_meta or get_curated_voice(job.preset_voice)
                if p_info:
                    display_name = str(p_info.get("name_my" if lang == "my" else "name_en") or p_info["id"])
            except Exception:
                pass

        model_name_scalar = str(getattr(model, "name", None) or "Standard")
        job.status = JobStatus.RUNNING.value
        job.started_at = utc_now()
        await session.commit()

        tracker = JobProgressTracker(
            bot=bot,
            chat_id=target_chat_id,
            message_id=target_msg_id,
            model_name=display_name,
            lang=lang,
        )
        await tracker.update_step(1)

        # Stage 2: Prepare base audio & Normalize
        await tracker.update_step(2)
        norm_wav_path = temp_dir / "norm.wav"
        if not is_voxcpm and not is_nara:
            if getattr(job, "source_audio_path", None) and Path(job.source_audio_path).is_file():
                logger.info("Direct audio input mode for job %s: normalizing %s", job.id, job.source_audio_path)
                await normalize_audio_to_wav(Path(job.source_audio_path), norm_wav_path)
            else:
                base_tts_path = temp_dir / "base.mp3"
                await generate_edge_tts(
                    text=job.input_text or "",
                    out_path=base_tts_path,
                    voice=job.edge_voice or "my-MM-ThihaNeural",
                    speed=job.speed_preset or DEFAULT_SPEED,
                )
                await normalize_audio_to_wav(base_tts_path, norm_wav_path)

        # Stage 3: Synthesis (local CPU persona or VoxCPM2) with live ticker
        if is_nara:
            out_name = f"persona_{job.preset_voice or 'voice'}"
        else:
            out_name = f"voxcpm_{job.preset_voice}" if getattr(job, "preset_voice", None) else model.name
        out_filename = get_output_filename(out_name)
        converted_wav_path = temp_dir / out_filename

        await tracker.update_step(3)
        await tracker.start_ticker(step=3)
        used_fallback = False
        _vox_runtime_seconds = 0.0
        # Batch BU: same treatment for the reference auto-trim flag —
        # read from the engine after the try/finally below.
        reference_trimmed = False
        # Initialized BEFORE the try (audit fix 2026-11-03): both are
        # read after the try/finally below (the engine fallback flag
        # and the stage-4 truncation gate), so a failure constructing
        # them inside the block must never be able to mask the real
        # error behind a NameError at those reads.
        engine_inst = None
        # Batch CW: rewrite digit runs in the SYNTHESIS text as
        # Myanmar number words, so VoxCPM reads numbers in Burmese
        # instead of English (and the Edge fallback below, which
        # receives this same clean_text, speaks the same words).
        # job.input_text is never mutated: the character-limit
        # validation and billing in create_voice_clone_job already ran
        # on the user's original text, and History/display keep
        # showing it. The normalization happens HERE, upstream of the
        # Batch CH chunker, so chunk planning and its token budget are
        # computed on the normalized (longer) text that is actually
        # synthesized.
        from app.services.number_words import normalize_numbers_for_speech

        clean_text = normalize_numbers_for_speech(
            job.input_text or "မင်္ဂလာပါခင်ဗျာ"
        )
        # Release the pooled connection for the synthesis stage
        # (audit fix 2026-11-03): stage 3 runs for minutes in an
        # executor and touches no DB state, so any transaction still
        # open here would pin one pool connection for the whole
        # generation. The stage-1 commit above already ended the
        # claim/validation transaction on the happy path — this makes
        # the release unconditional instead of incidental.
        await session.commit()
        try:
            if is_nara:
                import functools
                from app.services.recap_engine.nara_tts_engine import (
                    NARA_DEFAULT_VOICE,
                    NaraTTSEngine,
                    master_edge_fallback_wav,
                    record_nara_job_outcome,
                )

                _nara_t0 = time.monotonic()
                loop = asyncio.get_running_loop()
                try:
                    nara_eng = NaraTTSEngine(
                        work_dir=temp_dir,
                        rate=job.speed_preset or DEFAULT_SPEED,
                        normalize_numbers=False,
                    )
                    await loop.run_in_executor(
                        None,
                        functools.partial(
                            nara_eng.generate_channel99_voice,
                            clean_text,
                            job.preset_voice or NARA_DEFAULT_VOICE,
                            output_path=converted_wav_path,
                        ),
                    )
                    record_nara_job_outcome(kind="standalone", fell_back=False)
                except Exception as nara_err:
                    logger.warning(
                        "Local CPU persona synthesis failed for job %s (%s); "
                        "falling back to gender-matched Edge TTS (0 clone minutes deducted).",
                        job.id,
                        nara_err,
                    )
                    record_nara_job_outcome(kind="standalone", fell_back=True)
                    used_fallback = True
                    fb_edge_voice = (
                        (p_info_meta.get("edge_voice") if p_info_meta else None)
                        or getattr(job, "edge_voice", None)
                        or "my-MM-ThihaNeural"
                    )
                    fb_mp3 = temp_dir / "nara_fallback.mp3"
                    await generate_edge_tts(
                        text=clean_text,
                        out_path=fb_mp3,
                        voice=fb_edge_voice,
                        speed=job.speed_preset or DEFAULT_SPEED,
                    )
                    await asyncio.to_thread(
                        master_edge_fallback_wav,
                        nara_eng.ffmpeg if "nara_eng" in locals() else "",
                        fb_mp3,
                        converted_wav_path,
                    )
                finally:
                    _vox_runtime_seconds = round(max(0.0, time.monotonic() - _nara_t0), 3)
            elif is_voxcpm:
                logger.info("Starting VoxCPM 2 Cloud AI synthesis for job %s", job.id)
                import functools
                from app.services.voxcpm_engine import VoxCPMEngine, VoxCPMQuotaExhaustedError
                engine_inst = VoxCPMEngine(work_dir=temp_dir)

                ref_wav = None
                if getattr(job, "preset_voice", None) and getattr(job, "source_audio_path", None):
                    logger.warning(
                        "Voice job %s carried both preset_voice=%r and source_audio_path=%r; "
                        "ignoring source_audio_path (P0 mutual-exclusion guard)",
                        job.id,
                        job.preset_voice,
                        job.source_audio_path,
                    )
                elif getattr(job, "source_audio_path", None) and Path(job.source_audio_path).is_file():
                    ref_wav = Path(job.source_audio_path)
                elif (
                    not getattr(job, "preset_voice", None)
                    and getattr(model, "sample_audio_path", None)
                    and Path(model.sample_audio_path).is_file()
                ):
                    ref_wav = Path(model.sample_audio_path)
                elif (
                    getattr(job, "source_audio_path", None)
                    and not getattr(job, "preset_voice", None)
                ):
                    raise FileNotFoundError(
                        f"Reference audio file not found on worker disk: {job.source_audio_path}"
                    )

                control_instruction = None
                if getattr(job, "preset_voice", None):
                    from app.services.curated_voices import get_curated_voice
                    p_info = get_curated_voice(job.preset_voice)
                    if p_info:
                        control_instruction = p_info.get("control_instruction")
                        logger.info("Using curated persona '%s' for VoxCPM 2 job %s", job.preset_voice, job.id)

                _job_gender = str(getattr(job, "gender_preset", "") or "").strip().lower()
                _is_custom_same_gender_clone = (
                    ref_wav is not None
                    and not getattr(job, "preset_voice", None)
                    and _job_gender not in ("m2f", "f2m")
                )
                if not control_instruction:
                    if _is_custom_same_gender_clone:
                        # Prosody Phase 1A-1 #4: preserve fidelity control on custom same-gender
                        # clones instead of overwriting with generic Voice-Design prose.
                        from app.services.voxcpm_engine import DEFAULT_CLONE_FIDELITY_CONTROL

                        control_instruction = DEFAULT_CLONE_FIDELITY_CONTROL
                    else:
                        is_female = (
                            getattr(job, "edge_voice", "") == "my-MM-NilarNeural"
                            or _job_gender in ("m2f", "f2f")
                        )
                        if is_female:
                            control_instruction = (
                                "A sweet, gentle, natural Burmese female speaker with soft melodious voice, "
                                "clear feminine tone, warm studio acoustics, and fluent authentic native pronunciation."
                            )
                        else:
                            control_instruction = (
                                "A clear, natural, emotionally expressive Burmese male speaker with warm tone, "
                                "deep resonance, velvety cadence, and fluent authentic native pronunciation."
                            )

                # Batch CH: reference overhead for the chunk budget —
                # the persona reference transcript (exact, when this is
                # a persona job) plus the reference audio's duration
                # (the engine trims clone references to 45 s; the
                # chunker caps the estimate there too). Best-effort:
                # any probe failure just means a zero overhead, i.e.
                # the largest chunk budget.
                reference_transcript = ""
                reference_seconds = 0.0
                if getattr(job, "preset_voice", None):
                    try:
                        from app.services.curated_voices import get_persona_reference
                        from app.services.voxcpm_engine import is_voxcpm_reference_only_mode_enabled

                        _p_ref_path, _p_ref_text = get_persona_reference(
                            job.preset_voice
                        )
                        if ref_wav is None:
                            if not is_voxcpm_reference_only_mode_enabled():
                                reference_transcript = _p_ref_text or ""
                            if _p_ref_path and Path(_p_ref_path).is_file():
                                reference_seconds = float(
                                    get_wav_duration_seconds(Path(_p_ref_path))
                                )
                    except Exception:
                        reference_transcript = ""
                        reference_seconds = 0.0
                if ref_wav is not None:
                    try:
                        reference_seconds = float(get_wav_duration_seconds(ref_wav))
                    except Exception:
                        reference_seconds = 0.0

                from app.services.voxcpm_engine import (
                    _quota_failure_kind as _vx_quota_failure_kind,
                    is_voxcpm_capacity_or_congestion_error,
                    is_voxcpm_free_congestion_error,
                )

                if _dp_choice_state and _dp_choice_state.get("pinned_space"):
                    try:
                        engine_inst.pinned_space = str(_dp_choice_state["pinned_space"])
                    except Exception:
                        pass

                from app.services import gpu_runpod as _gpu_mod

                _ckpt_dir = settings.storage_root / "dp_refs" / str(job.id)
                _persisted_gr = (
                    _gpu_mod.parse_gpu_route_state(getattr(job, "gpu_route_state", None))
                    if _gpu_mod.gpu_tier_enabled()
                    else {}
                )
                _claim_wait_s = 0.0
                if _persisted_gr.get("wait_since"):
                    _st_dt = getattr(job, "started_at", None)
                    _st_epoch = _st_dt.timestamp() if _st_dt is not None else time.time()
                    _claim_wait_s = max(0.0, _st_epoch - float(_persisted_gr["wait_since"]))

                _prior_reroute = _gpu_mod.get_job_rerouted_info(str(job.id))
                if _persisted_gr.get("route") == "hf":
                    _was_gpu_rerouted = bool(_persisted_gr.get("reroute_reason"))
                    _prior_reroute_reason = str(_persisted_gr.get("reroute_reason") or "unavailable")
                elif _prior_reroute is not None:
                    _was_gpu_rerouted = True
                    _prior_reroute_reason = str(_prior_reroute.get("reroute_reason") or "unavailable")
                elif (_ckpt_dir / "manifest.json").is_file():
                    try:
                        _m_prev = json.loads((_ckpt_dir / "manifest.json").read_text(encoding="utf-8"))
                        if _m_prev.get("gpu_rerouted") is True:
                            _was_gpu_rerouted = True
                            _prior_reroute_reason = str(_m_prev.get("gpu_reroute_reason") or "unavailable")
                    except Exception:
                        pass

                # Round 4 (§5.2): claim-side `gpu_route_state` is authoritative when set;
                # direct `process_single_job` callers without a prior claim fall back to
                # `gpu_route_for_user`. Ignored completely when `gpu_tier_mode='off'`.
                if _dp_paid and _gpu_mod.gpu_tier_enabled():
                    if _persisted_gr.get("route") == "gpu":
                        _use_gpu_route = True
                    elif _persisted_gr.get("route") == "hf" or _was_gpu_rerouted:
                        _use_gpu_route = False
                    else:
                        _proj_usd = _gpu_mod.projected_job_cost_usd(len(clean_text))
                        _gpu_dec = _gpu_mod.gpu_route_for_user(
                            job.user_id,
                            is_paid=_dp_paid,
                            is_admin=_dp_is_admin,
                            projected_cost_usd=_proj_usd,
                        )
                        _use_gpu_route = bool(_gpu_dec.allowed)

                _prev_done = int((_dp_choice_state or {}).get("completed_units") or 0)
                if _use_gpu_route:
                    _gpu_slices_est = plan_session_slices(clean_text)
                    _est_units = max(1, len(_gpu_slices_est))
                    _est_gate_s = 0.0
                    _rem_needed_gpu_s = 0.0
                else:
                    _est_units, _est_gate_s, _est_needed_gpu_s = _hf_ledger.estimate_voxcpm_units_and_budget(
                        kind="clone",
                        text=clean_text,
                        reference_transcript=reference_transcript,
                        control_instruction=control_instruction or "",
                        reference_seconds=reference_seconds,
                    )
                    _rem_units = max(1, _est_units - _prev_done)
                    if is_clone_session_slices_enabled():
                        _sess_slices_est = plan_session_slices(clean_text)
                        _rem_slices_est = _sess_slices_est[_prev_done:] or _sess_slices_est[-1:]
                        _rem_needed_gpu_s = round(
                            sum(_hf_ledger.session_call_gate_s(len(s)) for s in _rem_slices_est)
                            * _hf_ledger.PRE_JOB_SAFETY_MULTIPLIER,
                            2,
                        )
                    else:
                        _rem_needed_gpu_s = round(
                            _rem_units * _est_gate_s * _hf_ledger.PRE_JOB_SAFETY_MULTIPLIER, 2
                        )
                    _hf_ledger.acquire_in_flight_gpu(str(job.id), _rem_needed_gpu_s)
                    _hf_in_flight_acquired = True

                _ckpt_progress: dict[str, Any] = {
                    "completed_units": _prev_done,
                    "total_units": _est_units,
                    "pinned_space": getattr(engine_inst, "pinned_space", None),
                }

                _vox_t0 = time.monotonic()
                register_active_clone_job(str(job.id))
                _clone_lease_registered = True
                _gpu_stay_retries = max(0, int(_persisted_gr.get("gpu_stay_retries") or 0))
                _gpu_later_cap_override_s: float | None = None
                _gpu_valve_wait_override_s: float | None = None
                if _gpu_stay_retries > 0:
                    _gpu_later_cap_override_s = _gpu_mod.GPU_STAY_LATER_CAP_S
                    _gpu_valve_wait_override_s = _gpu_mod.GPU_STAY_VALVE_CAP_S

                try:
                    while True:
                        try:
                            import inspect as _worker_inspect

                            loop = asyncio.get_running_loop()
                            _last_progress_mono = [time.monotonic()]

                            def _progress_hb() -> None:
                                _last_progress_mono[0] = time.monotonic()
                                touch_active_clone_job(str(job.id))

                            _terminal_chk = _make_clone_terminal_checker(loop, str(job.id), min_interval_s=0.0)
                            _gpu_ctx: dict[str, Any] | None = None
                            if _use_gpu_route:
                                _gpu_ctx = {
                                    "user_id": job.user_id,
                                    "is_paid": _dp_paid,
                                    "is_admin": _dp_is_admin,
                                    "claim_wait_s": _claim_wait_s,
                                    "cum_gpu_calls": max(
                                        0, int(_persisted_gr.get("cum_gpu_calls") or 0)
                                    ),
                                    "engine_switched": bool(
                                        int(_persisted_gr.get("hops") or 0) >= 1
                                        and _prev_done > 0
                                    ),
                                    "cancel_check": _make_gpu_cancel_checker(
                                        loop, str(job.id), abort_event=_abort_event
                                    ),
                                }
                                if _gpu_later_cap_override_s is not None:
                                    _gpu_ctx["later_slice_cap_override_s"] = _gpu_later_cap_override_s
                                if _gpu_valve_wait_override_s is not None:
                                    _gpu_ctx["valve_wait_override_s"] = _gpu_valve_wait_override_s
                            _allow_hf_reesc = False
                            if (not _use_gpu_route) and _dp_paid:
                                _allow_hf_reesc, _ = _gpu_mod.can_reescalate_to_gpu(
                                    _persisted_gr,
                                    user_id=job.user_id,
                                    is_paid=True,
                                    is_admin=_dp_is_admin,
                                    trigger="degradation_streak",
                                    check_live_health=False,
                                )
                            _synth_call_kw: dict[str, Any] = dict(
                                job_id=str(job.id),
                                text=clean_text,
                                output_wav=converted_wav_path,
                                reference_wav=ref_wav,
                                control_instruction=control_instruction,
                                preset_voice=getattr(job, "preset_voice", None),
                                speed=job.speed_preset or DEFAULT_SPEED,
                                progress_cb=tracker.set_custom_note,
                                reference_transcript=reference_transcript,
                                reference_seconds=reference_seconds,
                                tier="paid" if _dp_paid else "free",
                                allow_fallback=False,
                                gender_preset=_job_gender,
                                checkpoint_dir=_ckpt_dir,
                                checkpoint_progress=_ckpt_progress,
                                route="gpu" if _use_gpu_route else None,
                                gpu_route_ctx=_gpu_ctx,
                                user_id=job.user_id,
                            )
                            try:
                                _sv_sig = _worker_inspect.signature(_synthesize_voxcpm_voice_job)
                                _sv_var = any(
                                    p.kind == _worker_inspect.Parameter.VAR_KEYWORD
                                    for p in _sv_sig.parameters.values()
                                )
                                if _sv_var or "abort_event" in _sv_sig.parameters:
                                    _synth_call_kw["abort_event"] = _abort_event
                                if _sv_var or "terminal_status_check" in _sv_sig.parameters:
                                    _synth_call_kw["terminal_status_check"] = _terminal_chk
                                if _sv_var or "progress_heartbeat" in _sv_sig.parameters:
                                    _synth_call_kw["progress_heartbeat"] = _progress_hb
                                if _sv_var or "allow_hf_gpu_reescalation" in _sv_sig.parameters:
                                    _synth_call_kw["allow_hf_gpu_reescalation"] = _allow_hf_reesc
                            except Exception:
                                pass

                            _synth_exec_fut = loop.run_in_executor(
                                None,
                                functools.partial(
                                    _synthesize_voxcpm_voice_job,
                                    engine_inst,
                                    **_synth_call_kw,
                                ),
                            )
                            _inact_limit = float(CLONE_SLICE_INACTIVITY_S)
                            while not _synth_exec_fut.done():
                                _idle_s = time.monotonic() - _last_progress_mono[0]
                                _rem_inact = _inact_limit - _idle_s
                                if _rem_inact <= 0.0:
                                    _abort_event.set()
                                    logger.error(
                                        "Voice job %s exceeded %.0fs slice inactivity watchdog; aborting worker thread.",
                                        job.id,
                                        _inact_limit,
                                    )
                                    raise _CloneSliceInactivityTimeoutError(
                                        f"Voice job slice inactivity watchdog ({_inact_limit:.0f}s) exceeded"
                                    )
                                try:
                                    await asyncio.wait_for(
                                        asyncio.shield(_synth_exec_fut),
                                        timeout=min(5.0, _rem_inact),
                                    )
                                except asyncio.TimeoutError:
                                    continue
                            _synth_exec_fut.result()
                            if _hf_in_flight_acquired:
                                _hf_ledger.release_in_flight_gpu(str(job.id))
                                _hf_in_flight_acquired = False
                            if _use_gpu_route:
                                from app.services import free_gpu_overflow as _free_gpu_paid_ts

                                _free_gpu_paid_ts.record_paid_gpu_finished_ts()
                                _done_sl = int(getattr(engine_inst, "gpu_slices_completed", 0) or 0)
                                _calls_sl = int(getattr(engine_inst, "gpu_slice_calls_made", 0) or 0)
                                _rep_s = float(getattr(engine_inst, "gpu_reported_s_total", 0.0) or 0.0)
                                _exec_s = float(getattr(engine_inst, "gpu_execution_s_total", 0.0) or 0.0)
                                _delay_s = float(getattr(engine_inst, "gpu_delay_s_total", 0.0) or 0.0)
                                _cold_s = float(getattr(engine_inst, "gpu_cold_start_s_total", 0.0) or 0.0)
                                _pure_q_s = float(getattr(engine_inst, "gpu_pure_queue_wait_s_total", 0.0) or 0.0)
                                _fail_w_s = float(getattr(engine_inst, "gpu_last_failing_wait_s", 0.0) or 0.0)
                                _q_lim_s = float(getattr(engine_inst, "gpu_last_queue_limit_s", 0.0) or 0.0)
                                _rem_v_s = float(getattr(engine_inst, "gpu_last_rem_valve_s", 0.0) or 0.0)
                                _cold_wks = len(getattr(engine_inst, "gpu_seen_cold_workers", None) or ())
                                _h_init = int(getattr(engine_inst, "gpu_last_health_init", 0) or 0)
                                _cost_usd = _gpu_mod.job_cost_estimate_usd(_exec_s, _cold_s)
                                _gpu_cost_usd_final = _cost_usd
                                _gpu_reported_s_final = _rep_s
                                _gpu_calls_final = max(1, _calls_sl)
                                _cum_sl_done = int(_persisted_gr.get("cum_slices_on_gpu") or 0) + _done_sl
                                _cum_calls_done = int(_persisted_gr.get("cum_gpu_calls") or 0) + _calls_sl
                                _cum_cost_done = round(
                                    float(_persisted_gr.get("cum_gpu_cost_usd") or 0.0) + _cost_usd, 6
                                )
                                _hop_done = int(_persisted_gr.get("hops") or 0)
                                logger.info(
                                    "gpu_job_summary job=%s user=%s outcome=completed gpu_rerouted=False "
                                    "slices_done=%d slices_total=%d slice_calls=%d gpu_seconds_used=%.2f "
                                    "execution_s=%.3f delay_s=%.3f pure_queue_wait_s=%.3f failing_call_wait_s=%.3f "
                                    "queue_limit_s=%.1f claim_wait_s=%.1f rem_valve_s=%.1f cold_start_s=%.2f "
                                    "cold_workers=%d last_health_init=%d cost_est_usd=%.6f "
                                    "hop=%d cum_slices_on_gpu=%d cum_gpu_calls=%d cum_gpu_cost_usd=%.6f "
                                    "reroute_decision=none reroute_reason=none",
                                    job.id,
                                    job.user_id,
                                    _done_sl,
                                    _est_units,
                                    _calls_sl,
                                    _rep_s,
                                    _exec_s,
                                    _delay_s,
                                    _pure_q_s,
                                    _fail_w_s,
                                    _q_lim_s,
                                    _claim_wait_s,
                                    _rem_v_s,
                                    _cold_s,
                                    _cold_wks,
                                    _h_init,
                                    _cost_usd,
                                    _hop_done,
                                    _cum_sl_done,
                                    _cum_calls_done,
                                    _cum_cost_done,
                                )
                            elif _was_gpu_rerouted:
                                logger.info(
                                    "gpu_job_summary job=%s user=%s outcome=completed_on_hf gpu_rerouted=True "
                                    "hop=%d cum_slices_on_gpu=%d cum_gpu_calls=%d cum_gpu_cost_usd=%.6f "
                                    "reroute_reason=%s",
                                    job.id,
                                    job.user_id,
                                    int(_persisted_gr.get("hops") or 0),
                                    int(_persisted_gr.get("cum_slices_on_gpu") or _persisted_gr.get("slices_on_gpu") or 0),
                                    int(_persisted_gr.get("cum_gpu_calls") or 0),
                                    float(_persisted_gr.get("cum_gpu_cost_usd") or 0.0),
                                    _prior_reroute_reason or "unavailable",
                                )
                            break
                        except Exception as e_vox:
                            _hk_persona_rescued = False
                            if _hf_in_flight_acquired:
                                _hf_ledger.release_in_flight_gpu(str(job.id))
                                _hf_in_flight_acquired = False

                            from app.services.voxcpm_engine import VoxCPMAbortedError as _VxAborted

                            if isinstance(e_vox, (_CloneJobAbortedError, _VxAborted)):
                                _ab_status = getattr(e_vox, "db_status", None)
                                if not _ab_status:
                                    try:
                                        _ab_status = (
                                            await session.execute(select(Job.status).where(Job.id == job_id))
                                        ).scalar_one_or_none()
                                    except Exception:
                                        _ab_status = None
                                if _ab_status == JobStatus.CANCELLED.value:
                                    _gpu_mod.clear_job_rerouted(str(job.id))
                                    if not settings.is_admin(job.user_id):
                                        res_ref = await refund_or_release_job(
                                            session, job.user_id, str(job.id), reason="USER_CANCELLED"
                                        )
                                        if not res_ref.get("found"):
                                            from app.services.ledger import refund_job_seconds
                                            await refund_job_seconds(session, job.user_id, str(job.id))
                                        await session.commit()
                                return False

                            if isinstance(e_vox, _CloneSliceInactivityTimeoutError):
                                raise

                            # §4.3 + Phase B2 (2026-12-08): GPU availability/capacity failure ->
                            # evaluate HF viability + Gate A/B BEFORE rerouting to HF.
                            #   - Viable (and hops < MAX_ROUTE_HOPS) -> reroute to HF (sticky D8)
                            #   - Unviable + queue_wait/valve_exhausted + RunPod healthy -> stay on GPU (up to 2 retries, 180s/900s)
                            #   - Unviable + GPU cannot serve (or retries exhausted / hop cap) -> park WAITING_CHOICE (gpu_congestion), route stays "gpu"
                            if isinstance(e_vox, _gpu_mod.GpuUnavailableError):
                                if await _voice_job_cancelled(session, job):
                                    _gpu_mod.clear_job_rerouted(str(job.id))
                                    if not settings.is_admin(job.user_id):
                                        res_ref = await refund_or_release_job(
                                            session, job.user_id, str(job.id), reason="USER_CANCELLED"
                                        )
                                        if not res_ref.get("found"):
                                            from app.services.ledger import refund_job_seconds
                                            await refund_job_seconds(session, job.user_id, str(job.id))
                                        await session.commit()
                                    return False

                                _src_path = getattr(job, "source_audio_path", None)
                                if _src_path and Path(_src_path).is_file() and "temp" in str(_src_path):
                                    _dp_ref_dir = settings.storage_root / "dp_refs"
                                    _dp_ref_dir.mkdir(parents=True, exist_ok=True)
                                    _dp_ref_copy = _dp_ref_dir / f"{job.id}{Path(_src_path).suffix or '.wav'}"
                                    shutil.copy2(_src_path, _dp_ref_copy)
                                    job.source_audio_path = str(_dp_ref_copy)

                                _done_gpu_u = int(
                                    _ckpt_progress.get("completed_units")
                                    or getattr(engine_inst, "gpu_slices_completed", 0)
                                    or 0
                                )
                                _tot_gpu_u = max(
                                    1, int(_ckpt_progress.get("total_units") or _est_units or 1)
                                )
                                _all_gpu_sl = plan_session_slices(clean_text)
                                _rem_gpu_sl = (
                                    _all_gpu_sl[_done_gpu_u:]
                                    if 0 < _done_gpu_u < len(_all_gpu_sl)
                                    else _all_gpu_sl
                                )
                                _now_ev = time.time()
                                _viab_g = await asyncio.to_thread(
                                    _hf_ledger.evaluate_hf_viability_for_clone,
                                    _rem_gpu_sl,
                                    force_reload=True,
                                    now_ts=_now_ev,
                                    slices_on_gpu=_done_gpu_u,
                                    total_slices=max(_tot_gpu_u, len(_all_gpu_sl)),
                                    check_gates=True,
                                )

                                _exec_s_part = float(getattr(engine_inst, "gpu_execution_s_total", 0.0) or 0.0)
                                _delay_s_part = float(getattr(engine_inst, "gpu_delay_s_total", 0.0) or 0.0)
                                _cold_s_part = float(getattr(engine_inst, "gpu_cold_start_s_total", 0.0) or 0.0)
                                _pure_q_part = float(getattr(engine_inst, "gpu_pure_queue_wait_s_total", 0.0) or 0.0)
                                _fail_w_part = float(getattr(engine_inst, "gpu_last_failing_wait_s", 0.0) or 0.0)
                                _q_lim_part = float(getattr(engine_inst, "gpu_last_queue_limit_s", 0.0) or 0.0)
                                _rem_v_part = float(getattr(engine_inst, "gpu_last_rem_valve_s", 0.0) or 0.0)
                                _cold_wks_part = len(getattr(engine_inst, "gpu_seen_cold_workers", None) or ())
                                _h_init_part = int(getattr(engine_inst, "gpu_last_health_init", 0) or 0)
                                _rep_s_part = float(getattr(engine_inst, "gpu_reported_s_total", 0.0) or 0.0)
                                _calls_part = int(getattr(engine_inst, "gpu_slice_calls_made", 0) or 0)
                                _cost_part = _gpu_mod.job_cost_estimate_usd(_exec_s_part, _cold_s_part)
                                _cur_hops = int(_persisted_gr.get("hops") or 0)
                                _cum_sl_part = int(_persisted_gr.get("cum_slices_on_gpu") or 0) + int(
                                    getattr(engine_inst, "gpu_slices_completed", 0) or 0
                                )
                                _cum_calls_part = int(_persisted_gr.get("cum_gpu_calls") or 0) + _calls_part
                                _cum_cost_part = round(
                                    float(_persisted_gr.get("cum_gpu_cost_usd") or 0.0) + _cost_part, 6
                                )

                                _can_reroute_hf = bool(
                                    _viab_g.ok and _cur_hops < _gpu_mod.MAX_ROUTE_HOPS
                                )
                                _is_qwait_err = e_vox.kind in ("queue_wait", "valve_exhausted")
                                _can_stay_gpu = False
                                if (not _can_reroute_hf) and _is_qwait_err:
                                    if (
                                        _gpu_stay_retries < _gpu_mod.GPU_STAY_MAX_RETRIES
                                        and _pure_q_part < _gpu_mod.GPU_STAY_VALVE_CAP_S
                                        and _gpu_mod.midjob_route_allowed(_gpu_ctx).allowed
                                    ):
                                        def _chk_rp_healthy() -> bool:
                                            acct = _gpu_mod.resolve_account()
                                            if acct is None:
                                                return False
                                            try:
                                                cli = _gpu_mod.make_client(acct)
                                                hp = cli.health()
                                                if hp is not None and _gpu_mod.health_throttled_empty(hp):
                                                    return False
                                            except Exception:
                                                pass
                                            return True

                                        _can_stay_gpu = await asyncio.to_thread(_chk_rp_healthy)

                                if _can_reroute_hf:
                                    _rr_decision = "reroute_hf"
                                elif _can_stay_gpu:
                                    _rr_decision = "stay_gpu_hf_unviable"
                                else:
                                    _rr_decision = "park_gpu_congestion"

                                logger.info(
                                    "gpu_reroute_eval job=%s user=%s trigger=%s decision=%s "
                                    "hf_viable=%s reason=%s door_s=%.1f rem_slices=%d total_slices=%d "
                                    "viable_tokens=%d viable_cap=%d avail_s=%.1f needed_s=%.1f "
                                    "hop=%d stay_retries=%d",
                                    job.id,
                                    job.user_id,
                                    e_vox.kind,
                                    _rr_decision,
                                    _viab_g.ok,
                                    _viab_g.reason,
                                    _viab_g.door_s,
                                    _viab_g.rem_slices,
                                    _viab_g.total_slices,
                                    _viab_g.viable_tokens,
                                    _viab_g.viable_cap,
                                    _viab_g.avail_s,
                                    _viab_g.needed_rem_s,
                                    _cur_hops,
                                    _gpu_stay_retries,
                                )

                                # Branch A: stay on GPU with extended wait (180s later cap / 900s valve)
                                if _can_stay_gpu:
                                    _gpu_stay_retries += 1
                                    _gpu_later_cap_override_s = _gpu_mod.GPU_STAY_LATER_CAP_S
                                    _gpu_valve_wait_override_s = _gpu_mod.GPU_STAY_VALVE_CAP_S
                                    _stay_gr = dict(_persisted_gr)
                                    _stay_gr["route"] = "gpu"
                                    _stay_gr["gpu_stay_retries"] = _gpu_stay_retries
                                    _stay_gr["hf_viability"] = _viab_g.to_compact_dict()
                                    _stay_gr["hop_history"] = _gpu_mod.append_hop_history(
                                        _stay_gr,
                                        frm="gpu",
                                        to="stay_gpu",
                                        reason=f"stay:{_viab_g.reason}",
                                        ts=_now_ev,
                                        slices=_done_gpu_u,
                                    )
                                    _stay_gr_json = _gpu_mod.dump_gpu_route_state(_stay_gr)
                                    _persisted_gr = _gpu_mod.parse_gpu_route_state(_stay_gr_json)
                                    await session.execute(
                                        update(Job)
                                        .where(Job.id == job.id, Job.status == JobStatus.RUNNING.value)
                                        .values(gpu_route_state=_stay_gr_json)
                                        .execution_options(synchronize_session=False)
                                    )
                                    await session.commit()
                                    job.gpu_route_state = _stay_gr_json
                                    logger.info(
                                        "gpu_job_summary job=%s user=%s outcome=stay_gpu_retry gpu_rerouted=False "
                                        "slices_done=%d slices_total=%d slice_calls=%d gpu_seconds_used=%.2f "
                                        "execution_s=%.3f delay_s=%.3f pure_queue_wait_s=%.3f failing_call_wait_s=%.3f "
                                        "queue_limit_s=%.1f claim_wait_s=%.1f rem_valve_s=%.1f cold_start_s=%.2f "
                                        "cold_workers=%d last_health_init=%d cost_est_usd=%.6f "
                                        "hop=%d cum_slices_on_gpu=%d cum_gpu_calls=%d cum_gpu_cost_usd=%.6f "
                                        "reroute_decision=stay_gpu_hf_unviable hf_viable=%s hf_door_s=%.1f "
                                        "hf_viable_tokens=%d hf_viable_cap=%d hf_avail_s=%.1f reroute_reason=%s",
                                        job.id,
                                        job.user_id,
                                        _done_gpu_u,
                                        _tot_gpu_u,
                                        _calls_part,
                                        _rep_s_part,
                                        _exec_s_part,
                                        _delay_s_part,
                                        _pure_q_part,
                                        _fail_w_part,
                                        _q_lim_part,
                                        _claim_wait_s,
                                        _rem_v_part,
                                        _cold_s_part,
                                        _cold_wks_part,
                                        _h_init_part,
                                        _cost_part,
                                        _cur_hops,
                                        _cum_sl_part,
                                        _cum_calls_part,
                                        _cum_cost_part,
                                        _viab_g.ok,
                                        _viab_g.door_s,
                                        _viab_g.viable_tokens,
                                        _viab_g.viable_cap,
                                        _viab_g.avail_s,
                                        e_vox.kind,
                                    )
                                    continue

                                # Record partial RunPod cost telemetry before leaving worker (reroute or park)
                                if _done_gpu_u > 0 and _cost_part > 0.0:
                                    await record_cost_telemetry(
                                        session,
                                        job_id=str(job.id),
                                        user_id=job.user_id,
                                        provider="runpod",
                                        model_name=str(getattr(model, "name", "VoxCPM") or "VoxCPM"),
                                        requests_count=max(1, _calls_part),
                                        audio_seconds=0.0,
                                        runtime_seconds=_rep_s_part,
                                        usd_override=_cost_part,
                                        cost_basis="runpod_reconciled",
                                    )

                                # Branch B: HF unviable & GPU cannot serve -> park WAITING_CHOICE (gpu_congestion), route stays "gpu"
                                if not _can_reroute_hf:
                                    _park_gr = dict(_persisted_gr)
                                    _park_gr["route"] = "gpu"
                                    _park_gr.pop("reroute_reason", None)
                                    _park_gr["slices_on_gpu"] = _done_gpu_u
                                    _park_gr["cum_slices_on_gpu"] = _cum_sl_part
                                    _park_gr["cum_gpu_calls"] = _cum_calls_part
                                    _park_gr["cum_gpu_cost_usd"] = _cum_cost_part
                                    _park_gr["hf_viability"] = _viab_g.to_compact_dict()
                                    _park_gr["hop_history"] = _gpu_mod.append_hop_history(
                                        _park_gr,
                                        frm="gpu",
                                        to="park",
                                        reason=f"park:{e_vox.kind}",
                                        ts=_now_ev,
                                        slices=_done_gpu_u,
                                    )
                                    _park_gr_json = _gpu_mod.dump_gpu_route_state(_park_gr)
                                    _dp_repark_g = bool(
                                        _dp_choice_state
                                        and _dp_choice_state.get("prompt_message_id")
                                    )
                                    if _dp_repark_g and _dp_choice_state is not None:
                                        _dp_st_g = dict(_dp_choice_state)
                                        _dp_st_g["parked_at"] = _now_ev
                                        _dp_st_g.pop("resumed_at", None)
                                        _dp_st_g["completed_units"] = _done_gpu_u
                                        _dp_st_g["total_units"] = _tot_gpu_u
                                        _dp_st_g["needed_gpu_s"] = _viab_g.needed_rem_s
                                        _dp_st_g["worker_host"] = _vc.current_worker_host()
                                    else:
                                        _dp_st_g = _vc.new_choice_state(
                                            _vc.KIND_CLONE,
                                            completed_units=_done_gpu_u,
                                            total_units=_tot_gpu_u,
                                            needed_gpu_s=_viab_g.needed_rem_s,
                                            pinned_space=None,
                                            worker_host=_vc.current_worker_host(),
                                        )
                                    _dp_st_g["park_reason"] = "gpu_congestion"
                                    _dp_st_g["next_door_s"] = _viab_g.door_s
                                    _dp_st_json = _vc.dump_choice_state(_dp_st_g)
                                    _park_res = await session.execute(
                                        update(Job)
                                        .where(Job.id == job.id, Job.status == JobStatus.RUNNING.value)
                                        .values(
                                            status=JobStatus.WAITING_CHOICE.value,
                                            source_audio_path=getattr(job, "source_audio_path", None),
                                            gpu_route_state=_park_gr_json,
                                            voice_choice_state=_dp_st_json,
                                        )
                                        .execution_options(synchronize_session=False)
                                    )
                                    if not _park_res.rowcount:
                                        await session.rollback()
                                        return False
                                    await session.commit()
                                    job.status = JobStatus.WAITING_CHOICE.value
                                    job.gpu_route_state = _park_gr_json
                                    job.voice_choice_state = _dp_st_json
                                    parked = True
                                    if bot is not None:
                                        if _dp_repark_g:
                                            await _vc.refresh_choice_prompt(
                                                bot,
                                                chat_id=_dp_st_g.get("prompt_chat_id") or target_chat_id,
                                                message_id=_dp_st_g.get("prompt_message_id"),
                                                job_id=str(job.id),
                                                kind=_vc.KIND_CLONE,
                                                lang=lang,
                                                state=_dp_st_g,
                                            )
                                        else:
                                            _dp_mid_g = await _vc.deliver_choice_prompt(
                                                bot,
                                                chat_id=target_chat_id,
                                                message_id=target_msg_id,
                                                job_id=str(job.id),
                                                kind=_vc.KIND_CLONE,
                                                lang=lang,
                                                state=_dp_st_g,
                                            )
                                            if _dp_mid_g:
                                                _dp_st_g["prompt_chat_id"] = target_chat_id
                                                _dp_st_g["prompt_message_id"] = _dp_mid_g
                                                job.voice_choice_state = _vc.dump_choice_state(_dp_st_g)
                                                await session.commit()
                                    logger.info(
                                        "gpu_job_summary job=%s user=%s outcome=parked_gpu_congestion gpu_rerouted=False "
                                        "slices_done=%d slices_total=%d slice_calls=%d gpu_seconds_used=%.2f "
                                        "execution_s=%.3f delay_s=%.3f pure_queue_wait_s=%.3f failing_call_wait_s=%.3f "
                                        "queue_limit_s=%.1f claim_wait_s=%.1f rem_valve_s=%.1f cold_start_s=%.2f "
                                        "cold_workers=%d last_health_init=%d cost_est_usd=%.6f "
                                        "hop=%d cum_slices_on_gpu=%d cum_gpu_calls=%d cum_gpu_cost_usd=%.6f "
                                        "reroute_decision=park_gpu_congestion hf_viable=%s hf_door_s=%.1f "
                                        "hf_viable_tokens=%d hf_viable_cap=%d hf_avail_s=%.1f reroute_reason=%s",
                                        job.id,
                                        job.user_id,
                                        _done_gpu_u,
                                        _tot_gpu_u,
                                        _calls_part,
                                        _rep_s_part,
                                        _exec_s_part,
                                        _delay_s_part,
                                        _pure_q_part,
                                        _fail_w_part,
                                        _q_lim_part,
                                        _claim_wait_s,
                                        _rem_v_part,
                                        _cold_s_part,
                                        _cold_wks_part,
                                        _h_init_part,
                                        _cost_part,
                                        _cur_hops,
                                        _cum_sl_part,
                                        _cum_calls_part,
                                        _cum_cost_part,
                                        _viab_g.ok,
                                        _viab_g.door_s,
                                        _viab_g.viable_tokens,
                                        _viab_g.viable_cap,
                                        _viab_g.avail_s,
                                        e_vox.kind,
                                    )
                                    logger.info(
                                        "dp_park_event action=parked tier=paid kind=clone job=%s user=%s reason=gpu_congestion "
                                        "done_units=%d total_units=%d needed_gpu_s=%.1f repark=%s",
                                        job.id,
                                        job.user_id,
                                        _done_gpu_u,
                                        _tot_gpu_u,
                                        _viab_g.needed_rem_s,
                                        _dp_repark_g,
                                    )
                                    return False

                                # Branch C: HF viable -> reroute RUNNING -> QUEUED with sticky route=hf (D8)
                                _gpu_mod.mark_job_rerouted_to_hf(
                                    str(job.id),
                                    e_vox.kind,
                                    slices_on_gpu=_done_gpu_u,
                                )
                                if (_ckpt_dir / "manifest.json").is_file():
                                    try:
                                        _mf = json.loads((_ckpt_dir / "manifest.json").read_text(encoding="utf-8"))
                                        _mf["gpu_rerouted"] = True
                                        _mf["gpu_reroute_reason"] = e_vox.kind
                                        (_ckpt_dir / "manifest.json").write_text(
                                            json.dumps(_mf, ensure_ascii=False), encoding="utf-8"
                                        )
                                    except Exception:
                                        pass

                                _next_hop = _cur_hops + 1
                                _new_gr_dict = {
                                    **_persisted_gr,
                                    "route": "hf",
                                    "reroute_reason": e_vox.kind,
                                    "slices_on_gpu": _done_gpu_u,
                                    "hops": _next_hop,
                                    "last_hop_ts": round(_now_ev, 3),
                                    "cum_slices_on_gpu": _cum_sl_part,
                                    "cum_gpu_calls": _cum_calls_part,
                                    "cum_gpu_cost_usd": _cum_cost_part,
                                    "hf_viability": _viab_g.to_compact_dict(),
                                    "hop_history": _gpu_mod.append_hop_history(
                                        _persisted_gr,
                                        frm="gpu",
                                        to="hf",
                                        reason=e_vox.kind,
                                        ts=_now_ev,
                                        slices=_done_gpu_u,
                                    ),
                                }
                                _new_gr_dict.pop("gpu_stay_retries", None)
                                _new_gr_json = _gpu_mod.dump_gpu_route_state(_new_gr_dict)
                                _requeue_res = await session.execute(
                                    update(Job)
                                    .where(Job.id == job.id, Job.status == JobStatus.RUNNING.value)
                                    .values(
                                        status=JobStatus.QUEUED.value,
                                        source_audio_path=getattr(job, "source_audio_path", None),
                                        gpu_route_state=_new_gr_json,
                                    )
                                    .execution_options(synchronize_session=False)
                                )
                                job.gpu_route_state = _new_gr_json
                                if not _requeue_res.rowcount:
                                    await session.rollback()
                                    if await _voice_job_cancelled(session, job):
                                        _gpu_mod.clear_job_rerouted(str(job.id))
                                        if not settings.is_admin(job.user_id):
                                            res_ref = await refund_or_release_job(
                                                session, job.user_id, str(job.id), reason="USER_CANCELLED"
                                            )
                                            if not res_ref.get("found"):
                                                from app.services.ledger import refund_job_seconds
                                                await refund_job_seconds(session, job.user_id, str(job.id))
                                            await session.commit()
                                        return False
                                    job.status = JobStatus.QUEUED.value
                                    await session.commit()
                                else:
                                    await session.commit()
                                    job.status = JobStatus.QUEUED.value

                                gpu_rerouted = True
                                logger.info(
                                    "gpu_job_summary job=%s user=%s outcome=rerouted_to_hf gpu_rerouted=True "
                                    "slices_done=%d slices_total=%d slice_calls=%d gpu_seconds_used=%.2f "
                                    "execution_s=%.3f delay_s=%.3f pure_queue_wait_s=%.3f failing_call_wait_s=%.3f "
                                    "queue_limit_s=%.1f claim_wait_s=%.1f rem_valve_s=%.1f cold_start_s=%.2f "
                                    "cold_workers=%d last_health_init=%d cost_est_usd=%.6f "
                                    "hop=%d cum_slices_on_gpu=%d cum_gpu_calls=%d cum_gpu_cost_usd=%.6f "
                                    "reroute_decision=reroute_hf hf_viable=%s hf_door_s=%.1f "
                                    "hf_viable_tokens=%d hf_viable_cap=%d hf_avail_s=%.1f reroute_reason=%s",
                                    job.id,
                                    job.user_id,
                                    _done_gpu_u,
                                    _tot_gpu_u,
                                    _calls_part,
                                    _rep_s_part,
                                    _exec_s_part,
                                    _delay_s_part,
                                    _pure_q_part,
                                    _fail_w_part,
                                    _q_lim_part,
                                    _claim_wait_s,
                                    _rem_v_part,
                                    _cold_s_part,
                                    _cold_wks_part,
                                    _h_init_part,
                                    _cost_part,
                                    _next_hop,
                                    _cum_sl_part,
                                    _cum_calls_part,
                                    _cum_cost_part,
                                    _viab_g.ok,
                                    _viab_g.door_s,
                                    _viab_g.viable_tokens,
                                    _viab_g.viable_cap,
                                    _viab_g.avail_s,
                                    e_vox.kind,
                                )
                                return False

                            # Phase C1 Trigger 2 (F3): runtime HF degradation streak ->
                            # clear sticky HF and re-escalate remaining slices onto GPU.
                            if isinstance(e_vox, _CloneEscalateToGpuSignal):
                                _now_re2 = time.time()
                                _re2_ok, _re2_why = await asyncio.to_thread(
                                    _gpu_mod.can_reescalate_to_gpu,
                                    _persisted_gr,
                                    user_id=job.user_id,
                                    is_paid=_dp_paid,
                                    is_admin=_dp_is_admin,
                                    trigger="degradation_streak",
                                    now=_now_re2,
                                    check_live_health=True,
                                )
                                if _re2_ok:
                                    _src_p_re2 = getattr(job, "source_audio_path", None)
                                    if _src_p_re2 and Path(_src_p_re2).is_file() and "temp" in str(_src_p_re2):
                                        _dp_ref_dir_re2 = settings.storage_root / "dp_refs"
                                        _dp_ref_dir_re2.mkdir(parents=True, exist_ok=True)
                                        _dp_ref_copy_re2 = _dp_ref_dir_re2 / f"{job.id}{Path(_src_p_re2).suffix or '.wav'}"
                                        shutil.copy2(_src_p_re2, _dp_ref_copy_re2)
                                        job.source_audio_path = str(_dp_ref_copy_re2)
                                    _gpu_mod.clear_job_rerouted(str(job.id))
                                    if (_ckpt_dir / "manifest.json").is_file():
                                        try:
                                            _mf_re2 = json.loads((_ckpt_dir / "manifest.json").read_text(encoding="utf-8"))
                                            if isinstance(_mf_re2, dict):
                                                _mf_re2.pop("gpu_rerouted", None)
                                                _mf_re2.pop("gpu_reroute_reason", None)
                                                (_ckpt_dir / "manifest.json").write_text(
                                                    json.dumps(_mf_re2, ensure_ascii=False), encoding="utf-8"
                                                )
                                        except Exception:
                                            pass
                                    _next_hop_re2 = int(_persisted_gr.get("hops") or 0) + 1
                                    _gr_re2 = dict(_persisted_gr)
                                    _gr_re2["route"] = "gpu"
                                    _gr_re2.pop("reroute_reason", None)
                                    _gr_re2.pop("hybrid", None)
                                    _gr_re2.pop("hybrid_since", None)
                                    _gr_re2.pop("hybrid_escalated", None)
                                    _gr_re2.pop("gpu_stay_retries", None)
                                    _gr_re2["hops"] = _next_hop_re2
                                    _gr_re2["last_hop_ts"] = round(_now_re2, 3)
                                    _gr_re2["hop_history"] = _gpu_mod.append_hop_history(
                                        _persisted_gr,
                                        frm="hf",
                                        to="gpu",
                                        reason=f"reesc:{e_vox.reason}",
                                        ts=_now_re2,
                                        slices=e_vox.completed_slices,
                                    )
                                    _gr_re2_json = _gpu_mod.dump_gpu_route_state(_gr_re2)
                                    await session.execute(
                                        update(Job)
                                        .where(Job.id == job.id, Job.status == JobStatus.RUNNING.value)
                                        .values(
                                            status=JobStatus.QUEUED.value,
                                            source_audio_path=getattr(job, "source_audio_path", None),
                                            gpu_route_state=_gr_re2_json,
                                        )
                                        .execution_options(synchronize_session=False)
                                    )
                                    await session.commit()
                                    job.status = JobStatus.QUEUED.value
                                    job.gpu_route_state = _gr_re2_json
                                    gpu_rerouted = True
                                    logger.info(
                                        "gpu_reroute_eval job=%s user=%s trigger=%s decision=reescalate_gpu "
                                        "hop=%d done_units=%d total_units=%d",
                                        job.id,
                                        job.user_id,
                                        e_vox.reason,
                                        _next_hop_re2,
                                        e_vox.completed_slices,
                                        e_vox.total_slices,
                                    )
                                    logger.info(
                                        "gpu_job_summary job=%s user=%s outcome=reescalated_to_gpu gpu_rerouted=False "
                                        "slices_done=%d slices_total=%d hop=%d cum_slices_on_gpu=%d "
                                        "cum_gpu_calls=%d cum_gpu_cost_usd=%.6f reroute_decision=reescalate_gpu "
                                        "reroute_reason=%s",
                                        job.id,
                                        job.user_id,
                                        e_vox.completed_slices,
                                        e_vox.total_slices,
                                        _next_hop_re2,
                                        int(_persisted_gr.get("cum_slices_on_gpu") or 0),
                                        int(_persisted_gr.get("cum_gpu_calls") or 0),
                                        float(_persisted_gr.get("cum_gpu_cost_usd") or 0.0),
                                        e_vox.reason,
                                    )
                                    return False

                            _is_cap_err = (
                                isinstance(e_vox, VoxCPMQuotaExhaustedError)
                                or is_voxcpm_capacity_or_congestion_error(e_vox)
                            )
                            if _dp_paid and _is_cap_err:
                                _done_u = int(_ckpt_progress.get("completed_units") or _prev_done or 0)
                                _tot_u = max(1, int(_ckpt_progress.get("total_units") or _est_units or 1))
                                # Phase C1 Trigger 1 (F3): Paid HF quota/congestion collapse ->
                                # bounded HF->GPU re-escalation (30 s cooldown + live /health check).
                                if not _use_gpu_route:
                                    _now_re1 = time.time()
                                    _re1_ok, _re1_why = await asyncio.to_thread(
                                        _gpu_mod.can_reescalate_to_gpu,
                                        _persisted_gr,
                                        user_id=job.user_id,
                                        is_paid=True,
                                        is_admin=_dp_is_admin,
                                        trigger="quota_exhausted",
                                        now=_now_re1,
                                        check_live_health=True,
                                    )
                                    if _re1_ok:
                                        _src_p_re1 = getattr(job, "source_audio_path", None)
                                        if _src_p_re1 and Path(_src_p_re1).is_file() and "temp" in str(_src_p_re1):
                                            _dp_ref_dir_re1 = settings.storage_root / "dp_refs"
                                            _dp_ref_dir_re1.mkdir(parents=True, exist_ok=True)
                                            _dp_ref_copy_re1 = _dp_ref_dir_re1 / f"{job.id}{Path(_src_p_re1).suffix or '.wav'}"
                                            shutil.copy2(_src_p_re1, _dp_ref_copy_re1)
                                            job.source_audio_path = str(_dp_ref_copy_re1)
                                        _gpu_mod.clear_job_rerouted(str(job.id))
                                        if (_ckpt_dir / "manifest.json").is_file():
                                            try:
                                                _mf_re1 = json.loads((_ckpt_dir / "manifest.json").read_text(encoding="utf-8"))
                                                if isinstance(_mf_re1, dict):
                                                    _mf_re1.pop("gpu_rerouted", None)
                                                    _mf_re1.pop("gpu_reroute_reason", None)
                                                    (_ckpt_dir / "manifest.json").write_text(
                                                        json.dumps(_mf_re1, ensure_ascii=False), encoding="utf-8"
                                                    )
                                            except Exception:
                                                pass
                                        _next_hop_re1 = int(_persisted_gr.get("hops") or 0) + 1
                                        _gr_re1 = dict(_persisted_gr)
                                        _gr_re1["route"] = "gpu"
                                        _gr_re1.pop("reroute_reason", None)
                                        _gr_re1.pop("hybrid", None)
                                        _gr_re1.pop("hybrid_since", None)
                                        _gr_re1.pop("hybrid_escalated", None)
                                        _gr_re1.pop("gpu_stay_retries", None)
                                        _gr_re1["hops"] = _next_hop_re1
                                        _gr_re1["last_hop_ts"] = round(_now_re1, 3)
                                        _gr_re1["hop_history"] = _gpu_mod.append_hop_history(
                                            _persisted_gr,
                                            frm="hf",
                                            to="gpu",
                                            reason="reesc:quota_exhausted",
                                            ts=_now_re1,
                                            slices=_done_u,
                                        )
                                        _gr_re1_json = _gpu_mod.dump_gpu_route_state(_gr_re1)
                                        await session.execute(
                                            update(Job)
                                            .where(Job.id == job.id, Job.status == JobStatus.RUNNING.value)
                                            .values(
                                                status=JobStatus.QUEUED.value,
                                                source_audio_path=getattr(job, "source_audio_path", None),
                                                gpu_route_state=_gr_re1_json,
                                            )
                                            .execution_options(synchronize_session=False)
                                        )
                                        await session.commit()
                                        job.status = JobStatus.QUEUED.value
                                        job.gpu_route_state = _gr_re1_json
                                        gpu_rerouted = True
                                        logger.info(
                                            "gpu_reroute_eval job=%s user=%s trigger=hf_quota_collapse decision=reescalate_gpu "
                                            "hop=%d done_units=%d total_units=%d",
                                            job.id,
                                            job.user_id,
                                            _next_hop_re1,
                                            _done_u,
                                            _tot_u,
                                        )
                                        logger.info(
                                            "gpu_job_summary job=%s user=%s outcome=reescalated_to_gpu gpu_rerouted=False "
                                            "slices_done=%d slices_total=%d hop=%d cum_slices_on_gpu=%d "
                                            "cum_gpu_calls=%d cum_gpu_cost_usd=%.6f reroute_decision=reescalate_gpu "
                                            "reroute_reason=hf_quota_collapse",
                                            job.id,
                                            job.user_id,
                                            _done_u,
                                            _tot_u,
                                            _next_hop_re1,
                                            int(_persisted_gr.get("cum_slices_on_gpu") or 0),
                                            int(_persisted_gr.get("cum_gpu_calls") or 0),
                                            float(_persisted_gr.get("cum_gpu_cost_usd") or 0.0),
                                        )
                                        return False
                                if is_clone_session_slices_enabled() and float(_ckpt_progress.get("remaining_gpu_s") or 0.0) > 0:
                                    _rem_gpu_s = round(float(_ckpt_progress["remaining_gpu_s"]), 2)
                                else:
                                    _rem_gpu_s = round(
                                        max(1, _tot_u - _done_u) * _est_gate_s * _hf_ledger.PRE_JOB_SAFETY_MULTIPLIER,
                                        2,
                                    )
                                _pinned_sp = _ckpt_progress.get("pinned_space") or getattr(
                                    engine_inst, "pinned_space", None
                                )
                                _dp_repark = bool(
                                    _dp_choice_state
                                    and _dp_choice_state.get("prompt_message_id")
                                )
                                _src_path = getattr(job, "source_audio_path", None)
                                if _src_path and Path(_src_path).is_file() and "temp" in str(_src_path):
                                    _dp_ref_dir = settings.storage_root / "dp_refs"
                                    _dp_ref_dir.mkdir(parents=True, exist_ok=True)
                                    _dp_ref_copy = _dp_ref_dir / f"{job.id}{Path(_src_path).suffix or '.wav'}"
                                    shutil.copy2(_src_path, _dp_ref_copy)
                                    job.source_audio_path = str(_dp_ref_copy)

                                if _dp_repark and _dp_choice_state is not None:
                                    _dp_state = dict(_dp_choice_state)
                                    _dp_state["parked_at"] = time.time()
                                    _dp_state.pop("resumed_at", None)
                                    _dp_state["completed_units"] = _done_u
                                    _dp_state["total_units"] = _tot_u
                                    _dp_state["needed_gpu_s"] = _rem_gpu_s
                                    _dp_state["pinned_space"] = str(_pinned_sp) if _pinned_sp else None
                                    _dp_state["worker_host"] = _vc.current_worker_host()
                                else:
                                    _dp_state = _vc.new_choice_state(
                                        _vc.KIND_CLONE,
                                        completed_units=_done_u,
                                        total_units=_tot_u,
                                        needed_gpu_s=_rem_gpu_s,
                                        pinned_space=_pinned_sp,
                                        worker_host=_vc.current_worker_host(),
                                    )
                                job.status = JobStatus.WAITING_CHOICE.value
                                job.voice_choice_state = _vc.dump_choice_state(_dp_state)
                                await session.commit()
                                parked = True
                                if bot is not None:
                                    if _dp_repark:
                                        await _vc.refresh_choice_prompt(
                                            bot,
                                            chat_id=_dp_state.get("prompt_chat_id") or target_chat_id,
                                            message_id=_dp_state.get("prompt_message_id"),
                                            job_id=str(job.id),
                                            kind=_vc.KIND_CLONE,
                                            lang=lang,
                                            state=_dp_state,
                                        )
                                    else:
                                        _dp_mid = await _vc.deliver_choice_prompt(
                                            bot,
                                            chat_id=target_chat_id,
                                            message_id=target_msg_id,
                                            job_id=str(job.id),
                                            kind=_vc.KIND_CLONE,
                                            lang=lang,
                                            state=_dp_state,
                                        )
                                        if _dp_mid:
                                            _dp_state["prompt_chat_id"] = target_chat_id
                                            _dp_state["prompt_message_id"] = _dp_mid
                                            job.voice_choice_state = _vc.dump_choice_state(_dp_state)
                                            await session.commit()
                                logger.info(
                                    "Voice job %s parked (WAITING_CHOICE) at chunk %d/%d: %s",
                                    job.id,
                                    _done_u,
                                    _tot_u,
                                    e_vox,
                                )
                                _paid_q_refs = int(getattr(engine_inst, "quota_refusals", 0) or 0)
                                _paid_sp_tos = dict(getattr(engine_inst, "space_timeouts", None) or {})
                                _paid_reason_tag = (
                                    "quota_exhausted"
                                    if isinstance(e_vox, VoxCPMQuotaExhaustedError)
                                    else ("mixed_congestion" if _paid_q_refs > 0 else "space_timeout")
                                )
                                logger.info(
                                    "dp_park_event action=parked tier=paid kind=clone job=%s user=%s reason=%s done_units=%d total_units=%d needed_gpu_s=%.1f space_timeouts=%s quota_refusals=%d repark=%s",
                                    job.id,
                                    job.user_id,
                                    _paid_reason_tag,
                                    _done_u,
                                    _tot_u,
                                    _rem_gpu_s,
                                    _paid_sp_tos,
                                    _paid_q_refs,
                                    _dp_repark,
                                )
                                return False

                            if (not _dp_paid) and _is_cap_err:
                                if await _voice_job_cancelled(session, job):
                                    if not settings.is_admin(job.user_id):
                                        res_ref = await refund_or_release_job(
                                            session, job.user_id, str(job.id), reason="USER_CANCELLED"
                                        )
                                        if not res_ref.get("found"):
                                            from app.services.ledger import refund_job_seconds
                                            await refund_job_seconds(session, job.user_id, str(job.id))
                                        await session.commit()
                                    return False

                                _done_u = int(_ckpt_progress.get("completed_units") or _prev_done or 0)
                                _tot_u = max(1, int(_ckpt_progress.get("total_units") or _est_units or 1))
                                _pinned_sp = _ckpt_progress.get("pinned_space") or getattr(
                                    engine_inst, "pinned_space", None
                                )
                                if is_clone_session_slices_enabled():
                                    _all_sess_slices = plan_session_slices(clean_text)
                                    _next_slice_txt = (
                                        _all_sess_slices[min(_done_u, len(_all_sess_slices) - 1)]
                                        if _all_sess_slices
                                        else clean_text
                                    )
                                    _next_door_s = float(
                                        _hf_ledger.effective_session_admission_gate_s(
                                            len(_next_slice_txt), _pinned_sp
                                        )
                                    )
                                    if float(_ckpt_progress.get("remaining_gpu_s") or 0.0) > 0:
                                        _rem_gpu_s = round(float(_ckpt_progress["remaining_gpu_s"]), 2)
                                    else:
                                        _rem_sl = _all_sess_slices[_done_u:] or _all_sess_slices[-1:]
                                        _rem_gpu_s = round(
                                            sum(_hf_ledger.session_call_gate_s(len(s)) for s in _rem_sl)
                                            * _hf_ledger.PRE_JOB_SAFETY_MULTIPLIER,
                                            2,
                                        )
                                else:
                                    _next_door_s = max(
                                        45.0, float(_est_gate_s or _hf_ledger.DEFAULT_SPACE_GATE_S)
                                    )
                                    _rem_gpu_s = round(
                                        max(1, _tot_u - _done_u)
                                        * _est_gate_s
                                        * _hf_ledger.PRE_JOB_SAFETY_MULTIPLIER,
                                        2,
                                    )

                                _is_free_cong = is_voxcpm_free_congestion_error(
                                    e_vox, engine_inst, req_gate_s=_next_door_s
                                )
                                _free_parked_cnt = 0
                                if _is_free_cong:
                                    from app.services.queue import (
                                        MAX_GLOBAL_FREE_PARKED_JOBS,
                                        count_free_parked_clone_jobs,
                                    )

                                    _free_parked_cnt = await count_free_parked_clone_jobs(session)

                                if _is_free_cong and _free_parked_cnt < MAX_GLOBAL_FREE_PARKED_JOBS:
                                    _dp_repark = bool(
                                        _dp_choice_state
                                        and _dp_choice_state.get("prompt_message_id")
                                    )
                                    _src_path = getattr(job, "source_audio_path", None)
                                    if _src_path and Path(_src_path).is_file() and "temp" in str(_src_path):
                                        _dp_ref_dir = settings.storage_root / "dp_refs"
                                        _dp_ref_dir.mkdir(parents=True, exist_ok=True)
                                        _dp_ref_copy = _dp_ref_dir / f"{job.id}{Path(_src_path).suffix or '.wav'}"
                                        shutil.copy2(_src_path, _dp_ref_copy)
                                        job.source_audio_path = str(_dp_ref_copy)

                                    if _dp_choice_state is not None:
                                        _now_park_ts = time.time()
                                        _dp_state = dict(_dp_choice_state)
                                        # §2.2: preserve first_parked_at across re-parks even when prompt_message_id was None;
                                        # backfill from prior parked_at on legacy rows.
                                        if not float(_dp_state.get("first_parked_at") or 0.0):
                                            _dp_state["first_parked_at"] = float(
                                                _dp_choice_state.get("parked_at") or _now_park_ts
                                            )
                                        _dp_state["parked_at"] = _now_park_ts
                                        _dp_state.pop("resumed_at", None)
                                        _dp_state["completed_units"] = _done_u
                                        _dp_state["total_units"] = _tot_u
                                        _dp_state["needed_gpu_s"] = _rem_gpu_s
                                        _dp_state["pinned_space"] = str(_pinned_sp) if _pinned_sp else None
                                        _dp_state["worker_host"] = _vc.current_worker_host()
                                        _dp_state["tier"] = _vc.TIER_FREE
                                        _dp_state["park_reason"] = _vc.PARK_REASON_CONGESTION
                                        _dp_state["next_door_s"] = round(_next_door_s, 2)
                                    else:
                                        _dp_state = _vc.new_choice_state(
                                            _vc.KIND_CLONE,
                                            completed_units=_done_u,
                                            total_units=_tot_u,
                                            needed_gpu_s=_rem_gpu_s,
                                            pinned_space=_pinned_sp,
                                            worker_host=_vc.current_worker_host(),
                                            tier=_vc.TIER_FREE,
                                            park_reason=_vc.PARK_REASON_CONGESTION,
                                            next_door_s=_next_door_s,
                                        )
                                    job.status = JobStatus.WAITING_CHOICE.value
                                    job.voice_choice_state = _vc.dump_choice_state(_dp_state)
                                    await session.commit()
                                    parked = True
                                    if bot is not None:
                                        if _dp_repark:
                                            await _vc.refresh_choice_prompt(
                                                bot,
                                                chat_id=_dp_state.get("prompt_chat_id") or target_chat_id,
                                                message_id=_dp_state.get("prompt_message_id"),
                                                job_id=str(job.id),
                                                kind=_vc.KIND_CLONE,
                                                lang=lang,
                                                state=_dp_state,
                                            )
                                        else:
                                            _dp_mid = await _vc.deliver_choice_prompt(
                                                bot,
                                                chat_id=target_chat_id,
                                                message_id=target_msg_id,
                                                job_id=str(job.id),
                                                kind=_vc.KIND_CLONE,
                                                lang=lang,
                                                state=_dp_state,
                                            )
                                            if _dp_mid:
                                                _dp_state["prompt_chat_id"] = target_chat_id
                                                _dp_state["prompt_message_id"] = _dp_mid
                                                job.voice_choice_state = _vc.dump_choice_state(_dp_state)
                                                await session.commit()
                                    _free_q_refs = int(getattr(engine_inst, "quota_refusals", 0) or 0)
                                    _free_sp_tos = dict(getattr(engine_inst, "space_timeouts", None) or {})
                                    _free_saw_quota = (
                                        _free_q_refs > 0
                                        or isinstance(e_vox, VoxCPMQuotaExhaustedError)
                                        or (_vx_quota_failure_kind(str(e_vox).lower()) is not None)
                                    )
                                    if _free_saw_quota and _free_sp_tos:
                                        _free_reason_tag = "mixed_congestion"
                                    elif _free_saw_quota:
                                        _free_reason_tag = "space_quota_congestion"
                                    else:
                                        _free_reason_tag = "space_timeout"
                                    logger.info(
                                        "dp_park_event action=parked tier=free kind=clone job=%s user=%s reason=%s done_units=%d total_units=%d needed_gpu_s=%.1f space_timeouts=%s quota_refusals=%d repark=%s",
                                        job.id,
                                        job.user_id,
                                        _free_reason_tag,
                                        _done_u,
                                        _tot_u,
                                        _rem_gpu_s,
                                        _free_sp_tos,
                                        _free_q_refs,
                                        _dp_repark,
                                    )
                                    return False

                                # Trigger B (Free Clone GPU Batch Overflow, 2026-12-02): runtime
                                # VoxCPMQuotaExhaustedError with zero solvent tokens promotes into
                                # WAITING_CHOICE gpu_overflow queue instead of failing fast — copying
                                # temp -> dp_refs and setting parked=True so artifacts survive.
                                from app.services import free_gpu_overflow as _free_gpu

                                if (
                                    isinstance(e_vox, VoxCPMQuotaExhaustedError)
                                    and _free_gpu.free_gpu_overflow_enabled()
                                ):
                                    _pool_snap_b = _hf_ledger.load_pool_state(force=True)
                                    try:
                                        _has_solvent_b = bool(
                                            _hf_ledger.has_solvent_token_at_gate(
                                                _next_door_s, state=_pool_snap_b
                                            )
                                        )
                                    except TypeError:
                                        _has_solvent_b = bool(
                                            _hf_ledger.has_solvent_token_at_gate(_next_door_s)
                                        )
                                    if not _has_solvent_b:
                                        _now_b = time.time()
                                        _dec_b = _free_gpu.check_promotion_guards(
                                            int(job.user_id),
                                            getattr(job, "input_text", None),
                                            now=_now_b,
                                        )
                                        if _dec_b.allowed:
                                            _dp_repark_b = bool(
                                                _dp_choice_state
                                                and _dp_choice_state.get("prompt_message_id")
                                            )
                                            _src_path_b = getattr(job, "source_audio_path", None)
                                            if (
                                                _src_path_b
                                                and Path(_src_path_b).is_file()
                                                and "temp" in str(_src_path_b)
                                            ):
                                                _dp_ref_dir_b = settings.storage_root / "dp_refs"
                                                _dp_ref_dir_b.mkdir(parents=True, exist_ok=True)
                                                _dp_ref_copy_b = (
                                                    _dp_ref_dir_b
                                                    / f"{job.id}{Path(_src_path_b).suffix or '.wav'}"
                                                )
                                                shutil.copy2(_src_path_b, _dp_ref_copy_b)
                                                job.source_audio_path = str(_dp_ref_copy_b)

                                            if _dp_choice_state is not None:
                                                _dp_state_b = dict(_dp_choice_state)
                                                if not float(_dp_state_b.get("first_parked_at") or 0.0):
                                                    _dp_state_b["first_parked_at"] = float(
                                                        _dp_choice_state.get("parked_at") or _now_b
                                                    )
                                                _dp_state_b["parked_at"] = _now_b
                                                _dp_state_b.pop("resumed_at", None)
                                                _dp_state_b["completed_units"] = _done_u
                                                _dp_state_b["total_units"] = _tot_u
                                                _dp_state_b["needed_gpu_s"] = _rem_gpu_s
                                                _dp_state_b["pinned_space"] = (
                                                    str(_pinned_sp) if _pinned_sp else None
                                                )
                                                _dp_state_b["worker_host"] = _vc.current_worker_host()
                                                _dp_state_b["tier"] = _vc.TIER_FREE
                                                _dp_state_b["park_reason"] = "quota_exhausted"
                                                _dp_state_b["next_door_s"] = round(_next_door_s, 2)
                                            else:
                                                _dp_state_b = _vc.new_choice_state(
                                                    _vc.KIND_CLONE,
                                                    completed_units=_done_u,
                                                    total_units=_tot_u,
                                                    needed_gpu_s=_rem_gpu_s,
                                                    pinned_space=_pinned_sp,
                                                    worker_host=_vc.current_worker_host(),
                                                    tier=_vc.TIER_FREE,
                                                    park_reason="quota_exhausted",
                                                    next_door_s=_next_door_s,
                                                )
                                            _dp_state_b["gpu_overflow"] = _free_gpu.build_gpu_overflow_meta(
                                                _free_gpu.TRIGGER_RUNTIME_QUOTA,
                                                now=_now_b,
                                            )
                                            job.status = JobStatus.WAITING_CHOICE.value
                                            job.voice_choice_state = _vc.dump_choice_state(_dp_state_b)
                                            await session.commit()
                                            parked = True
                                            _free_gpu.record_free_gpu_promotion(
                                                int(job.user_id),
                                                getattr(job, "input_text", None),
                                                job_id=str(job.id),
                                                now=_now_b,
                                            )
                                            if bot is not None:
                                                if _dp_repark_b:
                                                    await _vc.refresh_choice_prompt(
                                                        bot,
                                                        chat_id=_dp_state_b.get("prompt_chat_id")
                                                        or target_chat_id,
                                                        message_id=_dp_state_b.get("prompt_message_id"),
                                                        job_id=str(job.id),
                                                        kind=_vc.KIND_CLONE,
                                                        lang=lang,
                                                        state=_dp_state_b,
                                                    )
                                                else:
                                                    _dp_mid_b = await _vc.deliver_choice_prompt(
                                                        bot,
                                                        chat_id=target_chat_id,
                                                        message_id=target_msg_id,
                                                        job_id=str(job.id),
                                                        kind=_vc.KIND_CLONE,
                                                        lang=lang,
                                                        state=_dp_state_b,
                                                    )
                                                    if _dp_mid_b:
                                                        _dp_state_b["prompt_chat_id"] = target_chat_id
                                                        _dp_state_b["prompt_message_id"] = _dp_mid_b
                                                        job.voice_choice_state = _vc.dump_choice_state(
                                                            _dp_state_b
                                                        )
                                                        await session.commit()
                                            logger.info(
                                                "free_gpu_event action=promoted trigger=%s job=%s user=%s done_units=%d total_units=%d",
                                                _free_gpu.TRIGGER_RUNTIME_QUOTA,
                                                job.id,
                                                job.user_id,
                                                _done_u,
                                                _tot_u,
                                            )
                                            return False
                                        else:
                                            if _dec_b.reason in ("per_user", "dedup_user_24h", "dedup_sybil"):
                                                _free_gpu.record_free_block_reason(_dec_b.reason, now=_now_b)
                                            logger.info(
                                                "free_gpu_event action=skipped_guard trigger=%s reason=%s job=%s user=%s",
                                                _free_gpu.TRIGGER_RUNTIME_QUOTA,
                                                _dec_b.reason,
                                                job.id,
                                                job.user_id,
                                            )

                                # §4.5 Runtime fallback (ONLY when hf_home_key_enabled / canary is active
                                # for this Free user and VoxCPM hit quota exhaustion after home-key + shared-pool walk):
                                # - NEVER splice local-voice audio mid-WAV.
                                # - Curated personas: discard partial VoxCPM audio and re-render the FULL text
                                #   once on a gender-matched free system voice (`nara`), charging daily allowance
                                #   (NOT the 180 s VoxCPM sub-cap).
                                # - Own-voice: NEVER silently substitute a local voice; refund 100% (0 s deducted),
                                #   mark FAILED, and offer a 1-tap inline button to render in a free system voice.
                                _hk_runtime_active = (
                                    (not _dp_paid)
                                    and (not _is_free_cong)
                                    and _hf_ledger.is_hf_home_key_active_for_user(job.user_id)
                                )
                                _is_curated_persona_job = bool(
                                    getattr(job, "preset_voice", None)
                                    and not getattr(job, "source_audio_path", None)
                                )
                                _hk_persona_rescued = False
                                if _hk_runtime_active and _is_curated_persona_job:
                                    try:
                                        from app.services.queue import pick_gender_matched_local_voice
                                        from app.services.recap_engine.nara_tts_engine import (
                                            NaraTTSEngine,
                                            get_nara_base_url,
                                            record_nara_job_outcome,
                                        )

                                        if get_nara_base_url():
                                            _local_slug = pick_gender_matched_local_voice(
                                                preset_voice=getattr(job, "preset_voice", None),
                                                gender_preset=_job_gender,
                                            )
                                            # Discard any partial VoxCPM output so we NEVER splice mid-WAV.
                                            try:
                                                converted_wav_path.unlink(missing_ok=True)
                                            except OSError:
                                                pass
                                            _nara_rt_eng = NaraTTSEngine(
                                                work_dir=temp_dir,
                                                rate=job.speed_preset or DEFAULT_SPEED,
                                                normalize_numbers=False,
                                            )
                                            loop_rt = asyncio.get_running_loop()
                                            await loop_rt.run_in_executor(
                                                None,
                                                functools.partial(
                                                    _nara_rt_eng.generate_channel99_voice,
                                                    clean_text,
                                                    _local_slug,
                                                    output_path=converted_wav_path,
                                                ),
                                            )
                                            if converted_wav_path.is_file() and converted_wav_path.stat().st_size > 100:
                                                record_nara_job_outcome(kind="standalone", fell_back=False)
                                                job.engine = "nara"
                                                job.preset_voice = _local_slug
                                                _vc.cleanup_clone_park_artifacts(str(job.id), None)
                                                _hk_persona_rescued = True
                                                logger.info(
                                                    "Free persona job %s rescued via full-text local voice '%s' "
                                                    "(no mid-WAV splice; VoxCPM sub-cap untouched)",
                                                    job.id,
                                                    _local_slug,
                                                )
                                    except Exception as _hk_nara_err:
                                        logger.warning(
                                            "Free persona job %s local-voice runtime rescue failed (%s); "
                                            "falling through to clean 100%% refund.",
                                            job.id,
                                            _hk_nara_err,
                                        )

                                if _hk_persona_rescued:
                                    # Proceed cleanly to Stage 4 delivery & billing (daily allowance, not VoxCPM cap).
                                    pass
                                else:
                                    # Free + quota exhaustion (or global Free park cap full) -> fail-fast + instant restore
                                    # (0 s deducted, never fall back to Edge/persona).
                                    if not settings.is_admin(job.user_id):
                                        res_ref = await refund_or_release_job(
                                            session, job.user_id, str(job.id), reason="JOB_FAILED"
                                        )
                                        if not res_ref.get("found"):
                                            from app.services.ledger import refund_job_seconds
                                            await refund_job_seconds(session, job.user_id, str(job.id))
                                    mb = await get_minute_balance(session, job.user_id)
                                    bal_label = _format_free_balance_label(mb.clone_spendable_seconds)
                                    _ff_reason = (
                                        "free_park_cap"
                                        if _is_free_cong
                                        else "quota_exhausted"
                                    )
                                    if _is_free_cong:
                                        quota_msg = t(
                                            "worker_error_free_park_cap",
                                            lang,
                                            bal=bal_label,
                                        )
                                    else:
                                        eta_label = _vc.quota_reset_estimate_label(needed_gpu_s=_rem_needed_gpu_s)
                                        quota_msg = t(
                                            "worker_error_quota_exhausted",
                                            lang,
                                            eta=eta_label,
                                            bal=bal_label,
                                        )
                                    job.status = JobStatus.FAILED.value
                                    job.error_message = quota_msg
                                    job.finished_at = utc_now()
                                    await session.commit()
                                    if _hk_runtime_active and not _is_curated_persona_job and bot is not None:
                                        # §4.5 Own-voice fence: 0 s deducted, NEVER auto-substitute;
                                        # offer a 1-tap opt-in button to render saved text in a free system voice.
                                        try:
                                            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

                                            _hk_kb = InlineKeyboardMarkup(
                                                inline_keyboard=[[
                                                    InlineKeyboardButton(
                                                        text=t("hk_btn_continue_local_voice", lang),
                                                        callback_data=f"hk:local:{job.id}",
                                                    )
                                                ]]
                                            )
                                            _own_msg = quota_msg + "\n\n" + t("hk_own_voice_runtime_prompt", lang)
                                            if target_msg_id:
                                                await bot.edit_message_text(
                                                    chat_id=target_chat_id,
                                                    message_id=target_msg_id,
                                                    text=_own_msg,
                                                    reply_markup=_hk_kb,
                                                    parse_mode="HTML",
                                                )
                                            else:
                                                await bot.send_message(
                                                    chat_id=target_chat_id,
                                                    text=_own_msg,
                                                    reply_markup=_hk_kb,
                                                    parse_mode="HTML",
                                                )
                                        except Exception:
                                            await safe_edit_status(bot, target_chat_id, target_msg_id, quota_msg)
                                    else:
                                        await safe_edit_status(bot, target_chat_id, target_msg_id, quota_msg)
                                    logger.info(
                                        "Free voice job %s failed-fast on quota/congestion (reason=%s, 0s deducted): %s",
                                        job.id,
                                        _ff_reason,
                                        e_vox,
                                    )
                                    return False

                            if not _hk_persona_rescued:
                                raise
                            break
                finally:
                    _vox_runtime_seconds = round(max(0.0, time.monotonic() - _vox_t0), 3)
            else:
                raise RuntimeError(
                    "Legacy trained voice model is no longer supported. "
                    "Please re-clone the voice with a short reference audio using VoxCPM2."
                )
        finally:
            await tracker.stop_ticker()

        # Transparency (fix 2026-10-29): the engine also falls back to
        # Edge TTS internally without raising, so read its flag — the
        # delivery note below must fire for that common path too, not
        # only when the engine raised into the except block above.
        if getattr(engine_inst, "last_fallback_used", False):
            used_fallback = True
        # Batch BU: the engine cloned from a trimmed reference when
        # the uploaded sample exceeded the 50 s Space cap — the
        # delivery note below must disclose that too.
        if getattr(engine_inst, "last_reference_trimmed", False):
            reference_trimmed = True

        # Stage 4: Preparing Output and Deducting Balance
        await tracker.update_step(4)
        duration_seconds = get_wav_duration_seconds(converted_wav_path)

        # Truncation gate (hunt #6): nothing compared the produced
        # audio against the submitted text, so a silently truncated
        # synthesis was charged and delivered as SUCCESS — the exact
        # 2026-10-29 incident (847 chars shipped in 23 s). Fail the
        # job instead (the failure path refunds any debit and tells
        # the user why) when the pace is physically implausible.
        implausible = _implausible_audio_reason(
            clean_text, duration_seconds, job_speed_preset
        )
        if implausible:
            raise RuntimeError(implausible)

        if not (converted_wav_path.is_file() and converted_wav_path.stat().st_size > 0):
            raise RuntimeError("Synthesized output audio file is missing or empty")

        # Owner rule (2026-12-07): once output audio exists and is valid,
        # stage it durably outside temp_dir; any subsequent DB or delivery
        # failure must NEVER mark the job FAILED.
        synthesis_completed = True
        eff_preset_voice = _safe_orm_attr(job, "preset_voice", job_preset_voice)
        eff_engine_val = _safe_orm_attr(job, "engine", job_engine)
        eff_source_audio_path = _safe_orm_attr(job, "source_audio_path", job_source_audio_path)
        _staged_meta = _stage_clone_completion(
            job_id=job_id,
            user_id=user_id,
            converted_wav_path=converted_wav_path,
            out_filename=out_filename,
            duration_seconds=int(duration_seconds or 0),
            used_fallback=bool(used_fallback),
            reference_trimmed=bool(reference_trimmed),
            is_nara=bool(is_nara),
            use_gpu_route=bool(_use_gpu_route),
            vox_runtime_seconds=float(_vox_runtime_seconds),
            gpu_cost_usd_final=_gpu_cost_usd_final,
            gpu_reported_s_final=float(_gpu_reported_s_final),
            gpu_calls_final=int(_gpu_calls_final),
            model_name=model_name_scalar,
            display_name=str(display_name or model_name_scalar),
            lang=lang,
            preset_voice=eff_preset_voice,
            source_audio_path=eff_source_audio_path,
            model_id=job_model_id,
            engine_value=eff_engine_val,
            auto_deliver=bool(getattr(job, "auto_deliver", job_auto_deliver)),
            is_paid=bool(_dp_paid),
            target_chat_id=target_chat_id,
            target_msg_id=target_msg_id,
        )
        ok_done, completion_parked = await _complete_synthesized_voice_job(
            session=session,
            job=job,
            bot=bot,
            job_id=job_id,
            user_id=user_id,
            target_chat_id=target_chat_id,
            target_msg_id=target_msg_id,
            meta=_staged_meta,
            prior_dp_choice_state=_dp_choice_state,
        )
        return ok_done

    except Exception as exc:
        # Owner rule hard guard (2026-12-07): once output audio exists and is
        # valid, a persistence/delivery exception must NEVER overwrite the job
        # to FAILED (except deterministic insufficient-balance rejections).
        if synthesis_completed and not _is_non_retryable_billing_error(exc):
            if _staged_meta is not None:
                await _park_completion_pending_job(
                    session=session,
                    job=job,
                    job_id=job_id,
                    user_id=user_id,
                    meta=_staged_meta,
                    prior_dp_choice_state=_dp_choice_state,
                    attempts=1,
                    last_error=exc,
                )
            else:
                await _rollback_preserving_scalars_worker(session)
                logger.error(
                    "clone_completion_unexpected_error job=%s user=%s err=%s: %s",
                    job_id,
                    user_id,
                    type(exc).__name__,
                    exc,
                )
            completion_parked = True
            return False

        # Clear any failed/PendingRollback transaction state without leaving ORM
        # rows expired, and check cancel state via pure scalar SELECT (never refresh).
        await _rollback_preserving_scalars_worker(session)
        cur_status = None
        try:
            cur_status = (
                await session.execute(select(Job.status).where(Job.id == job_id))
            ).scalar_one_or_none()
        except Exception:
            cur_status = _safe_orm_attr(job, "status", None)

        if cur_status == JobStatus.CANCELLED.value:
            if not settings.is_admin(user_id):
                try:
                    res_ref = await refund_or_release_job(
                        session, user_id, job_id, reason="USER_CANCELLED"
                    )
                    if not res_ref.get("found"):
                        from app.services.ledger import refund_job_seconds
                        await refund_job_seconds(session, user_id, job_id)
                    await session.commit()
                except Exception:
                    pass
            _sync_job_scalars(job, {"status": JobStatus.CANCELLED.value})
            return False

        logger.exception("Voice job %s failed: %s", job_id, exc)
        # Store/post only the curated message (audit fix 2026-11-03):
        # the raw exception text is in the log line above; the stored
        # error_message is rendered verbatim by the Mini App and the
        # status card below quotes it to the user.
        user_error = _user_facing_worker_error(exc, lang)
        fail_ts = utc_now()
        await session.execute(
            update(Job)
            .where(Job.id == job_id, Job.status != JobStatus.CANCELLED.value)
            .values(
                status=JobStatus.FAILED.value,
                error_message=user_error,
                finished_at=fail_ts,
            )
            .execution_options(synchronize_session=False)
        )

        # Refund or release reservation if any hold/debit occurred for this job
        if not settings.is_admin(user_id):
            res_ref = await refund_or_release_job(
                session, user_id, job_id, reason="JOB_FAILED"
            )
            if not res_ref.get("found"):
                from app.services.ledger import refund_job_seconds
                await refund_job_seconds(session, user_id, job_id)

        await session.commit()
        _sync_job_scalars(
            job,
            {
                "status": JobStatus.FAILED.value,
                "error_message": user_error,
                "finished_at": fail_ts,
            },
        )

        fail_msg = build_voice_failure_message(
            lang,
            job_id=job_id,
            reason=user_error,
            refunded=not settings.is_admin(user_id),
        )
        await safe_edit_status(bot, target_chat_id, target_msg_id, fail_msg)
        return False

    finally:
        _abort_event.set()
        if _clone_lease_registered:
            unregister_active_clone_job(job_id)
        if _hf_in_flight_acquired:
            _hf_ledger.release_in_flight_gpu(job_id)
        if not (parked or gpu_rerouted or completion_parked):
            try:
                from app.services import gpu_runpod as _gpu_cleanup_mod

                _gpu_cleanup_mod.clear_job_rerouted(job_id)
            except Exception:
                pass
        if tracker:
            await tracker.stop_ticker()
        # Phase A1 (F4): defer temp_dir/dp_refs deletion until the executor future finishes
        # or a 5 s grace elapses so cleanup never races a dying thread.
        _preserve_artifacts = bool(parked or gpu_rerouted or completion_parked)
        _cur_src_clean = _safe_orm_attr(job, "source_audio_path", job_source_audio_path)

        def _cleanup_dirs() -> None:
            shutil.rmtree(temp_dir, ignore_errors=True)
            if not _preserve_artifacts:
                _vc.cleanup_clone_park_artifacts(job_id, _cur_src_clean)
                if _cur_src_clean:
                    try:
                        p = Path(_cur_src_clean)
                        if p.is_file() and ("temp" in str(p) or "dp_refs" in str(p)):
                            p.unlink(missing_ok=True)
                    except Exception:
                        pass

        if _synth_exec_fut is not None and not _synth_exec_fut.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(_synth_exec_fut),
                    timeout=_CLONE_ABORT_CLEANUP_GRACE_S,
                )
            except BaseException:
                pass
            if not _synth_exec_fut.done():
                _synth_exec_fut.add_done_callback(lambda _f: _cleanup_dirs())
        _cleanup_dirs()


# Batch AJ (M11): base voice job deadline (progress-aware scaling in _compute_voice_job_deadline_seconds).
VOICE_JOB_DEADLINE_SECONDS = 1800
VOICE_JOB_DEADLINE_MAX_SECONDS = 5400
VOICE_JOB_DEADLINE_PER_SLICE_SECONDS = 150


def _compute_voice_job_deadline_seconds(job: Job | None) -> float:
    """Progress-aware voice-job deadline: ``min(5400, max(1800, planned_slices * 150))``.

    Preserves tightened override/test values when ``VOICE_JOB_DEADLINE_SECONDS < 1800``.
    """
    base = float(VOICE_JOB_DEADLINE_SECONDS)
    if base < 1800.0:
        return base
    planned_slices = 1
    if job is not None:
        raw_txt = getattr(job, "input_text", None) or ""
        if raw_txt:
            try:
                planned_slices = max(1, len(plan_session_slices(str(raw_txt))))
            except Exception:
                planned_slices = 1
        else:
            vc = _vc.parse_choice_state(getattr(job, "voice_choice_state", None))
            if vc and int(vc.get("total_units") or 0) > 1:
                planned_slices = int(vc["total_units"])
    return float(
        min(
            VOICE_JOB_DEADLINE_MAX_SECONDS,
            max(int(base), planned_slices * VOICE_JOB_DEADLINE_PER_SLICE_SECONDS),
        )
    )


async def _fail_timed_out_job(job_id: str) -> None:
    """Mark a deadline-killed job FAILED and refund any partial
    charge, in a fresh session (the processing session was cancelled
    mid-flight and cannot be trusted).

    Clone Completion Resilience (2026-12-07): if validated synthesized audio
    is already staged on disk, re-queue for completion instead of failing.
    """
    try:
        async with AsyncSessionLocal() as session:
            job = await session.get(Job, job_id)
            if job is None or job.status not in (
                JobStatus.QUEUED.value,
                JobStatus.RUNNING.value,
            ):
                return
            _hf_ledger.release_in_flight_gpu(str(job.id))
            if has_staged_clone_completion(str(job.id)):
                cur_vc = _vc.parse_choice_state(getattr(job, "voice_choice_state", None)) or {}
                cur_vc.setdefault("v", 1)
                cur_vc["kind"] = _vc.KIND_CLONE
                cur_vc["park_reason"] = _vc.PARK_REASON_COMPLETION_PENDING
                cur_vc["completion_pending"] = True
                cur_vc["worker_host"] = _vc.current_worker_host()
                job.status = JobStatus.QUEUED.value
                job.voice_choice_state = _vc.dump_choice_state(cur_vc)
                await session.commit()
                logger.warning(
                    "Timed-out voice job %s already has valid staged completion audio; "
                    "re-queued for completion instead of failing.",
                    job_id,
                )
                return
            job.status = JobStatus.FAILED.value
            job.error_message = "Voice job timed out (worker deadline exceeded)"
            job.finished_at = utc_now()
            if not settings.is_admin(job.user_id):
                res_ref = await refund_or_release_job(
                    session, job.user_id, str(job.id), reason="WORKER_TIMEOUT"
                )
                if not res_ref.get("found"):
                    from app.services.ledger import refund_job_seconds
                    await refund_job_seconds(session, job.user_id, str(job.id))
            await session.commit()
    except Exception as exc:
        logger.warning("Could not fail timed-out job %s: %s", job_id, exc)


async def _fail_timed_out_recap_job(job_id: str) -> None:
    """Fail a recap job that exceeded its worker deadline and issue an auto-refund.

    Recap Completion Resilience (2026-12-07): if rendered recap output is already
    staged on disk, re-queue for completion instead of failing/refunding.
    """
    try:
        from app.webapp.api import (
            _fail_stranded_recap_job,
            _load_persisted_recap_state,
            has_staged_recap_completion,
        )
        async with AsyncSessionLocal() as session:
            job = await session.get(Job, job_id)
            if job and job.status in (JobStatus.QUEUED.value, JobStatus.RUNNING.value):
                if has_staged_recap_completion(str(job.id)):
                    cur_vc = _vc.parse_choice_state(getattr(job, "voice_choice_state", None)) or {}
                    cur_vc.setdefault("v", 1)
                    cur_vc["kind"] = _vc.KIND_RECAP
                    cur_vc["park_reason"] = _vc.PARK_REASON_COMPLETION_PENDING
                    cur_vc["completion_pending"] = True
                    cur_vc["worker_host"] = _vc.current_worker_host()
                    job.status = JobStatus.QUEUED.value
                    job.voice_choice_state = _vc.dump_choice_state(cur_vc)
                    await session.commit()
                    logger.warning(
                        "Timed-out recap job %s already has staged completion output; "
                        "re-queued for completion instead of failing.",
                        job_id,
                    )
                    return
                state = _load_persisted_recap_state(job) or {}
                await _fail_stranded_recap_job(job_id, job.user_id, state)
    except Exception as exc:
        logger.warning("Could not fail timed-out recap job %s: %s", job_id, exc)


async def _run_recap_worker_task(job_id: str, bot: Bot | None = None) -> bool:
    """Execute a claimed recap job in a background worker task with deadline protection."""
    timeout_seconds = getattr(settings, "recap_stale_job_timeout_seconds", 2700)
    try:
        async with AsyncSessionLocal() as session:
            job = await session.get(Job, job_id)
            if not job:
                return False
            return await asyncio.wait_for(
                process_single_job(session=session, job=job, bot=bot),
                timeout=timeout_seconds,
            )
    except asyncio.TimeoutError:
        logger.error("Background recap job %s exceeded %ss deadline; failing it.", job_id, timeout_seconds)
        await _fail_timed_out_recap_job(job_id)
        return False
    except Exception as exc:
        logger.error("Background recap task error for job %s: %s", job_id, exc, exc_info=True)
        return False


async def claim_and_process_next_job(
    session: AsyncSession | None = None,
    bot: Bot | None = None,
    engine_filter: str | None = "voxcpm",
    skip_local_source: bool | None = None,
    allow_recap: bool | None = None,
    background_recap: bool = False,
    active_recap_tasks: set[asyncio.Task] | None = None,
) -> bool:
    """Atomically claim the oldest QUEUED job matching engine_filter and process it.

    Session scoping (audit fix 2026-11-03): with no session passed
    (the worker loop), the claim runs in its own short-lived session
    that closes the moment the job is claimed, and processing runs in
    a FRESH session — the old shape had the poll loop hand ONE
    session through the claim and the entire minutes-long processing.
    A caller that passes a session (direct callers, tests) keeps the
    old single-session behaviour exactly.
    """
    from app.services.dynamic_settings import refresh_dynamic_settings_if_changed
    from app.services.queue import claim_next_queued_job, has_queued_job_probe

    if session is not None:
        if isinstance(session, AsyncSession):
            await refresh_dynamic_settings_if_changed(session, min_interval_s=0.0)
        if allow_recap is None:
            allow_recap = getattr(settings, "recap_on_queue", False)
        job = await claim_next_queued_job(
            session,
            engine_filter=engine_filter,
            skip_local_source=skip_local_source,
            allow_recap=allow_recap,
        )
        if not job:
            return False
        is_recap = (
            job.job_type == JobType.RECAP.value
            or job.engine == "recap"
            or str(job.id).startswith("rc_")
        )
        timeout_seconds = (
            getattr(settings, "recap_stale_job_timeout_seconds", 2700)
            if is_recap
            else _compute_voice_job_deadline_seconds(job)
        )
        try:
            return await asyncio.wait_for(
                process_single_job(session=session, job=job, bot=bot),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError:
            if is_recap:
                logger.error("Recap job %s exceeded the %ss worker deadline; failing it.", job.id, timeout_seconds)
                await _fail_timed_out_recap_job(str(job.id))
            else:
                logger.error("Voice job %s exceeded the %ss worker deadline; failing it.", job.id, timeout_seconds)
                await _fail_timed_out_job(str(job.id))
            return False

    async with AsyncSessionLocal() as claim_session:
        await refresh_dynamic_settings_if_changed(claim_session, min_interval_s=0.0)
        eff_allow_recap = (
            allow_recap
            if allow_recap is not None
            else (
                bool(getattr(settings, "recap_on_queue", False))
                and (
                    active_recap_tasks is None
                    or len(active_recap_tasks) < getattr(settings, "recap_worker_concurrency", 1)
                )
            )
        )
        if not await has_queued_job_probe(
            claim_session,
            engine_filter=engine_filter,
            skip_local_source=skip_local_source,
            allow_recap=eff_allow_recap,
        ):
            return False
        job = await claim_next_queued_job(
            claim_session,
            engine_filter=engine_filter,
            skip_local_source=skip_local_source,
            allow_recap=eff_allow_recap,
            hydrate_winner=False,
        )
        if not job:
            return False
        await refresh_dynamic_settings_if_changed(claim_session, min_interval_s=0.0)
        _note_worker_job_claimed()
        job_id = str(job.id)
        is_recap = (
            job.job_type == JobType.RECAP.value
            or job.engine == "recap"
            or job_id.startswith("rc_")
        )

    if is_recap and background_recap:
        task = asyncio.create_task(_run_recap_worker_task(job_id, bot=bot))
        if active_recap_tasks is not None:
            active_recap_tasks.add(task)
        return True

    async with AsyncSessionLocal() as process_session:
        job = await process_session.get(Job, job_id)
        if job is None:
            return False
        timeout_seconds = (
            getattr(settings, "recap_stale_job_timeout_seconds", 2700)
            if is_recap
            else _compute_voice_job_deadline_seconds(job)
        )
        try:
            return await asyncio.wait_for(
                process_single_job(session=process_session, job=job, bot=bot),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError:
            if is_recap:
                logger.error("Recap job %s exceeded the %ss worker deadline; failing it.", job_id, timeout_seconds)
                await _fail_timed_out_recap_job(job_id)
            else:
                logger.error("Voice job %s exceeded the %ss worker deadline; failing it.", job_id, timeout_seconds)
                await _fail_timed_out_job(job_id)
            return False


WORKER_IDLE_BACKOFF_STEPS: tuple[float, ...] = (2.0, 5.0, 10.0)
WORKER_WARM_WINDOW_SECONDS: float = 20.0
WORKER_DB_ERROR_BACKOFF_STEPS: tuple[float, ...] = (5.0, 15.0, 30.0)
WORKER_HEARTBEAT_INTERVAL_SECONDS: float = 60.0

_LAST_JOB_CLAIMED_FLAG: bool = False
_LAST_WRITTEN_HEARTBEAT_META: dict[str, str] = {}


def _note_worker_job_claimed() -> None:
    global _LAST_JOB_CLAIMED_FLAG
    _LAST_JOB_CLAIMED_FLAG = True


def _consume_worker_job_claimed() -> bool:
    global _LAST_JOB_CLAIMED_FLAG
    claimed = _LAST_JOB_CLAIMED_FLAG
    _LAST_JOB_CLAIMED_FLAG = False
    return claimed


def reset_worker_heartbeat_cache() -> None:
    """Clear cached secondary-worker engine/host values (used by unit tests)."""
    _LAST_WRITTEN_HEARTBEAT_META.clear()


async def _upsert_bot_setting_single_roundtrip(
    session: AsyncSession,
    key: str,
    value: str,
    *,
    now_dt=None,
) -> None:
    """Upsert one ``bot_settings`` row in a single ``INSERT ... ON CONFLICT DO UPDATE``."""
    from app.models.schema import BotSetting
    from app.services.dynamic_settings import invalidate_dynamic_settings_cache

    ts = now_dt if now_dt is not None else utc_now()
    bind = session.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "") if bind is not None else ""
    if dialect_name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _dialect_insert
    else:
        from sqlalchemy.dialects.postgresql import insert as _dialect_insert

    stmt = (
        _dialect_insert(BotSetting)
        .values(key=key, value=value, updated_at=ts)
        .on_conflict_do_update(
            index_elements=[BotSetting.key],
            set_={"value": value, "updated_at": ts},
        )
    )
    await session.execute(stmt)
    invalidate_dynamic_settings_cache(key)
    if hasattr(settings, key):
        setattr(settings, key, value)


async def record_secondary_worker_heartbeat(
    session: AsyncSession,
    *,
    engine_filter: str | None = "voxcpm",
    host_override: str | None = None,
    now_dt=None,
) -> list[str]:
    """Write secondary-worker heartbeat (single upsert) + engine/host only on change."""
    import socket

    ts = now_dt if now_dt is not None else utc_now()
    hb_iso = ts.isoformat()
    engine_val = str(engine_filter or "all")
    host_val = (
        (host_override or "").strip()
        or os.getenv("VPS_PUBLIC_HOST", "").strip()
        or socket.gethostname()
        or "vps-worker"
    )

    written_keys: list[str] = ["worker_laptop_heartbeat"]
    await _upsert_bot_setting_single_roundtrip(
        session, "worker_laptop_heartbeat", hb_iso, now_dt=ts
    )
    pending_meta: dict[str, str] = {}
    if _LAST_WRITTEN_HEARTBEAT_META.get("worker_laptop_engine") != engine_val:
        await _upsert_bot_setting_single_roundtrip(
            session, "worker_laptop_engine", engine_val, now_dt=ts
        )
        written_keys.append("worker_laptop_engine")
        pending_meta["worker_laptop_engine"] = engine_val
    if host_val and _LAST_WRITTEN_HEARTBEAT_META.get("worker_laptop_host") != host_val:
        await _upsert_bot_setting_single_roundtrip(
            session, "worker_laptop_host", host_val, now_dt=ts
        )
        written_keys.append("worker_laptop_host")
        pending_meta["worker_laptop_host"] = host_val

    await session.commit()
    _LAST_WRITTEN_HEARTBEAT_META.update(pending_meta)
    return written_keys


class WorkerPollBackoff:
    """Pure stepped idle + warm-window + DB-error backoff state machine (Design 2 A2)."""

    def __init__(
        self,
        *,
        idle_steps: tuple[float, ...] = WORKER_IDLE_BACKOFF_STEPS,
        warm_window_s: float = WORKER_WARM_WINDOW_SECONDS,
        error_steps: tuple[float, ...] = WORKER_DB_ERROR_BACKOFF_STEPS,
    ) -> None:
        self.idle_steps = tuple(float(x) for x in idle_steps) or (2.0,)
        self.warm_window_s = float(warm_window_s)
        self.error_steps = tuple(float(x) for x in error_steps) or (5.0,)
        self.empty_streak: int = 0
        self.error_streak: int = 0
        self.last_job_completed_at: float | None = None

    def on_job_claimed(self) -> None:
        self.empty_streak = 0
        self.error_streak = 0

    def on_job_completed(self, now_monotonic: float) -> None:
        self.empty_streak = 0
        self.error_streak = 0
        self.last_job_completed_at = float(now_monotonic)

    def on_empty_tick(self, now_monotonic: float, *, active: bool = False) -> float:
        self.error_streak = 0
        in_warm = (
            self.last_job_completed_at is not None
            and (float(now_monotonic) - self.last_job_completed_at) < self.warm_window_s
        )
        if active or in_warm:
            self.empty_streak = 0
            return self.idle_steps[0]
        idx = min(self.empty_streak, len(self.idle_steps) - 1)
        delay = self.idle_steps[idx]
        self.empty_streak += 1
        return delay

    def on_db_error(self) -> float:
        idx = min(self.error_streak, len(self.error_steps) - 1)
        delay = self.error_steps[idx]
        self.error_streak += 1
        return delay


def _boot_cutoff_sweep_due(
    started_monotonic: float,
    last_sweep_monotonic: float,
    now_monotonic: float,
    *,
    grace_seconds: float = 600.0,
    interval_seconds: float = 300.0,
) -> bool:
    """Whether the periodic orphan sweep should run now (hunt #7).

    The sweep must not run during the first `grace_seconds` of
    uptime: during a deploy overlap the previous instance may still
    be legitimately finishing a job it started before this process
    booted. After the grace window the old instance is certainly
    gone, so any RUNNING row started before this process booted is
    orphaned. Thereafter the sweep repeats every `interval_seconds`.
    """
    return (
        now_monotonic - started_monotonic >= grace_seconds
        and now_monotonic - last_sweep_monotonic >= interval_seconds
    )


async def run_worker_loop(
    bot: Bot | None = None,
    poll_interval: float = 2.0,
    engine_filter: str = "voxcpm",
    skip_local_source: bool | None = None,
    allow_recap: bool | None = None,
) -> None:
    """Continuously poll for QUEUED jobs (defaulting to VoxCPM cloud engine) and process them."""
    logger.info("Starting background audio processing worker loop (engine_filter=%s)...", engine_filter)

    # Startup recovery: sweep orphaned RUNNING jobs before starting polling (primary only)
    if settings.instance_primary:
        from sqlalchemy import select as _sa_select

        from app.services.recovery import recover_stale_running_jobs
        try:
            async with AsyncSessionLocal() as session:
                recovered = await recover_stale_running_jobs(session=session, bot=bot)
                if recovered:
                    logger.info("Recovered %d orphaned stale jobs on worker startup: %s", len(recovered), recovered)
                _running_ids = list(
                    (
                        await session.execute(
                            _sa_select(Job.id).where(Job.status == JobStatus.RUNNING.value)
                        )
                    ).scalars().all()
                )
            await asyncio.to_thread(_hf_ledger.reconcile_in_flight_gpu, _running_ids)
        except Exception as e:
            logger.warning("Error during initial stale job recovery sweep: %s", e)

    # Periodic orphan sweep (hunt #7): the startup sweep alone uses
    # the fixed stale timeout, so a job that was mid-flight when the
    # previous process died — younger than the timeout at this boot —
    # was skipped and then never re-checked: it sat RUNNING (and its
    # owner saw "processing" forever) until the NEXT restart. Once
    # this loop has outlived the deploy-overlap grace window, re-run
    # recovery with a boot-relative timeout, whose cutoff is this
    # loop's own start: rows started before it are orphaned, rows
    # this loop claimed have a later started_at and are untouched.
    # Primary-only (Phase 1): secondary workers skip this to avoid
    # killing jobs actively rendering on the primary.
    import time as _time

    _loop_started = _time.monotonic()
    _last_stale_sweep = 0.0
    _last_heartbeat = 0.0
    _last_hf_reconcile = 0.0
    _active_recap_tasks: set[asyncio.Task] = set()
    _idle_steps = (
        WORKER_IDLE_BACKOFF_STEPS
        if poll_interval == 2.0
        else (float(poll_interval),)
    )
    _backoff = WorkerPollBackoff(idle_steps=_idle_steps)

    while True:
        try:
            _now_m = _time.monotonic()
            if _last_hf_reconcile == 0.0 or (_now_m - _last_hf_reconcile >= 900.0):
                _last_hf_reconcile = _now_m
                try:
                    from app.services.voxcpm_engine import get_available_hf_tokens

                    _hf_toks = get_available_hf_tokens()
                    if _hf_toks and getattr(settings, "database_url", "") and "sqlite" not in str(getattr(settings, "database_url", "")).lower():
                        await asyncio.to_thread(_hf_ledger.reconcile_if_env_changed, _hf_toks)
                except Exception as hf_exc:
                    logger.debug("HF pool ledger env-change check skipped in worker: %s", hf_exc)

            is_vps_worker = not bool(getattr(settings, "instance_primary", True))
            if is_vps_worker and str(getattr(settings, "worker_laptop_status", "ONLINE")).upper() == "PAUSED":
                from app.services.dynamic_settings import refresh_dynamic_settings_if_changed

                async with AsyncSessionLocal() as paused_session:
                    await refresh_dynamic_settings_if_changed(paused_session)
                if str(getattr(settings, "worker_laptop_status", "ONLINE")).upper() == "PAUSED":
                    if _last_heartbeat == 0.0 or (_now_m - _last_heartbeat >= WORKER_HEARTBEAT_INTERVAL_SECONDS):
                        _last_heartbeat = _now_m
                        try:
                            async with AsyncSessionLocal() as hb_session:
                                await record_secondary_worker_heartbeat(
                                    hb_session, engine_filter=engine_filter
                                )
                        except Exception as hb_exc:
                            logger.debug("Failed to record worker heartbeat while paused: %s", hb_exc)
                    await asyncio.sleep(_backoff.on_empty_tick(_now_m))
                    continue

            # Concurrency: maintain active recap task set (per-instance limit = RECAP_WORKER_CONCURRENCY)
            _active_recap_tasks = {t for t in _active_recap_tasks if not t.done()}
            recap_concurrency = getattr(settings, "recap_worker_concurrency", 1)
            can_claim_recap = (
                (allow_recap and len(_active_recap_tasks) < recap_concurrency)
                if allow_recap is not None
                else None
            )

            # Shared idle-tick session inside claim_and_process_next_job:
            # runs watermark settings refresh (15 s gated) -> SELECT 1 pre-probe -> claim.
            # Any DB exception here short-circuits the tick into 5 -> 15 -> 30 s backoff.
            _consume_worker_job_claimed()
            processed = await claim_and_process_next_job(
                bot=bot,
                engine_filter=engine_filter,
                skip_local_source=skip_local_source,
                allow_recap=can_claim_recap,
                background_recap=True,
                active_recap_tasks=_active_recap_tasks,
            )
            claimed_in_tick = _consume_worker_job_claimed()

            _now_after = _time.monotonic()
            if is_vps_worker and (_last_heartbeat == 0.0 or (_now_after - _last_heartbeat >= WORKER_HEARTBEAT_INTERVAL_SECONDS)):
                _last_heartbeat = _now_after
                try:
                    async with AsyncSessionLocal() as hb_session:
                        await record_secondary_worker_heartbeat(
                            hb_session, engine_filter=engine_filter
                        )
                except Exception as hb_exc:
                    logger.debug("Failed to record worker heartbeat: %s", hb_exc)

            if settings.instance_primary and _boot_cutoff_sweep_due(_loop_started, _last_stale_sweep, _now_after):
                _last_stale_sweep = _now_after
                try:
                    async with AsyncSessionLocal() as session:
                        recovered = await recover_stale_running_jobs(
                            session=session,
                            bot=bot,
                            stale_timeout_seconds=min(
                                int(settings.stale_job_timeout_seconds),
                                int(CLONE_STALE_INACTIVITY_S),
                            ),
                            recap_stale_timeout_seconds=getattr(settings, "recap_stale_job_timeout_seconds", 2700),
                        )
                        if recovered:
                            logger.info("Periodic sweep recovered %d stranded jobs: %s", len(recovered), recovered)
                except Exception as e:
                    logger.warning("Error during periodic stale job recovery sweep: %s", e)

            _active_recap_tasks = {t for t in _active_recap_tasks if not t.done()}
            if processed or claimed_in_tick:
                _backoff.on_job_claimed()
                _backoff.on_job_completed(_now_after)
            else:
                sleep_s = _backoff.on_empty_tick(_now_after, active=False)
                await asyncio.sleep(sleep_s)
        except asyncio.CancelledError:
            logger.info("Worker loop cancelled, shutting down.")
            break
        except Exception as e:
            err_sleep = _backoff.on_db_error()
            logger.error("Error in worker loop (backing off %.0fs): %s", err_sleep, e)
            await asyncio.sleep(err_sleep)
