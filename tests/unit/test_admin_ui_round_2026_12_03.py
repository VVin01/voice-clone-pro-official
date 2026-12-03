"""Unit & Node-VM pin tests for Admin / UI Fix Round (2026-12-03, A1–A8)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from app.models.enums import JobType
from app.services.voice_display import tts_engine_display_name, tts_voice_display_name
from app.webapp.api import _job_display_names

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
ADMIN_JS = (STATIC / "js" / "admin.js").read_text(encoding="utf-8")
APP_JS = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
I18N_JS = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")
MONOLITH_SRC_CSS = (STATIC / "css" / "monolith.src.css").read_text(encoding="utf-8")
MONOLITH_CSS = (STATIC / "css" / "monolith.css").read_text(encoding="utf-8")


def test_a5_backend_tts_display_names_resolve_gemini_and_edge_variants():
    assert tts_engine_display_name("gemini") == "Gemini"
    assert tts_engine_display_name("gemini_tts") == "Gemini"
    assert tts_engine_display_name("edge") == "Edge"
    assert tts_engine_display_name("edge_tts") == "Edge"
    assert tts_voice_display_name("gemini_tts", "Charon") == "ကိုသီဟ"

    gem_job = SimpleNamespace(job_type=JobType.TTS.value, engine="gemini", preset_voice="Charon")
    edge_job = SimpleNamespace(job_type=JobType.TTS.value, engine="edge_tts", preset_voice="my-MM-ThihaNeural")
    plain_job = SimpleNamespace(job_type=JobType.TTS.value, engine="tts", preset_voice="ကိုသီဟ")

    assert _job_display_names(gem_job, is_recap=False, is_tts=True) == ("ကိုသီဟ", "Gemini")
    assert _job_display_names(edge_job, is_recap=False, is_tts=True) == ("ကိုသီဟ", "Edge")
    assert _job_display_names(plain_job, is_recap=False, is_tts=True)[0] == "ကိုသီဟ"


def test_a5_admin_job_chip_derivation_never_puts_voxcpm_on_tts():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const adminSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "admin.js"))}, "utf8");
const start = adminSrc.indexOf("function deriveAdminJobChips(");
const end = adminSrc.indexOf("function renderAdminJobsData(", start);
const labels = {{
  adm_badge_recap: "🎬 RECAP",
  job_badge_tts: "🎧 TTS",
  adm_opt_engine_voxcpm: "☁️ VoxCPM AI",
}};
const ctx = {{ window: {{}}, t: (k) => labels[k] || k }};
vm.runInNewContext(adminSrc.slice(start, end), ctx);

const ttsGemini = ctx.deriveAdminJobChips({{
  id: "f69c72dd",
  job_type: "TTS",
  engine: "gemini",
  engine_display: "Gemini",
  voice_display: "ကိုသီဟ",
}});
const ttsEdge = ctx.deriveAdminJobChips({{
  id: "e1122334",
  job_type: "TTS",
  engine: "edge_tts",
  engine_display: "Edge",
  voice_display: "မနီလာ",
}});
const ttsBare = ctx.deriveAdminJobChips({{
  id: "b9988776",
  job_type: "TTS",
  engine: "tts",
  engine_display: "tts",
  preset_voice: "ကိုသီဟ",
}});
const voiceClone = ctx.deriveAdminJobChips({{
  id: "vc123456",
  job_type: "VOICE_CLONE",
  engine: "voxcpm",
  preset_voice: "ကိုမင်း",
}});
const recapJob = ctx.deriveAdminJobChips({{
  id: "rc_778899",
  job_type: "RECAP",
  engine: "recap",
  voice_display: "ကိုသီဟ",
}});
console.log(JSON.stringify({{ ttsGemini, ttsEdge, ttsBare, voiceClone, recapJob }}));
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
    out = json.loads(res.stdout.strip())

    gem_labels = [c["label"] for c in out["ttsGemini"]["chips"]]
    assert gem_labels == ["🎧 TTS", "Gemini", "ကိုသီဟ"]
    assert all("VoxCPM" not in lbl for lbl in gem_labels)

    edge_labels = [c["label"] for c in out["ttsEdge"]["chips"]]
    assert edge_labels == ["🎧 TTS", "Edge", "မနီလာ"]
    assert all("VoxCPM" not in lbl for lbl in edge_labels)

    bare_labels = [c["label"] for c in out["ttsBare"]["chips"]]
    assert bare_labels == ["🎧 TTS", "ကိုသီဟ"]
    assert all("VoxCPM" not in lbl and lbl != "tts" for lbl in bare_labels)

    assert [c["label"] for c in out["voiceClone"]["chips"]] == ["☁️ VoxCPM AI", "ကိုမင်း"]
    assert [c["label"] for c in out["recapJob"]["chips"]] == ["🎬 RECAP", "ကိုသီဟ"]


def test_a1_a6_a7_a8_dom_and_source_contracts():
    jobs_html = INDEX_HTML.split('id="adm-screen-jobs"', 1)[1].split('id="adm-screen-users"', 1)[0]
    assert 'id="adm-jobs-status-sel"' in jobs_html
    assert 'id="adm-hist-timeframe-sel"' in jobs_html
    assert 'id="adm-jobs-status-filters"' not in jobs_html
    assert 'id="adm-hist-timeframe-chips"' not in jobs_html

    pay_html = INDEX_HTML.split('id="payment-box"', 1)[1].split('id="slip-pay-ref"', 1)[0]
    assert '<div class="pay-title">💳 KBZPay (KPay)</div>' in pay_html
    assert '<div class="pay-title">💳 WavePay</div>' in pay_html

    assert 'class="header-more-item" id="btn-lite-toggle"' in INDEX_HTML
    assert "initLitePerformanceMode();" in APP_JS
    for key in ("header_more_lite", "lite_toggle_title", "btn_lite_aria", "lite_mode_on", "lite_mode_off"):
        assert f"{key}:" in I18N_JS

    assert 'class="btn secondary-btn adm-deliv-btn"' in ADMIN_JS

    for needle in (
        "#tab-history .hub-filter-chip.active",
        "html.lite[data-theme] body #tab-history .hub-filter-chip.active",
        "html[data-theme] body #tab-recap #recap-result-box #btn-recap-dl-video",
        "#recap-result-box .dl-sub-buttons",
        'html.lite[data-theme="dark"] body #tab-home #home-hero-card',
        'html.lite[data-theme="light"] body #tab-home #home-hero-card',
    ):
        assert needle in MONOLITH_SRC_CSS
    for needle in (
        "#tab-history .hub-filter-chip.active",
        "#btn-recap-dl-video",
        "#recap-result-box .dl-sub-buttons",
        "html.lite[data-theme=dark] body #tab-home #home-hero-card",
        "html.lite[data-theme=light] body #tab-home #home-hero-card",
    ):
        assert needle in MONOLITH_CSS


def test_a1_option1_timeframe_lock_and_restore_node_vm():
    script = f"""
