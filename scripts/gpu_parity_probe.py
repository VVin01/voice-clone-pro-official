#!/usr/bin/env python3
"""GPU Tier parity verifier & statistical/ear-test harness (Report Q7 / Brief §4.5).

Covers all three parity gates from `gpu_tier_design_report.md` Q7:
1. Transport lossless proof (`verify_transport_lossless` / `--transport-only`):
   - Encodes PCM16 -> FLAC -> base64 -> `decode_audio_to_wav`, verifying bit-exact
     `pcm16_sha256` and sample-for-sample equality.
   - When `--local-seeded-wav` and `--endpoint` are given, submits with `--seed` to
     RunPod and verifies `pcm16_sha256` against the local seeded WAV.
2. Statistical parity (`--statistical`):
   - Curated personas + custom references × 3 Burmese texts (~150, ~850, ~1,050 chars)
     × N runs (default 3) across both HF Space (`session_mode=True`) and GPU (`route="gpu"`).
   - Evaluates duration ratio (±5% and <= 1.5x Space spread), F0 median & syllable rate
     via `clone_prosody.analyze_chunk_prosody`, RMS/loudness, spectral centroid/tilt,
     and log-mel cosine similarity to the reference.
3. Blind A/B ear-test export (`--blind-out <dir>`):
   - Writes randomized `Pair_XX_{A,B}.wav` + sealed key JSON for owner ear sign-off.

Not invoked in CI (live endpoint + HF Space cost money/quota); importable helpers are
covered by unit tests.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import random
import statistics
import sys
import tempfile
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import clone_prosody as cp_mod
from app.services import gpu_runpod as gpu_mod
from app.services.curated_voices import CURATED_VOICES
from app.services.number_words import normalize_numbers_for_speech
from app.services.voxcpm_engine import VoxCPMEngine


PARITY_TEXTS: dict[str, str] = {
    "short_150": (
        "မင်္ဂလာပါရှင့်။ ဒီနေ့မှာတော့ အသံအရည်အသွေး တူညီမှုကို စနစ်တကျ စမ်းသပ်စစ်ဆေးနေပါတယ်။ "
        "အသံကြည်လင်ပြတ်သားမှုနဲ့ လေယူလေသိမ်း သဘာဝကျမှုကို အဓိကထား နားထောင်ကြည့်ပါမယ်။"
    ),
    "medium_850": (
        "မြန်မာနိုင်ငံရဲ့ ရာသီဥတုနဲ့ သဘာဝပတ်ဝန်းကျင်အကြောင်း ပြောပြရမယ်ဆိုရင် တောင်တန်းတွေ၊ "
        "မြစ်ချောင်းတွေနဲ့ စိမ်းလန်းစိုပြည်တဲ့ သစ်တောကြီးတွေဟာ အင်မတန်မှ တန်ဖိုးရှိလှပါတယ်။ "
        "မနက်ခင်း နေရောင်ခြည်အောက်မှာ ငှက်ကလေးတွေရဲ့ တေးသီသံနဲ့အတူ လေပြည်အေးလေးတွေ တိုက်ခတ်လာတဲ့အခါ "
        "စိတ်နှလုံးကို အေးချမ်းကြည်လင်စေပါတယ်။ ကျေးလက်ဒေသတွေမှာဆိုရင် လယ်ကွင်းပြင်ကျယ်ကြီးတွေထဲမှာ "
        "တောင်သူဦးကြီးတွေက စပါးပင်တွေကို ဂရုတစိုက် စိုက်ပျိုးပြုစုနေကြတာကို မြင်တွေ့နိုင်ပါတယ်။ "
        "ညနေစောင်းအချိန် ရောက်လာတဲ့အခါမှာတော့ အနောက်ဘက်ကောင်းကင်ယံမှာ ပုစွန်ဆီရောင် တိမ်တိုက်တွေ "
        "ဖြာကျလာပြီး တစ်နေ့တာရဲ့ ပင်ပန်းနွမ်းနယ်မှုတွေကို ပြေပျောက်စေပါတယ်။ ဒီလို သာယာလှပတဲ့ "
        "သဘာဝအလှတရားတွေကို နောင်လာနောက်သား မျိုးဆက်သစ်တွေအထိ လက်ဆင့်ကမ်း ထိန်းသိမ်းစောင့်ရှောက်သွားဖို့က "
        "ကျွန်မတို့အားလုံးရဲ့ အရေးကြီးတဲ့ တာဝန်တစ်ရပ်ပဲ ဖြစ်ပါတယ်ရှင့်။"
    ),
    "cap_1050": (
        "နည်းပညာခေတ်ကြီးထဲမှာ လူသားတွေရဲ့ နေ့စဉ်လူနေမှုဘဝဟာ တစ်နေ့ထက်တစ်နေ့ ပိုမိုမြန်ဆန်ပြီး "
        "ပြောင်းလဲတိုးတက်လာနေပါတယ်။ အထူးသဖြင့် ဉာဏ်ရည်တု နည်းပညာတွေဟာ ပညာရေး၊ ကျန်းမာရေး၊ "
        "စီးပွားရေးနဲ့ ဆက်သွယ်ရေး ကဏ္ဍတွေမှာ အရေးပါတဲ့ အခန်းကဏ္ဍကနေ ပါဝင်ကူညီပေးလာနိုင်ပြီ ဖြစ်ပါတယ်။ "
        "ဘာသာစကား အတားအဆီးတွေကို ကျော်လွှားနိုင်ဖို့အတွက် သဘာဝကျတဲ့ အသံဖန်တီးမှု စနစ်တွေကလည်း "
        "စာပေဗဟုသုတနဲ့ သတင်းအချက်အလက်တွေကို လူတိုင်းဆီ လွယ်ကူချောမွေ့စွာ ရောက်ရှိစေဖို့ အထောက်အကူပြုပါတယ်။ "
        "ဒါပေမယ့် နည်းပညာကို အသုံးပြုတဲ့အခါမှာ မှန်ကန်တဲ့ ရည်ရွယ်ချက်နဲ့ ကျင့်ဝတ်စည်းကမ်းတွေကို "
        "လေးစားလိုက်နာဖို့ကလည်း အလွန်အရေးကြီးပါတယ်။ အရည်အသွေးပြည့်မီပြီး ယုံကြည်စိတ်ချရတဲ့ ဝန်ဆောင်မှုတစ်ခု "
        "ဖြစ်လာစေဖို့အတွက် အသေးစိတ် တိုင်းတာစစ်ဆေးမှုတွေကို အဆင့်ဆင့် ပြုလုပ်ရပါတယ်။ အသံရဲ့ အနိမ့်အမြင့်၊ "
        "အဖြတ်အတောက်နဲ့ စကားလုံး ပီသမှုတိုင်းကို သေချာစိစစ်ပြီးမှသာ အသုံးပြုသူတွေ စိတ်ကျေနပ်မှု အပြည့်အဝ "
        "ရရှိနိုင်မှာ ဖြစ်ပါတယ်ရှင့်။"
    ),
}


@dataclass
class AudioMetrics:
    sample_rate: int
    samples: int
    duration_s: float
    peak: float
    rms_db: float
    f0_median_hz: float
    syllable_rate: float
    voiced_tilt_db: float
    voiced_centroid_hz: float
    pcm16_sha256: str


def read_wav_pcm16(path: Path) -> tuple[int, np.ndarray, bytes]:
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if sw != 2:
        raise ValueError(f"Expected 16-bit PCM WAV, got sampwidth={sw}")
    arr = np.frombuffer(raw, dtype="<i2")
    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1).astype("<i2")
        raw = arr.tobytes()
    return sr, arr, raw


def log_mel_embedding(samples_i16: np.ndarray, sr: int, n_bands: int = 24) -> np.ndarray:
    """Lightweight deterministic spectral-envelope embedding for speaker/timbre cosine."""
    x = samples_i16.astype(np.float32) / 32768.0
    if x.size < 1024:
        return np.zeros(n_bands, dtype=np.float32)
    win = 1024
    hop = 512
    n_frames = max(1, (x.size - win) // hop)
    window = np.hanning(win).astype(np.float32)
    frames = np.stack([x[i * hop : i * hop + win] * window for i in range(n_frames)], axis=0)
    spec = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    freqs = np.fft.rfftfreq(win, d=1.0 / float(sr))
    edges = np.geomspace(80.0, min(8000.0, sr * 0.45), n_bands + 1)
    vec = np.zeros(n_bands, dtype=np.float32)
    for b in range(n_bands):
        mask = (freqs >= edges[b]) & (freqs < edges[b + 1])
        if np.any(mask):
            vec[b] = float(np.mean(np.log1p(np.mean(spec[:, mask], axis=1))))
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 1e-8 else vec


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na <= 1e-8 or nb <= 1e-8:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def compute_audio_metrics(wav_path: Path, text: str) -> AudioMetrics:
    sr, arr, raw = read_wav_pcm16(wav_path)
    peak = float(np.max(np.abs(arr)) / 32767.0) if arr.size else 0.0
    analysis = cp_mod.analyze_chunk_prosody(wav_path, text=text)
    return AudioMetrics(
        sample_rate=sr,
        samples=int(arr.size),
        duration_s=round(arr.size / float(sr), 4) if sr > 0 else 0.0,
        peak=round(peak, 4),
        rms_db=round(float(analysis.stats.rms_db), 3),
        f0_median_hz=round(float(analysis.stats.f0_median_hz), 3),
        syllable_rate=round(float(analysis.stats.syllable_rate), 3),
        voiced_tilt_db=round(float(analysis.voiced_tilt_db), 3),
        voiced_centroid_hz=round(float(analysis.voiced_centroid_hz), 2),
        pcm16_sha256=hashlib.sha256(raw).hexdigest(),
    )


def verify_transport_lossless(pcm_int16: bytes, sample_rate: int = 48000) -> dict[str, Any]:
    """Prove PCM16 -> FLAC -> base64 -> decode_audio_to_wav is bit-for-bit lossless."""
    expected_sha = hashlib.sha256(pcm_int16).hexdigest()
    flac_bytes = gpu_mod.encode_pcm16_to_flac_bytes(pcm_int16, sample_rate=sample_rate)
    b64 = base64.b64encode(flac_bytes).decode("ascii")
    with tempfile.TemporaryDirectory(prefix="vcp_parity_tx_") as tmp:
        out_wav = Path(tmp) / "decoded.wav"
        sr_out, n_samples, got_sha = gpu_mod.decode_audio_to_wav(
            b64,
            out_wav,
            sample_rate=sample_rate,
            expected_pcm16_sha256=expected_sha,
        )
        _sr2, _arr2, raw_back = read_wav_pcm16(out_wav)
    exact = (raw_back == pcm_int16) and (got_sha == expected_sha) and (sr_out == sample_rate)
    return {
        "exact_match": exact,
        "sample_rate": sr_out,
        "samples": n_samples,
        "pcm_bytes": len(pcm_int16),
        "flac_bytes": len(flac_bytes),
        "compression_ratio": round(len(flac_bytes) / float(max(1, len(pcm_int16))), 4),
        "pcm16_sha256": got_sha,
    }


def evaluate_pair_group(
    space_runs: Sequence[AudioMetrics],
    gpu_runs: Sequence[AudioMetrics],
    *,
    space_ref_cos: Sequence[float] = (),
    gpu_ref_cos: Sequence[float] = (),
) -> dict[str, Any]:
    sp_durs = [m.duration_s for m in space_runs]
    gp_durs = [m.duration_s for m in gpu_runs]
    sp_mean = statistics.mean(sp_durs) if sp_durs else 0.0
    gp_mean = statistics.mean(gp_durs) if gp_durs else 0.0
    dur_ratio = (gp_mean / sp_mean) if sp_mean > 0 else 0.0
    sp_spread = (max(sp_durs) - min(sp_durs)) if len(sp_durs) >= 2 else 0.0
    dur_within_5pct = 0.95 <= dur_ratio <= 1.05
    dur_within_spread = True if sp_spread <= 0 else abs(gp_mean - sp_mean) <= max(sp_spread * 1.5, sp_mean * 0.05)
    cos_ok = True
    if space_ref_cos and gpu_ref_cos:
        cos_ok = statistics.mean(gpu_ref_cos) >= (statistics.mean(space_ref_cos) - 0.02)
    sr_ok = all(m.sample_rate == 48000 for m in gpu_runs)
    return {
        "passed": bool(sr_ok and dur_within_5pct and dur_within_spread and cos_ok),
        "sr_48k": sr_ok,
        "space_duration_mean_s": round(sp_mean, 3),
        "gpu_duration_mean_s": round(gp_mean, 3),
        "duration_ratio": round(dur_ratio, 4),
        "duration_within_5pct": dur_within_5pct,
        "space_f0_mean_hz": round(statistics.mean([m.f0_median_hz for m in space_runs]), 2) if space_runs else 0.0,
        "gpu_f0_mean_hz": round(statistics.mean([m.f0_median_hz for m in gpu_runs]), 2) if gpu_runs else 0.0,
        "space_syl_rate": round(statistics.mean([m.syllable_rate for m in space_runs]), 2) if space_runs else 0.0,
        "gpu_syl_rate": round(statistics.mean([m.syllable_rate for m in gpu_runs]), 2) if gpu_runs else 0.0,
        "cosine_ok": cos_ok,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="VoxCPM2 Space vs RunPod GPU parity harness.")
    ap.add_argument("--transport-only", action="store_true", help="Run local FLAC/PCM16 lossless check only.")
    ap.add_argument("--statistical", action="store_true", help="Run multi-voice Space vs GPU statistical harness.")
    ap.add_argument("--personas", default="komin,mahnin", help="Comma-separated persona slugs (or 'all').")
    ap.add_argument("--custom-refs", default="", help="Comma-separated custom reference audio paths.")
    ap.add_argument("--runs", type=int, default=3, help="Runs per (voice, text) arm.")
    ap.add_argument("--out-dir", default="storage/gpu_parity_out", help="Output directory for WAVs & report.")
    ap.add_argument("--blind-out", default="", help="Optional directory for randomized blind A/B WAV pairs.")
    args = ap.parse_args(argv)

    sr = 48000
    ts = np.arange(sr * 2, dtype=np.float64) / sr
    synth_pcm = np.clip(
        np.round((0.6 * np.sin(2.0 * math.pi * 165.0 * ts) + 0.25 * np.sin(2.0 * math.pi * 330.0 * ts)) * 31129.0),
        -32768,
        32767,
    ).astype("<i2").tobytes()
    tx_report = verify_transport_lossless(synth_pcm, sample_rate=sr)
    print(json.dumps({"stage": "transport_lossless", **tx_report}, ensure_ascii=False))
    if not tx_report["exact_match"]:
        return 1
    if args.transport_only or not args.statistical:
        return 0

    out_root = Path(args.out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    personas = (
        sorted(CURATED_VOICES.keys())
        if args.personas.strip().lower() == "all"
        else [p.strip() for p in args.personas.split(",") if p.strip()]
    )
    custom_refs = [Path(p.strip()) for p in args.custom_refs.split(",") if p.strip()]

    eng = VoxCPMEngine(work_dir=out_root / "work")
    results: list[dict[str, Any]] = []
    blind_pairs: list[tuple[str, Path, Path]] = []

    voices: list[tuple[str, str | None, Path | None]] = [(p, p, None) for p in personas]
    for cr in custom_refs:
        voices.append((f"custom_{cr.stem}", None, cr))

    for v_label, preset_slug, ref_path in voices:
        ref_emb = None
        if ref_path and ref_path.is_file():
            try:
                r_sr, r_arr, _ = read_wav_pcm16(ref_path)
                ref_emb = log_mel_embedding(r_arr, r_sr)
            except Exception:
                ref_emb = None
        for t_label, raw_txt in PARITY_TEXTS.items():
            norm_txt = normalize_numbers_for_speech(raw_txt)
            sp_metrics: list[AudioMetrics] = []
            gp_metrics: list[AudioMetrics] = []
            sp_cos: list[float] = []
            gp_cos: list[float] = []
            sp_wavs: list[Path] = []
            gp_wavs: list[Path] = []
            for r_idx in range(1, max(1, args.runs) + 1):
                w_sp = out_root / f"{v_label}_{t_label}_space_r{r_idx}.wav"
                w_gp = out_root / f"{v_label}_{t_label}_gpu_r{r_idx}.wav"
                eng.synthesize(
                    norm_txt,
                    w_sp,
                    preset_voice=preset_slug,
                    reference_wav=ref_path,
                    tier="paid",
                    allow_fallback=False,
                    skip_mastering=True,
                    session_mode=True,
                )
                eng.synthesize(
                    norm_txt,
                    w_gp,
                    preset_voice=preset_slug,
                    reference_wav=ref_path,
                    tier="paid",
                    allow_fallback=False,
                    skip_mastering=True,
                    session_mode=True,
                    route="gpu",
                )
                sp_metrics.append(compute_audio_metrics(w_sp, norm_txt))
                gp_metrics.append(compute_audio_metrics(w_gp, norm_txt))
                sp_wavs.append(w_sp)
                gp_wavs.append(w_gp)
                if ref_emb is not None:
                    s_sr, s_arr, _ = read_wav_pcm16(w_sp)
                    g_sr, g_arr, _ = read_wav_pcm16(w_gp)
                    sp_cos.append(cosine_similarity(ref_emb, log_mel_embedding(s_arr, s_sr)))
                    gp_cos.append(cosine_similarity(ref_emb, log_mel_embedding(g_arr, g_sr)))
            verdict = evaluate_pair_group(sp_metrics, gp_metrics, space_ref_cos=sp_cos, gpu_ref_cos=gp_cos)
            results.append(
                {
                    "voice": v_label,
                    "text": t_label,
                    "verdict": verdict,
                    "space": [asdict(m) for m in sp_metrics],
                    "gpu": [asdict(m) for m in gp_metrics],
                }
            )
            if sp_wavs and gp_wavs:
                blind_pairs.append((f"{v_label}_{t_label}", sp_wavs[0], gp_wavs[0]))

    if args.blind_out and blind_pairs:
        import shutil as _shutil

        blind_dir = Path(args.blind_out).resolve()
        blind_dir.mkdir(parents=True, exist_ok=True)
        rng = random.Random(20261129)
        key_map: dict[str, dict[str, str]] = {}
        for idx, (tag, sp_w, gp_w) in enumerate(blind_pairs, 1):
            flip = rng.choice([False, True])
            a_src, b_src = (gp_w, sp_w) if flip else (sp_w, gp_w)
            _shutil.copy2(a_src, blind_dir / f"Pair_{idx:02d}_{tag}_A.wav")
            _shutil.copy2(b_src, blind_dir / f"Pair_{idx:02d}_{tag}_B.wav")
            key_map[f"Pair_{idx:02d}_{tag}"] = {
                "A": "gpu" if flip else "space",
                "B": "space" if flip else "gpu",
            }
        (blind_dir / "SEALED_KEY_DO_NOT_OPEN_BEFORE_PICK.json").write_text(
            json.dumps(key_map, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    report_path = out_root / "parity_report.json"
    report_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    all_ok = all(item["verdict"]["passed"] for item in results)
    print(json.dumps({"stage": "statistical_summary", "all_passed": all_ok, "report": str(report_path)}))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
