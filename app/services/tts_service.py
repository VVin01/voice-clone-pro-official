"""Batch AW — standalone TTS tab service (Parts 2 + 3).

The TTS tab turns arbitrary text into audio with the two engines the
service already runs for recap narration — Gemini TTS and Microsoft
Edge TTS — under its OWN billing rules (owner decisions 2026-11-05):

* A TTS job is ``Job.job_type == "TTS"`` — never VOICE_CLONE — so the
  Batch AN daily voice-minute accounting (which counts VOICE_CLONE
  only) never sees it, and the voice-clone worker never claims it.
* It NEVER deducts purchased voice minutes, monthly/welcome seconds,
  or recap credits. Its cost is charged to the referral bucket FIRST
  (``ledger.draw_tts_referral_seconds`` — the referral bucket is the
  TTS balance since the AW re-scope), and only the remainder counts
  against the tab's own daily allowance
  (``tts_daily_limit_minutes_free`` / ``_paid``, 0 = unlimited).
* FAILED / CANCELLED TTS jobs refund their referral draw in full;
  a SUCCESS settles it against the measured duration, handing any
  over-drawn referral seconds back.
* Admins are exempt from the cap and never draw the referral bucket.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import shutil
import subprocess
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import settings
from app.models.enums import AccountCategory, JobStatus, JobType, LedgerDirection, LedgerSource, UserStatus
from app.models.schema import Job, MinuteLedgerEvent, User
from app.services.download_names import (
    branded_download_filename,
    short_job_code,
    tts_filename_label,
)
from app.services.ledger import (
    draw_tts_referral_seconds,
    get_minute_balance,
    get_or_create_user,
    refund_tts_referral_seconds,
    tts_referral_net_draw,
)
from app.services.queue import MEASURED_CHARS_PER_SECOND, PRE_CHECK_SAFETY_MARGIN
from app.services.speed import (
    DEFAULT_SPEED,
    SPEED_OPTIONS,
    normalize_api_speed,
    resolve_speed_tempo,
)

logger = logging.getLogger(__name__)

TTS_ENGINES = ("gemini", "edge")
# Batch BW: the old flat TTS_MAX_CHARS = 5000 is gone — the per-tier
# cap lives in tts_character_limit() below.
# One capsule row drives all three surfaces with unified speed values.
TTS_SPEED_RATES = SPEED_OPTIONS
TTS_DEFAULT_SPEED = DEFAULT_SPEED
EDGE_TTS_VOICES = {
    "thiha": "my-MM-ThihaNeural",
    "nilar": "my-MM-NilarNeural",
    "andrew": "en-US-AndrewMultilingualNeural",
    "brian": "en-US-BrianMultilingualNeural",
    "remy": "fr-FR-RemyMultilingualNeural",
    "ava": "en-US-AvaMultilingualNeural",
    "emma": "en-US-EmmaMultilingualNeural",
    "vivienne": "fr-FR-VivienneMultilingualNeural",
}
EDGE_VOICE_LANGUAGE_UNSUPPORTED_CODE = "edge_voice_language_unsupported"
EDGE_VOICE_LANGUAGE_UNSUPPORTED_REASON = "EDGE_VOICE_LANGUAGE_UNSUPPORTED"
MYANMAR_DOMINANCE_THRESHOLD = 0.5


def _resolve_edge_neural_voice(slug: str | None) -> str | None:
    raw = str(slug or "").strip().lower()
    if not raw:
        return None
    if raw in EDGE_TTS_VOICES:
        return EDGE_TTS_VOICES[raw]
    for canonical in EDGE_TTS_VOICES.values():
        if canonical.lower() == raw:
            return canonical
    return None


def edge_voice_supports_myanmar(slug: str | None) -> bool:
    """Return True ONLY for Myanmar (my-MM) Edge TTS voices (thiha, nilar)."""
    canonical = _resolve_edge_neural_voice(slug)
    return bool(canonical and canonical.startswith("my-MM-"))


def text_is_myanmar_dominant(text: str | None) -> bool:
    """Return True when Myanmar-block letters exceed 50% of alphabetic chars.

    Reuses ``app.services.myanmar_text._MY_BLOCK_RE`` (U+1000..U+109F).
    Only alphabetic characters (``ch.isalpha()``) are counted in both
    numerator and denominator so combining marks, digits, punctuation, and
    whitespace cannot skew the share.
    """
    from app.services.myanmar_text import _MY_BLOCK_RE

    raw = str(text or "")
    if not raw or not _MY_BLOCK_RE.search(raw):
        return False
    total_letters = 0
    myanmar_letters = 0
    for ch in raw:
        if ch.isalpha():
            total_letters += 1
            if _MY_BLOCK_RE.match(ch):
                myanmar_letters += 1
    if total_letters == 0:
        return False
    return (myanmar_letters / total_letters) > MYANMAR_DOMINANCE_THRESHOLD


def is_edge_voice_language_mismatch(voice: str | None, text: str | None) -> bool:
    """True ONLY for the proven-broken direction: Myanmar-dominant text +
    non-Myanmar Edge voice."""
    if not _resolve_edge_neural_voice(voice):
        return False
    return (not edge_voice_supports_myanmar(voice)) and text_is_myanmar_dominant(text)


def edge_voice_language_unsupported_message(
    voice: str | None,
    lang: str = "my",
) -> str:
    """Localized user-facing message for an unsupported Edge voice×language pair."""
    from app.services.i18n import t as _i18n_t
    from app.services.voice_display import tts_voice_display_name

    voice_display = tts_voice_display_name("edge", voice)
    msg = _i18n_t(
        EDGE_VOICE_LANGUAGE_UNSUPPORTED_CODE,
        lang or "my",
        voice_display=voice_display,
    )
    if msg == EDGE_VOICE_LANGUAGE_UNSUPPORTED_CODE:
        return (
            f"ရွေးထားတဲ့ အသံ ({voice_display}) က မြန်မာ စာသားကို မဖတ်နိုင်ပါဘူး။ "
            "မြန်မာ အသံ (ကိုသီဟ / မနီလာ) ကို ရွေးပါ, ဒါမှမဟုတ် Gemini engine ကို သုံးပါ။"
        )
    return msg


def _is_edge_no_audio_exception(exc: BaseException) -> bool:
    if any(cls.__name__ == "NoAudioReceived" for cls in type(exc).__mro__):
        return True
    msg = str(exc)
    return "NoAudioReceived" in msg or "stream produced no audio bytes" in msg


class EdgeVoiceLanguageUnsupportedError(RuntimeError):
    """Fail-fast error raised when Edge TTS returns NoAudioReceived on a
    Myanmar-dominant text with a non-Myanmar Edge voice."""

    code = EDGE_VOICE_LANGUAGE_UNSUPPORTED_CODE

    def __init__(self, voice: str | None, message: str | None = None) -> None:
        self.voice = voice
        super().__init__(message or edge_voice_language_unsupported_message(voice))
# Gemini charges one API call per generate_channel99_voice call (the
# recap engine calls it per segment), so long TTS text is chunked at
# sentence boundaries and the WAV parts concatenated.
TTS_CHUNK_CHARS = 400


def _speed_factor(rate: str) -> float:
    return resolve_speed_tempo(rate)


def estimate_tts_seconds(text: str, rate: str = TTS_DEFAULT_SPEED) -> float:
    """Pre-submit duration estimate — matches queue.estimate_voice_job_seconds
    while properly counting Myanmar combining marks (Mn/Mc) and letters."""
    valid = "".join(
        ch
        for ch in (text or "").strip()
        if ch.isalnum()
        or ch.isspace()
        or (0x1000 <= ord(ch) <= 0x109F)
        or unicodedata.category(ch).startswith(("L", "M", "N"))
    )
    if not valid:
        return 0.0
    return len(valid) / (MEASURED_CHARS_PER_SECOND * _speed_factor(rate)) * PRE_CHECK_SAFETY_MARGIN


def _is_tts_combining_mark(ch: str) -> bool:
    if not ch:
        return False
    code = ord(ch)
    if 0x102B <= code <= 0x103F or code in (0x1039, 0x103A):
        return True
    return unicodedata.category(ch) in ("Mn", "Mc")


def split_tts_text(text: str, max_chars: int = TTS_CHUNK_CHARS) -> list[str]:
    """Split text into <= max_chars chunks on sentence boundaries
    (Myanmar ။, decimal-safe ASCII terminators, newlines), hard-splitting
    over-long sentences without detaching Myanmar combining marks."""
    sentences = [
        s.strip()
        for s in re.split(r"(?<=[။!?])\s*|(?<!\d)\.(?!\d)\s*|\n+", text or "")
        if s.strip()
    ]
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        while len(sentence) > max_chars:
            cut = sentence.rfind(" ", 0, max_chars)
            if cut <= 0:
                cut = max_chars
                while cut > 1 and cut < len(sentence) and _is_tts_combining_mark(sentence[cut]):
                    cut -= 1
            piece, sentence = sentence[:cut].strip(), sentence[cut:].strip()
            if current:
                chunks.append(current)
                current = ""
            if piece:
                chunks.append(piece)
        if not sentence:
            continue
        if current and len(current) + 1 + len(sentence) > max_chars:
            chunks.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip() if current else sentence
    if current:
        chunks.append(current)
    return chunks


_DEFAULT_TTS_REFERRAL_NET_DRAW = tts_referral_net_draw


async def tts_cap_consumed_seconds(session: AsyncSession, user_id: int) -> float:
    """Today's TTS minutes already spoken for, in seconds — the AN
    accounting shape restricted to job_type TTS: SUCCESS rows count
    their measured ``seconds_consumed`` (estimate fallback), QUEUED /
    RUNNING rows count their submit estimate, FAILED / CANCELLED rows
    count nothing. Each row's cost is reduced by the referral seconds
    it drew (AW-10: only the remainder counts against the cap)."""
    from sqlalchemy.orm import defer

    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    stmt = (
        select(Job)
        .options(
            defer(Job.input_text),
            defer(Job.final_script),
            defer(Job.recap_config),
        )
        .where(
            Job.user_id == user_id,
            Job.job_type == JobType.TTS.value,
            Job.created_at >= today_start,
        )
    )
    rows = list((await session.execute(stmt)).scalars().all())
    need_text_ids: list[str] = []
    for job in rows:
        if job.status == JobStatus.SUCCESS.value:
            if float(job.seconds_consumed or 0) <= 0 and float(job.seconds_estimated or 0) <= 0:
                need_text_ids.append(str(job.id))
        elif job.status in (JobStatus.QUEUED.value, JobStatus.RUNNING.value):
            if float(job.seconds_estimated or 0) <= 0:
                need_text_ids.append(str(job.id))
    fallback_texts: dict[str, str] = {}
    if need_text_ids:
        txt_rows = (
            await session.execute(
                select(Job.id, Job.input_text).where(Job.id.in_(need_text_ids))
            )
        ).all()
        fallback_texts = {str(jid): (txt or "") for jid, txt in txt_rows}

    active_costs: list[tuple[Job, float]] = []
    for job in rows:
        if job.status == JobStatus.SUCCESS.value:
            cost = float(job.seconds_consumed or 0)
            if cost <= 0:
                cost = float(job.seconds_estimated or 0) or estimate_tts_seconds(
                    fallback_texts.get(str(job.id), ""),
                    job.speed_preset or TTS_DEFAULT_SPEED,
                )
        elif job.status in (JobStatus.QUEUED.value, JobStatus.RUNNING.value):
            cost = float(job.seconds_estimated or 0) or estimate_tts_seconds(
                fallback_texts.get(str(job.id), ""),
                job.speed_preset or TTS_DEFAULT_SPEED,
            )
        else:
            continue
        active_costs.append((job, cost))

    if not active_costs:
        return 0.0

    net_draw_map: dict[str, int] = {}
    if tts_referral_net_draw is _DEFAULT_TTS_REFERRAL_NET_DRAW:
        job_ids = [str(j.id) for j, _ in active_costs]
        all_refs = job_ids + [f"REFUND:{jid}" for jid in job_ids]
        ledger_rows = (
            await session.execute(
                select(
                    MinuteLedgerEvent.reference_id,
                    MinuteLedgerEvent.direction,
                    MinuteLedgerEvent.seconds,
                ).where(
                    MinuteLedgerEvent.user_id == user_id,
                    MinuteLedgerEvent.source == LedgerSource.REFERRAL.value,
                    MinuteLedgerEvent.reference_id.in_(all_refs),
                )
            )
        ).all()
        debits: dict[str, int] = {}
        credits: dict[str, int] = {}
        for ref_id, direction, sec_val in ledger_rows:
            ref_str = str(ref_id or "")
            val = int(sec_val or 0)
            if ref_str.startswith("REFUND:") and direction == LedgerDirection.CREDIT.value:
                orig = ref_str[7:]
                credits[orig] = credits.get(orig, 0) + val
            elif direction == LedgerDirection.DEBIT.value:
                debits[ref_str] = debits.get(ref_str, 0) + val
        for jid in job_ids:
            net_draw_map[jid] = max(0, debits.get(jid, 0) - credits.get(jid, 0))

    total = 0.0
    for job, cost in active_costs:
        if tts_referral_net_draw is _DEFAULT_TTS_REFERRAL_NET_DRAW:
            net_draw = net_draw_map.get(str(job.id), 0)
        else:
            net_draw = await tts_referral_net_draw(session, user_id, job.id)
        total += max(0.0, cost - net_draw)
    return total


def tts_daily_limit_minutes(user: User, *, is_admin: bool) -> int:
    if is_admin:
        return 0
    if user.account_category == AccountCategory.PURCHASED:
        return int(getattr(settings, "tts_daily_limit_minutes_paid", 60) or 0)
    return int(getattr(settings, "tts_daily_limit_minutes_free", 15) or 0)


def tts_character_limit(user: User, *, is_admin: bool) -> int:
    """Batch BW: the caller's per-generation character cap for the TTS
    tab — the SAME tier pair the voice-clone paths enforce
    (settings.character_limit_free / _purchased; owner decision
    2026-11-07 unifies them at FREE 1,000 / PAID 5,000 across Voice
    Clone and TTS), additionally bounded by the infrastructure safety
    ceiling. Admins are bound only by that ceiling, mirroring the
    voice choke point's admin branch in queue.py. Before BW this tab
    enforced one flat 5,000-char cap for everyone, so a FREE user
    could submit 5,000 chars here while the voice tab rejected them
    at their tier limit."""
    safety = int(getattr(settings, "infrastructure_safety_character_limit", 15000) or 15000)
    if is_admin:
        return safety
    if user.account_category == AccountCategory.PURCHASED:
        tier = int(getattr(settings, "character_limit_purchased", 15000) or 15000)
    else:
        tier = int(getattr(settings, "character_limit_free", 3000) or 3000)
    return min(tier, safety)


async def create_tts_job(
    session: AsyncSession,
    user_id: int,
    *,
    text: str,
    engine: str,
    voice: str,
    speed_rate: str,
) -> tuple[Job | None, str]:
    """Create a QUEUED TTS job under the AW billing rules.

    Returns (job, "QUEUED") on success or (None, reason) where reason
    is one of EMPTY_TEXT / INVALID_ENGINE / INVALID_VOICE /
    INVALID_SPEED / TEXT_EXCEEDS_CHARACTER_LIMIT /
    CONCURRENT_JOB_LIMIT_EXCEEDED / TTS_DAILY_LIMIT_EXCEEDED /
    USER_BLOCKED. Mirrors create_voice_clone_job's choke-point shape:
    Zawgyi is normalised here so every caller bills and synthesizes
    the same text, and the per-user row lock serialises the
    concurrency + cap + referral-draw checks (the AN/claim discipline).
    """
    from app.services.myanmar_text import normalize_myanmar_intake_text

    engine = str(engine or "").strip().lower()
    if engine not in TTS_ENGINES:
        return None, "INVALID_ENGINE"
    voice = str(voice or "").strip()
    if engine == "gemini":
        from app.services.recap_engine.gemini_tts_engine import GEMINI_VOICE_NAMES

        if voice not in GEMINI_VOICE_NAMES:
            return None, "INVALID_VOICE"
    else:
        ev_key = voice.lower()
        if ev_key in EDGE_TTS_VOICES:
            voice = ev_key
        else:
            rev = {v.lower(): k for k, v in EDGE_TTS_VOICES.items()}
            if ev_key in rev:
                voice = rev[ev_key]
            else:
                return None, "INVALID_VOICE"
    norm_speed = normalize_api_speed(speed_rate)
    if norm_speed is None:
        return None, "INVALID_SPEED"
    speed_rate = norm_speed

    user, _ = await get_or_create_user(session, user_id)
    if user.status == UserStatus.BLOCKED:
        return None, "USER_BLOCKED"
    is_admin = settings.is_admin(user_id)

    intake_res = normalize_myanmar_intake_text(text or "")
    if intake_res.fired:
        logger.info(
            "myanmar_intake_repair user=%s path=%s zawgyi_converted=%s mark_reordered=%s drift_sites_detected=%d drift_mode=%s corrupt_detected=%s corrupt_anomalies=%d",
            user_id,
            "tts.create_tts_job",
            intake_res.zawgyi_converted,
            intake_res.mark_reordered,
            intake_res.drift_sites_detected,
            intake_res.drift_mode,
            intake_res.corrupt_unicode_detected,
            intake_res.corrupt_unicode_anomalies,
        )
    text = intake_res.text
    if not text.strip():
        return None, "EMPTY_TEXT"
    if len(text) > tts_character_limit(user, is_admin=is_admin):
        return None, "TEXT_EXCEEDS_CHARACTER_LIMIT"
    if engine == "edge" and is_edge_voice_language_mismatch(voice, text):
        return None, EDGE_VOICE_LANGUAGE_UNSUPPORTED_REASON

    estimate = estimate_tts_seconds(text, speed_rate)

    if not is_admin:
        # Per-user row lock — same discipline as the voice choke point:
        # it serialises concurrent submits so the concurrency count,
        # the cap check and the referral draw all see one truth.
        await session.execute(
            select(User).where(User.id == user.id).with_for_update()
        )
        running_count = int(
            (
                await session.execute(
                    select(func.count(Job.id)).where(
                        Job.user_id == user_id,
                        Job.status.in_((JobStatus.QUEUED.value, JobStatus.RUNNING.value)),
                    )
                )
            ).scalar_one()
        )
        if running_count >= settings.max_concurrent_jobs_per_user:
            return None, "CONCURRENT_JOB_LIMIT_EXCEEDED"

        balance = await get_minute_balance(session, user_id)
        draw = min(int(balance.referral_seconds or 0), int(math.ceil(estimate)))
        limit_min = tts_daily_limit_minutes(user, is_admin=False)
        if limit_min > 0:
            consumed = await tts_cap_consumed_seconds(session, user_id)
            remainder = estimate - draw
            if consumed + remainder > limit_min * 60:
                logger.info(
                    "TTS daily cap reject for user %s: consumed %.0fs + remainder %.0fs > %s min",
                    user_id, consumed, remainder, limit_min,
                )
                return None, "TTS_DAILY_LIMIT_EXCEEDED"
    else:
        draw = 0

    job = Job(
        id=str(uuid.uuid4()),
        user_id=user_id,
        chat_id=user_id,
        job_type=JobType.TTS.value,
        engine=engine,
        input_text=text,
        preset_voice=voice if engine == "gemini" else EDGE_TTS_VOICES[voice],
        edge_voice=EDGE_TTS_VOICES[voice] if engine == "edge" else None,
        speed_preset=speed_rate,
        seconds_estimated=int(round(estimate)),
        status=JobStatus.QUEUED.value,
    )
    session.add(job)
    await session.flush()
    if draw > 0:
        await draw_tts_referral_seconds(session, user_id, job.id, draw)
    logger.info(
        "TTS job %s queued for user %s (engine=%s voice=%s est=%.0fs referral_draw=%ss)",
        job.id, user_id, engine, voice, estimate, draw,
    )
    return job, "QUEUED"


def _find_binary(name: str) -> str:
    found = shutil.which(name)
    return found or name


def edge_voice_key_for_gemini_voice(gemini_voice: str | None) -> str:
    """Batch CE: the Edge twin voice KEY for a picked Gemini voice —
    the same gender via GEMINI_VOICE_GENDER (female → nilar, male →
    thiha); an unmapped name defaults to thiha."""
    from app.services.recap_engine.gemini_tts_engine import GEMINI_VOICE_GENDER

    name = str(gemini_voice or "").strip().removeprefix("gemini:")
    return "nilar" if GEMINI_VOICE_GENDER.get(name) == "female" else "thiha"


def _is_gemini_exhaustion(exc: BaseException, engine: object | None = None) -> bool:
    """Batch CE: the fallback trigger set — ONLY exhaustion-class
    Gemini failures: no keys configured, every key dead/exhausted in
    the engine's own accounting, and the engine's exhausted fail-fast
    state. Any other synthesis error keeps the job-fails behaviour."""
    if engine is not None and getattr(engine, "exhausted", False):
        return True
    try:
        from app.services.recap_engine.gemini_tts_engine import GeminiTTSError
    except Exception:  # pragma: no cover - engine module always present
        GeminiTTSError = None  # type: ignore[assignment]
    if GeminiTTSError is not None and isinstance(exc, GeminiTTSError):
        # The one GeminiTTSError that is NOT exhaustion: an unknown
        # voice name — a config error the Edge twin cannot fix.
        return "Unknown Gemini voice" not in str(exc)
    # This service's own no-keys raise (a plain RuntimeError above).
    return "no Gemini API key configured" in str(exc)


def _fallback_reason_class(exc: BaseException) -> str:
    msg = str(exc)
    if "no Gemini API key configured" in msg:
        return "no_keys"
    if "location is not supported" in msg:
        return "location_unsupported"
    return "pool_exhausted"


def _synth_chunks(engine_obj: object, chunks: list[str], voice: str) -> list[Path]:
    parts: list[Path] = []
    for chunk in chunks:
        part = Path(engine_obj.generate_channel99_voice(chunk, voice))
        if not part.is_file() or part.stat().st_size < 256:
            raise RuntimeError("TTS engine returned no usable audio.")
        parts.append(part)
    return parts


def _build_routed_engine(ctx, ffmpeg: str, work_dir: Path, rate: str):
    """Batch CG: build the own-key → pool composite for one job from
    a resolved GeminiRouteContext. Either side may be absent (no
    usable own key / pool closed or unconfigured); returns None when
    neither route exists. The context's key value is handed ONLY to
    the engine constructor — never logged."""
    from app.services.recap_engine.gemini_tts_engine import (
        GeminiTTSEngine,
        RoutedGeminiEngine,
        collect_gemini_keys,
    )

    own_engine = None
    if ctx.has_usable_own_key:
        try:
            own_engine = GeminiTTSEngine(
                ffmpeg=ffmpeg, work_dir=work_dir, rate=rate,
                keys=[ctx.own_key],
                # Batch DN: a user-owned key's quota is theirs alone —
                # its successes must not enter the shared pool ledger.
                record_usage=False,
                log=lambda msg: logger.info("TTS gemini (own key): %s", msg),
            )
        except Exception:
            own_engine = None
    pool_engine = None
    if ctx.pool_allowed:
        keys = collect_gemini_keys()
        if keys:
            try:
                pool_engine = GeminiTTSEngine(
                    ffmpeg=ffmpeg, work_dir=work_dir, rate=rate, keys=keys,
                    log=lambda msg: logger.info("TTS gemini: %s", msg),
                )
            except Exception:
                pool_engine = None
    if own_engine is None and pool_engine is None:
        return None
    return RoutedGeminiEngine(
        own_engine, pool_engine,
        log=lambda msg: logger.info("TTS gemini route: %s", msg),
    )


def _record_route_outcome(job: Job, ctx, routed) -> None:
    """Batch CG: stamp the job's route truth + the transient outcome
    the executor settles (pool debit / invalid marking) after the
    synthesis succeeds."""
    from app.services.gemini_key_service import log_route

    if routed.pool_requests and routed.own_requests:
        job.tts_route = "own_pool_mix"
        route_class = "pool"
    elif routed.pool_requests:
        job.tts_route = "pool"
        route_class = "pool"
    else:
        job.tts_route = "own_key"
        route_class = "own_key"
    if routed.own_key_invalid:
        job.gemini_key_broken = True
    job._cg_outcome = {
        "route": route_class,
        "pool_seconds": float(routed.pool_seconds),
        "pool_requests": int(routed.pool_requests),
        "own_key_invalid": bool(routed.own_key_invalid),
        "taste_blocked": False,
    }
    log_route(route_class, ctx.user_id, ctx.tier)


def _synthesize_tts_audio_sync(job: Job) -> tuple[Path, float]:
    """Blocking synthesis (run via asyncio.to_thread): chunk the text,
    synthesize each chunk with the selected engine, concatenate the
    WAV parts into the job's output file, and probe its duration.

    Batch CE: an exhaustion-class Gemini failure re-synthesises the
    ENTIRE job on the Edge twin of the picked voice (partial Gemini
    chunks are discarded — voices never mix inside one file) and
    stamps ``job.tts_fallback_used`` + ``job.edge_voice`` so the
    delivery caption can tell the truth; the row's engine /
    preset_voice keep the picked values for History."""
    from app.services.recap_engine.core import EdgeTTSEngine, probe_duration

    ffmpeg = _find_binary("ffmpeg")
    ffprobe = _find_binary("ffprobe")
    work_dir = Path(settings.storage_root) / "tts_work" / job.id
    work_dir.mkdir(parents=True, exist_ok=True)
    raw_input = str(job.input_text or "")
    try:
        from app.services.myanmar_text import repair_burmese_mark_order

        normalized_input = repair_burmese_mark_order(raw_input)
    except Exception:
        normalized_input = raw_input
    chunks = split_tts_text(normalized_input)
    if not chunks:
        raise ValueError("EMPTY_TEXT")

    rate = job.speed_preset or TTS_DEFAULT_SPEED
    if job.engine == "gemini":
        from app.services.recap_engine.gemini_tts_engine import (
            GeminiTTSEngine,
            collect_gemini_keys,
        )

        ctx = getattr(job, "_cg_route_ctx", None)
        gemini_engine = None
        if ctx is not None and ctx.taste_blocked:
            # Batch CG Item 3b, server side: a FREE user whose taste
            # is spent (and who has no usable own key) is NEVER
            # silently switched — the client prompt offered the key
            # first; a submit that still arrives as Gemini lands
            # truthfully on the Edge twin with the fallback flag, and
            # the caption names the key option (route "edge_taste").
            from app.services.gemini_key_service import log_route

            edge_voice = EDGE_TTS_VOICES[
                edge_voice_key_for_gemini_voice(job.preset_voice)
            ]
            engine_obj = EdgeTTSEngine(
                ffmpeg=ffmpeg, work_dir=work_dir, rate=rate, pitch="+0Hz",
                log=lambda msg: logger.info("TTS edge: %s", msg),
            )
            parts = _synth_chunks(engine_obj, chunks, edge_voice)
            job.tts_fallback_used = True
            job.edge_voice = edge_voice
            job.tts_route = "edge_taste"
            job._cg_outcome = {
                "route": "edge",
                "pool_seconds": 0.0,
                "pool_requests": 0,
                "own_key_invalid": False,
                "taste_blocked": True,
            }
            log_route("edge", ctx.user_id, ctx.tier)
        else:
            try:
                if ctx is not None:
                    routed = _build_routed_engine(ctx, ffmpeg, work_dir, rate)
                    if routed is None:
                        raise RuntimeError(
                            "Gemini TTS: no Gemini API key configured."
                        )
                    gemini_engine = routed
                    job._cg_routed = routed
                    parts = _synth_chunks(routed, chunks, job.preset_voice)
                    _record_route_outcome(job, ctx, routed)
                else:
                    keys = collect_gemini_keys()
                    if not keys:
                        raise RuntimeError(
                            "Gemini TTS: no Gemini API key configured."
                        )
                    gemini_engine = GeminiTTSEngine(
                        ffmpeg=ffmpeg, work_dir=work_dir, rate=rate, keys=keys,
                        log=lambda msg: logger.info("TTS gemini: %s", msg),
                    )
                    parts = _synth_chunks(gemini_engine, chunks, job.preset_voice)
            except Exception as exc:
                if not _is_gemini_exhaustion(exc, gemini_engine):
                    raise
                logger.warning(
                    "TTS fallback: gemini->edge job=%s reason=%s",
                    job.id, _fallback_reason_class(exc),
                )
                edge_voice = EDGE_TTS_VOICES[
                    edge_voice_key_for_gemini_voice(job.preset_voice)
                ]
                engine_obj = EdgeTTSEngine(
                    ffmpeg=ffmpeg, work_dir=work_dir, rate=rate, pitch="+0Hz",
                    log=lambda msg: logger.info("TTS edge: %s", msg),
                )
                parts = _synth_chunks(engine_obj, chunks, edge_voice)
                job.tts_fallback_used = True
                job.edge_voice = edge_voice
                if ctx is not None:
                    # Batch CG: the whole job re-synthesised on Edge —
                    # discarded Gemini chunks debit NOTHING (delivered
                    # seconds only), but a key Google rejected stays
                    # marked so the user is told + the key is flagged.
                    job.tts_route = "edge_exhausted"
                    routed = getattr(job, "_cg_routed", None)
                    job._cg_outcome = {
                        "route": "edge",
                        "pool_seconds": 0.0,
                        "pool_requests": 0,
                        "own_key_invalid": bool(
                            routed is not None and routed.own_key_invalid
                        ),
                        "taste_blocked": False,
                    }
                    if job._cg_outcome["own_key_invalid"]:
                        job.gemini_key_broken = True
                    from app.services.gemini_key_service import log_route

                    log_route("edge", ctx.user_id, ctx.tier)
    else:
        engine_obj = EdgeTTSEngine(
            ffmpeg=ffmpeg, work_dir=work_dir, rate=rate, pitch="+0Hz",
            log=lambda msg: logger.info("TTS edge: %s", msg),
        )
        voice = job.edge_voice or job.preset_voice or EDGE_TTS_VOICES["thiha"]
        try:
            parts = _synth_chunks(engine_obj, chunks, voice)
        except Exception as exc:
            if (
                not isinstance(exc, EdgeVoiceLanguageUnsupportedError)
                and _is_edge_no_audio_exception(exc)
                and is_edge_voice_language_mismatch(voice, normalized_input)
            ):
                raise EdgeVoiceLanguageUnsupportedError(voice) from exc
            raise

    outputs_dir = Path(settings.storage_root) / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    out_path = outputs_dir / f"{job.id}.wav"
    if len(parts) == 1:
        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(parts[0]),
               "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", str(out_path)]
    else:
        list_file = work_dir / "concat.txt"
        list_file.write_text(
            "".join(
                "file '" + p.resolve().as_posix().replace("'", "'\\''") + "'\n"
                for p in parts
            ),
            encoding="utf-8",
        )
        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat",
               "-safe", "0", "-i", str(list_file),
               "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", str(out_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0 or not out_path.is_file():
        raise RuntimeError(f"TTS concat failed: {(proc.stderr or '')[-300:]}")
    duration = probe_duration(ffprobe, out_path)
    return out_path, float(duration or 0.0)


def _format_tts_delivery_duration(seconds: Optional[float | int]) -> str:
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


def _format_tts_retention_hours(hours: int, lang: str) -> str:
    raw = str(int(hours))
    if (lang or "my").strip().lower().startswith("my"):
        return raw.translate(str.maketrans("0123456789", "၀၁၂၃၄၅၆၇၈၉"))
    return raw


def _format_tts_clone_balance_minutes(minutes: float) -> str:
    val = round(float(minutes), 1)
    if val <= 0.0:
        val = 0.1
    return f"{int(val)}" if val == int(val) else f"{val:.1f}"


def build_tts_completion_caption(
    lang: str,
    *,
    engine_name: str,
    voice_name: str,
    duration_seconds: Optional[float | int],
    job_id: str,
    retention_hours: int = 24,
    fell_back: bool = False,
    taste_blocked: bool = False,
    key_broken: bool = False,
    is_purchased: bool = False,
    clone_balance_minutes: Optional[float] = None,
) -> str:
    """Build the compact TTS completion caption (Part F)."""
    import html as _html
    from app.services.i18n import t as _tts_t

    caption = _tts_t(
        "tts_delivery_caption",
        lang,
        engine=_html.escape(str(engine_name or "")),
        voice=_html.escape(str(voice_name or "")),
        duration=_format_tts_delivery_duration(duration_seconds),
        job_id=short_job_code(job_id),
        retention_hours=_format_tts_retention_hours(retention_hours, lang),
    )
    if fell_back:
        caption += "\n" + _tts_t("tts_fallback_note", lang)
        if taste_blocked:
            caption += "\n" + _tts_t("tts_taste_key_hint", lang)
            if (
                is_purchased
                and clone_balance_minutes is not None
                and float(clone_balance_minutes) > 0
            ):
                caption += "\n" + _tts_t(
                    "tts_taste_clone_steer_hint",
                    lang,
                    minutes=_format_tts_clone_balance_minutes(
                        float(clone_balance_minutes)
                    ),
                )
    if key_broken:
        caption += "\n" + _tts_t("tts_own_key_broken_note", lang)
    return caption


def build_tts_completion_keyboard(lang: str, *, app_url: str):
    """Build a 1-button-per-full-width-row keyboard for TTS completion."""
    if not app_url:
        return None
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
    from app.services.i18n import t as _tts_t

    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=_tts_t("clone_btn_miniapp_listen", lang),
                web_app=WebAppInfo(url=f"{app_url}?tab=tab-tts"),
            )
        ]
    ])


async def _deliver_tts_to_chat(job: Job, out_path: Path) -> None:
    """Best-effort bot-chat delivery of the finished TTS audio (the
    same send-to-Telegram pattern voice jobs use). A delivery failure
    never fails the job — the Mini App download stays available."""
    try:
        if not settings.bot_token:
            return
        from app.services.telegram_bot_factory import (
            create_telegram_bot,
            get_telegram_max_upload_bytes,
            get_telegram_max_upload_mb,
            send_cached_telegram_media,
        )

        if out_path.stat().st_size > get_telegram_max_upload_bytes():
            logger.info(
                "TTS job %s output exceeds the Bot API %dMB cap; chat delivery skipped",
                job.id,
                get_telegram_max_upload_mb(),
            )
            return

        lang = "my"
        is_purchased = False
        clone_balance_minutes: Optional[float] = None
        taste_blocked = (getattr(job, "tts_route", None) == "edge_taste")
        try:
            from app.db.session import AsyncSessionLocal
            from app.services.ledger import get_minute_balance, get_or_create_user

            async with AsyncSessionLocal() as _sess:
                _owner, _ = await get_or_create_user(_sess, job.user_id)
                lang = _owner.language_code or "my"
                is_purchased = (
                    _owner.account_category == AccountCategory.PURCHASED.value
                )
                if taste_blocked and is_purchased:
                    _bal = await get_minute_balance(_sess, job.user_id)
                    if _bal is not None and _bal.clone_spendable_seconds > 0:
                        clone_balance_minutes = float(_bal.clone_spendable_minutes)
        except Exception:
            pass
        from app.services.voice_display import (
            tts_engine_display_name,
            tts_voice_display_name,
        )

        caption_engine = tts_engine_display_name(getattr(job, "engine", None))
        caption_voice = tts_voice_display_name(getattr(job, "engine", None), getattr(job, "preset_voice", None))
        fell_back = bool(getattr(job, "tts_fallback_used", False))
        eff_engine_raw = "edge" if fell_back else getattr(job, "engine", None)
        eff_voice_raw = (
            (getattr(job, "edge_voice", None) or EDGE_TTS_VOICES["thiha"])
            if fell_back
            else getattr(job, "preset_voice", None)
        )
        if fell_back:
            caption_engine = tts_engine_display_name("edge")
            caption_voice = tts_voice_display_name("edge", eff_voice_raw, lang=lang)
        elif str(lang or "my").strip().lower().startswith("en"):
            caption_voice = tts_voice_display_name(eff_engine_raw, eff_voice_raw, lang=lang)
        filename = branded_download_filename(
            "TTS",
            "wav",
            title=tts_filename_label(eff_engine_raw, eff_voice_raw),
            job_id=job.id,
        )
        ret_days = max(1, int(getattr(settings, "media_retention_days", 1) or 1))
        dur_sec = getattr(job, "duration_seconds", None) or getattr(job, "seconds_consumed", None)
        caption = build_tts_completion_caption(
            lang,
            engine_name=caption_engine,
            voice_name=caption_voice,
            duration_seconds=dur_sec,
            job_id=str(job.id),
            retention_hours=ret_days * 24,
            fell_back=fell_back,
            taste_blocked=taste_blocked,
            key_broken=bool(getattr(job, "gemini_key_broken", False)),
            is_purchased=is_purchased,
            clone_balance_minutes=clone_balance_minutes,
        )
        kb = build_tts_completion_keyboard(lang, app_url=str(getattr(settings, "mini_app_url", "") or ""))
        send_kwargs: dict[str, Any] = {"caption": caption, "parse_mode": "HTML"}
        if kb is not None:
            send_kwargs["reply_markup"] = kb
        bot = create_telegram_bot(token=settings.bot_token)
        try:
            await send_cached_telegram_media(
                bot,
                media_kind="audio",
                chat_id=job.chat_id or job.user_id,
                file_path=out_path,
                filename=filename,
                **send_kwargs,
            )
        finally:
            await bot.session.close()
    except Exception:
        logger.warning("TTS job %s chat delivery failed", job.id, exc_info=True)


# TTS Completion Resilience (2026-12-07): mirror clone/recap parameters.
# 5 attempts total (0s + 5s + 15s + 30s + 60s = 110s, ~2 min).
TTS_COMPLETION_RETRY_MAX_ATTEMPTS = 5
TTS_COMPLETION_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (5.0, 15.0, 30.0, 60.0)


def _tts_completion_meta_path(job_id: str) -> Path:
    return Path(settings.storage_root) / "dp_refs" / str(job_id) / "tts_completion_meta.json"


def _save_staged_tts_completion(job_id: str, meta: dict) -> None:
    import json as _json
    import os as _os

    payload = dict(meta)
    payload.setdefault("job_id", str(job_id))
    meta_path = _tts_completion_meta_path(job_id)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = meta_path.parent / "tts_completion_meta.json.tmp"
    tmp_path.write_text(_json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    _os.replace(tmp_path, meta_path)


def _load_staged_tts_completion(job_id: str) -> dict | None:
    """Return durable TTS completion payload iff valid metadata and non-empty output WAV exist."""
    import json as _json

    meta_path = _tts_completion_meta_path(job_id)
    if not meta_path.is_file():
        return None
    try:
        meta = _json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(meta, dict) or str(meta.get("job_id") or "") != str(job_id):
        return None
    out_raw = meta.get("out_path")
    if not out_raw:
        return None
    out_p = Path(str(out_raw))
    if not (out_p.is_file() and out_p.stat().st_size > 0):
        return None
    return meta


def has_staged_tts_completion(job_id: str) -> bool:
    """True when `job_id` has validated synthesized TTS audio staged on disk awaiting completion."""
    return _load_staged_tts_completion(job_id) is not None


def _cleanup_staged_tts_completion(job_id: str) -> None:
    meta_path = _tts_completion_meta_path(job_id)
    for p in (meta_path, meta_path.parent / "tts_completion_meta.json.tmp"):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        if meta_path.parent.is_dir() and not any(meta_path.parent.iterdir()):
            meta_path.parent.rmdir()
    except OSError:
        pass


async def _park_tts_completion_pending(
    *,
    job_id: str,
    meta: dict,
    attempts: int,
    last_error: Exception,
) -> bool:
    """Park a synthesized TTS job in non-terminal `WAITING_CHOICE` (`completion_pending`)
    when DB completion retries are exhausted. NEVER marks FAILED, NEVER refunds,
    and preserves the synthesized WAV + staged metadata for sweep/recovery resume."""
    import json as _json
    import time as _time
    from app.db.session import AsyncSessionLocal
    from app.models.schema import AuditLog
    from app.services import voice_choice as _vc

    now_ts = _time.time()
    err_txt = f"{type(last_error).__name__}: {last_error}"[:240]
    meta["last_error"] = err_txt
    meta["parked_at"] = now_ts
    try:
        _save_staged_tts_completion(job_id, meta)
    except Exception:
        pass

    park_state = {
        "v": 1,
        "kind": "tts",
        "park_reason": _vc.PARK_REASON_COMPLETION_PENDING,
        "completion_pending": True,
        "first_parked_at": now_ts,
        "parked_at": now_ts,
        "worker_host": _vc.current_worker_host(),
        "out_path": str(meta.get("out_path") or ""),
        "completion_meta_path": str(_tts_completion_meta_path(job_id)),
        "completion_attempts": int(attempts),
        "last_error": err_txt,
        "tier": _vc.TIER_FREE,
    }
    db_parked = False
    try:
        async with AsyncSessionLocal() as session:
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
                        details_json=_json.dumps(
                            {
                                "kind": "tts",
                                "attempts": int(attempts),
                                "out_path": str(meta.get("out_path") or ""),
                                "last_error": err_txt,
                            },
                            ensure_ascii=False,
                        ),
                    )
                )
                await session.commit()
                db_parked = True
            else:
                await session.rollback()
    except Exception as park_err:
        logger.error(
            "tts_completion_park_db_write_failed job=%s park_err=%s: %s",
            job_id,
            type(park_err).__name__,
            park_err,
        )

    logger.error(
        "tts_completion_parked job=%s db_parked=%s status=%s attempts=%d out_path=%s last_error=%s",
        job_id,
        db_parked,
        JobStatus.WAITING_CHOICE.value if db_parked else "UNCHANGED_NON_TERMINAL",
        attempts,
        meta.get("out_path"),
        err_txt,
    )
    return db_parked


async def execute_tts_job(job_id: str) -> None:
    """Run one TTS job in-process (spawned as a background task by the
    /tts/generate endpoint, mirroring the recap runner): claim
    QUEUED → RUNNING, synthesize session-free, settle the referral draw
    against the measured duration in a fresh session with bounded retries,
    and deliver to the bot chat. Any SYNTHESIS failure marks the job FAILED
    and refunds the referral draw in full; once synthesized audio exists and
    is valid, post-synthesis DB failures retry and park non-terminal instead
    of failing the job."""
    import time as _time
    from types import SimpleNamespace
    from app.db.session import AsyncSessionLocal
    from app.services import voice_choice as _vc

    route_ctx = None
    _tts_synth_completed = False
    _staged_meta: dict | None = _load_staged_tts_completion(job_id)

    if _staged_meta is None:
        async with AsyncSessionLocal() as session:
            claim_res = await session.execute(
                update(Job)
                .where(Job.id == job_id, Job.status == JobStatus.QUEUED.value)
                .values(
                    status=JobStatus.RUNNING.value,
                    started_at=datetime.now(timezone.utc),
                )
                .execution_options(synchronize_session=False)
            )
            if not claim_res.rowcount:
                await session.rollback()
                return
            job = (
                await session.execute(select(Job).where(Job.id == job_id))
            ).scalar_one()
            # Batch CG: resolve the Gemini route (own key → pool →
            # Edge) for Gemini-picked jobs BEFORE synthesis; the
            # context rides the job object as a transient attribute
            # (memory only — the key value is never persisted).
            if job.engine == "gemini":
                try:
                    from app.services.gemini_key_service import (
                        resolve_gemini_route,
                    )

                    _owner, _ = await get_or_create_user(session, job.user_id)
                    route_ctx = await resolve_gemini_route(
                        session,
                        _owner,
                        is_admin=settings.is_admin(job.user_id),
                        estimated_seconds=float(job.seconds_estimated or 0.0),
                    )
                    job._cg_route_ctx = route_ctx
                except Exception:
                    logger.warning(
                        "TTS job %s: CG route resolution failed; legacy pool path",
                        job_id, exc_info=True,
                    )
                    route_ctx = None
            await session.commit()
            session.expunge(job)

    try:
        if _staged_meta is not None:
            logger.info("Resuming staged completion for TTS job %s without re-synthesis.", job_id)
            out_path = Path(str(_staged_meta["out_path"]))
            duration = float(_staged_meta.get("duration") or 0.0)
            _synth_fallback_used = bool(_staged_meta.get("tts_fallback_used"))
            _synth_edge_voice = _staged_meta.get("edge_voice")
            _synth_tts_route = _staged_meta.get("tts_route")
            _synth_key_broken = bool(_staged_meta.get("gemini_key_broken"))
            _cg_outcome = _staged_meta.get("cg_outcome")
            if _staged_meta.get("route_tier"):
                route_ctx = SimpleNamespace(tier=_staged_meta["route_tier"])
            _tts_synth_completed = True
        else:
            out_path, duration = await asyncio.to_thread(_synthesize_tts_audio_sync, job)
            _synth_fallback_used = bool(getattr(job, "tts_fallback_used", False))
            _synth_edge_voice = getattr(job, "edge_voice", None)
            _synth_tts_route = getattr(job, "tts_route", None)
            _synth_key_broken = bool(getattr(job, "gemini_key_broken", False))
            _cg_outcome = getattr(job, "_cg_outcome", None)
            if not (Path(out_path).is_file() and Path(out_path).stat().st_size > 0):
                raise RuntimeError("Synthesized TTS output file is missing or empty")
            _staged_meta = {
                "v": 1,
                "job_id": str(job_id),
                "out_path": str(out_path),
                "duration": float(duration or 0.0),
                "tts_fallback_used": _synth_fallback_used,
                "edge_voice": _synth_edge_voice,
                "tts_route": _synth_tts_route,
                "gemini_key_broken": _synth_key_broken,
                "cg_outcome": _cg_outcome,
                "route_tier": getattr(route_ctx, "tier", None) if route_ctx is not None else None,
                "cg_settled": False,
                "success_committed": False,
                "delivered": False,
                "created_at": _time.time(),
            }
            try:
                _save_staged_tts_completion(job_id, _staged_meta)
            except Exception as _st_err:
                logger.warning("TTS job %s: could not write staged completion meta: %s", job_id, _st_err)
            _tts_synth_completed = True

        # Bounded retry loop for post-synthesis completion (status re-check ->
        # SUCCESS + settlement -> commit as one unit).
        _max_attempts = max(1, int(TTS_COMPLETION_RETRY_MAX_ATTEMPTS))
        _backoffs = tuple(TTS_COMPLETION_RETRY_BACKOFF_SECONDS)
        _completed_job: Job | None = None

        for _attempt in range(1, _max_attempts + 1):
            try:
                async with AsyncSessionLocal() as session:
                    job = (
                        await session.execute(select(Job).where(Job.id == job_id))
                    ).scalar_one_or_none()
                    if job is None:
                        try:
                            out_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        _cleanup_staged_tts_completion(job_id)
                        return
                    if job.status == JobStatus.CANCELLED.value:
                        logger.info("TTS job %s was cancelled during synthesis; keeping CANCELLED.", job_id)
                        net_cancelled = await tts_referral_net_draw(session, job.user_id, job.id)
                        if net_cancelled > 0:
                            await refund_tts_referral_seconds(
                                session,
                                job.user_id,
                                job.id,
                                keep_seconds=0,
                                note=f"TTS job {job_id} cancelled mid-synthesis (Referral refund)",
                            )
                            await session.commit()
                        try:
                            out_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        _cleanup_staged_tts_completion(job_id)
                        return
                    if job.status == JobStatus.SUCCESS.value:
                        # Commit-ack-drop idempotency: already committed SUCCESS on a prior attempt.
                        session.expunge(job)
                        _completed_job = job
                        _staged_meta["success_committed"] = True
                        try:
                            _save_staged_tts_completion(job_id, _staged_meta)
                        except Exception:
                            pass
                        break
                    if job.status == JobStatus.FAILED.value:
                        # Genuine external terminal failure before our completion attempt.
                        _cleanup_staged_tts_completion(job_id)
                        return

                    if _synth_fallback_used:
                        job.tts_fallback_used = True
                    if _synth_edge_voice is not None:
                        job.edge_voice = _synth_edge_voice
                    if _synth_tts_route is not None:
                        job.tts_route = _synth_tts_route
                    if _synth_key_broken:
                        job.gemini_key_broken = True
                    job.result_path = str(out_path)
                    job.seconds_consumed = int(round(duration))
                    job.status = JobStatus.SUCCESS.value
                    job.finished_at = datetime.now(timezone.utc)
                    job.error_message = None
                    if _vc.is_completion_pending_state(
                        _vc.parse_choice_state(getattr(job, "voice_choice_state", None))
                    ):
                        job.voice_choice_state = None
                    # Batch CG settle: debit the SUCCESSFUL pool draws
                    # (taste/budget — FREE only, enforced inside the helper)
                    # and flag a key Google rejected mid-job so the user is
                    # told (caption note) and routing skips it from now on.
                    if _cg_outcome is not None and not _staged_meta.get("cg_settled"):
                        try:
                            from app.services.gemini_key_service import (
                                debit_pool_usage,
                                mark_user_key_invalid,
                            )

                            if _cg_outcome.get("own_key_invalid"):
                                await mark_user_key_invalid(session, job.user_id)
                            if route_ctx is not None and _cg_outcome.get("pool_requests"):
                                await debit_pool_usage(
                                    session,
                                    job.user_id,
                                    tier=route_ctx.tier,
                                    seconds=float(_cg_outcome.get("pool_seconds") or 0.0),
                                    requests=int(_cg_outcome.get("pool_requests") or 0),
                                )
                        except Exception:
                            logger.warning(
                                "TTS job %s: CG settle failed", job_id, exc_info=True
                            )
                    # Settle: keep only the referral seconds the audio actually
                    # cost; hand any over-draw back (idempotent reconcile).
                    net = await tts_referral_net_draw(session, job.user_id, job.id)
                    if net > 0:
                        await refund_tts_referral_seconds(
                            session, job.user_id, job.id,
                            keep_seconds=min(net, int(job.seconds_consumed)),
                            note=f"TTS job {job_id} settled (Referral)",
                        )
                    await session.commit()
                    session.expunge(job)
                    _completed_job = job
                    _staged_meta["cg_settled"] = True
                    _staged_meta["success_committed"] = True
                    try:
                        _save_staged_tts_completion(job_id, _staged_meta)
                    except Exception:
                        pass
                    break
            except Exception as comp_err:
                if _attempt < _max_attempts:
                    _delay_s = float(_backoffs[min(_attempt - 1, len(_backoffs) - 1)]) if _backoffs else 0.0
                    logger.warning(
                        "tts_completion_retry job=%s attempt=%d/%d delay_s=%.1f err=%s: %s",
                        job_id,
                        _attempt,
                        _max_attempts,
                        _delay_s,
                        type(comp_err).__name__,
                        comp_err,
                    )
                    if _delay_s > 0:
                        await asyncio.sleep(_delay_s)
                    continue
                await _park_tts_completion_pending(
                    job_id=job_id,
                    meta=_staged_meta,
                    attempts=_attempt,
                    last_error=comp_err,
                )
                return

        if _completed_job is not None:
            logger.info("TTS job %s SUCCESS (%.1fs)", job_id, duration)
            if not _staged_meta.get("delivered"):
                await _deliver_tts_to_chat(_completed_job, out_path)
                _staged_meta["delivered"] = True
            _cleanup_staged_tts_completion(job_id)
    except Exception as exc:  # noqa: BLE001 — job failure path
        if _tts_synth_completed and _staged_meta is not None:
            await _park_tts_completion_pending(
                job_id=job_id,
                meta=_staged_meta,
                attempts=1,
                last_error=exc,
            )
            return
        logger.exception("TTS job %s failed", job_id)
        try:
            async with AsyncSessionLocal() as session:
                job = (
                    await session.execute(select(Job).where(Job.id == job_id))
                ).scalar_one_or_none()
                if job is not None and job.status not in (
                    JobStatus.SUCCESS.value,
                    JobStatus.CANCELLED.value,
                    JobStatus.WAITING_CHOICE.value,
                ):
                    job.status = JobStatus.FAILED.value
                    job.error_message = str(exc)[:500]
                    job.finished_at = datetime.now(timezone.utc)
                    await refund_tts_referral_seconds(session, job.user_id, job_id)
                    await session.commit()
        except Exception:
            logger.exception("TTS job %s failure bookkeeping failed", job_id)
    finally:
        # Remove temporary per-chunk synthesis work dir after final output merge / failure.
        try:
            work_dir = Path(settings.storage_root) / "tts_work" / job_id
            if work_dir.exists() and not work_dir.is_symlink():
                shutil.rmtree(work_dir, ignore_errors=True)
        except Exception:
            pass
