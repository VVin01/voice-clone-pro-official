"""Voice Studio simplified flat picker UX (updated 2026-12-07 per owner approval).

The Voice Clone picker matches the TTS tab pattern: in Persona mode, the
always-open `#persona-picker-card` / `#curated-personas-card` renders a single
flat `<select id="voice-persona-select">` plus a single preview button
`#btn-voice-persona-preview`, with no `#voice-selected-row` summary chip, no
`#btn-change-voice` toggle, no `picker-collapsed` state, and no
`.persona-filter-row` gender chips.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP_JS = (ROOT / "app/webapp/static/js/app.js").read_text(encoding="utf-8")
I18N_JS = (ROOT / "app/webapp/static/js/i18n.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "app/webapp/static/index.html").read_text(encoding="utf-8")


def test_flat_picker_precedes_ref_audio_and_text_input():
    picker = INDEX_HTML.index('id="persona-picker-card"')
    curated = INDEX_HTML.index('id="curated-personas-card"')
    select = INDEX_HTML.index('id="voice-persona-select"')
    preview = INDEX_HTML.index('id="btn-voice-persona-preview"')
    text_input = INDEX_HTML.index('id="voice-text-input"')
    assert picker < curated < select < preview < text_input
    assert picker < INDEX_HTML.index('id="ref-audio-section"')


def test_retired_summary_row_collapse_and_gender_chips_absent():
    assert 'id="voice-selected-row"' not in INDEX_HTML
    assert 'id="voice-selected-name"' not in INDEX_HTML
    assert 'id="voice-selected-avatar"' not in INDEX_HTML
    assert 'id="btn-change-voice"' not in INDEX_HTML
    assert "picker-collapsed" not in INDEX_HTML
    assert "persona-filter-row" not in INDEX_HTML
    assert INDEX_HTML.count('id="voice-persona-select"') == 1
    assert INDEX_HTML.count('id="persona-picker-card"') == 1
    assert INDEX_HTML.count('id="curated-personas-card"') == 1


def test_custom_mode_toggles_picker_and_ref_audio_section():
    fn = APP_JS[APP_JS.index("function switchVoxCPMSubMode"):]
    fn = fn[: fn.index("\n}\n")]
    assert 'getElementById("persona-picker-card")' in fn
    assert 'getElementById("curated-personas-card")' in fn
    assert 'getElementById("ref-audio-section")' in fn
    assert 'getElementById("voice-selected-row")' not in fn


def test_existing_voice_hooks_preserved():
    for hook in (
        'id="voice-text-input"',
        'id="char-count"',
        'id="btn-generate-voice"',
        'id="voice-persona-select"',
        'id="btn-voice-persona-preview"',
        'id="curated-personas-card"',
        'id="ref-audio-section"',
        'id="btn-submode-curated"',
        'id="btn-submode-custom"',
    ):
        assert hook in INDEX_HTML, hook
    assert "function playVoicePreview(" in APP_JS
    assert "function renderCuratedVoices(" in APP_JS


def test_option_label_uses_short_persona_name():
    assert "function personaShortName(" in APP_JS
    fn = APP_JS[APP_JS.index("function formatPersonaOptionLabel("):]
    fn = fn[: fn.index("\n}\n")]
    assert "personaShortName(" in fn


def test_new_i18n_keys_have_my_en_parity():
    for key in ("voice_selected_label", "voice_change", "voice_pick_title"):
        assert I18N_JS.count(f"{key}:") == 2, key
