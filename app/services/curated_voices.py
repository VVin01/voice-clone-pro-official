"""
curated_voices.py - Studio-Mastered Curated Voice Personas for Burmese TTS & Voice Clone Pro.
Provides 12 meticulously tuned Burmese voice personas (6 Male, 6 Female)
with authentic native Burmese pronunciation, tailored vocal pitch, pacing,
and broadcast-grade acoustic studio mastering (FFmpeg EQ, dynamics & limiting).

Human-only rule (2026-10-29): every curated slot must be a natural human
voice. Two slots were previously presented as non-human characters and
were CONVERTED (not deleted) — same slot id and name, underlying voice
remapped to an existing human persona:
  - komyat (was: ghost-story character) -> human voice of komin
    (male human storyteller, same Edge base ThihaNeural).
  - machaw (was: anime/cartoon character) -> human voice of mamay
    (female human friendly guide, same Edge base NilarNeural).
The remap is done with "reference_id": VoxCPM2 reference audio and
reference transcript come from the human persona, the control
instruction and pitch/formant are neutral human values, and the
display name/description/badge/avatar are human. No new audio file
or model id was created, and nothing was re-recorded or re-trained —
this is a remap of existing human voices onto the same slots.
The total count stays 12.

Update (2026-11-06, Batch BF): komyat and machaw no longer borrow
another persona's voice. Each now carries its OWN AI-designed VoxCPM2
voice (designed, cloned and owner-approved on 2026-11-06; see
PERSONA_REFERENCE_SOURCES), so the "reference_id" remap above has
been removed — reference audio and transcript resolve per-slot. The
same batch also replaced the reference voices of kozayar, kophone
and mayoon with AI-designed ones, tempo-adjusted koaung's FLEURS
reference, and pointed mahnin at a pause-edited cut of her flagship
reference. Two owner verdicts landed after the initial build and are
folded into the same batch: komyat's sample and design reference
were pause-compressed (voiced audio untouched), and kothura's
FLEURS voice was replaced by a new AI-designed voice (v5 candidate
A, a bright news-anchor design). No persona's text, control
instruction, cfg or mastering parameters changed.
"""

from __future__ import annotations

import os
import re
import shutil
import logging
import asyncio
import subprocess
from pathlib import Path
from typing import Dict, Any, List, Optional, Callable

from app.services.speed import DEFAULT_SPEED, resolve_speed_rate

logger = logging.getLogger(__name__)

