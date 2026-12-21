# #1847 Saved Searches (Career Ledger) screenshots

Before and after captures for the Saved Searches screen redesign (#1847), built on top of the merged Career Ledger design system (#1808 / PR #1829) and Dashboard (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `morgan@example.invalid`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1847\before`), copied unchanged apart from 256-colour PNG compression.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated FastAPI app on `http://127.0.0.1:18827/` against a disposable copy of the fictional SQLite fixture DB (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). Every non-loopback network request was blocked.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | `#saved-searches` anchor inside Jobs. Before showed only a lone input + disabled button with zero saved searches visible; after shows the saved searches ruled ledger immediately in the viewport alongside the aligned save-current-filters form and constrained 420px `Suggested job titles` select. |
| `before/`, `after/` | `scheduled-search-profiles-light-desktop` | `Scheduled search profiles` section inside Sources. After puts the ruled saved searches table first and tucks creation/seeds/campaign policy into a calm secondary editor with collapsible disclosures. |
| `after/` | `scheduled-search-profiles-dark-desktop`, `scheduled-search-profiles-light-mobile`, `scheduled-search-profiles-editor-light-desktop` | Additional dark desktop, mobile, and expanded create/edit form captures verifying contrast, alignment, and mobile layout. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs to keep this folder compact.
