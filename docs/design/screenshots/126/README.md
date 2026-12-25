# #126 [MJ-REQ-125] Source submission policy screenshots

Comparable before and after captures for the source policy editor added to the
Automation screen. All data is fictional; no real profile, credential, job
application, or personal data appears in any image. External submission stays
OFF.

## Sources

- **Before** (`before/`): built from `origin/main` at
  `5da895f515d39ac8ee535070b563b12401799aad` (base of the source-policy PR).
- **After** (`after/`): built from this branch's final web changes (commit SHA
  recorded on the PR; `apps/web/dist` built with `npm run build`).

## How the captures were produced

- Static production build served on loopback:
  - before: `http://127.0.0.1:18802/`
  - after: `http://127.0.0.1:18801/`
- Headless Chromium via Python Playwright; no GUI window or dialog was opened.
- Synthetic profile **Morgan Example** (`profile-1`) with deterministic mocked
  local API responses, including the default MJ-REQ-125 rows
  (`greenhouse`/`lever` autosubmit on, `workday` off, unknown fallback off) and
  `external_submission_enabled: false`. No non-loopback requests were made.
- Viewports: desktop `1280×800`, mobile `390×844`. Themes: `light` and `dark`
  (`prefers-color-scheme` matched); `deviceScaleFactor: 1`.
- Route: `Automation` tab, top of screen and (after only) the new
  **Source submission policy** section.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `*-automation-top-{light,dark}-desktop.png`, `*-automation-top-light-mobile.png` | Comparable top of the Automation screen. The after capture places the new source policy section below the existing global switches, limits, and rules. |
| `after/` | `after-source-policy-{light,dark}-desktop.png`, `after-source-policy-light-mobile.png` | New per-source policy editor: editable autofill/autosubmit rows, unknown fallback row, add/remove source controls, save/reload actions, and the visible External submission OFF state. |
