"""Pinned unit tests for Recap Micro-Segment Merge + Bracket Unwrap (2026-11-29).

Covers production incident rc_1795890166_314b51 (segment 12 of 30 = "မသေ")
and the Q4 Burmese bracket-unwrap rider in spoken_text().
"""
from __future__ import annotations

import copy
import json
import re
import subprocess
import wave
from pathlib import Path
from typing import Any

import pytest

from app.services.recap_engine import core as recap_core
from app.services.recap_engine import voxcpm_engine as recap_vox_mod
from app.services.recap_engine.core import (
    EdgeSmartSync,
    _is_micro_narration,
    join_merged_narration,
    make_paths,
    merge_micro_segments,
    normalize_segments,
    prune_checkpoint_to_segments,
    segment_basename,
    segment_fingerprint,
    spoken_text,
)
from app.services.recap_engine.script_editing import (
    apply_script_edits,
    list_script_segments,
)


def _baseline_normalize_without_merge(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Reference pre-2026-11-29 normalize_segments behaviour for byte-identical check."""
    raw = plan.get("segments")
    assert isinstance(raw, list) and raw
    out: list[dict[str, Any]] = []
    for source_index, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        text = str(item.get("narration", item.get("text", ""))).strip()
        start = float(item.get("video_start", item.get("start", 0.0)))
        end = float(item.get("video_end", item.get("end", 0.0)))
        if not text or end <= start + 0.01:
            continue
        out.append({
            "segment_id": len(out) + 1,
            "source_index": source_index,
            "video_start": round(max(0.0, start), 3),
            "video_end": round(max(0.0, end), 3),
            "narration": text,
        })
    from app.services.recap_engine.recap_planner import audit_script_ending_credit

    out = audit_script_ending_credit(out)
    out.sort(key=lambda x: (x["video_start"], x["video_end"]))
    for i, seg in enumerate(out, 1):
        seg["segment_id"] = i
    return out


def _space_split_sentences(text: str) -> list[str]:
    """Exact sentence-splitting logic from session_space/app.py:70-78."""
    cleaned = re.sub(r"\[.*?\]|\(.*?\)", "", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return []
    raw_parts = re.split(r"([။.?!]+)", cleaned)
    sentences: list[str] = []
    for i in range(0, len(raw_parts) - 1, 2):
        s = (raw_parts[i] + raw_parts[i + 1]).strip()
        if s:
            sentences.append(s)
    if len(raw_parts) % 2 == 1 and raw_parts[-1].strip():
        sentences.append(raw_parts[-1].strip())
    return [s for s in sentences if len(s.strip()) >= 2]


def _write_pcm_wav(path: Path, duration_s: float = 0.6, sr: int = 24000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(sr * duration_s))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x10\x00" * n_frames)
    return path


# ---------------------------------------------------------------------------
# 1. Incident reproduction: rc_1795890166_314b51 (30 segments, seg 12 = "မသေ")
# ---------------------------------------------------------------------------

def test_incident_rc_1795890166_314b51_30_segment_plan_merges_seg12_forward():
    seg11_text = "ယုန်ကြီးက သစ်ပင်အောက်မှာ အေးအေးဆေးဆေး အိပ်နေတယ်။"  # 48 chars, ends with ။
    seg12_text = "မသေ"  # 3 chars / 2 syllables, no ။
    seg13_text = "သူက အန္တရာယ်ကျရောက်တော့မယ့် အခြေအနေကို လုံးဝ မသိသေးဘူး။"  # 55 chars, ends with ။
    assert len(seg11_text) >= 44 and seg11_text.endswith("။")
    assert len(seg13_text) >= 51 and seg13_text.endswith("။")

    raw_segments: list[dict[str, Any]] = []
    for idx in range(30):
        start = round(idx * 3.0, 3)
        end = round((idx + 1) * 3.0, 3)
        if idx == 10:
            narration = seg11_text
        elif idx == 11:
            narration = seg12_text
        elif idx == 12:
            narration = seg13_text
        else:
            narration = f"ဒီဇာတ်ဝင်ခန်း အမှတ် {idx + 1} မှာ သူတို့ ဆက်သွားကြတယ်။"
        raw_segments.append({
            "atomic_id": idx + 1,
            "video_start": start,
            "video_end": end,
            "narration": narration,
        })

    plan = {"segments": raw_segments}
    unmerged_first_11 = _baseline_normalize_without_merge(
        {"segments": copy.deepcopy(raw_segments[:11])}
    )

    out = normalize_segments(plan)
    assert len(out) == 29

    # Segments 1..11 (out[0..10]) are 100% byte-identical in dict, basename, and fingerprint.
    for i in range(11):
        assert out[i] == unmerged_first_11[i]
        assert "merged_source_indices" not in out[i]
        assert segment_basename(out[i]) == segment_basename(unmerged_first_11[i])
        assert segment_fingerprint(out[i], "voxcpm_komin") == segment_fingerprint(
            unmerged_first_11[i], "voxcpm_komin"
        )

    # Segment 12 ("မသေ") merged forward into old segment 13 (now segment_id 12).
    merged_seg = out[11]
    assert merged_seg["segment_id"] == 12
    assert merged_seg["source_index"] == 11
    assert merged_seg["merged_source_indices"] == [11, 12]
    assert merged_seg["video_start"] == 33.0
    assert merged_seg["video_end"] == 39.0
    assert merged_seg["narration"] == f"{seg12_text} {seg13_text}"

    # Remaining segments renumber cleanly 13..29 with no extra keys on unmerged rows.
    assert [s["segment_id"] for s in out[12:]] == list(range(13, 30))
    for s in out[12:]:
        assert "merged_source_indices" not in s


# ---------------------------------------------------------------------------
# 2. Direction matrix + frozen boundary canaries
# ---------------------------------------------------------------------------

def test_direction_position_1_merges_forward():
    plan = {
        "segments": [
            {"video_start": 0.0, "video_end": 0.4, "narration": "အို။"},
            {"video_start": 0.4, "video_end": 4.0, "narration": "သူ အခန်းထဲကို ချက်ချင်း ဝင်လာတယ်။"},
        ]
    }
    out = normalize_segments(plan)
    assert len(out) == 1
    assert out[0]["segment_id"] == 1
    assert out[0]["merged_source_indices"] == [0, 1]
    assert out[0]["video_start"] == 0.0 and out[0]["video_end"] == 4.0
    assert out[0]["narration"] == "အို၊ သူ အခန်းထဲကို ချက်ချင်း ဝင်လာတယ်။"


def test_direction_final_position_merges_backward_after_ending_credit_drop():
    plan = {
        "segments": [
            {"video_start": 0.0, "video_end": 4.0, "narration": "သူတို့ အားလုံး ဘေးကင်းသွားကြပြီ။"},
            {"video_start": 4.0, "video_end": 4.4, "narration": "ဟုတ်ပ။"},
            # Ending credit line dropped by audit_script_ending_credit BEFORE merge_micro_segments:
            {"video_start": 4.4, "video_end": 8.0, "narration": "ကြည့်ရှုပေးတဲ့အတွက် ကျေးဇူးတင်ပါတယ် subscribe လုပ်ပေးပါ။"},
        ]
    }
    out = normalize_segments(plan)
    assert len(out) == 1
    assert out[0]["merged_source_indices"] == [0, 1]
    assert out[0]["video_start"] == 0.0 and out[0]["video_end"] == 4.4
    assert out[0]["narration"] == "သူတို့ အားလုံး ဘေးကင်းသွားကြပြီ၊ ဟုတ်ပ။"


def test_direction_interior_unclosed_previous_merges_backward():
    plan = {
        "segments": [
            {"video_start": 0.0, "video_end": 3.0, "narration": "သူ အပြင်ကို ထွက်သွားပေမယ့်"},  # no terminal ။
            {"video_start": 3.0, "video_end": 3.4, "narration": "မသေ"},
            {"video_start": 3.4, "video_end": 7.0, "narration": "နောက်တစ်နေ့မှာ ပြန်ရောက်လာခဲ့တယ်။"},
        ]
    }
    out = normalize_segments(plan)
    assert len(out) == 2
    assert out[0]["merged_source_indices"] == [0, 1]
    assert out[0]["narration"] == "သူ အပြင်ကို ထွက်သွားပေမယ့် မသေ"
    assert out[1]["narration"] == "နောက်တစ်နေ့မှာ ပြန်ရောက်လာခဲ့တယ်။"


def test_direction_interior_both_closed_merges_backward():
    plan = {
        "segments": [
            {"video_start": 0.0, "video_end": 3.0, "narration": "သူ တံခါးကို ဖွင့်လိုက်တယ်။"},
            {"video_start": 3.0, "video_end": 3.5, "narration": "ဘာလဲ။"},
            {"video_start": 3.5, "video_end": 7.0, "narration": "အထဲမှာ ဘယ်သူမှ မရှိတော့ပါဘူး။"},
        ]
    }
    out = normalize_segments(plan)
    assert len(out) == 2
    assert out[0]["merged_source_indices"] == [0, 1]
    assert out[0]["narration"] == "သူ တံခါးကို ဖွင့်လိုက်တယ်၊ ဘာလဲ။"
    assert out[1]["segment_id"] == 2


def test_direction_contiguity_and_window_cap_rules():
    # 1) Contiguity tie-break beats sentence rule: prev has 2.0s gap, next is contiguous (0.0s gap).
    plan_contig = {
        "segments": [
            {"video_start": 0.0, "video_end": 3.0, "narration": "သူ အခန်းထဲ ဝင်လာတယ်။"},
            {"video_start": 5.0, "video_end": 5.4, "narration": "ဘာလဲ။"},  # both closed, would pick prev if both contiguous
            {"video_start": 5.4, "video_end": 9.0, "narration": "နောက်ကနေ တစ်ယောက် လိုက်လာတယ်။"},
        ]
    }
    out_contig = normalize_segments(plan_contig)
    assert len(out_contig) == 2
    assert out_contig[1]["merged_source_indices"] == [1, 2]
    assert out_contig[1]["narration"] == "ဘာလဲ၊ နောက်ကနေ တစ်ယောက် လိုက်လာတယ်။"

    # 2) MAX_MERGED_WINDOW_SEC = 24.0 tie-break: prev is already 23.8s, so merging into prev -> 24.2s > 24.0s.
    plan_cap = {
        "segments": [
            {"video_start": 0.0, "video_end": 23.8, "narration": "ဒီရှည်လျားတဲ့ ဇာတ်ဝင်ခန်းထဲမှာ သူတို့ အကြာကြီး စကားပြောနေကြတယ်။"},
            {"video_start": 23.8, "video_end": 24.2, "narration": "ဘာလဲ။"},
            {"video_start": 24.2, "video_end": 28.0, "narration": "အဲဒီနောက် ရုတ်တရက် မီးပျက်သွားတယ်။"},
        ]
    }
    out_cap = normalize_segments(plan_cap)
    assert len(out_cap) == 2
    assert out_cap[1]["merged_source_indices"] == [1, 2]


def test_single_segment_micro_plan_passes_through_unchanged():
    plan = {"segments": [{"video_start": 0.0, "video_end": 1.2, "narration": "မသေ"}]}
    out = normalize_segments(plan)
    assert len(out) == 1
    assert out[0] == {
        "segment_id": 1,
        "source_index": 0,
        "video_start": 0.0,
        "video_end": 1.2,
        "narration": "မသေ",
    }


def test_frozen_boundary_canaries_do_not_trigger_micro():
    # Frozen test canaries that sit right on the >=8 speakable / >=3 syllables floor:
    assert _is_micro_narration("အပိုင်း 1။") is False
    assert _is_micro_narration("ပြင်လိုက်တယ်။") is False
    # Below floor:
    assert _is_micro_narration("မသေ") is True
    assert _is_micro_narration("ဘာလဲ။") is True


# ---------------------------------------------------------------------------
# 3. Seam invariant (session_space/app.py sentence splitter compatibility)
# ---------------------------------------------------------------------------

def test_seam_invariant_softens_terminal_punctuation_to_burmese_comma():
    merged = join_merged_narration("မသေ။", "သူက ပြေးသွားတယ်။")
    assert merged == "မသေ၊ သူက ပြေးသွားတယ်။"
    chunks = _space_split_sentences(merged)
    assert len(chunks) == 1
    assert chunks[0] == "မသေ၊ သူက ပြေးသွားတယ်။"

    quoted = join_merged_narration('သူက "မသေ?!"', "ပြေးသွားတယ်။")
    assert quoted == 'သူက "မသေ၊" ပြေးသွားတယ်။'
    assert len(_space_split_sentences(quoted)) == 1


# ---------------------------------------------------------------------------
# 4. Chain-merge + excised silent gap clamp
# ---------------------------------------------------------------------------

def test_chain_merge_adjacent_three_char_stubs_until_floor_met():
    plan = {
        "segments": [
            {"video_start": 0.0, "video_end": 0.3, "narration": "အို"},
            {"video_start": 0.3, "video_end": 0.6, "narration": "ဟင်"},
            {"video_start": 0.6, "video_end": 4.0, "narration": "သူတို့ အံ့ဩပြီး ရပ်ကြည့်နေကြတယ်။"},
        ]
    }
    out = normalize_segments(plan)
    assert len(out) == 1
    assert out[0]["merged_source_indices"] == [0, 1, 2]
    assert out[0]["narration"] == "အို ဟင် သူတို့ အံ့ဩပြီး ရပ်ကြည့်နေကြတယ်။"
    assert out[0]["video_start"] == 0.0 and out[0]["video_end"] == 4.0


def test_gap_clamp_never_absorbs_excised_ten_second_silence():
    # Case A: final micro-segment separated from PREVIOUS by a 10.0s silent gap.
    plan_prev = {
        "segments": [
            {"video_start": 0.0, "video_end": 4.0, "narration": "သူ အခန်းထဲကနေ ထွက်သွားခဲ့တယ်။"},
            {"video_start": 14.0, "video_end": 14.4, "narration": "မသေ"},
        ]
    }
    out_prev = normalize_segments(plan_prev)
    assert len(out_prev) == 1
    assert out_prev[0]["video_start"] == 0.0
    assert out_prev[0]["video_end"] == 4.4  # extended only by micro_dur=0.4s, NOT 14.4s

    # Case B: position-1 micro-segment separated from NEXT by a 10.0s silent gap.
    plan_next = {
        "segments": [
            {"video_start": 4.0, "video_end": 4.4, "narration": "မသေ"},
            {"video_start": 14.4, "video_end": 19.0, "narration": "သူ နောက်တစ်ခါ ပြန်ထလာခဲ့တယ်။"},
        ]
    }
    out_next = normalize_segments(plan_next)
    assert len(out_next) == 1
    assert out_next[0]["video_start"] == 14.0  # extended backward only by micro_dur=0.4s, NOT 4.0s
    assert out_next[0]["video_end"] == 19.0


# ---------------------------------------------------------------------------
# 5. Byte-identical invariant when all segments meet floor
# ---------------------------------------------------------------------------

def test_byte_identical_output_when_no_segment_is_micro():
    plan = {
        "segments": [
            {"atomic_id": 1, "video_start": 0.0, "video_end": 2.5, "narration": "အပိုင်း 1။"},
            {"atomic_id": 2, "video_start": 2.5, "video_end": 5.5, "narration": "ပြင်လိုက်တယ်။"},
            {"atomic_id": 3, "video_start": 5.5, "video_end": 9.25, "narration": "သူ အခန်းထဲကို အမြန် ပြေးဝင်သွားတယ်။"},
        ]
    }
    expected = _baseline_normalize_without_merge(copy.deepcopy(plan))
    actual = normalize_segments(copy.deepcopy(plan))
    assert actual == expected
    assert json.dumps(actual, ensure_ascii=False, sort_keys=True) == json.dumps(
        expected, ensure_ascii=False, sort_keys=True
    )
    for a, e in zip(actual, expected):
        assert list(a.keys()) == ["segment_id", "source_index", "video_start", "video_end", "narration"]
        assert segment_basename(a) == segment_basename(e)
        assert segment_fingerprint(a, "voxcpm_komin") == segment_fingerprint(e, "voxcpm_komin")


# ---------------------------------------------------------------------------
# 6. Script editor round-trip + EdgeSmartSync checkpoint prune
# ---------------------------------------------------------------------------

def test_script_editor_roundtrip_on_merged_segment_is_idempotent_and_preserves_translations():
    plan = {
        "segments": [
            {
                "atomic_id": 1,
                "timestamp": "00:00:00,000 --> 00:00:03,000",
                "video_start": 0.0,
                "video_end": 3.0,
                "source_text": "He stood still.",
                "narration": "သူ ငြိမ်ငြိမ်လေး ရပ်နေခဲ့တယ်။",
                "translation": "သူ ငြိမ်ငြိမ်လေး ရပ်နေခဲ့တယ်။",
            },
            {
                "atomic_id": 2,
                "timestamp": "00:00:03,000 --> 00:00:03,400",
                "video_start": 3.0,
                "video_end": 3.4,
                "source_text": "Not dead,",
                "narration": "မသေ",
                "translation": "မသေ",
            },
            {
                "atomic_id": 3,
                "timestamp": "00:00:03,400 --> 00:00:07,000",
                "video_start": 3.4,
                "video_end": 7.0,
                "source_text": "he ran away fast.",
                "narration": "သူ အမြန်ဆုံး ပြေးထွက်သွားတယ်။",
                "translation": "သူ အမြန်ဆုံး ပြေးထွက်သွားတယ်။",
            },
        ]
    }
    translations = {
        "items": [
            {"id": 1, "translation": "သူ ငြိမ်ငြိမ်လေး ရပ်နေခဲ့တယ်။"},
            {"id": 2, "translation": "မသေ"},
            {"id": 3, "translation": "သူ အမြန်ဆုံး ပြေးထွက်သွားတယ်။"},
        ]
    }

    listed = list_script_segments(plan)
    assert len(listed) == 2
    assert listed[1]["index"] == 2
    assert listed[1]["source_text"] == "Not dead, he ran away fast."
    assert listed[1]["narration"] == "မသေ သူ အမြန်ဆုံး ပြေးထွက်သွားတယ်။"

    edited_text = "မသေသေးဘဲ သူ အမြန်ဆုံး ပြေးထွက်သွားတယ်။"
    res = apply_script_edits(plan, translations, [{"index": 2, "narration": edited_text}])
    assert res["updated"] == 1

    # Absorbed row cleared in smart_sync_plan.json, primary row updated with merged window.
    assert plan["segments"][1]["narration"] == edited_text
    assert plan["segments"][1]["video_start"] == 3.0
    assert plan["segments"][1]["video_end"] == 7.0
    assert plan["segments"][2]["narration"] == ""
    assert plan["segments"][2]["translation"] == ""

    # timestamp_translations.json keeps absorbed atomic_id=3 NON-EMPTY!
    assert translations["items"][1]["translation"] == edited_text
    assert translations["items"][2]["translation"] == "သူ အမြန်ဆုံး ပြေးထွက်သွားတယ်။"
    assert all(bool(item["translation"].strip()) for item in translations["items"])

    # Reload is idempotent: no double-merge, exact same count, window, source_text, and narration.
    reloaded = normalize_segments(plan)
    assert len(reloaded) == 2
    assert reloaded[1]["narration"] == edited_text
    assert reloaded[1]["video_start"] == 3.0 and reloaded[1]["video_end"] == 7.0
    relisted = list_script_segments(plan)
    assert len(relisted) == 2
    assert relisted[1]["narration"] == edited_text
    assert relisted[1]["source_text"] == "Not dead, he ran away fast."


def test_checkpoint_prune_drops_stale_pre_merge_keys_and_reuses_pre_merge_wavs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    job_dir = tmp_path / "job_resume"
    job_dir.mkdir(parents=True)
    src = job_dir / "source.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=duration=5:size=320x180:rate=24",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(src),
        ],
        check=True,
    )

    plan = {
        "segments": [
            {"video_start": 0.0, "video_end": 1.5, "narration": "ပထမ အပိုင်းကို စတင်ပြသနေပါတယ်။"},
            {"video_start": 1.5, "video_end": 3.0, "narration": "ဒုတိယ အပိုင်းကိုလည်း ဆက်လက်ပြသတယ်။"},
            {"video_start": 3.0, "video_end": 3.3, "narration": "မသေ"},
            {"video_start": 3.3, "video_end": 5.0, "narration": "တတိယ အပိုင်းမှာ သူ လွတ်မြောက်သွားတယ်။"},
        ]
    }
    plan_path = job_dir / "smart_sync_plan.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    synthesized_texts: list[str] = []

    class _RecordingVox:
        def __init__(self, **_kw):
            pass

        def _adapt_reference_for_clone(self, p):
            return Path(p)

        def synthesize(self, text, output_wav, **_kw):
            synthesized_texts.append(text)
            return _write_pcm_wav(Path(output_wav), duration_s=0.8)

    monkeypatch.setattr(recap_vox_mod, "VoxCPMEngine", _RecordingVox)

    # Pass 1: produce authentic WAVs + checkpoint entries for segments 1 & 2.
    initial_plan = {"segments": plan["segments"][:2]}
    plan_path = job_dir / "smart_sync_plan.json"
    plan_path.write_text(json.dumps(initial_plan, ensure_ascii=False), encoding="utf-8")
    voice = "voxcpm_komin"

    EdgeSmartSync(
        job_dir=str(job_dir),
        source_path=str(src),
        plan_path=str(plan_path),
        voice=voice,
        overlays={"tts_engine": "voxcpm"},
        render_final_video=False,
        log=lambda _m: None,
    ).run()
    assert len(synthesized_texts) == 2

    # Now write full 4-row plan (seg 3 = "မသေ" merges into seg 4 -> 3 post-merge segments)
    # and inject stale pre-merge keys S0003 & S0004 into checkpoint.json.
    plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    post_merge_segs = normalize_segments(plan)
    assert len(post_merge_segs) == 3
    paths = make_paths(job_dir)
    ckpt = json.loads(paths.checkpoint.read_text(encoding="utf-8"))
    stale_base_3 = "S0003_00h00m03s000__00h00m03s300"
    stale_base_4 = "S0004_00h00m03s300__00h00m05s000"
    ckpt["audio"][stale_base_3] = {"fingerprint": "stale3", "path": "missing3.wav", "duration": 0.3}
    ckpt["audio"][stale_base_4] = {"fingerprint": "stale4", "path": "missing4.wav", "duration": 1.0}
    ckpt.setdefault("video", {})[stale_base_3] = {"fingerprint": "stale_v3", "path": "v3.mp4"}
    paths.checkpoint.write_text(json.dumps(ckpt, ensure_ascii=False), encoding="utf-8")

    synthesized_texts.clear()
    sync = EdgeSmartSync(
        job_dir=str(job_dir),
        source_path=str(src),
        plan_path=str(plan_path),
        voice=voice,
        overlays={"tts_engine": "voxcpm"},
        render_final_video=False,
        log=lambda _m: None,
    )
    sync.run()

    # Pre-merge segments 1 & 2 hit WAV cache; ONLY merged segment 3 was synthesized!
    assert len(synthesized_texts) == 1
    assert synthesized_texts[0].startswith("မသေ တတိယ အပိုင်းမှာ")

    saved_ckpt = json.loads(paths.checkpoint.read_text(encoding="utf-8"))
    assert stale_base_3 not in saved_ckpt["audio"]
    assert stale_base_4 not in saved_ckpt["audio"]
    assert stale_base_3 not in saved_ckpt["video"]
    assert set(saved_ckpt["audio"].keys()) == {segment_basename(s) for s in post_merge_segs}


# ---------------------------------------------------------------------------
# 7. Part 4 Rider: spoken_text() non-Latin bracket unwrap
# ---------------------------------------------------------------------------

def test_spoken_text_unwraps_burmese_parentheses_and_square_brackets():
    assert (
        spoken_text("(ဇာတ်သိမ်းပိုင်းမှာ ဆက်လက်ရှုစားပါ။)")
        == "ဇာတ်သိမ်းပိုင်းမှာ ဆက်လက်ရှုစားပါ။"
    )
    assert (
        spoken_text("[ဇာတ်သိမ်းပိုင်းမှာ ဆက်လက်ရှုစားပါ။]")
        == "ဇာတ်သိမ်းပိုင်းမှာ ဆက်လက်ရှုစားပါ။"
    )
    # Mixed Burmese + Latin inside parens still contains Burmese -> unwrapped, not stripped!
    assert spoken_text("(အပိုင်း 12)") == "အပိုင်း 12"


def test_spoken_text_preserves_latin_gloss_stripping():
    assert spoken_text("ဇာတ်လမ်း (ep. 12)") == "ဇာတ်လမ်း"
    assert spoken_text("ဂူ (Gu)") == "ဂူ"
    assert (
        spoken_text("(ဇာတ်သိမ်းပိုင်းမှာ ဆက်လက်ရှုစားပါ။) (ep. 12)")
        == "ဇာတ်သိမ်းပိုင်းမှာ ဆက်လက်ရှုစားပါ။"
    )