const fs = require("fs");
const vm = require("vm");
const adminSrc = fs.readFileSync({json.dumps(str(STATIC / "js" / "admin.js"))}, "utf8");
const start = adminSrc.indexOf("const admJobsFilter = {{");
const end = adminSrc.indexOf("function deriveAdminJobChips(", start);
const makeOpt = (v, t) => ({{ value: v, textContent: t, innerText: t }});
const selStatus = {{
  value: "active",
  options: [makeOpt("active", "Active"), makeOpt("SUCCESS", "Succeeded"), makeOpt("FAILED", "Failed"), makeOpt("all", "All")],
}};
const selTf = {{
  value: "24h",
  disabled: false,
  attrs: {{}},
  classes: new Set(),
  setAttribute(k, v) {{ this.attrs[k] = v; }},
  classList: {{ toggle(c, on) {{ if (on) selTf.classes.add(c); else selTf.classes.delete(c); }} }},
}};
const selType = {{ value: "all" }};
const ctx = {{
  window: {{}},
  t: (k) => k,
  _admJobsCounts: {{ active: 2, success: 5, failed: 1, total: 8 }},
  loadAdminJobs: () => {{}},
  document: {{
    getElementById: (id) => (
      id === "adm-jobs-status-sel" ? selStatus :
      id === "adm-hist-timeframe-sel" ? selTf :
      id === "adm-hist-type-sel" ? selType : null
    ),
  }},
}};
vm.runInNewContext(adminSrc.slice(start, end), ctx);

ctx.setAdminJobsStatus("active");
const activeSnap = {{ tfVal: selTf.value, tfDisabled: selTf.disabled, activeOpt: selStatus.options[0].textContent }};
ctx.setAdminJobsStatus("SUCCESS");
const successSnap = {{ tfVal: selTf.value, tfDisabled: selTf.disabled }};
ctx.setAdminHistFilter("timeframe", "7d");
ctx.setAdminJobsStatus("active");
const relockSnap = {{ tfVal: selTf.value, tfDisabled: selTf.disabled }};
ctx.setAdminJobsStatus("all");
const restoredSnap = {{ tfVal: selTf.value, tfDisabled: selTf.disabled }};
console.log(JSON.stringify({{ activeSnap, successSnap, relockSnap, restoredSnap }}));
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
    out = json.loads(res.stdout.strip())
    assert out["activeSnap"] == {"tfVal": "all", "tfDisabled": True, "activeOpt": "adm_jobs_filter_active · 2"}
    assert out["successSnap"] == {"tfVal": "24h", "tfDisabled": False}
    assert out["relockSnap"] == {"tfVal": "all", "tfDisabled": True}
    assert out["restoredSnap"] == {"tfVal": "7d", "tfDisabled": False}