# Free synthetic preset voices powered locally on CPU (Apache-2.0
# YeeNyunn/nara-mini-v1 synthetic checkpoints; internal only, never user-facing
# as human donors or branded "Nara"/"Kokoro"). Placed first so Free voices
# lead the blended 16-voice picker before the 12 VIP Personas (8M/8F split).
CURATED_VOICES: Dict[str, Dict[str, Any]] = {
    "kobanyar": {
        "id": "kobanyar",
        "gender": "male",
        "name_my": "ကိုဗညား (စကားပြောကောင်းသူ)",
        "name_en": "Ko Banyar (Warm Host)",
        "desc_my": "နွေးထွေးပြတ်သားပြီး ဇာတ်လမ်းနှင့် ရှင်းလင်းချက်အတွက် သင့်တော်သော အသံ",
        "desc_en": "Warm, articulate male narrator ideal for stories and explainers",
        "avatar": "🎙️",
        "badge_my": "စကားပြောကောင်းသူ",
        "badge_en": "Warm Host",
        "edge_voice": "my-MM-ThihaNeural",
        "pitch": "+0Hz",
        "rate_offset": 12,
        "formant_ratio": 1.0,
        "engine": "nara",
        "nara_voice": "ko-banyar",
        "tier_required": "free",
        "sample_text": "မင်္ဂလာပါခင်ဗျာ။ ကျွန်တော်က ကိုဗညားပါ။ ဇာတ်လမ်းကောင်းလေးတွေနဲ့ ဗဟုသုတအကြောင်းအရာတွေကို သဘာဝကျကျ နားဆင်နိုင်အောင် တင်ဆက်ပေးသွားပါမယ်။",
    },
    "htetmyat": {
        "id": "htetmyat",
        "gender": "male",
        "name_my": "ကိုထက်မြတ် (ရှင်းလင်းပြောသူ)",
        "name_en": "Ko Htet Myat (Clear Explainer)",
        "desc_my": "သန့်ရှင်းတိကျပြီး ရှင်းလင်းတင်ဆက်မှုများအတွက် သင့်တော်သော အသံ",
        "desc_en": "Crisp, steady male voice suited for explainers, reviews, and documentaries",
        "avatar": "🎧",
        "badge_my": "ရှင်းလင်းပြောသူ",
        "badge_en": "Clear Explainer",
        "edge_voice": "my-MM-ThihaNeural",
        "pitch": "+0Hz",
        "rate_offset": 12,
        "formant_ratio": 1.0,
        "engine": "nara",
        "nara_voice": "htet-myat",
        "tier_required": "free",
        "sample_text": "မင်္ဂလာပါ။ ကျွန်တော် ကိုထက်မြတ်ပါ။ ခေတ်သစ် နည်းပညာနဲ့ သတင်းအချက်အလက်တွေကို တိကျရှင်းလင်းစွာ ပြန်လည်မျှဝေပေးသွားပါမယ်။",
    },
    "shoon": {
        "id": "shoon",
        "gender": "female",
        "name_my": "မရွှန်း (ဇာတ်လမ်းပြောသူ)",
        "name_en": "Ma Shoon (Storyteller)",
        "desc_my": "ချိုသာနူးညံ့ပြီး စိတ်ဝင်စားဖွယ် ဇာတ်လမ်းပြောပြနိုင်သော အသံ",
        "desc_en": "Warm, expressive female storyteller suited for recaps and audio stories",
        "avatar": "🌸",
        "badge_my": "ဇာတ်လမ်းပြောသူ",
        "badge_en": "Storyteller",
        "edge_voice": "my-MM-NilarNeural",
        "pitch": "+0Hz",
        "rate_offset": 12,
        "formant_ratio": 1.0,
        "engine": "nara",
        "nara_voice": "shoon",
        "tier_required": "free",
        "sample_text": "မင်္ဂလာပါရှင်။ ကျွန်မက မရွှန်းပါ။ စိတ်ဝင်စားဖွယ် ရုပ်ရှင်ဇာတ်လမ်းတွေနဲ့ ခံစားချက်အပြည့် ဇာတ်ကြောင်းတွေကို သဘာဝကျကျ ဖတ်ပြပေးသွားပါမယ်။",
    },
    "thazin": {
        "id": "thazin",
        "gender": "female",
        "name_my": "မသဇင် (အေးဆေးတည်ငြိမ်သူ)",
        "name_en": "Ma Thazin (Calm Narrator)",
        "desc_my": "အေးချမ်းတည်ငြိမ်ပြီး နားဆင်ရလွယ်ကူသော ဇာတ်ကြောင်းပြော အသံ",
        "desc_en": "Calm, balanced female narrator suited for documentaries and long reads",
        "avatar": "🌿",
        "badge_my": "အေးဆေးတည်ငြိမ်သူ",
        "badge_en": "Calm Narrator",
        "edge_voice": "my-MM-NilarNeural",
        "pitch": "+0Hz",
        "rate_offset": 12,
        "formant_ratio": 1.0,
        "engine": "nara",
        "nara_voice": "thazin",
        "tier_required": "free",
        "sample_text": "မင်္ဂလာပါရှင်။ ကျွန်မ မသဇင်ပါ။ တိတ်ဆိတ်အေးချမ်းတဲ့ လေသံနဲ့ ဇာတ်လမ်းကောင်းလေးတွေကို သက်သောင့်သက်သာ နားဆင်နိုင်အောင် တင်ဆက်ပေးပါမယ်။",
    },
    "komin": {
        "id": "komin",
        "gender": "male",
        "name_my": "ကိုမင်း (ရုပ်ရှင်ဇာတ်လမ်းပြောသူ)",
        "name_en": "Ko Min (Movie Recap Storyteller)",
        "desc_my": "ရုပ်ရှင် Recap အတွက် သင့်တော်သော အသံ",
        "desc_en": "Deep, warm, cinematic narrator ideal for movie recaps and docudramas",
        "avatar": "👨‍💼",
        "badge_my": "ရုပ်ရှင် Recap",
        "badge_en": "Movie Recap",
        "edge_voice": "my-MM-ThihaNeural",
        "pitch": "-3Hz",
        "rate_offset": 10,
        "formant_ratio": 0.96,
        "sample_text": "ညနေခင်း လေပြည်အေးလေး တိုက်ခတ်လာချိန်မှာ တောင်တန်းတွေပေါ် မြူခိုးပါးပါးလေးတွေ ဖုံးလွှမ်းလာပါတယ်။ တိတ်ဆိတ်တဲ့ ပတ်ဝန်းကျင်ထဲမှာ သစ်ရွက်လှုပ်သံကို အတိုင်းသား ကြားနေရပါတယ်။ သဘာဝရဲ့ အလှအပဟာ စိတ်ကို အေးချမ်းစေပါတယ်။",
        "af_filter": (
            "asetrate=42336,aresample=44100,atempo=1.0417,"
            "highpass=f=70,afftdn=nr=10:nf=-50:tn=1,"
            "deesser=i=0.5:m=0.5:f=0.5:s=o,"
            "equalizer=f=130:width_type=o:w=1:g=3.0,"
            "equalizer=f=3200:width_type=o:w=1:g=1.5,"
            "equalizer=f=7200:width_type=q:w=2:g=-3.5,"
            "lowpass=f=9500,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "A warm, deep, authoritative, emotionally resonant Burmese male movie recap storyteller. "
            "Natural human breathing, velvety cadence, warm acoustic studio presence with pristine Burmese pronunciation, zero robotic artifact."
        ),
        "cfg_value": 2.0,
    },
    "kothura": {
        "id": "kothura",
        "gender": "male",
        "name_my": "ကိုသူရ (သတင်းနှင့် Documentary)",
        "name_en": "Ko Thura (News & Documentary)",
        "desc_my": "သန့်ရှင်းပြတ်သားပြီး ခိုင်မာသော သတင်းကြေညာသူ စတိုင်လ်",
        "desc_en": "Crisp, formal, authoritative anchor tone for educational & news content",
        "avatar": "🎙️",
        "badge_my": "သတင်း ရှင်းလင်းချက်",
        "badge_en": "News Explainer",
        "edge_voice": "my-MM-ThihaNeural",
        "pitch": "-3Hz",
        "rate_offset": 12,
        "formant_ratio": 0.96,
        "sample_text": "မင်္ဂလာပါခင်ဗျာ။ ဒီကနေ့ သတင်းနှင့် မှတ်တမ်းတင် အကြောင်းအရာများကို ရှင်းလင်းပြတ်သားစွာ တင်ဆက်ပေးသွားပါမည်။",
        "af_filter": (
            "asetrate=42336,aresample=44100,atempo=1.0417,deesser=i=0.5:m=0.5:f=0.5:s=o,highpass=f=70,equalizer=f=130:width_type=o:w=1:g=3.0,equalizer=f=3200:width_type=o:w=1:g=1.5,equalizer=f=7200:width_type=q:w=2:g=-3.5,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "A professional, formal, crisp Burmese male documentary narrator and news anchor. "
            "Clear natural cadence, warm studio acoustic presence, articulate diction with zero metallic noise."
        ),
        "cfg_value": 2.1,
    },
    "koaung": {
        "id": "koaung",
        "gender": "male",
        "name_my": "ကိုအောင် (ခေတ်မီ Viral Creator)",
        "name_en": "Ko Aung (Energetic Viral Creator)",
        "desc_my": "သွက်လက်တက်ကြွပြီး TikTok/Shorts နှင့် လိုက်ဖက်သော လူငယ်အသံ",
        "desc_en": "Fast-paced, vibrant, casual youth creator voice for TikTok and Shorts",
        "avatar": "⚡",
        "badge_my": "TikTok & Shorts",
        "badge_en": "TikTok & Shorts",
        "edge_voice": "my-MM-ThihaNeural",
        "pitch": "-3Hz",
        "rate_offset": 16,
        "formant_ratio": 0.96,
        "sample_text": "ဟေး အားလုံးပဲ မင်္ဂလာပါဗျာ။ အောင်အောင်ပါ၊ ခေတ်မီတဲ့ အကြောင်းအရာသစ်တွေကို အတူတူ လေ့လာကြရအောင်!",
        "af_filter": (
            "asetrate=42336,aresample=44100,atempo=1.0417,deesser=i=0.5:m=0.5:f=0.5:s=o,highpass=f=70,equalizer=f=130:width_type=o:w=1:g=3.0,equalizer=f=3200:width_type=o:w=1:g=1.5,equalizer=f=7200:width_type=q:w=2:g=-3.5,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "An enthusiastic, upbeat, vibrant young Burmese male creator. "
            "Natural conversational rhythm, expressive organic inflection for TikTok and Shorts, clear studio clarity without distortion."
        ),
        "cfg_value": 2.0,
    },
    "mahnin": {
        "id": "mahnin",
        "gender": "female",
        "name_my": "မနှင်း (အချစ်ဇာတ်လမ်း & Audiobook)",
        "name_en": "Ma Hnin (Sweet Romance & Audiobook)",
        "desc_my": "နူးညံ့ချိုသာပြီး ရင်ထဲထိရှစေသော ဝတ္ထုစာအုပ်ဖတ်ပြသံ",
        "desc_en": "Gentle, melodious, heartfelt female voice for audiobooks & soft storytelling",
        "avatar": "👩‍🦰",
        "badge_my": "နူးညံ့ချိုသာ",
        "badge_en": "Gentle & Sweet",
        "edge_voice": "my-MM-NilarNeural",
        "pitch": "+2Hz",
        "rate_offset": 9,
        "formant_ratio": 1.025,
        "sample_text": "မင်္ဂလာပါရှင်။ နှင်းနှင်း ဖြစ်ပါတယ်။ ချိုသာနူးညံ့တဲ့ အသံလေးနဲ့ ဝတ္ထုဇာတ်လမ်းလေးတွေ ဖတ်ပြပေးပါ့မယ်နော်။",
        "af_filter": (
            "asetrate=45203,aresample=44100,atempo=0.9756,"
            "highpass=f=75,afftdn=nr=10:nf=-50:tn=1,"
            "deesser=i=0.5:m=0.5:f=0.5:s=o,"
            "equalizer=f=240:width_type=o:w=1:g=1.8,"
            "equalizer=f=3500:width_type=o:w=1:g=1.5,"
            "equalizer=f=7200:width_type=q:w=2:g=-3.5,"
            "lowpass=f=9500,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "A gentle, sweet, emotionally tender Burmese female audiobook narrator. "
            "Soft, melodious tone, soothing organic delivery, warm intimate presence with no robotic buzz."
        ),
        "cfg_value": 2.0,
    },
    "manadi": {
        "id": "manadi",
        "gender": "female",
        "name_my": "မနဒီ (သည်းထိတ်ရင်ဖို & Movie Drama)",
        "name_en": "Ma Nadi (Dramatic Thriller Narrator)",
        "desc_my": "သည်းထိတ်ရင်ဖိုနှင့် စိတ်ဝင်စားဖွယ် ဇာတ်ဝင်ခန်းများကို ပေါ်လွင်စေသော အသံ",
        "desc_en": "Suspenseful, dramatic, expressive female voice for thrilling narratives",
        "avatar": "🎭",
        "badge_my": "သည်းထိတ်ရင်ဖို",
        "badge_en": "Thriller",
        "edge_voice": "my-MM-NilarNeural",
        "pitch": "+2Hz",
        "rate_offset": 11,
        "formant_ratio": 1.025,
        "sample_text": "သည်းထိတ်ရင်ဖိုနဲ့ လျှို့ဝှက်ဆန်းကြယ်တဲ့ အဖြစ်အပျက်တွေကို နဒီနဲ့အတူ အဆုံးထိ ရင်ခုန်စွာ နားဆင်လိုက်ကြရအောင်။",
        "af_filter": (
            "asetrate=45203,aresample=44100,atempo=0.9756,deesser=i=0.5:m=0.5:f=0.5:s=o,highpass=f=70,equalizer=f=240:width_type=o:w=1:g=1.8,equalizer=f=3500:width_type=o:w=1:g=1.5,equalizer=f=7200:width_type=q:w=2:g=-3.5,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "A dramatic, suspenseful, emotionally intense Burmese female movie recap narrator. "
            "Dynamic vocal contrast, natural cinematic inflection, zero digital clipping or harsh sibilance."
        ),
        "cfg_value": 2.1,
    },
    "mamay": {
        "id": "mamay",
        "gender": "female",
        "name_my": "မမေ (ကြော်ငြာ & စီးပွားရေး လမ်းညွှန်)",
        "name_en": "Ma May (Commercial & Friendly Guide)",
        "desc_my": "ယဉ်ကျေးဖော်ရွေပြီး ယုံကြည်စိတ်ချရသော စီးပွားရေးကြော်ငြာသံ",
        "desc_en": "Articulate, polite, trustworthy, bright commercial & explainer voice",
        "avatar": "🌟",
        "badge_my": "ကြော်ငြာ အသံ",
        "badge_en": "Commercial Voice",
        "edge_voice": "my-MM-NilarNeural",
        "pitch": "+2Hz",
        "rate_offset": 13,
        "formant_ratio": 1.025,
        "sample_text": "မင်္ဂလာပါရှင်။ သင့်လုပ်ငန်းနှင့် ပရိုမိုးရှင်းများကို ပိုမိုဆွဲဆောင်မှုရှိစေဖို့ မေမေက အကောင်းဆုံး ကူညီပေးပါရစေရှင်။",
        "af_filter": (
            "asetrate=45203,aresample=44100,atempo=0.9756,deesser=i=0.5:m=0.5:f=0.5:s=o,highpass=f=70,equalizer=f=240:width_type=o:w=1:g=1.8,equalizer=f=3500:width_type=o:w=1:g=1.5,equalizer=f=7200:width_type=q:w=2:g=-3.5,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "A bright, articulate, friendly, and persuasive Burmese female commercial voice. "
            "Polite, trustworthy, modern clear studio broadcast timbre with organic smoothness."
        ),
        "cfg_value": 2.0,
    },
    "kozayar": {
        "id": "kozayar",
        "gender": "male",
        "name_my": "ကိုဇေယျာ (အက်ရှင်ဇာတ်ကားကြီး & Trailer)",
        "name_en": "Ko Zayar (Epic Action & Movie Trailer)",
        "desc_my": "ဩဇာတိက္ကမကြီးမားပြီး ရုပ်ရှင်ကားကြီးများ၏ အဖွင့်ကြေညာသံ",
        "desc_en": "Deep, bass-rich, resonant blockbuster movie trailer voice with powerful impact",
        "avatar": "🎬",
        "badge_my": "Epic Cinema",
        "badge_en": "Epic Cinema",
        "edge_voice": "my-MM-ThihaNeural",
        "pitch": "-3Hz",
        "rate_offset": 8,
        "formant_ratio": 0.96,
        "sample_text": "မင်္ဂလာပါ။ ရင်ခုန်စိတ်လှုပ်ရှားဖွယ် အက်ရှင်ဇာတ်ကားကြီးများ၏ အကောင်းဆုံး ဇာတ်ဝင်ခန်းများကို ခံစားကြည့်ရှုလိုက်ပါ။",
        "af_filter": (
            "asetrate=42336,aresample=44100,atempo=1.0417,deesser=i=0.5:m=0.5:f=0.5:s=o,highpass=f=70,equalizer=f=130:width_type=o:w=1:g=3.0,equalizer=f=3200:width_type=o:w=1:g=1.5,equalizer=f=7200:width_type=q:w=2:g=-3.5,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "A deep, bass-rich, resonant, dramatic Burmese male blockbuster movie trailer narrator. "
            "Authoritative gravitas, cinematic impact, velvety low-end warmth with pristine Burmese pronunciation."
        ),
        "cfg_value": 2.2,
    },
    "komyat": {
        "id": "komyat",
        "gender": "male",
        "name_my": "ကိုမြတ် (လူသားဇာတ်လမ်းပြောသူ)",
        "name_en": "Ko Myat (Human Storyteller)",
        "desc_my": "နွေးထွေးပြီး ရှင်းလင်းသော လူသားဇာတ်လမ်းပြောသံ — ဇာတ်လမ်းနှင့် စာအုပ်များအတွက်",
        "desc_en": "Warm, clear, natural human storyteller for stories and audiobooks",
        "avatar": "🎙️",
        "badge_my": "ဇာတ်လမ်းပြောသူ",
        "badge_en": "Storyteller",
        "edge_voice": "my-MM-ThihaNeural",
        "pitch": "-3Hz",
        "rate_offset": 10,
        "formant_ratio": 0.96,
        # Own voice (2026-11-06, Batch BF): this slot was a ghost-story
        # character remapped onto komin's voice in 2026-10-29; it now
        # carries its own AI-designed VoxCPM2 voice + reference (see
        # PERSONA_REFERENCE_SOURCES), so no reference_id remains.
        "sample_text": "မင်္ဂလာပါခင်ဗျာ။ ကျွန်တော် ကိုမြတ်ပါ။ စိတ်ဝင်စားဖွယ် ဇာတ်လမ်းများကို ရှင်းလင်းနွေးထွေးစွာ ပြောပြပေးသွားပါ့မယ်။",
        "af_filter": (
            "asetrate=42336,aresample=44100,atempo=1.0417,deesser=i=0.5:m=0.5:f=0.5:s=o,highpass=f=70,equalizer=f=130:width_type=o:w=1:g=3.0,equalizer=f=3200:width_type=o:w=1:g=1.5,equalizer=f=7200:width_type=q:w=2:g=-3.5,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "A warm, clear, natural Burmese male human storyteller. "
            "Conversational narration with natural breathing and human cadence, no character effects."
        ),
        "cfg_value": 2.0,
    },
    "kophone": {
        "id": "kophone",
        "gender": "male",
        "name_my": "ကိုဘုန်း (နည်းပညာ & ဗဟုသုတ)",
        "name_en": "Ko Phone (Tech & Educational Explainer)",
        "desc_my": "တိကျရှင်းလင်းပြီး သိပ္ပံနှင့် နည်းပညာ ဗဟုသုတ ဝေမျှရန် သင့်တော်သော အသံ",
        "desc_en": "Clear, engaging, articulate explainer voice for tech tutorials, gadgets and science",
        "avatar": "💻",
        "badge_my": "Tech & Science",
        "badge_en": "Tech & Science",
        "edge_voice": "my-MM-ThihaNeural",
        "pitch": "-3Hz",
        "rate_offset": 13,
        "formant_ratio": 0.96,
        "sample_text": "နည်းပညာနှင့် ဗဟုသုတဆိုင်ရာ အကြောင်းအရာများကို လွယ်ကူရှင်းလင်းစွာ မျှဝေပေးနေတဲ့ ကိုဘုန်း ဖြစ်ပါတယ်။",
        "af_filter": (
            "asetrate=42336,aresample=44100,atempo=1.0417,deesser=i=0.5:m=0.5:f=0.5:s=o,highpass=f=70,equalizer=f=130:width_type=o:w=1:g=3.0,equalizer=f=3200:width_type=o:w=1:g=1.5,equalizer=f=7200:width_type=q:w=2:g=-3.5,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "An articulate, engaging, intelligent Burmese male explainer. "
            "Clean, friendly, informative pacing ideal for technology and educational tutorials with zero robotic noise."
        ),
        "cfg_value": 2.0,
    },
    "mayoon": {
        "id": "mayoon",
        "gender": "female",
        "name_my": "မယွန်း (အိပ်ဆေးပုံပြင် & ASMR)",
        "name_en": "Ma Yoon (Calm Meditation & ASMR)",
        "desc_my": "စိတ်ကို အေးချမ်းစေသော တရားထိုင်နှင့် အိပ်ဆေးပုံပြင်သံ",
        "desc_en": "Ultra-soft, tranquil voice designed for guided meditation and sleep relaxation",
        "avatar": "🌙",
        "badge_my": "အေးချမ်း ASMR",
        "badge_en": "Peaceful ASMR",
        "edge_voice": "my-MM-NilarNeural",
        "pitch": "+2Hz",
        "rate_offset": 7,
        "formant_ratio": 1.025,
        "sample_text": "တစ်နေ့တာ ပင်ပန်းသမျှတွေကို မေ့ဖျောက်ပြီး စိတ်အေးချမ်းစွာ အိပ်စက်အနားယူနိုင်ဖို့ မယွန်းက ကူညီပေးပါ့မယ်နော်။",
        "af_filter": (
            "asetrate=45203,aresample=44100,atempo=0.9756,deesser=i=0.5:m=0.5:f=0.5:s=o,highpass=f=70,equalizer=f=240:width_type=o:w=1:g=1.8,equalizer=f=3500:width_type=o:w=1:g=1.5,equalizer=f=7200:width_type=q:w=2:g=-3.5,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "An ultra-soft, serene, tranquil, whispery Burmese female voice. "
            "Extremely relaxing, gentle, calm tempo ideal for meditation, ASMR and bedtime stories, pristine natural warmth."
        ),
        "cfg_value": 1.8,
    },
    "machaw": {
        "id": "machaw",
        "gender": "female",
        "name_my": "မချော (Creator & Guide)",
        "name_en": "Ma Chaw (Human Creator & Guide)",
        "desc_my": "ဖော်ရွေပြီး ရှင်းလင်းသော လူသား Creator အသံ — ဗီဒီယိုနှင့် လမ်းညွှန်များအတွက်",
        "desc_en": "Friendly, clear, natural human creator voice for videos and guides",
        "avatar": "🌟",
        "badge_my": "Creator & Guide",
        "badge_en": "Creator & Guide",
        "edge_voice": "my-MM-NilarNeural",
        "pitch": "+2Hz",
        "rate_offset": 12,
        "formant_ratio": 1.025,
        # Own voice (2026-11-06, Batch BF): this slot was an
        # anime/cartoon character remapped onto mamay's voice in
        # 2026-10-29; it now carries its own AI-designed VoxCPM2 voice
        # + reference (see PERSONA_REFERENCE_SOURCES), so no
        # reference_id remains.
        "sample_text": "မင်္ဂလာပါရှင်။ ကျွန်မ မချောပါ။ ဗီဒီယိုများနှင့် လမ်းညွှန်များကို ဖော်ရွေရှင်းလင်းစွာ ပြောပြပေးသွားပါ့မယ်။",
        "af_filter": (
            "asetrate=45203,aresample=44100,atempo=0.9756,deesser=i=0.5:m=0.5:f=0.5:s=o,highpass=f=70,equalizer=f=240:width_type=o:w=1:g=1.8,equalizer=f=3500:width_type=o:w=1:g=1.5,equalizer=f=7200:width_type=q:w=2:g=-3.5,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "A friendly, clear, natural Burmese female human creator and guide. "
            "Warm, articulate delivery with natural human intonation, no character effects."
        ),
        "cfg_value": 2.0,
    },
    "mathiri": {
        "id": "mathiri",
        "gender": "female",
        "name_my": "မသီရိ (Luxury Brand & Lifestyle)",
        "name_en": "Ma Thiri (Luxury Brand & Lifestyle)",
        "desc_my": "ခေတ်မီဆန်းပြားပြီး အဆင့်အတန်းမြင့်သော Lifestyle ကြော်ငြာသံ",
        "desc_en": "Chic, sophisticated, stylish influencer tone for fashion, beauty and luxury brands",
        "avatar": "💎",
        "badge_my": "Luxury Lifestyle",
        "badge_en": "Luxury Lifestyle",
        "edge_voice": "my-MM-NilarNeural",
        "pitch": "+2Hz",
        "rate_offset": 11,
        "formant_ratio": 1.025,
        "sample_text": "ခေတ်မီဆန်းပြားပြီး အဆင့်အတန်းမြင့်မားတဲ့ လူနေမှုဘဝပုံစံ အကြောင်းအရာများကို မသီရိက တင်ဆက်ပေးသွားမှာ ဖြစ်ပါတယ်ရှင်။",
        "af_filter": (
            "asetrate=45203,aresample=44100,atempo=0.9756,deesser=i=0.5:m=0.5:f=0.5:s=o,highpass=f=70,equalizer=f=240:width_type=o:w=1:g=1.8,equalizer=f=3500:width_type=o:w=1:g=1.5,equalizer=f=7200:width_type=q:w=2:g=-3.5,loudnorm=I=-15:TP=-1.0:LRA=7"
        ),
        "control_instruction": (
            "An elegant, chic, highly sophisticated Burmese female influencer and brand ambassador. "
            "Confident, modern, silky smooth vocal texture for luxury and lifestyle with zero distortion."
        ),
        "cfg_value": 2.1,
    },
}


