# #1841 Applications (Career Ledger) screenshots

Before and after captures for the Applications screen redesign (#1841), built on top of the merged Career Ledger design system (#1808 / PR #1829) and consistent with the Dashboard screen (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `Example Systems Inc.`, `Juniper & Co`, `Harborlight Systems`, `Cedar Labs`, `Northstar Metrics`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1841\before`), compressed to 256-colour PNGs.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated FastAPI app on loopback (`127.0.0.1`) against a temporary copy of the fictional SQLite fixture DB (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). Non-loopback network requests were blocked.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `content-light-desktop`, `detail-light-desktop`, `detail-light-mobile` | Main Applications view after dismissing setup (`Set up later`) and selected application detail pane. |
| `after/` | `content-dark-desktop`, `content-light-mobile`, `content-dark-mobile`, `detail-dark-desktop`, `board-light-desktop`, `board-dark-desktop` | Additional dark/mobile captures plus full-width Board view confirming populated-only columns with sticky stage headers, ruled ledger rows, and zero WCAG 2.1 AA contrast failures. |

## Verification summary

- Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome.
- Desktop `scrollHeight` (content view): `6592px` baseline → `4484px` redesigned (-32%).
- WCAG 2.1 AA contrast failures across all captured light/dark desktop/mobile/board/detail views: `0`.
- Keyboard checks: `Skip to main content` link is first in tab order (`true`), `List view`/`Board view` toggle works with keyboard (`Enter`, `aria-pressed`), application row opens detail pane with keyboard (`Enter`).
- Known limitation (pre-existing, out of scope for `#1841`): in the mobile (`390×844`) selected-detail view, the full document reports `scrollWidth: 526` (`overflowX: 136px`). Origin verified via Playwright DOM measurement: the sibling `<fieldset>` rendered below `.applications-screen` containing `<ApplicationAutomationModePreference />` (`apps/web/src/application-automation-mode-preference.tsx`), specifically `section[aria-label="Application automation preference"] > p` (`scrollWidth: 508` vs `clientWidth: 354`), where the unbroken 64-character application ID lacks `overflow-wrap: anywhere`. `content-light-mobile` and `content-dark-mobile` both have `overflowX: 0`.
