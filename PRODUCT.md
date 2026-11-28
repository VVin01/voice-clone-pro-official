# Product — Voice Clone Pro

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

- **Primary users:** Myanmar (Burmese) users on mobile phones opening the Telegram Mini App inside Telegram WebView to clone voices, generate TTS audio, create AI video recaps, download media, manage VIP plans, and review job history.
- **Secondary user (Owner-only):** Single owner using the built-in Admin console (`#tab-admin`) to manage users, payment slips, pricing/settings, and operations.

## Product Purpose

Voice Clone Pro is the Telegram Mini App companion for the Burmese AI Voice Clone and Video Recap Telegram bot. It lets Burmese mobile users clone voices from reference audio, synthesize speech, and produce narrated video recaps cleanly on small mobile screens, while giving the owner a single-operator admin console in the same app.

## Operating Context

- **Runtime environment:** Telegram Mini App running inside Telegram WebView (primarily mobile phones, supporting light/dark themes, safe-area insets, and lite mode).
- **Frontend stack:** Vanilla HTML, CSS, and JavaScript with no frontend framework (`app/webapp/static/index.html`, `app/webapp/static/css/style.css`, `app/webapp/static/js/app.js`, `admin.js`, `i18n.js`), served by the FastAPI web server.
- **Core user surfaces:** Home (`#tab-home`), Voice Clone (`#tab-voice`), TTS (`#tab-tts`), Video Recap (`#tab-recap`), Recap Job (`#tab-recap-job`), Downloader (`#tab-downloader`), VIP (`#tab-vip`), History (`#tab-history`), Profile (`#tab-profile`), and owner-only Admin (`#tab-admin`).

## Capabilities and Constraints

- **UI language:** Burmese (`my`) is the primary UI language.
- **Single-language headings:** Never mix Burmese and English within a single heading — one language per heading.
- **CSS append-only rule:** `app/webapp/static/css/style.css` is strictly append-only. Add new rules at the end of the file; never rewrite existing rules.
- **Large-file preservation:** `app/webapp/static/index.html`, `app/webapp/static/js/app.js`, and `app/webapp/static/css/style.css` must not be split or rewritten casually.
- **Dynamic pricing:** Prices render from database `PricingPlan` rows and must never be hardcoded in UI markup or scripts.
- **No framework / no extra runtime deps:** Keep the frontend pure vanilla HTML/CSS/JS; dev tooling stays out of the production Docker image.

## Brand Commitments

- **Product name:** Voice Clone Pro.
- **Typography (binding):** `Noto Sans Myanmar` / `Padauk` for Burmese legibility.
- **Layout & density rules (binding):**
  - One control per full-width row — never pair controls into half-width columns.
  - Full Burmese labels must remain completely visible (no clipped or cramped labels).
  - Compact layout without feeling cramped or crowded.
  - Progressive disclosure: reveal detailed options or secondary information only when requested.

## Evidence on Hand

- **Brand logo:** `app/webapp/static/img/brand-logo.svg`
- **Bundled Myanmar fonts:** `app/webapp/static/fonts/NotoSansMyanmar-Bold.ttf`, `app/webapp/static/fonts/Padauk-Bold.ttf`, `app/webapp/static/fonts/NotoSerifMyanmar-Bold.ttf`, `app/webapp/static/fonts/Pyidaungsu-Bold.ttf`
- **Audio previews & references:** `app/webapp/static/audio/`
- **Incumbent visual implementation:** Existing live Mini App markup and theme in `app/webapp/static/` (not yet extracted into `DESIGN.md`).

## Product Principles

1. **Full-width clarity for Burmese mobile screens:** Every interactive control gets its own full-width row so Burmese labels read completely without wrapping awkwardly or truncating.
2. **Compact yet breathable:** Keep vertical space efficient for mobile Telegram WebView while preserving enough spacing so screens never feel cramped.
3. **Details on demand:** Show essential actions first and hide secondary settings or technical details behind progressive disclosure until the user asks for them.
4. **Pure single-language headings:** Keep every heading strictly in one language (Burmese primary) so navigation and hierarchy scan cleanly.
5. **Preserve stability in existing assets:** Extend `style.css` strictly by appending and avoid destructive rewrites of the monolithic frontend files.

## Accessibility & Inclusion

- Designed for Burmese-script rendering (`Noto Sans Myanmar` / `Padauk`) on mobile Telegram WebView screens, prioritizing full label readability, clear touch rows, and `prefers-reduced-motion` / lite-mode support.
