"""Seam proof + unit tests for NaraTTSEngine (Consult §3.3 / §3.4 / §7)."""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

from app.config import settings
from app.services.recap_engine import nara_tts_engine as nte
from app.services.recap_engine.core import concat_audio
from app.services.tts_service import _is_tts_combining_mark


def _make_speech_like_wav(freq_hz: float = 190.0, dur_s: float = 0.65, rate: int = 24000, amp: float = 0.25) -> bytes:
    """Create a 24 kHz mono pcm_s16le WAV with gentle onset/offset matching ONNX synthesis."""
    n = int(round(rate * dur_s))
    t = np.arange(n, dtype=np.float64) / float(rate)
    sig = amp * (0.7 * np.sin(2.0 * np.pi * freq_hz * t) + 0.3 * np.sin(2.0 * np.pi * (freq_hz * 2.02) * t))
    fade = min(int(rate * 0.02), n // 6)
    if fade > 1:
        ramp = 0.5 * (1.0 - np.cos(np.pi * np.linspace(0.0, 1.0, fade)))
        sig[:fade] *= ramp
        sig[-fade:] *= ramp[::-1]
    pcm = np.clip(np.round(sig * 32767.0), -32768.0, 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _measure_lufs(wav_path: Path) -> float:
    res = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(wav_path), "-af", "ebur128=framelog=quiet", "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    matches = re.findall(r"I:\s*([-\d.]+)\s*LUFS", res.stderr)
    assert matches, f"Could not parse LUFS from {res.stderr}"
    return float(matches[-1])


class _FakeResp:
    def __init__(self, status_code: int, content: bytes = b"", data: dict | None = None, headers: dict | None = None):
        self.status_code = status_code
        self.content = content if content else (json.dumps(data).encode("utf-8") if data is not None else b"")
        self._data = data
        self.headers = headers or {}

    def json(self):
        if self._data is not None:
            return self._data
        return json.loads(self.content.decode("utf-8"))


def test_prechunker_myanmar_mixed_limits_and_no_combining_mark_splits():
    nte.reset_nara_state_for_tests()
    pure_my = (
        "မြန်မာနိုင်ငံ၏ သဘာဝတောတောင်ရှုခင်းများနှင့် ရှေးဟောင်းယဉ်ကျေးမှု အမွေအနှစ်များသည် "
        "ကမ္ဘာလှည့်ခရီးသွားများအား အထူးဆွဲဆောင်လျက်ရှိပါသည် ။ "
    ) * 14
    chunks = nte.plan_nara_chunks(pure_my)
    assert len(chunks) >= 6
    for ch in chunks:
        assert len(ch.text) <= nte.NARA_MAX_PURE_MY_CHARS
        assert not _is_tts_combining_mark(ch.text[0]), f"Orphan combining mark at start: {ch.text[:8]!r}"

    mixed = (
        "2026 Hollywood Action Movie Season 4 Episode 12 ဇာတ်လမ်းအကျဉ်းချုပ်ကို AI System Version 3.8 ဖြင့် "
        "FPS 60 HD Video Format ထဲမှာ Review တင်ဆက်ပေးထားပါတယ် "
    ) * 10
    mixed_chunks = nte.plan_nara_chunks(mixed)
    assert len(mixed_chunks) >= 6
    for ch in mixed_chunks:
        assert len(ch.text) <= nte.NARA_MAX_MIXED_CHARS
        assert not _is_tts_combining_mark(ch.text[0])

    # Paragraphs & sentence pauses obey grammar weights and 0.0 on tail
    para_txt = "ပထမစာကြောင်း။ ဒုတိယစာကြောင်း။\n\nနောက်အပိုဒ် ဖြစ်ပါတယ်!"
    p_chunks = nte.plan_nara_chunks(para_txt)
    assert len(p_chunks) == 3
    assert p_chunks[0].pause_after_sec == pytest.approx(0.30)
    assert p_chunks[1].pause_after_sec == pytest.approx(0.45)
    assert p_chunks[2].pause_after_sec == pytest.approx(0.0)


def test_recursive_halving_on_422_does_not_open_breaker(tmp_path):
    nte.reset_nara_state_for_tests()
    calls: list[str] = []
    wav_ok = _make_speech_like_wav(dur_s=0.45)

    def _post(url, payload, timeout):
        t = payload["text"]
        calls.append(t)
        if len(t) > 70:
            return _FakeResp(422, data={"code": "PHONEME_LIMIT_EXCEEDED", "tokens": 550, "max_tokens": 508})
        return _FakeResp(200, content=wav_ok, headers={"X-Nara-Duration-S": "0.45"})

    eng = nte.NaraTTSEngine(work_dir=tmp_path, base_url="http://localhost:18090", http_post=_post)
    out = eng.generate_channel99_voice("မင်္ဂလာပါခင်ဗျာ " * 8, "kobanyar")
    assert out.is_file() and out.stat().st_size > 1000
    assert any(len(c) > 70 for c in calls)
    assert any(len(c) <= 70 for c in calls)
    assert not nte.is_nara_breaker_open()
    snap = nte.get_nara_telemetry_snapshot()
    assert snap["breaker"]["consecutive_failures"] == 0
    assert snap["today"]["failures"] == 0


def test_breaker_opens_after_3_transport_failures_and_recovers(tmp_path, monkeypatch):
    nte.reset_nara_state_for_tests()
    monkeypatch.setattr(nte, "REQUEST_RETRY_BACKOFF_S", 0.01)
    attempts = [0]

    def _failing_post(url, payload, timeout):
        attempts[0] += 1
        return _FakeResp(503, data={"code": "DOWN", "detail": "sidecar busy"})

    eng = nte.NaraTTSEngine(work_dir=tmp_path, base_url="http://localhost:18090", http_post=_failing_post)
    for _ in range(3):
        with pytest.raises(nte.NaraTTSUnavailableError):
            eng.generate_channel99_voice("စမ်းသပ်ချက်", "shoon")

    assert nte.is_nara_breaker_open()
    calls_at_open = attempts[0]
    with pytest.raises(nte.NaraTTSUnavailableError, match="breaker is open"):
        eng.generate_channel99_voice("ထပ်စမ်းမယ်", "shoon")
    assert attempts[0] == calls_at_open  # short-circuited cleanly without HTTP call

    # Half-open recovery once cooldown expires
    st = nte.load_nara_state()
    st["breaker_open_until"] = 1.0
    nte.save_nara_state(st)
    wav_ok = _make_speech_like_wav(dur_s=0.45)
    eng_ok = nte.NaraTTSEngine(
        work_dir=tmp_path,
        base_url="http://localhost:18090",
        http_post=lambda u, p, t: _FakeResp(200, content=wav_ok, headers={"X-Nara-Duration-S": "0.45"}),
    )
    recovered = eng_ok.generate_channel99_voice("ပြန်ကောင်းပြီ", "shoon")
    assert recovered.is_file()
    assert not nte.is_nara_breaker_open()


def test_synthetic_seam_zero_voids_zero_clicks_and_44k_15_lufs(tmp_path):
    nte.reset_nara_state_for_tests()
    freqs = [175.0, 210.0, 195.0, 225.0]
    idx = [0]

    def _post(url, payload, timeout):
        i = idx[0]
        idx[0] += 1
        return _FakeResp(
            200,
            content=_make_speech_like_wav(freq_hz=freqs[i % len(freqs)], dur_s=0.55),
            headers={"X-Nara-Duration-S": "0.55"},
        )

    eng = nte.NaraTTSEngine(work_dir=tmp_path / "studio", base_url="http://localhost:18090", http_post=_post)
    passage = (
        "ပထမစာကြောင်းမှာ သဘာဝကျတဲ့ အသံနဲ့ ဇာတ်လမ်းစပါမယ်။ "
        "ဒုတိယစာကြောင်းမှာ 2026 Version Review ကို ရှင်းပြပါမယ်။\n\n"
        "တတိယစာကြောင်းမှာ နောက်ဆုံး အပိုင်းကို ပေါင်းစပ်ထားပါတယ်။ "
        "စတုတ္ထစာကြောင်းမှာ ပုံမှန်အတိုင်း အဆုံးသတ်ပါမယ်။"
    )
    out = eng.generate_channel99_voice(passage, "kobanyar")
    with wave.open(str(out), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 44100
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")

    # Scan 10 ms windows across the entire assembled output: zero digital zero frames (comfort bed >= -66 dBFS)
    win = 441  # 10 ms at 44.1 kHz
    n_wins = pcm.size // win
    blocks = pcm[: n_wins * win].astype(np.float32).reshape(n_wins, win)
    rms_db = 20.0 * np.log10(np.maximum(1e-9, np.sqrt(np.mean(blocks * blocks, axis=1)) / 32768.0))
    # Skip very first/last fade-in/out edge blocks; interior seams must be >= -66 dBFS (comfort noise bed -58 dBFS)
    interior_min_db = float(np.min(rms_db[2:-2]))
    assert interior_min_db >= -66.0, f"Detected digital-zero pocket at {interior_min_db:.2f} dBFS"

    # Zero DC step clicks larger than peak local sample step
    diffs = np.abs(np.diff(pcm.astype(np.int32)))
    assert int(np.max(diffs)) < 12000

    # Integrated loudness ~ -15 LUFS
    lufs = _measure_lufs(out)
    assert -16.5 <= lufs <= -13.5, f"Measured loudness {lufs} LUFS out of spec"


def test_real_onnx_live_seam_and_recap_timeline_protocol(tmp_path):
    """Consult §3.3 proof over real downloaded ONNX checkpoints when staged locally."""
    model_dir = Path(
        r"C:\Users\awint\.gemini\antigravity\brain\f3e22d0b-50b1-42b4-9050-fdd8b17c6d57\scratch\nara_upstream"
    )
    if os.environ.get("NARA_RUN_LIVE_SEAM") != "1" or not (model_dir / "onnx" / "shoon" / "encoder.onnx").is_file():
        pytest.skip("Set NARA_RUN_LIVE_SEAM=1 with local ONNX weights to execute live seam protocol")

    os.environ["NARA_MODEL_DIR"] = str(model_dir)
    from fastapi.testclient import TestClient
    from services.nara_tts_sidecar import app as sidecar_mod

    nte.reset_nara_state_for_tests()
    passages = [
        # Passage 1: Pure Myanmar long story (>1,500 chars)
        (
            "shoon",
            (
                "ညနေခင်း လေပြည်အေးလေး တိုက်ခတ်လာချိန်မှာ တောင်တန်းတွေပေါ် မြူခိုးပါးပါးလေးတွေ ဖုံးလွှမ်းလာပါတယ်။ "
                "တိတ်ဆိတ်တဲ့ ပတ်ဝန်းကျင်ထဲမှာ သစ်ရွက်လှုပ်သံကို အတိုင်းသား ကြားနေရပါတယ်။ "
                "ဇာတ်လမ်းရဲ့ အဓိကဇာတ်ကောင်ဟာ မိမိရဲ့ မိသားစုကို ကာကွယ်ဖို့ ခက်ခဲတဲ့ ဆုံးဖြတ်ချက်တစ်ခုကို ချမှတ်ခဲ့ရပါတယ်၊ "
                "ဒါပေမဲ့ သူ့ရဲ့ ယုံကြည်ချက်က ဘယ်တော့မှ ပျောက်ကွယ်မသွားခဲ့ပါဘူး။\n\n"
            ) * 6,
        ),
        # Passage 2: Mixed Burmese + English + numbers (>1,500 chars)
        (
            "kobanyar",
            (
                "2026 AI Technology Update Episode 15 မှာ Gemini API နဲ့ Local CPU TTS Engine တွေကို ယှဉ်တွဲပြီး "
                "44.1 kHz Studio Quality အထိ ထုတ်လုပ်နိုင်ပါပြီ၊ Version 2.5 Upgrade မှာ Latency 35% အထိ လျှော့ချပေးထားပါတယ်။ "
                "Movie Recap Creator များအတွက် Render Time မြန်ဆန်ပြီး Audio Loudness -15 LUFS အတိအကျ ညှိပေးထားတာမို့ "
                "Background Music နဲ့ ရောစပ်ရာမှာ အသံကြည်လင်ပြတ်သားနေပါလိမ့်မယ်။\n\n"
            ) * 6,
        ),
        # Passage 3: Calm narrator (>1,500 chars)
        (
            "thazin",
            (
                "ကောင်းမွန်တဲ့ ဇာတ်လမ်းတစ်ပုဒ်ကို နားထောင်သူတွေ စိတ်ထဲစွဲကျန်နေစေဖို့ အသံနေအသံထားနဲ့ စည်းချက်မှန်ကန်မှုဟာ အရေးကြီးဆုံးပါပဲ။ "
                "တစ်ခါတလေ ခေတ္တရပ်နားမှုလေးတွေက စကားလုံးတွေထက် ပိုပြီး အဓိပ္ပာယ်ရှိတတ်ပါတယ်၊ "
                "ဒါကြောင့် စာပိုဒ်တိုင်း စာကြောင်းတိုင်းကြားမှာ သဘာဝကျတဲ့ အသက်ရှူသံနေရာလေးတွေ ထည့်သွင်းပေးထားပါတယ်။\n\n"
            ) * 6,
        ),
    ]

    with TestClient(sidecar_mod.app) as client:
        def _asgi_post(url, payload, timeout):
            return client.post("/synthesize", json=payload)

        def _asgi_get(url, timeout):
            return client.get("/health")

        eng = nte.NaraTTSEngine(
            work_dir=tmp_path / "real_seam",
            base_url="http://testserver",
            rate="+12%",
            http_post=_asgi_post,
            http_get=_asgi_get,
        )
        assert eng.is_healthy()

        # Part (a): 3 long passages (>= 1,500 chars)
        for idx_p, (voice_slug, text) in enumerate(passages, 1):
            assert len(text) >= 1500
            out_wav = eng.generate_channel99_voice(text, voice_slug)
            with wave.open(str(out_wav), "rb") as wf:
                assert wf.getnchannels() == 1
                assert wf.getsampwidth() == 2
                assert wf.getframerate() == 44100
                dur_s = wf.getnframes() / 44100.0
                pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")

            chars_per_sec = len(text.strip()) / max(0.1, dur_s)
            assert 8.0 <= chars_per_sec <= 26.0, f"Passage {idx_p} pace {chars_per_sec:.2f} c/s abnormal"

            win = 441  # 10 ms
            n_wins = pcm.size // win
            blocks = pcm[: n_wins * win].astype(np.float32).reshape(n_wins, win)
            rms_db = 20.0 * np.log10(np.maximum(1e-9, np.sqrt(np.mean(blocks * blocks, axis=1)) / 32768.0))
            assert float(np.min(rms_db[4:-4])) >= -66.0, f"Passage {idx_p} hit digital zero pocket!"

            lufs = _measure_lufs(out_wav)
            assert -16.5 <= lufs <= -13.5, f"Passage {idx_p} LUFS={lufs}"

        # Part (b): 60-segment Recap timeline including merged >200-char segments (reuse sub-template cleanly)
        seg_a = eng.synthesize_recap_segment(
            "ဇာတ်ကောင်နှစ်ဦးဟာ မုန်တိုင်းထဲက တံတားဟောင်းကြီးပေါ်မှာ နောက်ဆုံးအကြိမ် ပြန်ဆုံတွေ့ကြပြီး "
            "အတိတ်က လျှို့ဝှက်ချက်တွေကို ဖွင့်ဟပြောပြခဲ့ကြပါတယ်။ ဒါပေမဲ့ အချိန်က သိပ်မကျန်တော့ပါဘူး။",
            "htetmyat",
            dst=tmp_path / "seg_long_a.wav",
            skip_mastering=True,
        )
        seg_b = eng.synthesize_recap_segment(
            "နောက်ဆုံးတော့ မြို့တော်ကြီးရဲ့ မီးရောင်တွေအောက်မှာ သူတို့ရဲ့ ခရီးစဉ် အောင်မြင်စွာ ပြီးဆုံးသွားခဲ့ပါတယ်။",
            "htetmyat",
            dst=tmp_path / "seg_short_b.wav",
            skip_mastering=True,
        )
        timeline_parts = [seg_a if (i % 2 == 0) else seg_b for i in range(60)]
        joined_voice = tmp_path / "voice_track.wav"
        concat_audio(eng.ffmpeg, timeline_parts, joined_voice, tmp_path, total_duration=120.0)
        mastered_voice = tmp_path / "voice_mastered.wav"
        nte.master_nara_wav(eng.ffmpeg, joined_voice, mastered_voice, sample_rate=48000, channels=2)
        assert -16.5 <= _measure_lufs(mastered_voice) <= -13.5
