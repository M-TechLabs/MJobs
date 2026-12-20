# #1840 Jobs list and detail (Career Ledger) screenshots

Before and after captures for the Jobs list and detail screen redesign (#1840), built on top of the merged Career Ledger design system (#1808 / PR #1829) and Dashboard (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `Juniper & Co`, `Harborlight Systems`, `Brightline Works`, `Example Systems Inc.`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1840\before`), copied unchanged apart from 256-colour PNG compression.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated FastAPI app on `http://127.0.0.1:18820/` against a temporary copy of the fictional SQLite fixture DB (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). Every non-loopback network request was blocked.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `content-light-desktop`, `detail-light-desktop`, `detail-dark-desktop`, `empty-light-desktop` | Main SplitView list/detail, selected job detail (light/dark), and empty search state (after includes `Clear filters` and hides disabled bulk bar). |
| `before/`, `after/` | `light-mobile`, `dark-mobile`, `detail-light-mobile` | Mobile 390×844 initial view (light/dark) and risk signals wrapping with zero horizontal overflow. |
| `after/` | `content-dark-desktop`, `detail-dark-mobile`, `filters-open-light-desktop`, `filters-sheet-light-mobile`, `no-profile-light-desktop` | Dark content/mobile detail, desktop progressive-disclosure Filters drawer, mobile Filters Dialog bottom sheet, and no-profile empty state. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs.
