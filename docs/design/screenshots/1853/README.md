# Contacts (#1853) — Career Ledger screenshots

All captures use sanitized fictional fixture data only (`Morgan Example` / `morgan@example.invalid`, `Riley Sample`, `Casey Demo`, `Jordan Example`, `Alex Placeholder` / `alex@example.invalid`) served from an isolated loopback FastAPI + SQLite fixture instance (`http://127.0.0.1:<ephemeral>`). No real applicant data, credentials, or external provider requests are included.

## Before (`2d933329d70057c9fcc43e17e81668d6d2da4170`)

- `before/light-desktop.png` — 1440×900 light initial load
- `before/dark-desktop.png` — 1440×900 dark initial load
- `before/content-light-desktop.png` — 1440×900 light after dismissing setup (expanded add form hides saved contacts)
- `before/fullpage-light-desktop.png` — 1440×900 light full page (`scrollHeight=5743px`, 30 buttons, 32 inputs)
- `before/light-mobile.png` — 390×844 light mobile
- `before/dark-mobile.png` — 390×844 dark mobile

## After (this PR)

- `after/light-desktop.png` — 1440×900 light initial load
- `after/dark-desktop.png` — 1440×900 dark initial load
- `after/content-light-desktop.png` — 1440×900 light after collapsing setup (`scrollHeight=2003px`, 11 visible buttons, 6 visible inputs, 0 horizontal overflow)
- `after/content-dark-desktop.png` — 1440×900 dark after collapsing setup
- `after/dialog-light-desktop.png` — 1440×900 light `Add professional contact` `Dialog` with two-column `Field` grid
- `after/empty-light-desktop.png` — 1440×900 light empty profile state (`EmptyState`)
- `after/fullpage-light-desktop.png` — 1440×900 light full page including saved contacts `SplitView`, linked records, interaction history, and evidence-bound contact proposals
- `after/light-mobile.png` — 390×844 light mobile initial load
- `after/dark-mobile.png` — 390×844 dark mobile initial load
- `after/content-light-mobile.png` — 390×844 light mobile after collapsing setup
- `after/content-dark-mobile.png` — 390×844 dark mobile after collapsing setup

## Key improvements

- **Height & noise reduction:** Desktop `scrollHeight` dropped from `5743px` to `2003px` (-65%); visible buttons dropped from 30 to 11; visible inputs dropped from 32 to 6.
- **Saved contacts above the fold:** Compact `RecordTable` + `SplitView` shows all saved contacts and the active contact detail immediately; creation/editing moved into shared `Dialog` with pixel-aligned two-column `Field` grid and inline validation.
- **Shared primitives & zero raw colors:** `professional-contacts.css` uses semantic design tokens from `style.css` only (no raw hex/rgb/rgba).
- **Accessibility:** Skip link present, keyboard navigation (`ArrowDown`/`ArrowUp`/`Home`/`End`) across contact rows, `Dialog` Escape close + focus return verified, `SkeletonRows` / `EmptyState` / `ErrorState` roles wired, and zero horizontal overflow on desktop (1440px) and mobile (390px).
- **Safety:** Review-only and local-only; external submission stays OFF; safe HTTP/HTTPS URL checks preserved; no API contract changes.
