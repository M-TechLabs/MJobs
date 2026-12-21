# #1844 Documents (Career Ledger) screenshots

Before and after captures for the Documents screen redesign (#1844), built on top of the merged Career Ledger design system (#1808 / PR #1829) and consistent with the Dashboard redesign (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `Harborlight Systems`, `Juniper & Co`, `Example Systems Inc.`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1844\before`), copied unchanged apart from 256-colour PNG compression.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated FastAPI app on `http://127.0.0.1:18824/` against a temporary copy of the fictional SQLite fixture DB (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). Every non-loopback network request was blocked.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `content-light-desktop`, `no-profile-light-desktop` | Main Documents view after dismissing setup (`Set up later`), and no-profile empty state. |
| `after/` | `content-dark-desktop`, `content-light-mobile`, `content-dark-mobile`, `archive-light-desktop` | Dark desktop and mobile content views plus a close-up of the ruled Document archive with the `All` / `Active` / `Archived` filter control. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs to keep the folder compact.

## Measured improvements (content view, desktop 1440×900)

- Scroll height: `7054px` → `4548px` (`-35.5%`).
- Legacy `.panel` / `.alert` elements inside `#documents`: `5` → `0`.
- Horizontal overflow: none at `1440px` desktop or `390px` mobile.
- Unnamed buttons / unlabeled controls: `0` / `0`.
- Skip link (`Skip to main content`): present.
- Primary `Upload document` header action focuses the `Document type` control cleanly.
