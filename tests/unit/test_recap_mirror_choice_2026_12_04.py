"""Part A (2026-12-04): Unlocked Recap Mirror choice regression tests.

Verifies:
- New control `#recap-mirror-toggle` in Step 2 `#recap-fine-body` (checked by default, zero emojis,
  MY/EN `recap_mirror_choice_lbl` parity)
- `state.recapMirror` defaults to `true` (including when `undefined`), persists via prefs & snapshot,
  and drives both CSS `.mirrored` preview and `mirror_video` in composite + generate payloads
- Backend models (`RecapConfigRequest`, `RecapPreviewCompositeRequest`, `DEFAULT_USER_PREFS`) and
  FFmpeg visual filters (`core._visual_filters`) respect `mirror_video=False` vs `True`.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "webapp" / "static"
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
APP_JS = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
I18N_JS = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")


def _extract(src: str, start: str, end: str) -> str:
    i = src.index(start)
    j = src.index(end, i)
    return src[i:j]


def test_recap_mirror_control_dom_and_i18n():
    fine_start = INDEX_HTML.index('id="recap-fine-body"')
    fine_end = INDEX_HTML.index('id="recap-subtitle-group"', fine_start)
    mirror_slice = INDEX_HTML[fine_start:fine_end]

    assert 'id="recap-mirror-group"' in mirror_slice
    assert 'id="recap-mirror-row"' in mirror_slice
    assert 'for="recap-mirror-toggle"' in mirror_slice
    m_inp = re.search(r'<input[^>]*id="recap-mirror-toggle"[^>]*>', mirror_slice)
    assert m_inp is not None
    assert "checked" in m_inp.group(0)
    assert 'data-i18n="recap_mirror_choice_lbl"' in mirror_slice

    # Old retired button ID stays gone
    assert 'id="btn-toggle-mirror"' not in INDEX_HTML

    assert 'recap_mirror_choice_lbl: "ဗီဒီယို ဘယ်ညာ ပြောင်းရန်"' in I18N_JS
    assert 'recap_mirror_choice_lbl: "Mirror video"' in I18N_JS


def test_recap_mirror_client_default_toggle_and_payload_vm():
    locked_block = _extract(APP_JS, 'const RECAP_LOCKED_FILL = "blur";', "function collectAccountPrefs()")
    collect_fn = _extract(APP_JS, "function collectAccountPrefs()", "function applyAccountPrefs(")
    apply_fn = _extract(APP_JS, "function applyAccountPrefs(", "async function loadAccountPrefs()")
    composite_fn = _extract(APP_JS, "function recapCompositePayload()", "function scheduleRecapCompositeRefresh()")
    build_fn = _extract(APP_JS, "function buildRecapConfig(url)", "async function handleStartRecap()")

    # Extract change listener attached to #recap-mirror-toggle
    toggle_start = APP_JS.index('const mirrorToggleEl = document.getElementById("recap-mirror-toggle");')
    toggle_end = APP_JS.index('const ddAutoDetectEl = document.getElementById("recap-blur-autodetect-toggle");', toggle_start)
    toggle_wiring = APP_JS[toggle_start:toggle_end]

    # Extract visual preview line for .mirrored class
    canvas_start = APP_JS.index("const fillMode = RECAP_LOCKED_FILL;")
    canvas_end = APP_JS.index("// 3. Keep thumbnail on Canvas", canvas_start)
    canvas_block = APP_JS[canvas_start:canvas_end]

    node_script = f"""
const vm = require('vm');
const listeners = {{}};
const els = {{
    'recap-mirror-toggle': {{
        checked: true,
        addEventListener: (ev, fn) => {{ listeners['mirror_' + ev] = fn; }},
    }},
    'canvas-bg-mockup': {{ className: '' }},
    'slider-blur-y': {{ value: '85' }},
    'slider-blur-h': {{ value: '7' }},
    'slider-blur-x': {{ value: '4' }},
    'slider-blur-w': {{ value: '92' }},
    'slider-blur-strength': {{ value: '18' }},
    'slider-sub-y': {{ value: '5' }},
    'slider-sub-x': {{ value: '50' }},
    'slider-sub-w': {{ value: '92' }},
    'recap-script-review-toggle': {{ checked: false }},
    'recap-split-toggle': {{ checked: false }},
}};

const st = {{
    user: {{ is_admin: true, is_vip: true }},
    recapRatio: '9:16',
    recapSpeed: '+12%',
    recapBlurSubs: true,
    recapBlurBoxes: [],
    recapBurnSubs: true,
    recapSubPosBand: 'bottom',
    recapSubStyle: 'yellow',
    recapFontSize: 16,
    recapSubFont: 'padauk',
    recapLines: 1,
    recapLogo: true,
    recapLogoPos: 'top-right',
    recapLogoScale: 0.16,
    recapLogoOpacity: 0.70,
    recapSubRenderMode: 'timeline',
    recapSubEffect: 'none',
    recapEmbedSoftSubs: true,
    recapRenderQuality: 'standard',
    recapTtsEngine: 'voxcpm',
    recapVerifiedSourceUrl: 'https://example.com/v.mp4',
    recapSplitMinutes: 3,
}};

let compositeRefreshCalls = 0;
let settingsSaveCalls = 0;
let recapCompositeHash = 'abc';