# Reference clips (2026-10-29 rebuild, 2026-11-06 Batch BF): when a
# persona has an entry here and the wav + transcript sidecar exist,
# job cloning uses that reference instead of the preview sample mp3.
# The 2026-10-29 rebuild put eight personas on openly licensed corpus
# recordings. Batch BF (2026-11-06) replaced five references with
# AI-designed VoxCPM voices created in-house and owner-approved
# (kozayar, komyat, kophone, mayoon, machaw — komyat and machaw
# previously borrowed komin's / mamay's references and now have their
# own; kothura's FLEURS reference was likewise replaced by an
# AI-designed voice, v5 candidate A, approved later the same day),
# tempo-adjusted koaung's FLEURS reference, and gave flagship
# mahnin an entry pointing at a pause-edited cut of her own flagship
# reference (her sample mp3 previously doubled as her reference).
# komin has no entry (owner-approved, unchanged) and still resolves
# to his preview sample.
PERSONA_REFERENCE_SOURCES: Dict[str, Dict[str, str]] = {
    "kothura": {"dataset": "AI-designed voice (VoxCPM), 2026-11-06", "license": "AI-generated in-house — no third-party recording"},
    "koaung": {
        "dataset": "Google FLEURS my_mm",
        "license": "CC-BY 4.0",
        "note": "Reference tempo-adjusted (atempo x1.35, 2026-11-06) to the house pace standard; transcript unchanged.",
    },
    "kozayar": {"dataset": "AI-designed voice (VoxCPM), 2026-11-06", "license": "AI-generated in-house — no third-party recording"},
    "kophone": {"dataset": "AI-designed voice (VoxCPM), 2026-11-06", "license": "AI-generated in-house — no third-party recording"},
    "manadi": {"dataset": "OpenSLR SLR80 (Burmese Speech Corpus)", "license": "CC-BY-SA 4.0"},
    "mamay": {"dataset": "OpenSLR SLR80 (Burmese Speech Corpus)", "license": "CC-BY-SA 4.0"},
    "mayoon": {"dataset": "AI-designed voice (VoxCPM), 2026-11-06", "license": "AI-generated in-house — no third-party recording"},
    "mathiri": {"dataset": "OpenSLR SLR80 (Burmese Speech Corpus)", "license": "CC-BY-SA 4.0"},
    # Added 2026-11-06 (Batch BF): own AI-designed references for the
    # two formerly remapped slots, and flagship mahnin's pause-edited
    # reference.
    "komyat": {"dataset": "AI-designed voice (VoxCPM), 2026-11-06", "license": "AI-generated in-house — no third-party recording"},
    "machaw": {"dataset": "AI-designed voice (VoxCPM), 2026-11-06", "license": "AI-generated in-house — no third-party recording"},
    "mahnin": {"dataset": "In-house flagship voice (greeting-free reference, owner pick 2026-11-28)", "license": "AI-generated in-house — no third-party recording"},
}


