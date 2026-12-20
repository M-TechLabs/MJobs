# #1852 Career Stories (Career Ledger) screenshots

Before and after captures for the Career Stories screen redesign (#1852), built on top of the merged Career Ledger design system (#1808 / PR #1829) and aligned with Dashboard (#1839 / PR #1861). All data is sanitized fictional fixture data (`Morgan Example`, `morgan@example.invalid`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1852\before`), copied unchanged apart from 256-colour PNG compression.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated FastAPI app on `http://127.0.0.1:18842/` against a temporary copy of the fictional SQLite fixture DB (`MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). Every non-loopback network request was blocked.

## Key visual and accessibility improvements

- Removed duplicate `Career story bank` `<h2>` heading (`storyH2Count`: 2 → 1).
- Eliminated mobile horizontal overflow at `390×844` caused by unbroken `Linked fact fingerprint` hex strings (`scrollWidth`: 491px → 390px, including with all fingerprint `<details>` expanded).
- Replaced `.panel` boxes (`panels`: 3 → 0) and stacked full-width forms with a `PageHeader`, `SplitView` (`RecordTable` story list with arrow-key navigation + 2×2 STAR `Field` editor), and ruled `LedgerSection` blocks for revision history and profile section recommendations.
- Reduced desktop scroll height from 5125px to ~3000px.
- Kept legacy unstructured story revisions clean by omitting the empty 4-dash STAR grid when only `unstructuredText` is present.
- Added shared `SkeletonRows`, `ErrorState`, and `EmptyState` primitives.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `content-light-desktop`, `fullpage-light-desktop` | Main Career Stories view after dismissing setup (`Set up later`). |
| `after/` | `content-dark-desktop`, `content-light-mobile`, `content-dark-mobile` | Additional dark desktop and mobile content views confirming contrast, stacked mobile record rows, and zero horizontal overflow at `390×844`. |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs.
