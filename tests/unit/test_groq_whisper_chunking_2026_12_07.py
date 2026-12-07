"""Unit tests for Groq Whisper 413 fix — chunked transcription for long sources (2026-12-07).

Covers:
- Small files (<= 24 MB): single POST, unchanged result shape.
- Large files (> 24 MB): ffmpeg stream-copy segment split, ordered chunk POSTs,
  time-offset merging of segments & words, sequential segment ids, shared key
  rotation across chunks, quality filtering, aggregate averages, language from
  chunk 1, and temp cleanup.
- Duration probing via ffprobe when media_duration is omitted, and chunk-length
  formula clamping to [600, 2400].
- Failure semantics: any chunk failing on all keys returns None (never partial).
- 413 handling: never marks key failed/cooled-down, never retries same payload
  on another key; single-file 413 -> 1 POST -> None; chunk 413 -> split chunk
  in half once -> succeed or second 413 -> None.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import key_rotation
from app.services.recap_engine.services import whisper_service as ws_mod
from app.services.recap_engine.services.whisper_service import (
    GROQ_CHUNK_MAX_SECONDS,
    GROQ_CHUNK_MIN_SECONDS,
    GROQ_UPLOAD_LIMIT_BYTES,
    WhisperTimestampService,
)

_KEYS = [
    "gsk_chunk_test_key_alpha_1111111111",
    "gsk_chunk_test_key_bravo_2222222222",
    "gsk_chunk_test_key_charlie_33333333",
]


def _setup_groq_env(monkeypatch: pytest.MonkeyPatch, keys: list[str] | None = None) -> None:
    key_list = keys if keys is not None else _KEYS
    monkeypatch.setenv("GROQ_API_KEYS", ",".join(key_list))
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    key_rotation.health_for("groq").reset()
    import importlib

    monkeypatch.setattr(
        importlib.import_module("app.config.settings"),
        "get_groq_whisper_model",
        lambda: "whisper-large-v3-turbo",
    )


def _patch_stat_sizes(monkeypatch: pytest.MonkeyPatch, size_predicate) -> None:
    """Override Path.stat().st_size for matching paths without allocating 30+ MB on disk."""
    orig_stat = Path.stat

    def fake_stat(self: Path, *args, **kwargs):
        real = orig_stat(self, *args, **kwargs)
        override = size_predicate(self)
        if override is not None:
            return os.stat_result(
                (
                    real.st_mode,
                    real.st_ino,
                    real.st_dev,
                    real.st_nlink,
                    real.st_uid,
                    real.st_gid,
                    int(override),
                    real.st_atime,
                    real.st_mtime,
                    real.st_ctime,
                )
            )
        return real

    monkeypatch.setattr(Path, "stat", fake_stat)


def _make_fake_subprocess(
    *,
    compressed_bytes: bytes = b"ID3" + b"\x00" * 64,
    split_counts: list[int] | None = None,
    ffprobe_duration: float | None = None,
    recorded_cmds: list[list[str]] | None = None,
):
    """Build a fake subprocess.run handling pre-compress, ffprobe, and ffmpeg segment splits."""
    counts = list(split_counts or [2])

    def fake_run(cmd, **_kwargs):
        cmd_list = [str(c) for c in cmd]
        if recorded_cmds is not None:
            recorded_cmds.append(cmd_list)

        exe = Path(cmd_list[0]).name.lower()
        if "ffprobe" in exe:
            if ffprobe_duration is not None:
                return SimpleNamespace(returncode=0, stdout=f"{ffprobe_duration}\n", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="no duration")

        # ffmpeg segment split
        if "-f" in cmd_list and "segment" in cmd_list:
            pattern = cmd_list[-1]
            n_parts = counts.pop(0) if counts else 2
            for idx in range(n_parts):
                out_path = Path(re.sub(r"%0?\d*d", f"{idx:03d}", pattern))
                out_path.write_bytes(b"ID3CHUNK" + bytes([idx]) * 32)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        # ffmpeg pre-compress
        out_path = Path(cmd_list[-1])
        out_path.write_bytes(compressed_bytes)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return fake_run


def test_small_file_single_post_identical_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_groq_env(monkeypatch)
    audio = tmp_path / "short.mp3"
    audio.write_bytes(b"ID3" + b"\x00" * 128)
    # Exactly at the 24 MB boundary -> stays on single-file path.
    _patch_stat_sizes(
        monkeypatch,
        lambda p: GROQ_UPLOAD_LIMIT_BYTES if p.name.startswith("_groq_fast_") or p == audio else None,
    )

    cmds: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", _make_fake_subprocess(recorded_cmds=cmds))

    posts: list[tuple[str, str]] = []

    def fake_post(_url, headers=None, files=None, **_kwargs):
        posts.append((headers["Authorization"], files["file"][0]))
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "language": "en",
                "text": "Hello world",
                "segments": [
                    {
                        "id": 0,
                        "start": 0.5,
                        "end": 2.0,
                        "text": "Hello world",
                        "avg_logprob": -0.25,
                        "no_speech_prob": 0.05,
                        "compression_ratio": 1.1,
                        "words": [
                            {"word": "Hello", "start": 0.5, "end": 1.1},
                            {"word": "world", "start": 1.2, "end": 2.0},
                        ],
                    }
                ],
            },
        )

    import requests

    monkeypatch.setattr(requests, "post", fake_post)

    svc = WhisperTimestampService(log=lambda _m: None)
    res = svc._transcribe_groq(str(audio), media_duration=60.0)

    assert len(posts) == 1
    assert not any("-f" in c and "segment" in c for c in cmds)
    assert res == {
        "backend": "groq-whisper",
        "model": "whisper-large-v3-turbo",
        "language": "en",
        "language_probability": 1.0,
        "segments": [
            {
                "id": 0,
                "start": 0.5,
                "end": 2.0,
                "duration": 1.5,
                "text": "Hello world",
                "words": [
                    {"start": 0.5, "end": 1.1, "text": "Hello"},
                    {"start": 1.2, "end": 2.0, "text": "world"},
                ],
                "avg_logprob": -0.25,
                "no_speech_prob": 0.05,
                "compression_ratio": 1.1,
            }
        ],
        "word_count": 2,
        "avg_logprob": -0.25,
        "avg_no_speech_prob": 0.05,
        "compression_ratio": 1.1,
    }
    assert list(tmp_path.glob("*_groq_*")) == []


def test_large_file_chunked_order_offsets_ids_words_and_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _setup_groq_env(monkeypatch)
    src = tmp_path / "movie_68min.mp4"
    src.write_bytes(b"\x00" * 256)

    # Simulate 68-minute film compressed to ~33 MB MP3 (> 24 MB).
    thirty_three_mb = 33 * 1024 * 1024
    _patch_stat_sizes(
        monkeypatch,
        lambda p: thirty_three_mb if p.name.startswith("_groq_fast_") else None,
    )

    cmds: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        subprocess,
        "run",
        _make_fake_subprocess(split_counts=[3], recorded_cmds=cmds),
    )

    chunk_payloads = [
        {
            "language": "my",
            "duration": 1500.0,
            "segments": [
                {
                    "id": 0,
                    "start": 1.0,
                    "end": 4.0,
                    "text": "First chunk speech",
                    "avg_logprob": -0.2,
                    "no_speech_prob": 0.1,
                    "compression_ratio": 1.0,
                    "words": [
                        {"word": "First", "start": 1.0, "end": 1.8},
                        {"word": "chunk", "start": 1.9, "end": 2.7},
                        {"word": "speech", "start": 2.8, "end": 4.0},
                    ],
                },
                # Hallucination / silence segment should still be filtered out per chunk.
                {
                    "id": 1,
                    "start": 5.0,
                    "end": 7.0,
                    "text": "noise",
                    "avg_logprob": -1.5,
                    "no_speech_prob": 0.95,
                },
            ],
        },
        {
            "language": "en",  # First chunk's language ("my") must win.
            "duration": 1500.0,
            # Top-level words (Groq verbose_json style) matched by chunk-local range then offset.
            "words": [
                {"word": "Second", "start": 2.0, "end": 3.0},
                {"word": "chunk", "start": 3.1, "end": 4.2},
            ],
            "segments": [
                {
                    "id": 0,
                    "start": 2.0,
                    "end": 4.2,
                    "text": "Second chunk",
                    "avg_logprob": -0.4,
                    "no_speech_prob": 0.2,
                    "compression_ratio": 1.2,
                }
            ],
        },
        {
            "language": "en",
            "duration": 1080.0,
            "segments": [
                {
                    "id": 0,
                    "start": 10.0,
                    "end": 15.0,
                    "text": "Final chunk",
                    "avg_logprob": -0.6,
                    "no_speech_prob": 0.3,
                    "compression_ratio": 1.4,
                    "words": [
                        {"word": "Final", "start": 10.0, "end": 12.0},
                        {"word": "chunk", "start": 12.1, "end": 15.0},
                    ],
                }
            ],
        },
    ]

    posted_files: list[str] = []
    posted_keys: list[str] = []

    def fake_post(_url, headers=None, files=None, **_kwargs):
        idx = len(posted_files)
        posted_files.append(files["file"][0])
        posted_keys.append(headers["Authorization"].split()[-1])
        payload = chunk_payloads[idx]
        return SimpleNamespace(status_code=200, json=lambda p=payload: p)

    import requests

    monkeypatch.setattr(requests, "post", fake_post)

    logs: list[str] = []
    svc = WhisperTimestampService(log=logs.append)
    res = svc._transcribe_groq(str(src), media_duration=4080.0)

    # Verify ffmpeg segment split used stream copy and distinct chunk prefix.
    split_cmds = [c for c in cmds if "-f" in c and "segment" in c]
    assert len(split_cmds) == 1
    assert "-c" in split_cmds[0] and split_cmds[0][split_cmds[0].index("-c") + 1] == "copy"
    assert "-protocol_whitelist" in split_cmds[0]
    assert "_groq_chunk_" in split_cmds[0][-1]

    # N chunk POSTs in strict order; key rotation continues across chunks (not key 0 every time).
    assert len(posted_files) == 3
    assert posted_files == sorted(posted_files)
    assert posted_keys == [_KEYS[0], _KEYS[1], _KEYS[2]]

    assert res is not None
    assert res["backend"] == "groq-whisper"
    assert res["model"] == "whisper-large-v3-turbo"
    assert res["language"] == "my"
    assert res["language_probability"] == 1.0
    assert res["word_count"] == 7  # 3 + 2 + 2

    segs = res["segments"]
    assert [s["id"] for s in segs] == [0, 1, 2]
    assert segs[0]["start"] == 1.0 and segs[0]["end"] == 4.0
    assert segs[1]["start"] == 1502.0 and segs[1]["end"] == 1504.2
    assert segs[2]["start"] == 3010.0 and segs[2]["end"] == 3015.0

    # Words offset too (both inline segment words and top-level words).
    assert segs[0]["words"][0]["start"] == 1.0
    assert segs[1]["words"] == [
        {"start": 1502.0, "end": 1503.0, "text": "Second"},
        {"start": 1503.1, "end": 1504.2, "text": "chunk"},
    ]
    assert segs[2]["words"] == [
        {"start": 3010.0, "end": 3012.0, "text": "Final"},
        {"start": 3012.1, "end": 3015.0, "text": "chunk"},
    ]

    # Averages computed across ALL merged segments: (-0.2 - 0.4 - 0.6)/3 = -0.4, etc.
    assert res["avg_logprob"] == -0.4
    assert res["avg_no_speech_prob"] == 0.2
    assert res["compression_ratio"] == 1.2

    # Per-chunk progress logged and all temp files deleted.
    assert any("chunk 1/3" in m for m in logs)
    assert any("chunk 3/3" in m for m in logs)
    assert list(tmp_path.glob("*_groq_*")) == []


@pytest.mark.parametrize(
    "upload_mb,probed_duration,expected_chunk_seconds",
    [
        # Very high byte rate: 20 MB / (60 MB / 1000s) = 333s -> clamped to 600
        (60, 1000.0, GROQ_CHUNK_MIN_SECONDS),
        # Mid byte rate: 20 MB / (30 MB / 1800s) = 1200s -> interior
        (30, 1800.0, 1200),
        # 64 kbps MP3: 20 MB / (33 MB / 4080s) = 2472s -> clamped to 2400
        (33, 4080.0, GROQ_CHUNK_MAX_SECONDS),
    ],
)
def test_ffprobe_duration_and_chunk_seconds_formula_clamps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upload_mb: int,
    probed_duration: float,
    expected_chunk_seconds: int,
):
    _setup_groq_env(monkeypatch)
    audio = tmp_path / "long.mp3"
    audio.write_bytes(b"ID3" + b"\x00" * 64)

    _patch_stat_sizes(
        monkeypatch,
        lambda p: upload_mb * 1024 * 1024 if (p == audio or p.name.startswith("_groq_fast_")) else None,
    )

    cmds: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        subprocess,
        "run",
        _make_fake_subprocess(
            split_counts=[2],
            ffprobe_duration=probed_duration,
            recorded_cmds=cmds,
        ),
    )

    import requests

    monkeypatch.setattr(
        requests,
        "post",
        lambda *_a, **_kw: SimpleNamespace(
            status_code=200,
            json=lambda: {
                "language": "en",
                "duration": float(expected_chunk_seconds),
                "segments": [{"start": 0.0, "end": 1.0, "text": "ok"}],
            },
        ),
    )

    svc = WhisperTimestampService(log=lambda _m: None)
    # Omit media_duration to force ffprobe duration probing.
    res = svc._transcribe_groq(str(audio), media_duration=None)
    assert res is not None

    assert any("ffprobe" in Path(c[0]).name.lower() for c in cmds)
    split_cmd = [c for c in cmds if "-f" in c and "segment" in c][0]
    seg_time = int(split_cmd[split_cmd.index("-segment_time") + 1])
    assert seg_time == expected_chunk_seconds
    assert list(tmp_path.glob("*_groq_*")) == []


def test_chunk_failure_on_all_keys_returns_none_no_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _setup_groq_env(monkeypatch)
    src = tmp_path / "film.mp4"
    src.write_bytes(b"\x00" * 128)
    _patch_stat_sizes(
        monkeypatch,
        lambda p: 35 * 1024 * 1024 if p.name.startswith("_groq_fast_") else None,
    )

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", _make_fake_subprocess(split_counts=[3]))

    calls_by_chunk: list[str] = []

    def fake_post(_url, headers=None, files=None, **_kwargs):
        fname = files["file"][0]
        calls_by_chunk.append(fname)
        if fname.endswith("000.mp3"):
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "language": "en",
                    "duration": 2000.0,
                    "segments": [{"start": 0.0, "end": 2.0, "text": "chunk one ok"}],
                },
            )
        # Chunk 2 fails on every key.
        return SimpleNamespace(status_code=503, text="service unavailable")

    import requests

    monkeypatch.setattr(requests, "post", fake_post)

    svc = WhisperTimestampService(log=lambda _m: None)
    res = svc._transcribe_groq(str(src), media_duration=5000.0)

    assert res is None
    # Chunk 1 succeeded (1 POST), chunk 2 tried all 3 keys (3 POSTs), chunk 3 never attempted.
    assert sum(1 for f in calls_by_chunk if f.endswith("000.mp3")) == 1
    assert sum(1 for f in calls_by_chunk if f.endswith("001.mp3")) == 3
    assert sum(1 for f in calls_by_chunk if f.endswith("002.mp3")) == 0
    assert list(tmp_path.glob("*_groq_*")) == []


def test_single_file_413_stops_immediately_no_key_rotation_no_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _setup_groq_env(monkeypatch)
    audio = tmp_path / "borderline.mp3"
    audio.write_bytes(b"ID3" + b"\x00" * 128)

    monkeypatch.setattr(shutil, "which", lambda _name: None)

    attempts: list[str] = []

    def fake_post(_url, headers=None, **_kwargs):
        attempts.append(headers["Authorization"].split()[-1])
        return SimpleNamespace(status_code=413, text="Request Entity Too Large")

    import requests

    monkeypatch.setattr(requests, "post", fake_post)

    svc = WhisperTimestampService(log=lambda _m: None)
    res = svc._transcribe_groq(str(audio), media_duration=120.0)

    assert res is None
    assert len(attempts) == 1
    used_key = attempts[0]
    assert not key_rotation.health_for("groq").in_cooldown(used_key)


def test_chunk_413_splits_chunk_in_half_once_and_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _setup_groq_env(monkeypatch)
    src = tmp_path / "high_bitrate.mp4"
    src.write_bytes(b"\x00" * 128)
    _patch_stat_sizes(
        monkeypatch,
        lambda p: 36 * 1024 * 1024 if p.name.startswith("_groq_fast_") else None,
    )

    cmds: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    # First split -> 2 chunks; half-split of chunk 2 -> 2 halves.
    monkeypatch.setattr(
        subprocess,
        "run",
        _make_fake_subprocess(split_counts=[2, 2], ffprobe_duration=1600.0, recorded_cmds=cmds),
    )

    posted: list[tuple[str, str]] = []

    def fake_post(_url, headers=None, files=None, **_kwargs):
        key = headers["Authorization"].split()[-1]
        fname = files["file"][0]
        posted.append((fname, key))

        if "_half_" not in fname and fname.endswith("000.mp3"):
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "language": "en",
                    "duration": 2000.0,
                    "segments": [
                        {
                            "start": 1.0,
                            "end": 3.0,
                            "text": "chunk one",
                            "words": [{"word": "chunk", "start": 1.0, "end": 2.0}, {"word": "one", "start": 2.1, "end": 3.0}],
                        }
                    ],
                },
            )
        if "_half_" not in fname and fname.endswith("001.mp3"):
            # Chunk 2 hits 413 -> must NOT rotate keys or cool key down; must half-split.
            return SimpleNamespace(status_code=413, text="Payload Too Large")
        if "_half_000.mp3" in fname:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "language": "en",
                    "duration": 800.0,
                    "segments": [
                        {
                            "start": 5.0,
                            "end": 8.0,
                            "text": "chunk two first half",
                            "words": [{"word": "first", "start": 5.0, "end": 6.5}, {"word": "half", "start": 6.6, "end": 8.0}],
                        }
                    ],
                },
            )
        if "_half_001.mp3" in fname:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "language": "en",
                    "duration": 800.0,
                    "segments": [
                        {
                            "start": 2.0,
                            "end": 4.0,
                            "text": "chunk two second half",
                            "words": [{"word": "second", "start": 2.0, "end": 3.0}, {"word": "half", "start": 3.1, "end": 4.0}],
                        }
                    ],
                },
            )
        raise AssertionError(f"Unexpected upload filename: {fname}")

    import requests

    monkeypatch.setattr(requests, "post", fake_post)

    svc = WhisperTimestampService(log=lambda _m: None)
    res = svc._transcribe_groq(str(src), media_duration=3600.0)

    assert res is not None
    # Chunk 1 (1 POST), Chunk 2 (1 POST -> 413, no key retry), Half 1 (1 POST), Half 2 (1 POST).
    assert len(posted) == 4
    chunk2_key = posted[1][1]
    assert not key_rotation.health_for("groq").in_cooldown(chunk2_key)

    segs = res["segments"]
    assert [s["id"] for s in segs] == [0, 1, 2]
    assert [s["text"] for s in segs] == [
        "chunk one",
        "chunk two first half",
        "chunk two second half",
    ]
    assert segs[0]["start"] == 1.0 and segs[0]["end"] == 3.0
    assert segs[1]["start"] == 2005.0 and segs[1]["end"] == 2008.0
    assert segs[2]["start"] == 2802.0 and segs[2]["end"] == 2804.0
    assert segs[1]["words"][0]["start"] == 2005.0
    assert segs[2]["words"][1]["end"] == 2804.0
    assert res["word_count"] == 6

    # All chunk and half-chunk temp files cleaned up.
    assert list(tmp_path.glob("*_groq_*")) == []


def test_chunk_second_413_after_half_split_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _setup_groq_env(monkeypatch)
    src = tmp_path / "huge.mp4"
    src.write_bytes(b"\x00" * 128)
    _patch_stat_sizes(
        monkeypatch,
        lambda p: 40 * 1024 * 1024 if p.name.startswith("_groq_fast_") else None,
    )

    cmds: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        subprocess,
        "run",
        _make_fake_subprocess(split_counts=[2, 2], ffprobe_duration=1200.0, recorded_cmds=cmds),
    )

    posted: list[str] = []

    def fake_post(_url, headers=None, files=None, **_kwargs):
        posted.append(files["file"][0])
        return SimpleNamespace(status_code=413, text="Payload Too Large")

    import requests

    monkeypatch.setattr(requests, "post", fake_post)

    svc = WhisperTimestampService(log=lambda _m: None)
    res = svc._transcribe_groq(str(src), media_duration=2400.0)

    assert res is None
    # Chunk 1 gets 413 (1 POST) -> half-split -> half 1 gets 413 (1 POST) -> stops immediately.
    assert len(posted) == 2
    assert "_half_" not in posted[0]
    assert "_half_000.mp3" in posted[1]
    for k in _KEYS:
        assert not key_rotation.health_for("groq").in_cooldown(k)
    assert list(tmp_path.glob("*_groq_*")) == []