# ---------------------------------------------------------------------------
# Studio mastering spec (2026-10-30): the exact pipeline that made the
# flagship voices komin / mahnin sound like real studio recordings,
# applied to every other persona. The flagship parameter sets themselves
# are owner-approved and are NOT touched by this unification.
#
# Spec (per gender):
#   pitch -3Hz (male) / +2Hz (female); formant ratio 0.96 / 1.025
#   (formant is realised as asetrate=<44100*ratio> + atempo compensation,
#   exactly as in the flagship af_filters).
#   DSP order: deesser -> highpass 70Hz -> body EQ (male 130Hz +3.0dB,
#   female 240Hz +1.8dB) -> presence EQ (male 3200Hz, female 3500Hz,
#   +1.5dB) -> 7200Hz -3.5dB metallic-treble cut ->
#   loudnorm I=-15:TP=-1.0:LRA=7.
# The sample-rate fix stays first: callers resample to 44100 Hz before
# this chain (the chain's own leading asetrate assumes a 44100 Hz input).
STUDIO_SPEC_MALE_PROMPT = (
    "A warm, deep, authoritative, emotionally resonant Burmese male movie recap storyteller. "
    "Natural human breathing, velvety cadence, warm acoustic studio presence with pristine Burmese pronunciation, zero robotic artifact."
)
STUDIO_SPEC_FEMALE_SWEET_PROMPT = (
    "A gentle, sweet, emotionally tender Burmese female audiobook narrator. "
    "Soft, melodious tone, soothing organic delivery, warm intimate presence with no robotic buzz."
)
STUDIO_SPEC_FEMALE_WARM_PROMPT = (
    "A warm, natural, gentle Burmese female narrator with a soft melodious voice. "
    "Soothing organic delivery, warm intimate studio presence, pristine Burmese pronunciation with no robotic buzz."
)

