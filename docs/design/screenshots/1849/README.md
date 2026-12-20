# #1849 Diagnostics (Career Ledger) screenshots

Before and after captures for the Diagnostics screen redesign (#1849), built on top of the merged Career Ledger design system (#1808 / PR #1829) and matching the Dashboard screen layout (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `morgan@example.invalid`, `Northstar Careers Feed`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1849\before`), copied unchanged apart from 256-colour median-cut PNG compression.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated FastAPI app on `http://127.0.0.1:18824/` against a temporary copy of the fictional SQLite fixture DB (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). Non-loopback network requests were aborted. Populated failure captures (`populated-*`) use loopback Playwright GET route mocks with fictional operation and source failure records (`AI_PROVIDER_UNAVAILABLE`, `BROWSER_TIMEOUT`, `SOURCE_RATE_LIMITED`).

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `content-light-desktop` | Main Diagnostics view after dismissing setup (`Set up later`). Baseline shows 7 empty `.panel` cards (`scrollHeight=3691px`); after shows one ruled 7-row `RecordTable` (`scrollHeight=1254px`, 0 `.panel` cards, 0 `.empty` boxes). |
| `after/` | `content-dark-desktop`, `content-light-mobile`, `content-dark-mobile` | Dark desktop and mobile healthy workflow views confirming contrast, compact `0` + status chip pairing on mobile, and zero horizontal overflow at `390×844`. |
| `after/` | `populated-light-desktop`, `populated-dark-desktop`, `populated-light-mobile` | Populated failure state with fictional mocked records showing `Needs attention` above `Other workflows`, expandable `Inspect source` / `Inspect failure` details, top-aligned rows, and `Open Job` / `Retry` / `Dismiss` actions. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs.
