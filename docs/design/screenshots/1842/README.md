# #1842 Settings and AI Settings (Career Ledger) screenshots

Before and after captures for the Settings and AI Settings screen redesign (#1842), built on top of the merged Career Ledger design system (#1808 / PR #1829) and consistent with Dashboard (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `morgan@example.invalid`). No real resume, job application, account, token, credential, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1842\before`), copied unchanged apart from 256-colour PNG compression.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated loopback-only FastAPI app against a temporary copy of the fictional SQLite fixture DB (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). All non-loopback network requests were blocked. Full-resolution copies are stored under `H:\DEV\MJobs-campaign\design\screenshots\1842\`.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `ai-settings-light-desktop`, `ai-settings-dark-desktop`, `ai-settings-light-mobile`, `ai-settings-dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `ai-settings-content-light-desktop` | Main AI Settings view after dismissing setup (`Set up later`). |
| `before/` | `settings-light-desktop` | Baseline Settings alias view (identical body to AI Settings). |
| `after/` | `ai-settings-content-dark-desktop`, `ai-settings-fullpage-light-desktop`, `ai-settings-content-light-mobile`, `ai-settings-content-dark-mobile`, `settings-content-light-desktop`, `no-profile-light-desktop` | Dark desktop, full-page scroll view, mobile content views (390×844, zero horizontal overflow), contextual Settings view with `Profile & backups`, and no-profile `EmptyState`. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs.
