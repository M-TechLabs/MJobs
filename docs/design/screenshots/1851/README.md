# #1851 Profile (Career Ledger) screenshots

Before and after captures for the Profile screen redesign (#1851), built on top of the merged Career Ledger design system (#1808 / PR #1829) and aligned with the Dashboard layout (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `morgan@example.invalid`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1851\before`), copied unchanged apart from 256-colour PNG compression.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated FastAPI app on loopback against a temporary copy of the fictional SQLite fixture DB (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). Every non-loopback network request was aborted.

## Key improvements

- Daily high-value editing (`Career facts`, `Reusable application answers`, `Resume history`) moves above the fold for existing profiles; `Contact details` stays first when creating a new profile.
- Replaced 15 stacked `.panel` boxes and duplicate primary save buttons with ruled `LedgerSection`s, a compact summary scope strip, a section jump nav, and one primary `Save profile` button.
- Normalized raw identifier-derived contact labels to sentence case (`First name`, `Address line 1`, `Postal code`, `LinkedIn`, `GitHub`, `Portfolio`).
- Replaced `<select multiple>` boxes with accessible checkbox chip groups for employment types, work arrangements, and shifts.
- Grouped policy and admin utilities (`Company discovery policy`, `Sensitive answer preferences`, `Settings transfer`, `Data export`, `Google Sheets tracker sync (append-only)`, `Restore a profile backup`, and `Try the local demo` in fixture mode) into ruled, initially open `<details>` disclosures. Each remains collapsible.
- With the policy and admin disclosures open, the content desktop capture measures **9,184px**, down from **11,282px** baseline (18.6% reduction), with zero horizontal overflow at `1440×900` and `390×844` and zero raw lowercase labels.
- Preserved all `data-first-run-anchor` attributes, fact verification/approval/rejection safety flows, and review-only / external submission OFF boundaries.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `content-light-desktop`, `fullpage-light-desktop` | Main Profile view after dismissing setup (`Set up later`); the refreshed full-page after capture shows policy and admin disclosures open by default. |
| `after/` | `content-dark-desktop`, `content-light-mobile`, `content-dark-mobile`, `no-profile-light-desktop` | Additional dark/mobile content views and the new-profile (`Create profile`) state. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs to keep repository size small.