const ctx = {{
    window: {{}},
    state: st,
    localStorage: {{ getItem: () => null, setItem: () => {{}} }},
    canUseRecapRenderQuality: () => true,
    normalizeEdgeVoiceKey: (v) => String(v || 'thiha'),
    recapCompositeSourceUrl: () => st.recapVerifiedSourceUrl,
    ddStylePresets: {{ yellow: {{ outlineWidth: 3.0, bgOpacity: 0, textColor: '#FFD700', outlineColor: '#000000', bgColor: '#000000' }} }},
    normalizeSpeedOption: (s) => s || '+12%',
    prefsSnapshotJson: (p) => JSON.stringify(p),
    USER_PREFS_CACHE_KEY: 'vcp_user_prefs',
    userPrefsLastSavedJson: null,
    URL: {{ revokeObjectURL: () => {{}} }},
    document: {{
        getElementById: (id) => els[id] || null,
        querySelector: () => null,
        querySelectorAll: () => [],
    }},
    haptic: () => {{}},
    scheduleRecapCompositeRefresh: () => {{ compositeRefreshCalls += 1; }},
    saveRecapSettingsSoon: () => {{ settingsSaveCalls += 1; }},
    applyStudioTheme: () => {{}},
    setLanguage: () => {{}},
}};

const code = [
    "let recapCompositeHash = 'abc';",
    "function updateCanvasMockupVisuals() {{ const canvas = document.getElementById('canvas-bg-mockup');\\n" + {json.dumps(canvas_block)} + "\\n}}",
    {json.dumps(locked_block)},
    {json.dumps(collect_fn)},
    {json.dumps(apply_fn)},
    {json.dumps(composite_fn)},
    {json.dumps(build_fn)},
    {json.dumps(toggle_wiring)},
].join("\\n");
vm.runInNewContext(code, ctx);

// 1. Fresh user / undefined state defaults mirror=true across state, canvas, prefs, composite, submit
ctx.syncLockedRecapDefaultsToState();
ctx.updateCanvasMockupVisuals();
const fresh = {{
    recapMirror: st.recapMirror,
    canvasClass: els['canvas-bg-mockup'].className,
    prefsMirror: ctx.collectAccountPrefs().recapMirror,
    compositeMirror: ctx.recapCompositePayload().mirror_video,
    submitMirror: ctx.buildRecapConfig('https://example.com/v.mp4').mirror_video,
}};

// 2. Toggle OFF
els['recap-mirror-toggle'].checked = false;
listeners['mirror_change']();
ctx.syncLockedRecapDefaultsToState();
const offState = {{
    recapMirror: st.recapMirror,
    canvasClass: els['canvas-bg-mockup'].className,
    prefsMirror: ctx.collectAccountPrefs().recapMirror,
    compositeMirror: ctx.recapCompositePayload().mirror_video,
    submitMirror: ctx.buildRecapConfig('https://example.com/v.mp4').mirror_video,
    compositeRefreshCalls,
    settingsSaveCalls,
}};

// 3. Apply saved prefs (true then false) & toggle back ON
ctx.applyAccountPrefs({{ recapMirror: false }});
ctx.syncLockedRecapDefaultsToState();
const afterApplyFalse = st.recapMirror;

els['recap-mirror-toggle'].checked = true;
listeners['mirror_change']();
const onState = {{
    recapMirror: st.recapMirror,
    canvasClass: els['canvas-bg-mockup'].className,
    submitMirror: ctx.buildRecapConfig('https://example.com/v.mp4').mirror_video,
}};

console.log(JSON.stringify({{ fresh, offState, afterApplyFalse, onState }}));
"""
    proc = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip())

    assert out["fresh"]["recapMirror"] is True
    assert "mirrored" in out["fresh"]["canvasClass"].split()
    assert out["fresh"]["prefsMirror"] is True
    assert out["fresh"]["compositeMirror"] is True
    assert out["fresh"]["submitMirror"] is True

    assert out["offState"]["recapMirror"] is False
    assert "mirrored" not in out["offState"]["canvasClass"].split()
    assert out["offState"]["prefsMirror"] is False
    assert out["offState"]["compositeMirror"] is False
    assert out["offState"]["submitMirror"] is False
    assert out["offState"]["compositeRefreshCalls"] >= 1
    assert out["offState"]["settingsSaveCalls"] >= 1

    assert out["afterApplyFalse"] is False

    assert out["onState"]["recapMirror"] is True
    assert "mirrored" in out["onState"]["canvasClass"].split()
    assert out["onState"]["submitMirror"] is True


def test_recap_mirror_backend_defaults_and_visual_filters():
    from app.services.recap_engine import core
    from app.webapp import api as api_mod

    assert api_mod.DEFAULT_USER_PREFS["recapMirror"] is True
    assert "recapMirror" in api_mod.USER_PREF_BOOLS

    # Default models default to mirror_video=True
    cfg_def = api_mod.RecapConfigRequest(url="https://example.com/v.mp4")
    pv_def = api_mod.RecapPreviewCompositeRequest()
    assert cfg_def.mirror_video is True
    assert pv_def.mirror_video is True

    # Explicit mirror_video=False is honored (never overridden)
    cfg_off = api_mod.RecapConfigRequest(url="https://example.com/v.mp4", mirror_video=False)
    pv_off = api_mod.RecapPreviewCompositeRequest(mirror_video=False)
    assert cfg_off.mirror_video is False
    assert pv_off.mirror_video is False

    # _visual_filters builds hflip iff mirror_video=True
    vf_on, _ = core._visual_filters(mirror_video=True, zoom_factor=1.1)
    vf_off, _ = core._visual_filters(mirror_video=False, zoom_factor=1.1)
    assert "hflip" in vf_on
    assert "hflip" not in vf_off