FLAGSHIP_PERSONA_IDS = frozenset({"komin", "mahnin"})


def build_studio_mastering_filter(gender: str, formant_ratio: float) -> str:
    """Build the studio-spec mastering chain for one persona.

    The returned chain starts with the formant prefix (asetrate shift +
    aresample + atempo compensation) and assumes the caller has already
    resampled the input to 44100 Hz (see the 2026-10-29 sample-rate fix
    in synthesize_curated_persona / apply_persona_mastering).
    """
    ratio = float(formant_ratio or 1.0)
    sr_shift = int(round(44100 * ratio + 1e-6))
    atempo_comp = 1.0 / ratio
    prefix = f"asetrate={sr_shift},aresample=44100,atempo={atempo_comp:.4f},"
    if str(gender or "").strip().lower() == "female":
        body_eq = "equalizer=f=240:width_type=o:w=1:g=1.8"
        presence_eq = "equalizer=f=3500:width_type=o:w=1:g=1.5"
    else:
        body_eq = "equalizer=f=130:width_type=o:w=1:g=3.0"
        presence_eq = "equalizer=f=3200:width_type=o:w=1:g=1.5"
    return (
        f"{prefix}"
        "deesser=i=0.5:m=0.5:f=0.5:s=o,"
        "highpass=f=70,"
        f"{body_eq},{presence_eq},"
        "equalizer=f=7200:width_type=q:w=2:g=-3.5,"
        "loudnorm=I=-15:TP=-1.0:LRA=7"
    )


