# #1854 Learning (Career Ledger) screenshots

Before and after captures for the Learning (`SkillGapHeatmap`) screen redesign (#1854), built on top of the merged Career Ledger design system (#1808 / PR #1829) and aligned with the Dashboard (#1839) and Profile (#1851) layouts. All data is sanitized fictional fixture data (`Morgan Example`, `morgan@example.invalid`). No real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline captures from `2d933329d70057c9fcc43e17e81668d6d2da4170` (`H:\DEV\MJobs-campaign\design\screens\1854\before`), copied unchanged apart from 256-colour PNG compression.
- **After (`after/`):** built from this branch's `apps/web/dist`, served by an isolated FastAPI app on loopback against a temporary copy of the fictional SQLite fixture DB (`MJOBS_OPERATION_MODE=FIXTURE`, `MJOBS_EXTERNAL_SUBMISSIONS_ENABLED=0`). Every non-loopback network request was aborted.

## Key improvements

- Removed the two tall tinted boxes (`How to read this heatmap` and `Optional learning plan`) that filled the entire desktop viewport above the heatmap data.
- Placed `Optional learning plan` (`aria-label="AI learning plan"`) in a slim ruled action bar with a single primary `Generate learning plan` button, keeping skill rows (`Python`) visible above the fold at `1440×900`.
- Converted `How to read this heatmap` into a bounded collapsible `<details>` disclosure in the `LedgerSection` header action slot so the full methodology and unknown-data explanation remain accessible without burying data.
- Replaced stacked `.panel`/`.fact` boxes and vertical 8-item `<dl>` stacks with ruled skill rows, accessible `<meter>` bars with tabular `X / Y` ratios on the shared scored-job scale, `StatusChip` indicators (`Works without AI`, `Evidence on file`, `N gap(s)`), and a compact 4-column metric matrix.
- Adopted `SkeletonRows` (loading), `ErrorState` (recoverable error with `Retry`), and `EmptyState` (no profile, no scored jobs, and no recurring skills) inside the named `Skill gap heatmap` region.
- Content desktop height dropped from **4,468px** to **1,503px** (**66.4% reduction**) with zero horizontal overflow at `1440×900` and `390×844` and `0` legacy `.panel` containers.
- Verified keyboard navigation: `Skip to main content` is the first Tab stop and focuses `<main>`; Enter opens both `How to read this heatmap` and `View 8 jobs behind this skill`.
- Preserved all existing API contracts, profile-version binding, abort guards, and manual-review-only / external-submission-OFF boundaries.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `light-desktop`, `dark-desktop`, `light-mobile`, `dark-mobile` | Initial view with `First-run setup` expanded (default behavior preserved). |
| `before/`, `after/` | `content-light-desktop`, `fullpage-light-desktop` | Main Learning view after dismissing setup (`Set up later`). |
| `after/` | `content-dark-desktop`, `content-light-mobile`, `content-dark-mobile`, `guide-open-light-desktop` | Additional dark/mobile content views and expanded guide + evidence disclosure state. |
| `before/`, `after/` | `no-profile-light-desktop` | No-profile state (`after/` captured with setup dismissed to show `EmptyState`). |

Viewports: desktop `1440×900`, mobile `390×844`, device scale 1, headless Chrome. Images are median-cut 256-colour PNGs to keep repository size small.

_Cross-cutting shell note (outside #1854 scope): the no-profile view still displays the unscoped `Jobs 8` badge in the shared navigation rail; no edits were made to `navigation.tsx`, `style.css`, or `ui/components.tsx`._
