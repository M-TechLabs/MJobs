# #1850 Pipeline (Career Ledger) screenshots

Before and after captures for the Pipeline screen redesign (#1850), built on top of the merged Career Ledger design system (#1808 / PR #1829) and aligned with Dashboard (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `Cedar Labs`, `Northstar Metrics`, `Example Systems Inc.`, `Brightline Works`, `Fieldnote Studio`, `Juniper & Co`, `Harborlight Systems`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1850\before`), copied unchanged apart from 256-colour PNG compression.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated FastAPI app on loopback (`127.0.0.1`) against a temporary copy of the fictional SQLite fixture DB (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). Every non-loopback network request was blocked.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `content-light-desktop`, `fullpage-light-desktop` | Main Pipeline workbench and Application history after dismissing setup (`Set up later`). Desktop scroll height dropped from `5596px` to `2032px` (`5` ready-to-prepare rows visible above the fold vs. `1`). |
| `after/` | `content-dark-desktop`, `content-light-mobile`, `content-dark-mobile` | Dark desktop and mobile content views confirming WCAG 2.1 AA contrast (0 failures, min `5.06:1` light / `5.60:1` dark), ruled record layout, and zero horizontal overflow at `390×844`. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs for compact repository storage. Full-resolution copies are stored under `H:\DEV\MJobs-campaign\design\screenshots\1850\`.
