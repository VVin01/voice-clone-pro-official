"""Regression tests for EdgeSmartSync._use_full_gpu_recap AttributeError fix (2026-12-08).

Covers:
1. EdgeSmartSync initializes self._use_full_gpu_recap (default False, explicit True).
2. Free-tier EdgeSmartSync.run() reaches the HF home-key pin block without AttributeError
   and skips the block when use_full_gpu_recap=True.
3. recap_pipeline.run_recap_pipeline wires use_full_gpu_recap from
   recap_full_gpu_mode_covers_user(...) (True when covered, False when off or free-tier).
4. AST invariant: every bare self.<attr> read in EdgeSmartSync is initialized in __init__
   (or defined on the class).
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import gpu_runpod as gpu_mod
from app.services import hf_pool_ledger as hk_ledger
from app.services.recap_engine import core as core_mod
from app.services.recap_engine import recap_pipeline as pipeline_mod


def test_edge_smart_sync_use_full_gpu_recap_default_and_explicit(tmp_path):
    runner_default = core_mod.EdgeSmartSync(
        job_dir=str(tmp_path / "j1"),
        voice="voxcpm_burmese_narrator",
        paid_tier=False,
        user_id=6065799794,
    )
    assert runner_default._use_full_gpu_recap is False

    runner_gpu = core_mod.EdgeSmartSync(
        job_dir=str(tmp_path / "j2"),
        voice="voxcpm_burmese_narrator",
        paid_tier=True,
        user_id=6065799794,
        use_full_gpu_recap=True,
    )
    assert runner_gpu._use_full_gpu_recap is True


class _StopAfterHomeKeyCheck(RuntimeError):
    """Sentinel raised right after the HF home-key pin block is evaluated."""


def test_edge_smart_sync_free_tier_reaches_home_key_block_without_attribute_error(
    tmp_path, monkeypatch
):
    job_dir = tmp_path / "job_free"
    job_dir.mkdir(parents=True, exist_ok=True)
    src_video = job_dir / "source.mp4"
    src_video.write_bytes(b"fake-video")
    plan_path = job_dir / "smart_sync_plan.json"
    plan_path.write_text(
        json.dumps(
            {
                "segments": [
                    {
                        "id": 1,
                        "video_start": 0.0,
                        "video_end": 2.0,
                        "narration": "မင်္ဂလာပါ",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    class _FakeVoxEngine:
        def __init__(self, *args, **kwargs):
            self.hf_tokens = ["hf_tok_a"]
            self.preferred_token = None
            self.seed = None
            self.job_memory = None
            self.token_bind_index = 0
            self.space_pin = None
            self.pin_space_enabled = False

    import app.services.voxcpm_engine as vox_mod

    monkeypatch.setattr(vox_mod, "VoxCPMEngine", _FakeVoxEngine)
    monkeypatch.setattr(core_mod, "probe_video_size", lambda *_a, **_kw: (1280, 720))

    hk_checked: list[int] = []

    def fake_hk_active(uid: int) -> bool:
        hk_checked.append(int(uid))
        return False

    monkeypatch.setattr(hk_ledger, "is_hf_home_key_active_for_user", fake_hk_active)
    monkeypatch.setattr(
        core_mod.EdgeSmartSync,
        "_produce_segment_audio",
        lambda *_a, **_kw: (_ for _ in ()).throw(_StopAfterHomeKeyCheck("reached tts")),
    )

    # 1. Free-tier default (use_full_gpu_recap=False) reaches home-key check cleanly
    runner_free = core_mod.EdgeSmartSync(
        job_dir=str(job_dir),
        source_path=str(src_video),
        plan_path=str(plan_path),
        voice="voxcpm_burmese_narrator",
        overlays={"tts_engine": "voxcpm"},
        paid_tier=False,
        user_id=6065799794,
    )
    assert runner_free._use_full_gpu_recap is False
    with pytest.raises(_StopAfterHomeKeyCheck):
        runner_free.run()
    assert hk_checked == [6065799794]

    # 2. When use_full_gpu_recap=True, the HF home-key pin block is skipped
    hk_checked.clear()
    runner_gpu = core_mod.EdgeSmartSync(
        job_dir=str(job_dir),
        source_path=str(src_video),
        plan_path=str(plan_path),
        voice="voxcpm_burmese_narrator",
        overlays={"tts_engine": "voxcpm"},
        paid_tier=False,
        user_id=6065799794,
        use_full_gpu_recap=True,
    )
    assert runner_gpu._use_full_gpu_recap is True
    with pytest.raises(_StopAfterHomeKeyCheck):
        runner_gpu.run()
    assert hk_checked == []


@pytest.mark.parametrize(
    ("paid_tier", "full_gpu_covered", "expected"),
    [
        (True, True, True),
        (True, False, False),
        (False, True, False),
    ],
)
def test_recap_pipeline_wires_use_full_gpu_recap(
    tmp_path, monkeypatch, paid_tier, full_gpu_covered, expected
):
    src_video = tmp_path / "src.mp4"
    src_video.write_bytes(b"fake-video")
    job_dir = tmp_path / f"job_{paid_tier}_{full_gpu_covered}"
    job_dir.mkdir(parents=True, exist_ok=True)
    plan_path = job_dir / "smart_sync_plan.json"
    plan_data = {
        "segments": [
            {"id": 1, "video_start": 0.0, "video_end": 2.0, "narration": "မင်္ဂလာပါ"}
        ]
    }
    plan_path.write_text(json.dumps(plan_data), encoding="utf-8")

    monkeypatch.setattr(gpu_mod, "warm_gpu_workers_async", lambda **_kw: None)
    monkeypatch.setattr(
        gpu_mod,
        "recap_full_gpu_mode_covers_user",
        lambda **_kw: full_gpu_covered,
    )
    monkeypatch.setattr(gpu_mod, "recap_streaming_narration_covers_user", lambda **_kw: False)
    monkeypatch.setattr(gpu_mod, "recap_session_batch_covers_user", lambda **_kw: False)

    class _FakePlanner:
        def __init__(self, *args, **kwargs):
            pass

        def build(self, *_args, **_kwargs):
            return plan_path, plan_data

    monkeypatch.setattr(pipeline_mod, "RecapPlanBuilder", _FakePlanner)
    monkeypatch.setattr(pipeline_mod, "probe_video_size", lambda *_a, **_kw: (1280, 720))

    captured: dict[str, object] = {}
    real_cls = core_mod.EdgeSmartSync

    class _SpyRunner(real_cls):
        def __init__(self, *args, **kwargs):
            captured["kwarg"] = kwargs.get("use_full_gpu_recap")
            super().__init__(*args, **kwargs)
            captured["attr"] = self._use_full_gpu_recap

        def run(self):
            out_final = Path(self.job_dir) / "final.mp4"
            out_final.write_bytes(b"rendered")
            return {"final": str(out_final), "stage_timings": {}}

    monkeypatch.setattr(pipeline_mod, "EdgeSmartSync", _SpyRunner)

    pipeline_mod.run_recap_pipeline(
        source_video_path=str(src_video),
        job_dir=str(job_dir),
        tts_engine="voxcpm",
        voice="voxcpm_burmese_narrator",
        paid_tier=paid_tier,
        user_id=6065799794,
        is_admin=False,
        protection_level="off",
    )

    assert captured["kwarg"] is expected
    assert captured["attr"] is expected


def test_edge_smart_sync_all_bare_self_reads_initialized_in_init():
    src = Path("app/services/recap_engine/core.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    cls_node = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "EdgeSmartSync"
    )
    class_members = set()
    init_assigned = set()
    bare_reads: dict[str, list[tuple[str, int]]] = {}

    for item in cls_node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            class_members.add(item.name)
        elif isinstance(item, ast.Assign):
            for t in item.targets:
                if isinstance(t, ast.Name):
                    class_members.add(t.id)
        elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            class_members.add(item.target.id)

    for item in cls_node.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(item):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "self"
            ):
                if isinstance(node.ctx, ast.Store) and item.name == "__init__":
                    init_assigned.add(node.attr)
                elif isinstance(node.ctx, ast.Load):
                    bare_reads.setdefault(node.attr, []).append((item.name, node.lineno))

    uninitialized = {
        attr: locs
        for attr, locs in bare_reads.items()
        if attr not in class_members and attr not in init_assigned
    }
    assert uninitialized == {}, f"Uninitialized self.<attr> reads in EdgeSmartSync: {uninitialized}"
