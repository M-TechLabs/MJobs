# #1840 Jobs list and detail (Career Ledger) screenshots

Before and after captures for the Jobs list and detail screen redesign (#1840), built on top of the merged Career Ledger design system (#1808 / PR #1829) and Dashboard (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `Juniper & Co`, `Fieldnote Studio`, `Harborlight Systems`, `Brightline Works`, `Example Systems Inc.`, `Northstar Metrics`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170`, copied unchanged apart from 256-colour PNG compression.
- **After (`after/`):** original PR #1862 captures built from that branch's `apps/web/dist`, plus merge-refresh captures (`merged-*.png`) built from the refreshed branch on base `c27c9a306` with `apps/web/dist`, served by an isolated loopback FastAPI app on an ephemeral local port against a temporary sanitized SQLite fixture database (`operation_mode=FIXTURE`, external submissions off). Every non-loopback network request was blocked.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `content-light-desktop`, `detail-light-desktop`, `detail-dark-desktop`, `empty-light-desktop` | Main SplitView list/detail, selected job detail (light/dark), and empty search state (after includes `Clear filters` and hides disabled bulk bar). |
| `before/`, `after/` | `light-mobile`, `dark-mobile`, `detail-light-mobile` | Mobile 390×844 initial view (light/dark) and risk signals wrapping with zero horizontal overflow. |
| `after/` | `content-dark-desktop`, `detail-dark-mobile`, `filters-open-light-desktop`, `filters-sheet-light-mobile`, `no-profile-light-desktop` | Dark content/mobile detail, desktop progressive-disclosure Filters drawer, mobile Filters Dialog bottom sheet, and no-profile empty state. |
| `after/` | `merged-jobs-light-desktop`, `merged-jobs-detail-light-desktop`, `merged-jobs-secondary-tools-light-desktop`, `merged-jobs-dark-desktop`, `merged-jobs-light-mobile`, `merged-filters-sheet-light-mobile` | Merge-refresh captures on the refreshed branch: Jobs list/filters, selected detail (light/dark), Search tools and history showing the saved-searches ledger preserved from main, mobile zero-overflow view, and mobile Filters dialog. Fixtures use the fictional profile `Morgan Example` and six fictional roles plus one paused saved search. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs.