def persona_mastering_filter(persona_id: str) -> Optional[str]:
    """Studio-spec mastering chain for *persona_id*, or None.

    Returns None for the flagship personas (komin/mahnin — their
    owner-approved processing stays exactly as authored) and for
    unknown ids, so callers fall back to their previous behaviour.
    A persona carrying "reference_id" would resolve to that persona
    first, like get_persona_reference(); since Batch BF (2026-11-06)
    no persona carries one — komyat and machaw have their own voices
    now, so komyat takes the standard male studio chain here (his
    gender/formant match komin's) instead of inheriting komin's
    flagship exemption.
    """
    info = get_curated_voice(persona_id)
    if not info:
        return None
    ref_id = info.get("reference_id")
    if ref_id:
        ref_info = get_curated_voice(ref_id)
        if ref_info:
            info = ref_info
    if info.get("id") in FLAGSHIP_PERSONA_IDS:
        return None
    return build_studio_mastering_filter(
        str(info.get("gender") or "male"),
        float(info.get("formant_ratio", 1.0) or 1.0),
    )


def apply_persona_mastering(
    src_path: Path | str,
    dst_path: Path | str,
    persona_id: str,
    *,
    prefix: str = "",
) -> bool:
    """Master *src_path* into *dst_path* with the persona's studio chain.

    The 44100 Hz sample-rate fix is applied first, then *prefix* (e.g.
    a tempo stage), then the persona chain. Returns False (leaving the
    caller to use its generic mastering) for flagship/unknown personas
    or when ffmpeg is unavailable or fails.
    """
    chain = persona_mastering_filter(persona_id)
    if not chain:
        return False
    ffmpeg_bin = shutil.which("ffmpeg") or r"C:\ffmpeg\bin\ffmpeg.exe"
    if not ffmpeg_bin:
        return False
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-protocol_whitelist", "file,pipe",
                "-i", str(src_path),
                "-af", f"aresample=44100,{prefix}{chain}",
                "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le",
                str(dst),
            ],
            check=True, capture_output=True, timeout=60,
        )
    except Exception as e_ff:
        logger.debug("Persona studio mastering failed for %s: %s", persona_id, e_ff)
        return False
    return dst.is_file() and dst.stat().st_size > 1000


