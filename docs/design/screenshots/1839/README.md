# #1839 Dashboard (Career Ledger) screenshots

Before and after captures for the Dashboard screen redesign (#1839), built on top of the merged Career Ledger design system (#1808 / PR #1829). All data is sanitized fictional fixture data (`Morgan Example`, `Northstar Metrics`, `Cedar Labs`, `Example Systems Inc.`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1839\before`), copied unchanged apart from 256-colour PNG compression.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated FastAPI app on `http://127.0.0.1:18819/` against a temporary copy of the fictional SQLite fixture DB (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). Every non-loopback network request was blocked.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `content-light-desktop`, `no-profile-light-desktop` | Main Dashboard view after dismissing setup (`Set up later`), and no-profile empty state. |
| `after/` | `content-dark-desktop`, `content-light-mobile`, `content-dark-mobile` | Additional dark desktop and mobile content views confirming contrast, ruled ledger layout, and zero horizontal overflow at 390×844. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs to keep the folder under 500 KB.
