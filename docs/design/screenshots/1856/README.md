# #1856 Activity (Career Ledger) screenshots

Before and after captures for the Activity screen redesign (#1856), built on top of the merged Career Ledger design system (#1808 / PR #1829) and aligned with Dashboard (#1839) and Profile (#1851). All data is sanitized fictional fixture data (`Morgan Example`, `morgan@example.invalid`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1856\before`), copied unchanged.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated FastAPI app on loopback against a temporary fictional SQLite fixture DB (`MJOBS_OPERATION_MODE=FIXTURE`, `MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). Every non-loopback network request was aborted.

## Key improvements

- Reordered Activity by user value: **History** (`Audit history`, `Search history`, `Company discovery activity` & `Company discovery queue`) sits above the fold, followed by **Operations** (`Saved operation progress` + `Recorded operations` + `Dead-letter queue`) and **System & retention** (`Service health` + `Worker health`, `Transient data retention` + `Retention settings`).
- Eliminated the nested `.panel`-inside-`.panel` box, duplicate `Background operations` H2 heading, duplicate `id="dashboard"`, and contradictory `"Saved operations were recovered..."` copy on empty operation lists.
- Replaced 13 stacked `.panel` boxes and 21 mixed-style buttons with ruled Career Ledger sections (`activity-screen.css`, zero raw hex/rgb/hsl colors), a single prominent `Refresh activity` action in `PageHeader`, a 5-column summary scope strip, and quiet jump navigation (`History`, `Operations`, `System & retention`).
- Preserved the safe-projection privacy boundary: `Recorded operations` renders as a sibling section outside `Saved operation progress` so raw `op.error` fields never leak into the safe-projection region.
- Upgraded loading, empty, and error states to `SkeletonRows`, `EmptyState`, and `ErrorState` styling (including the two live fixture-mode Retention error alerts).
- Desktop content height dropped from **5,954px** to **2,907px** (**51.2% reduction**) with **0** legacy `.panel` containers, **0** console errors, **0** external requests, and **zero horizontal overflow** at `1440×900` and `390×844`.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `content-light-desktop`, `fullpage-light-desktop` | Main Activity view after dismissing setup (`Set up later`). |
| `after/` | `content-dark-desktop`, `content-light-mobile`, `content-dark-mobile`, `operations-light-desktop` | Additional dark/mobile content views and the live active operation + dead-letter state. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs to keep repository size small.