def get_persona_reference(voice_id: str) -> tuple[Optional[str], str]:
    """Return (sample_audio_path, sample_transcript) for the given curated persona.

    If the persona was remapped to a human voice (``reference_id``), the
    reference audio AND transcript come from that human persona, so the
    transcript always matches the reference clip used for cloning.

    Personas rebuilt on a real human reference clip (see
    ``PERSONA_REFERENCE_SOURCES``) return that wav + its exact transcript
    when both files are present; otherwise the preview sample is used,
    exactly as before.
    """
    info = get_curated_voice(voice_id)
    if not info:
        return None, ""
    ref_id = info.get("reference_id")
    if ref_id:
        ref_info = get_curated_voice(ref_id)
        if ref_info:
            info = ref_info
    pid = info["id"]
    if pid in PERSONA_REFERENCE_SOURCES:
        # Batch AJ H9: the persona reference WAVs are the cloning
        # source material — they sat under webapp/static, where the
        # unauthenticated /static mount served them to anyone (free
        # off-platform cloning of every persona). The HTTP route to
        # them is now hard-blocked in server.py (404), and resolution
        # prefers the non-static app/assets location; the legacy
        # static directory remains only as an on-disk fallback until
        # the WAV binaries can move through a binary-capable sync
        # route (the snapshot-push connector carries UTF-8 text
        # only, no deletions). The Mini App picker never touches
        # these paths — it uses the API sample endpoint.
        for refs_dir in (
            Path(__file__).resolve().parent.parent / "assets" / "audio" / "references",
            Path(__file__).resolve().parent.parent / "webapp" / "static" / "audio" / "references",
        ):
            ref_wav = refs_dir / f"{pid}.wav"
            ref_txt = refs_dir / f"{pid}.txt"
            if ref_wav.is_file() and ref_wav.stat().st_size > 1000 and ref_txt.is_file():
                transcript = ref_txt.read_text(encoding="utf-8").strip()
                if transcript:
                    return str(ref_wav.resolve()), transcript
    sample_text = str(info.get("sample_text") or "").strip()
    samples_dir = Path(__file__).resolve().parent.parent / "webapp" / "static" / "audio" / "samples"
    cand = samples_dir / f"{pid}.mp3"
    if cand.is_file() and cand.stat().st_size > 1000:
        return str(cand.resolve()), sample_text
    return None, sample_text


def get_curated_voice(voice_id: str) -> Dict[str, Any] | None:
    if not voice_id:
        return None
    slug = str(voice_id).strip().lower()
    if slug.startswith("voxcpm_"):
        slug = slug.replace("voxcpm_", "")
    return CURATED_VOICES.get(slug)


def list_curated_voices(
    lang: str = "my",
    *,
    user_id: Optional[int] = None,
    is_vip: Optional[bool] = None,
    is_admin: Optional[bool] = None,
    filter_nara_by_gate: bool = False,
) -> List[Dict[str, Any]]:
    result = []
    is_my = (lang == "my")
    nara_allowed = True
    enabled_nara_set: set[str] | None = None
    tier_gate_active = True
    if filter_nara_by_gate:
        from app.services.recap_engine.nara_tts_engine import (
            is_nara_enabled_for_user,
            nara_tier_restructure_active,
            parse_enabled_nara_voices,
        )

        nara_allowed = is_nara_enabled_for_user(
            user_id, is_vip=bool(is_vip), is_admin=is_admin
        )
        enabled_nara_set = set(parse_enabled_nara_voices())
        tier_gate_active = nara_tier_restructure_active()

    for vid, v in CURATED_VOICES.items():
        is_nara_slot = v.get("engine") == "nara"
        if filter_nara_by_gate and is_nara_slot:
            if (not nara_allowed) or (enabled_nara_set is not None and vid not in enabled_nara_set):
                continue
        if is_nara_slot:
            tier_req = "free"
        elif filter_nara_by_gate:
            tier_req = "paid" if tier_gate_active else "free"
        else:
            tier_req = str(v.get("tier_required") or "paid")

        result.append({
            "id": v["id"],
            "gender": v["gender"],
            "name": v["name_my"] if is_my else v["name_en"],
            "description": v["desc_my"] if is_my else v["desc_en"],
            "badge": v["badge_my"] if is_my else v["badge_en"],
            "avatar": v["avatar"],
            "sample_audio_url": f"/api/voices/sample/{v['id']}",
            "tier_required": tier_req,
            "pool_dependent": not is_nara_slot,
        })
    return result


def compute_curated_rate(base_offset: int, user_speed: float | str | None) -> str:
    """Resolve Edge TTS rate string using the unified speed contract.

    ``base_offset`` is retained for signature compatibility and test fixtures;
    VoxCPM and Edge fallback now deliver the exact same user-selected tempo
    without adding hidden per-persona rate offsets.
    """
    return resolve_speed_rate(user_speed)


# Edge TTS requests are kept short on purpose: one request per chunk, and
# the caller concatenates every chunk in order, so a long text can never
# be silently shortened to whatever a single request happened to return.
# 800 Burmese characters are ~2400 UTF-8 bytes, safely under the
# edge_tts library's own 4096-byte internal split.
_PERSONA_TTS_CHUNK_CHARS = 800


