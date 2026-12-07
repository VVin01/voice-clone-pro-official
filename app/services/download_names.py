"""Premium branded download filenames & short job codes (2026-12-07).

One consistent scheme for every user-facing download / delivery name:

    Voice Clone Pro - <Label> - <CODE>.<ext>

- Voice clone: ``Voice Clone Pro - Ko Banyar - 7DD09.wav``
- TTS:         ``Voice Clone Pro - Edge Thiha - 79F28.wav``
- Recap:       ``Voice Clone Pro - Recap - Bagan Travel Guide - 8F7590.mp4``
- Aux recap:   ``Voice Clone Pro - Recap - Bagan Travel Guide - Script - 8F7590.txt``
- Multi-part:  ``Voice Clone Pro - Recap - Bagan Travel Guide - 8F7590 - Part 02.mp4``

Short job codes (one rule used in file names AND user-facing messages):
- UUID job ids -> first 5 alphanumeric chars, UPPERCASE (e.g. ``7dd098ed-...`` -> ``7DD09``).
- Recap ids (``rc_<digits>_<hex>``) -> trailing segment, UPPERCASE (e.g. ``rc_1796593018_8f7590`` -> ``8F7590``).

Only the *display* name changes (Content-Disposition, Telegram upload names,
client-side save names) — files on disk keep their existing names.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Optional

BRAND_PREFIX = "Voice Clone Pro"
MAX_FILENAME_LEN = 90

_KIND_STRIP_RE = re.compile(r"[^A-Za-z0-9]")
_EXT_STRIP_RE = re.compile(r"[^a-z0-9]")
_ALNUM_RE = re.compile(r"[^A-Za-z0-9]")
_RECAP_ID_RE = re.compile(r"^rc_\d+_([A-Za-z0-9]+)$", re.IGNORECASE)
_AUDIO_EXTS = frozenset({".wav", ".mp3", ".ogg", ".oga", ".m4a", ".aac", ".flac"})

_RECAP_AUX_LABELS = {
    "script": "Script",
    "recapscript": "Script",
    "subtitles": "Subtitles",
    "recapaudio": "Audio",
}


def sanitize_filename_label(raw: object) -> str:
    """Make a title filesystem-safe for use inside a download filename.

    Keeps letters, marks and numbers (so Burmese titles survive with
    their combining marks intact) plus spaces and hyphens; path
    separators, control characters and punctuation are dropped.
    Whitespace runs and underscores collapse to single spaces (no underscores).
    """
    if not raw:
        return ""
    s = unicodedata.normalize("NFC", str(raw))
    kept = []
    for ch in s:
        if unicodedata.category(ch)[0] in ("L", "M", "N") or ch in (" ", "-"):
            kept.append(ch)
        elif ch == "_" or ch.isspace():
            kept.append(" ")
    s = re.sub(r"\s+", " ", "".join(kept))
    return s.strip("- ")


def short_job_code(job_id: object) -> str:
    """Short user-facing job code (UPPERCASE).

    - Recap ids (``rc_<digits>_<hex>``): trailing segment, UPPERCASE
      (e.g. ``rc_1796593018_8f7590`` -> ``8F7590``).
    - UUID / other job ids: first 5 alphanumeric chars, UPPERCASE
      (e.g. ``7dd098ed-e20a-4ab3-a103-90fa0afc1078`` -> ``7DD09``).
    """
    raw = str(job_id or "").strip()
    if not raw:
        return ""
    m = _RECAP_ID_RE.match(raw)
    if m:
        return m.group(1).upper()
    alnum = _ALNUM_RE.sub("", raw)
    return alnum[:5].upper() if alnum else ""


def job_tag(job_id: object) -> str:
    """Short job code alias (backwards-compatible name for :func:`short_job_code`)."""
    return short_job_code(job_id)


def voice_filename_label(
    preset_voice: Optional[str] = None,
    *,
    custom_voice_name: Optional[str] = None,
) -> str:
    """English/sanitized label for a Voice Clone download filename.

    - Curated persona -> bare ``name_en`` (e.g. ``Ko Banyar``).
    - User's own saved voice -> sanitized saved voice name (audio extension stripped).
    """
    slug = str(preset_voice or "").strip()
    if slug:
        try:
            from app.services.curated_voices import get_curated_voice

            info = get_curated_voice(slug)
        except Exception:
            info = None
        if info:
            return sanitize_filename_label(info.get("name_en") or info.get("name_my") or slug)
        return sanitize_filename_label(slug)

    raw_custom = str(custom_voice_name or "").strip()
    if raw_custom:
        p = Path(raw_custom)
        if p.suffix.lower() in _AUDIO_EXTS and p.stem:
            raw_custom = p.stem
        return sanitize_filename_label(raw_custom)
    return ""


async def resolve_job_custom_voice_name(session, job) -> Optional[str]:
    """Resolve the user's saved custom voice name for a non-preset Voice Clone job.

    Checks the user's ``UserPreference`` (``savedCustomVoiceName`` matching the
    uploaded ``source_audio_path`` stem) and falls back to a personal ``VoiceModel``
    name (never the system ``voxcpm-cloud-ai`` placeholder).
    """
    if session is None or job is None or getattr(job, "preset_voice", None):
        return None
    try:
        src = str(getattr(job, "source_audio_path", None) or "").strip()
        uid = getattr(job, "user_id", None)
        if src and uid is not None:
            import json as _json
            from app.models.schema import UserPreference

            pref_row = await session.get(UserPreference, uid)
            if pref_row is not None and pref_row.prefs_json:
                prefs = _json.loads(pref_row.prefs_json)
                saved_id = str(prefs.get("savedCustomVoiceId") or "").strip()
                saved_name = str(prefs.get("savedCustomVoiceName") or "").strip()
                if saved_name and (not saved_id or Path(src).stem == saved_id):
                    return saved_name
    except Exception:
        pass
    try:
        model_id = getattr(job, "model_id", None)
        if model_id is not None:
            from app.models.enums import VoiceModelType
            from app.models.schema import VoiceModel

            model = await session.get(VoiceModel, model_id)
            if model is not None and getattr(model, "type", None) == VoiceModelType.PERSONAL.value:
                m_name = str(getattr(model, "name", "") or "").strip()
                if m_name:
                    return m_name
    except Exception:
        pass
    return None


def tts_filename_label(
    engine: Optional[str],
    preset_voice: Optional[str],
) -> str:
    """English ``<Engine> <voice display name>`` label for a TTS download filename."""
    from app.services.voice_display import (
        tts_engine_display_name,
        tts_voice_display_name_en,
    )

    eng = tts_engine_display_name(engine)
    voice = tts_voice_display_name_en(engine, preset_voice)
    parts = [p for p in (eng, voice) if p]
    return sanitize_filename_label(" ".join(parts))


def branded_download_filename(
    kind: str,
    ext: str,
    *,
    title: Optional[str] = None,
    job_id: Optional[str] = None,
    part: Optional[int] = None,
) -> str:
    """Build a ``Voice Clone Pro - <Label> - <CODE>.<ext>`` download filename.

    ``kind`` is the branded kind segment (``Recap``, ``RecapAudio``,
    ``Subtitles``, ``Script``, ``RecapScript``, ``Voice``, ``TTS``).
    ``ext`` is the file's real extension (leading dot optional).
    The whole name is capped at ~90 characters by truncating the title/label,
    never the brand, auxiliary kind, short code, part suffix, or extension.
    """
    kind_clean = _KIND_STRIP_RE.sub("", str(kind or "")) or "File"
    kind_low = kind_clean.lower()
    ext_clean = _EXT_STRIP_RE.sub("", str(ext or "").lower().lstrip(".")) or "bin"
    label = sanitize_filename_label(title)
    code = short_job_code(job_id)

    part_suffix = ""
    if part is not None:
        try:
            part_suffix = f" - Part {int(part):02d}"
        except (TypeError, ValueError):
            part_suffix = ""

    code_seg = f" - {code}" if code else ""

    if kind_low == "recap" or kind_low in _RECAP_AUX_LABELS:
        aux_seg = f" - {_RECAP_AUX_LABELS[kind_low]}" if kind_low in _RECAP_AUX_LABELS else ""
        prefix = f"{BRAND_PREFIX} - Recap"
        suffix = f"{aux_seg}{code_seg}{part_suffix}.{ext_clean}"
        if label:
            budget = max(0, MAX_FILENAME_LEN - len(prefix) - 3 - len(suffix))
            if budget > 0:
                if len(label) > budget:
                    label = label[:budget].rstrip("- ") or label[:budget].strip()
                if label:
                    return f"{prefix} - {label}{suffix}"
        return f"{prefix}{suffix}"

    # Voice, TTS, or generic file
    eff_label = label or kind_clean or "File"
    prefix = f"{BRAND_PREFIX} - "
    suffix = f"{code_seg}{part_suffix}.{ext_clean}"
    budget = max(0, MAX_FILENAME_LEN - len(prefix) - len(suffix))
    if budget > 0 and len(eff_label) > budget:
        eff_label = eff_label[:budget].rstrip("- ") or eff_label[:budget].strip()
    return f"{prefix}{eff_label}{suffix}"
