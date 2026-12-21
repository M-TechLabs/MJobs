# #1843 Review Queue (Career Ledger) screenshots

Before and after captures for the Review Queue screen redesign (#1843), built on top of the merged Career Ledger design system (#1808 / PR #1829) and aligned with the Dashboard implementation (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `Example Systems Inc.`, `Northstar Metrics`, `Cedar Labs`, `Harborlight Systems`, `Juniper & Co`, `Fieldnote Studio`, `Brightline Works`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1843\before`), copied unchanged apart from 256-colour PNG compression.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated loopback FastAPI app against a temporary copy of the fictional SQLite fixture DB (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`, `operation_mode="FIXTURE"`). Every non-loopback network request was blocked.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `content-light-desktop`, `no-profile-light-desktop` | Main Review Queue view after dismissing setup (`Set up later`), and no-profile empty state. |
| `after/` | `content-dark-desktop`, `content-light-mobile`, `content-dark-mobile` | Additional dark desktop and mobile content views confirming contrast, ruled ledger rows, horizontal 3-column daily evidence strip, and zero horizontal overflow at 390×844. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chromium. Full-resolution captures (including `fullpage-light-desktop.png` and `audit-after.json`) are stored under `H:\DEV\MJobs-campaign\design\screenshots\1843\`. Images here are median-cut 256-colour PNGs to keep the repo light.
