"""Round 1A regression tests: Recap speed pills, ETA 4-root-cause fix, and cache headers."""
from __future__ import annotations

import pathlib
import re
import time

import pytest
from starlette.requests import Request

from app.services import recap_eta
from app.webapp import api as api_mod
from app.webapp import server as srv_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"


def test_recap_speed_picker_has_seg_full_and_monolith_rules():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    style = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
    mono_src = (STATIC / "css" / "monolith.src.css").read_text(encoding="utf-8")
    mono_css = (STATIC / "css" / "monolith.css").read_text(encoding="utf-8")

    m = re.search(r'<div[^>]*id="recap-speed-picker"[\s\S]*?</div>', html)
    assert m is not None
    block = m.group(0)
    assert "recap-speed-grid" in block
    assert "speed-capsule-pill" not in block
    for speed, key in (
        ("-6%", "speed_m6"),
        ("+0%", "speed_0"),
        ("+12%", "speed_12_capsule"),
        ("+20%", "speed_20"),
        ("+25%", "speed_25"),
    ):
        assert f'data-speed="{speed}"' in block
        assert f'<span class="seg-short">{speed}</span>' in block
        assert f'<span class="seg-full" data-i18n="{key}">' in block

    for css_text in (style, mono_src):
        assert "#tab-recap #recap-speed-picker.recap-speed-grid" in css_text
        assert "#tab-recap #recap-speed-picker .speed-seg.active .seg-full" in css_text
    assert "backdrop-filter" not in style[style.index("/* Gate 3 Follow-up (2026-12-05):"):].lower()
    assert "#tab-recap #recap-speed-picker" in mono_css


def test_recap_eta_covers_all_post_sync_stages_without_cold_540s_fallback():
    for stage in ("png", "overlay", "mux", "split", "upload", "finalize"):
        assert stage in recap_eta.STAGE_ORDER
        assert stage in recap_eta.PROGRESS_BANDS
        assert stage in api_mod._RECAP_STAGE_BANDS

    full_lo, full_hi = recap_eta.total_range("voxcpm", 374, 95, "standard")
    ov_lo, ov_hi, ov_pt = recap_eta.remaining_range(
        "overlay", engine="voxcpm", duration_seconds=374, segments_total=95, stage_frac=0.3
    )
    mux_lo, mux_hi, mux_pt = recap_eta.remaining_range(
        "mux", engine="voxcpm", duration_seconds=374, segments_total=95, stage_frac=0.5
    )
    assert ov_pt < full_lo * 0.25
    assert mux_pt < ov_pt
    assert ov_lo <= ov_pt <= ov_hi
    assert mux_lo <= mux_pt <= mux_hi

    # Fast GPU and Nara routes return lower narration times without altering legacy 'voxcpm'
    gpu_lo, gpu_hi = recap_eta.total_range("voxcpm", 374, 95, "standard", narration_route="gpu")
    nara_lo, nara_hi = recap_eta.total_range("voxcpm", 374, 95, "standard", narration_route="nara")
    assert nara_hi < gpu_hi < full_lo


def test_interleaved_tts_sync_callbacks_preserve_tts_observed_pace():
    entry = {
        "user_id": 1,
        "status": "RUNNING",
        "tts_engine": "voxcpm",
        "narration_route": "gpu",
        "source_duration_seconds": 374.0,
        "segments_count": 95,
        "created_at": time.time() - 60,
        "eta_run_started_at": time.time() - 60,
        "progress_percent": 65,
    }
    api_mod._recap_eta_note_progress(entry, "tts", "10/95")
    t0 = entry["eta_mark_first"][1]
    entry["eta_stage_marks"]["tts"]["since"] = t0 - 30.0
    entry["eta_stage_marks"]["tts"]["first"] = (10, t0 - 20.0)
    # Interleaved video sync update must NOT erase tts marks
    api_mod._recap_eta_note_progress(entry, "sync", "8/95")
    api_mod._recap_eta_note_progress(entry, "tts", "15/95")
    pace = api_mod._recap_observed_pace(entry, "tts")
    assert pace is not None and 2.5 <= pace <= 6.0

    # Entering overlay stage produces <150s remaining estimate (never ~540s cold total)
    api_mod._recap_set_entry_label(entry, "✨ Compositing video overlay", stage="overlay")
    entry["progress_percent"] = 92
    eta = api_mod._recap_eta_from_entry(entry, {"buckets": {}, "engines": {}, "global": None}, 0)
    assert entry["progress_stage"] == "overlay"
    # With no trusted medians in status payload, in-job rule returns None; with global median it uses remaining_range
    eta_med = api_mod._recap_eta_from_entry(
        entry, {"buckets": {}, "engines": {}, "global": (650.0, 5)}, 0
    )
    assert eta_med["eta_seconds"] is not None
    assert eta_med["eta_seconds"] < 150


@pytest.mark.asyncio
async def test_serve_index_monolith_immutable_v_param_and_no_store_headers():
    resp = await srv_mod.serve_index()
    html = resp.body.decode("utf-8")
    assert "/static/css/monolith.css?m=" in html
    assert re.search(r"/static/css/monolith\.css\?m=[^&\"']+&v=[^\"']+", html)
    assert resp.headers["Cache-Control"] == "no-cache, no-store, must-revalidate, max-age=0"

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/static/css/monolith.css",
        "query_string": b"m=tag1&v=tag1",
        "headers": [],
    }
    req = Request(scope)

    async def _next(_req):
        from starlette.responses import Response
        return Response(b"/* css */", status_code=200)

    out_resp = await srv_mod.add_no_cache_headers(req, _next)
    assert out_resp.headers["Cache-Control"] == "public, max-age=31536000, immutable"
