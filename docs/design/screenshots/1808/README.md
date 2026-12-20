# #1808 Career Ledger design system screenshots

A compact set of before and after captures for the shared design system in PR #1829. All data is fictional. No real resume, job application, account, token or personal data appears in any image.

## Sources

- **Before** (`before/`): built from `a498343fc`, which was `origin/main` when the branch started. The images were captured on 2026-12-20 for the design archive and copied here unchanged apart from compression.
- **After** (`after/`): built from commit `20876e95d`, the last commit that changes rendering on this branch. Later commits add only this folder and documentation.
- **Reference page** (`design-system/`): `apps/web/design-system.html` at the same commit, served by the Vite dev server on `http://127.0.0.1:18821/`. This page exists only after the change, so it has no before image.

## How the app screens were captured

- An isolated FastAPI app on `http://127.0.0.1:18812/` served the built `apps/web/dist`, with a separate fixture SQLite database and the loopback mock job source. Port 18801 and personal data were not used.
- The fixture is the fictional profile "Morgan Example" with synthetic jobs (Northstar Metrics, Cedar Labs and others), applications, stories and contacts.
- The browser blocked every request that was not to a loopback address.
- Headless Chrome, device scale 1. Desktop is 1440×900 and mobile is 390×844.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `dashboard-{light,dark}-{desktop,mobile}`, `jobs-light-desktop`, `jobs-empty-desktop`, `jobs-detail-mobile`, `settings-light-desktop` | Comparable pairs. The change is the shared shell: the rail, top bar, persistent safety flag, mobile bottom bar and the empty state. Screen content is unchanged, because screen restyles are tracked separately (#1839 to #1856). |
| `after/` only | `more-sheet-open-mobile`, `skip-link-focus-desktop` | New states. The capture checked that the skip link is the first tab stop and that it moves focus to `<main>`. |
| `design-system/` | `overview-{light,dark}-desktop`, `overview-light-mobile`, `controls-{light,dark}-desktop`, `records-light-desktop`, `records-dark-mobile`, `states-{light,dark}-{desktop,mobile}`, `dialog-dark-desktop`, `dialog-light-mobile` | Tokens, buttons, inputs (hint, error and disabled), records and chips, list and detail, the empty, loading and error states, and the dialog, which becomes a bottom sheet on mobile. |

The images are 256-colour PNGs (median cut, no dithering) to keep this folder under 1 MB.
