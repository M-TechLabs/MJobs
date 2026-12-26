# UI/UX item 67 — Pipeline stage workbench captures

Before and after captures for the Pipeline stage workbench presentation slice.
All data is sanitized fictional fixture data (`Morgan Example`, `Cedar Labs`,
`Brightline Works`, `Fieldnote Studio`, `Example Systems Inc.`,
`Northstar Metrics`, `Harborlight Systems`). No real resume, application,
account, token, or personal data appears in any image.

## Sources

- **Before (`before/`):** baseline working tree at `02cfbbf46`, built to
  `apps/web/dist` without presentation edits.
- **After (`after/`):** refreshed `apps/web/src/pipeline-workbench.tsx` and
  pipeline-scoped `apps/web/src/style.css` presentation in this worktree, built
  to `apps/web/dist`.
- **Fixture:** isolated temporary SQLite store seeded with the synthetic
  `fixture` profile, six synthetic jobs across needs scoring, needs review
  (closed and failed preparation), and ready to prepare stages, plus one
  prepared-application history row. An ephemeral FastAPI app on loopback
  served the built web app; every non-loopback request was aborted. No
  persistent server, real provider, or external submission was used.
- **Browser:** headless Chromium, device scale factor 1, light theme.
  Desktop `1440x900`; mobile `390x844`.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `desktop-1440-top`, `desktop-1440-full`, `mobile-390-top`, `mobile-390-full` | Default readiness view after the first-run setup strip is hidden. |
| `after/` | `desktop-1440-diagnostics-open`, `mobile-390-diagnostics-open` | Native readiness disclosure opened by keyboard on the closed job; focus ring stays on the summary and the safe blocker reasons remain readable. |
| `after/` | `desktop-1440-filter-focus`, `mobile-390-filter-focus` | Stage filter chip focused by keyboard, applied to `Needs review`, with `aria-pressed="true"`, filter scope announcement, and the group heading kept visible. |

## Measured changes

- Readiness stage counts are now keyboard-operable filter chips (`aria-pressed`)
  beside the preserved `Group by readiness` select, with a live filtered-scope
  line (`Showing 1 of 6 displayed jobs in Needs review.`).
- Per-row readiness reasons moved into native closed-by-default `<details>`
  disclosures (`Readiness details · N reasons`) while preserving every blocker
  message, `aria-label`, and the passed / no-reason copy.
- Stage chips and the disclosure summary show a 3px `:focus-visible` outline;
  primary stage-chip and row-action controls meet the 44px mobile touch height.
- Full-page capture height: desktop `1667px` → `1677px` (stage filter pills add
  10px); mobile `2597px` → `2544px` while moving from always-visible blockers
  to on-demand diagnostics and one-row mobile stage chips.
- Mobile Pipeline history rows stack as primary / stage+state / action instead
  of overlapping columns at `390px`; no page-level horizontal overflow occurs at
  `390px` or `1440px`.
- Preserved truth and safety labels: `External submission OFF`,
  `Queue acceptance is not employer submission or confirmation.`,
  `No new source collection or employer submission.`,
  `Unknown score — not treated as zero`, closed-job and failed-preparation
  blocker messages, and the fixed preparation/scoring notices including
  `No employer submission was made.` and `Score refresh did not complete.`.

## 320px containment correction (combined preview 46dc99ef)

The 320px captures under `320/` reproduce and verify the narrow-viewport
correction on combined preview `46dc99ef4ddf667e206e8ec0a24875c20338b390`.
`before-320-*` uses the baseline tree; `after-320-*` uses only Pipeline-scoped
CSS (`apps/web/src/style.css`) in this correction branch. `after-390-pipeline`
and `after-1440-pipeline` confirm the wider layouts remain usable. All images
use the same isolated synthetic fixture and loopback-only headless Chromium
setup at device scale 1.

| Folder | Images | Notes |
|---|---|---|
| `320/` | `before-320-pipeline`, `after-320-pipeline` | Standalone Pipeline top view: the baseline clips the right side at a 380px document width; the corrected view fits the 320px content column and wraps the stage chips. |
| `320/` | `before-320-applications-embed`, `after-320-applications-embed` | The same Pipeline component embedded in Applications: baseline stage chips reach x=`380.3` inside a `288px` section; corrected embed stays inside the `288px` section and wraps chips. |
| `320/` | `after-390-pipeline`, `after-390-applications-embed`, `after-1440-pipeline`, `after-1440-applications-embed` | Wider mobile (`390x844`) and desktop (`1440x900`) Pipeline and embed remain contained. |

Measured (`documentWidth` / section width / stage-strip client width):

- Pipeline at `320`: `380` / `364.3` / `364` → `320` / `288` / `288`.
- Applications embed at `320`: `380` / `288` (box; `scrollWidth 364`) / `364`
  → `320` / `288` / `288`.
- Pipeline and embed at `390`: `390` / `358` / `358` (unchanged containment).
- Pipeline and embed at `1440`: `1440` / `1099.84` / `364` (unchanged desktop).
- Root cause: the mobile `.pipeline-workbench` grid auto track accepted the
  `nowrap` stage-chip strip's `364.3px` intrinsic width. The correction constrains
  `.pipeline-screen`/`.pipeline-workbench` with `minmax(0,1fr)` and `min-width:0`
  plus scoped `max-width:100%` on the filter bar and stage strip, and lets the
  mobile chips wrap at narrow widths instead of forcing the document wider.
- Targeted headless `tests/browser/test_pipeline_layout_67.py` verifies both
  mounts at `320`, `390`, and `1440`: containment, keyboard stage filtering and
  clearing, readiness disclosure open/close, 44px touch targets, non-overlapping
  Pipeline history rows, row actions/readback, and preserved status/truth labels.