def _split_persona_text(text: str, max_chars: int = _PERSONA_TTS_CHUNK_CHARS) -> List[str]:
    """Split *text* into ordered, lossless chunks of at most *max_chars*.

    Boundaries prefer Burmese sentence ends (။), then clause commas (၊),
    then whitespace. ``"".join(chunks)`` always reproduces the input
    exactly — no character is dropped, added, or reordered.
    """
    clean = str(text or "")
    if len(clean) <= max_chars:
        return [clean] if clean else []

    # Sentence-sized units, delimiter kept attached to its unit.
    units: List[str] = []
    start = 0
    for m in re.finditer(r"။|\n", clean):
        units.append(clean[start:m.end()])
        start = m.end()
    if start < len(clean):
        units.append(clean[start:])

    # Hard-split any unit that is still too long.
    pieces: List[str] = []
    for unit in units:
        while len(unit) > max_chars:
            cut = unit.rfind("၊", 0, max_chars)
            if cut < max_chars // 2:
                cut = unit.rfind(" ", 0, max_chars)
            if cut < max_chars // 2:
                cut = max_chars
            else:
                cut += 1  # keep the delimiter with the left piece
            pieces.append(unit[:cut])
            unit = unit[cut:]
        if unit:
            pieces.append(unit)

    # Pack pieces greedily into chunks without splitting them further.
    chunks: List[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + len(piece) > max_chars:
            chunks.append(current)
            current = piece
        else:
            current += piece
    if current:
        chunks.append(current)
    return chunks


def _edge_tts_to_mp3(text: str, voice: str, rate_str: str, pitch: str, dest_mp3: Path) -> None:
    """Run one Edge TTS request for *text* and save the MP3 to *dest_mp3*.

    Batch AJ M11: every attempt is bounded (120 s, aligned with the
    engine's Edge bound). The old code caught the bounded attempt's
    failure — including its timeout — and fell back to an UNBOUNDED
    direct run of the same call, so a stalled socket pinned the
    worker forever; the retry is now bounded too, and a second
    failure propagates."""
    import edge_tts

    async def _run_edge():
        comm = edge_tts.Communicate(text, voice, rate=rate_str, pitch=pitch)
        await comm.save(str(dest_mp3))

    def _bounded_attempt() -> None:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            fut = executor.submit(lambda: asyncio.run(_run_edge()))
            fut.result(timeout=120)

    try:
        _bounded_attempt()
    except Exception as e_run:
        logger.warning("Persona TTS attempt failed: %s; one bounded retry", e_run)
        _bounded_attempt()

    if not dest_mp3.is_file() or dest_mp3.stat().st_size < 200:
        raise RuntimeError("Edge TTS failed to synthesize an audio chunk")


def synthesize_curated_persona(
    text: str,
    persona_id: str,
    output_wav: Path | str,
    speed: float | str | None = DEFAULT_SPEED,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Path:
    """
    Synthesize authentic native Burmese speech with persona-specific pitch,
    cadence, and broadcast studio audio mastering.
    """
    out_path = Path(output_wav).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    clean_text = str(text or "").strip()
    if not clean_text:
        raise ValueError("Cannot synthesize empty text.")

    info = get_curated_voice(persona_id) or CURATED_VOICES["komin"]
    voice = info.get("edge_voice", "my-MM-ThihaNeural")
    pitch = str(info.get("pitch") or "+0Hz").strip()
    if not (pitch.startswith("+") or pitch.startswith("-")):
        pitch = f"+{pitch}"
    rate_offset = int(info.get("rate_offset", 10))
    rate_str = compute_curated_rate(rate_offset, speed)
    formant_ratio = float(info.get("formant_ratio", 1.0) or 1.0)
    formant_prefix = ""
    if abs(formant_ratio - 1.0) > 0.005:
        sr_shift = int(round(44100 * formant_ratio))
        atempo_comp = 1.0 / formant_ratio
        formant_prefix = f"asetrate={sr_shift},aresample=44100,atempo={atempo_comp:.4f},"
    af_filter = info.get(
        "af_filter",
        (
            f"{formant_prefix}highpass=f=75,afftdn=nr=10:nf=-50:tn=1,"
            "deesser=i=0.5:m=0.5:f=0.5:s=o,"
            "equalizer=f=7200:width_type=q:w=2:g=-3.5,"
            "lowpass=f=9500,loudnorm=I=-15:TP=-1.0:LRA=7"
        )
    )
    af_fallback = (
        f"{formant_prefix}highpass=f=75,deesser=i=0.5:m=0.5:f=0.5:s=o,"
        "equalizer=f=7200:width_type=q:w=2:g=-3.5,lowpass=f=9500,"
        "acompressor=threshold=-18dB:ratio=2.2:attack=20:release=120:makeup=1.2,alimiter=limit=0.92"
    )

    msg = f"🎙️ Curated Persona [{info['id']}] ({info['name_en']}): voice={voice}, rate={rate_str}, pitch={pitch}"
    logger.info(msg)
    if log_fn:
        try:
            log_fn(msg)
        except Exception:
            pass

    temp_mp3 = out_path.with_suffix(".persona_temp.mp3")
    temp_mp3.unlink(missing_ok=True)

    # Synthesize EVERY chunk of the text and concatenate the parts in
    # order (fix 2026-10-29): long input is never entrusted to a single
    # Edge request, so the delivered audio always covers the full text.
    text_chunks = _split_persona_text(clean_text)
    part_mp3s: List[Path] = []
    try:
        for idx, chunk_text in enumerate(text_chunks):
            part = out_path.with_suffix(f".persona_part{idx}.mp3")
            _edge_tts_to_mp3(chunk_text, voice, rate_str, pitch, part)
            part_mp3s.append(part)

        if len(part_mp3s) == 1:
            shutil.copy2(str(part_mp3s[0]), str(temp_mp3))
        else:
            ffmpeg_join = shutil.which("ffmpeg") or r"C:\ffmpeg\bin\ffmpeg.exe"
            if not ffmpeg_join:
                raise RuntimeError("FFmpeg is required to join persona TTS chunks")
            list_file = out_path.with_suffix(".persona_concat.txt")
            list_file.write_text(
                "".join(
                    "file '{}'\n".format(str(p.resolve()).replace("'", "'\\''"))
                    for p in part_mp3s
                ),
                encoding="utf-8",
            )
            try:
                subprocess.run(
                    [
                        ffmpeg_join, "-y", "-hide_banner", "-loglevel", "error",
                        "-protocol_whitelist", "file,pipe",
                        "-f", "concat", "-safe", "0", "-i", str(list_file),
                        "-c:a", "libmp3lame", "-ar", "24000", "-ac", "1",
                        str(temp_mp3),
                    ],
                    check=True, capture_output=True, timeout=60,
                )
            finally:
                list_file.unlink(missing_ok=True)
    finally:
        for part in part_mp3s:
            try:
                part.unlink(missing_ok=True)
            except Exception:
                pass

    if not temp_mp3.is_file() or temp_mp3.stat().st_size < 1000:
        raise RuntimeError(f"Edge TTS failed to synthesize audio for persona {persona_id}")

    # Studio Broadcast Mastering via FFmpeg (44.1kHz mono PCM 16-bit WAV with exact header)
    #
    # Sample-rate fix (2026-10-29): edge_tts always delivers a 24000 Hz
    # MP3, but the persona af_filters were authored for a 44100 Hz input
    # — their leading asetrate=<44100 * formant_ratio> only makes sense
    # on a 44100 Hz stream. Fed the raw 24 kHz file, asetrate played it
    # ~1.76x too fast and too high (a ~42 s narration came out as
    # ~23 s at double pitch; live job 457f294a). Resampling to 44100 Hz
    # FIRST restores the authored behaviour: pitch shifts by exactly
    # formant_ratio and the duration is preserved.
    ffmpeg_bin = shutil.which("ffmpeg") or r"C:\ffmpeg\bin\ffmpeg.exe"
    converted_cleanly = False
    if ffmpeg_bin:
        for candidate_af in (af_filter, af_fallback):
            try:
                cmd = [
                    ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                    "-protocol_whitelist", "file,pipe",
                    "-i", str(temp_mp3),
                    "-af", f"aresample=44100,{candidate_af}",
                    "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le",
                    str(out_path)
                ]
                subprocess.run(cmd, check=True, capture_output=True, timeout=30)
                if out_path.is_file() and out_path.stat().st_size > 1000:
                    converted_cleanly = True
                    break
            except Exception as e_ff:
                logger.debug("FFmpeg persona mastering candidate failed: %s", e_ff)

    if not converted_cleanly:
        shutil.copy2(str(temp_mp3), str(out_path))

    try:
        temp_mp3.unlink(missing_ok=True)
    except Exception:
        pass

    return out_path
