# UI/UX item 67 — Activity presentation refresh captures

Before and after captures for the Activity screen refinement. All data is
sanitized fictional fixture data (`Morgan Example`, `Example Systems Inc.`,
`Harborlight Systems`, `Northwind Example`, `Juniper Example`, synthetic
guidance/worker/retention records). No real profile, application, resume,
account, token, or personal data appears in any image or metrics file.

## Sources

- **Before (`before/`):** baseline from current `origin/main`
  (`02cfbbf46e6c8a5c927a4c238925e55d6155051b`), built to `apps/web/dist`.
- **After (`after/`):** Activity-owned presentation changes in this worktree
  (`activity-ledger.tsx`, `activity-screen.css`, `retention-policy.tsx`, and
  their focused tests) built to `apps/web/dist`.
- **Fixture:** an isolated temporary SQLite database seeded with the synthetic
  `fixture` profile. An ephemeral FastAPI app on loopback served the built web
  app; Playwright route responses supplied deterministic synthetic Activity
  records for audit history (22 events), search history (3 runs), company
  discovery activity/queue, operations/dead letters, worker health, readiness,
  and retention preview/policy. Every non-loopback request was aborted. No
  persistent server, external submission, or real provider was used.
- **Browser:** headless Chromium, device scale factor 1, light theme. Desktop
  `1440x900`; mobile `390x844`.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `desktop-top`, `desktop-full`, `mobile-top`, `mobile-full` | Activity at rest with the first-run setup strip still mounted as in the shared shell. |
| `after/` | `desktop-audit-filtered`, `mobile-audit-filtered` | Audit history filtered to `JOB_DISCOVERED` with visible `Showing 3 of 22 audit events` count and `Clear filters` action. |
| `after/` | `desktop-retention-open`, `mobile-retention-open` | Secondary `Retention settings and cleanup consent` native disclosure opened by keyboard Enter; the summary shows its visible `3px solid` focus ring and the preserved settings controls. |
| `after/` | `mobile-search-scrolled` | Mobile horizontal scroll inside the existing `Scrollable search history` region; later columns remain readable instead of wrapping into single characters. |

Fixture measurements are in `before-metrics.json` and `after-metrics.json`.

## Measured changes

- Full Activity document scroll height: desktop `6011px` -> `5165px`
  (`-14.1%`); mobile `9457px` -> `7340px` (`-22.4%`).
- Secondary `Retention settings` section height: desktop `1519px` -> `146px`;
  mobile `2180px` -> `163px`. The `Retention settings` region stays visible;
  the native `Retention settings and cleanup consent` disclosure starts closed
  and opens by keyboard with its existing inputs, consent checkbox, data-flow
  action, save/reload actions, error and status rendering preserved.
- First-visible status on mobile: Activity header height `136px` -> `98px`;
  status strip height `184px` -> `168px`; History band top `787px` -> `733px`
  so the History heading is visible above the bottom navigation while all five
  scope summary values stay above it. `Refresh activity` is a compact `127px`
  action instead of a full-width row.
- Audit history now has two labeled client-side filter controls (search query
  and event type), a live `Showing X of Y audit events` status, and clear
  actions. The 22 recorded events remain the authoritative source; filtering is
  view-only (`Filters affect this view only; recorded audit history is
  unchanged.`), and clearing restores all 22 events. The audit list keeps
  `<ol aria-label="Audit history">` and `data-audit-event-id` semantics; its
  scroll wrapper is now a keyboard-reachable `region` named
  `Scrollable audit history` (`tabindex="0"`, `3px` focus ring).
- Audit scroll region metadata: before `role=None`, `tabIndex=-1`, no filter
  controls; after `role="region"`, `tabIndex=0`, 2 labeled filter controls, and a
  total of 5 native disclosures in the Activity screen.
- Mobile table readability inside the existing horizontal scroll regions:
  search history wrapper client `356px` / scroll `1208px` (mobile table
  `min-width: 960px`), worker queue health `356px` / `620px`
  (`min-width: 620px`), and retention preview `356px` / `480px`
  (`min-width: 480px`). Rows no longer shrink into one-character columns; with
  normal mobile word wrapping, `greenhouse`, `mjobs-ai`, and the visible table
  headers stay readable. Document horizontal overflow remains `false` at
  `1440px` and `390px`.
- Displayed errors, redaction, and data controls preserved: dead-letter reasons
  (`RETRY_LIMIT_REACHED`, `DOCUMENT_GENERATION_FAILED`), retry-blocked copy,
  enabled/disabled Retry task and Discard actions, recorded operations error
  text, Cancel, Refresh activity, all retention controls, and read-only search
  history behavior remain. Synthetic raw audit payload canaries are never
  rendered. Filtering and opening secondary details issued no writes and made
  no external requests; `/retention/data-flow` is requested only after the
  explicit `Show data-flow policy` action.
- Reduced motion: no new animation was added; the native disclosure opens
  immediately and existing global reduced-motion behavior is unchanged.

## Checks

- `npm ci --no-audit --no-fund` in `apps/web` (pinned `package-lock.json`)
  PASS.
- Targeted Vitest one file at a time: `activity-ledger.test.tsx` (10),
  `activity-audit-filter.test.tsx` (1), `feature-connections.test.tsx` (33),
  `retention-policy.test.tsx` (13), `application-readback-guards.test.tsx`
  (12), `injected-request-lifecycle.test.tsx` (17),
  `activity-mobile-overflow.test.tsx` (2) all PASS.
- `npm --prefix apps/web run build` (TypeScript typecheck plus Vite build)
  PASS.
- Targeted ESLint on changed TypeScript files PASS.
- Targeted isolated Chromium tests one at a time PASS:
  `tests.browser.test_activity_layout_67`,
  `tests.browser.test_activity_mobile_overflow`,
  `tests.browser.test_retention_policy`,
  `tests.browser.test_transient_retention`,
  `tests.browser.test_dead_letter_queue`,
  `tests.browser.test_audit_subject_history`,
  `tests.browser.test_audit_history`,
  `tests.browser.test_company_discovery_activity`.
- `tests/browser/test_retention_policy.py` was updated only to open the new
  native retention settings disclosure before its existing privacy and control
  assertions; all assertions and cleanup/request expectations remain intact.
- `git diff --check` PASS.

## Scope and ownership

Changed Activity-owned files only:

- `apps/web/src/activity-ledger.tsx`
- `apps/web/src/activity-screen.css`
- `apps/web/src/retention-policy.tsx`
- `apps/web/src/activity-ledger.test.tsx`
- `apps/web/src/activity-audit-filter.test.tsx` (new)
- `apps/web/src/feature-connections.test.tsx`
- `tests/browser/test_activity_layout_67.py` (new)
- `tests/browser/test_retention_policy.py`
- `docs/design/screenshots/67-activity/` (captures, metrics, this report)

No shared navigation or `apps/web/src/main.tsx` changes were made, and no
Automation, Pipeline, Review Queue, or Analytics files were touched. At the
time of this work, `origin/main` was
`02cfbbf46e6c8a5c927a4c238925e55d6155051b`, the old `MulattoTech/ui-workflow`
checkpoint branch remained untouched and clean at
`47f29213e6a5ab87d1e506267503b27c95b4f501`, and no open PR or active sibling
`ui-67-*` branch changed an Activity-owned path.

## Combined desktop-safety preview follow-up (`46dc99ef4`)

The combined desktop-safety preview
`46dc99ef4ddf667e206e8ec0a24875c20338b390` (desktop sidebar safety merged over
the secondary route preview `b04013f9040935a1d7223b04dc0dca924a0b30c2`) raised
the shared mobile topbar to `252px` at 320 and 390 while all Activity-owned
files were identical to the standalone Activity head
`0d83fd987b31af68fea9fec50f5bacce913e65d5`. The checkpointed Activity hold was
reproduced before changing anything: `tests/browser/test_activity_layout_67.py`
line 506 reported History top `792px` against the `774px` limit at `390x844`
(bottom nav top `778.625px`), matching `preview-matrix.txt` and
`preview-activity_layout_67.txt`.

This follow-up changes only Activity-owned mobile presentation and its
targeted tests (`apps/web/src/activity-screen.css`,
`apps/web/src/activity-ledger.test.tsx`, and
`tests/browser/test_activity_layout_67.py`) on the distinct local branch
`MulattoTech/ui-67-activity-combined-390`: tighter mobile header-stack and
ledger gaps, a compact `12px` supporting description, a compact two-column
scope strip with the Profile row inline, and a single-row `44px` jump nav at
`360px` and below using the existing `12px` type floor. All five scope
statuses, audit records, filters, errors, controls, focus behavior, and touch
targets remain; desktop spacing and all shared shell/other route files are
unchanged.

| Context | 320x800 History top / nav top / test limit | 390x844 History top / nav top / test limit | 1440x900 History top |
|---|---|---|---|
| Standalone `0d83fd987` | `785 / 735 / 730` (pre-existing below fold) | `733 / 779 / 774` (above) | `500` |
| Combined baseline `46dc99ef4` | `844 / 735 / 730` (below fold) | `792 / 779 / 774` (checkpoint hold) | `500` |
| Combined after Activity refinement | `706 / 735 / 730` (`29px` above nav) | `689 / 779 / 774` (`90px` above nav) | `500` |

- Combined mobile header / scope strip / jump nav heights: at 390
  `98 / 168 / 44` -> `65 / 130 / 44`; at 320 `98 / 168 / 96` -> `82 / 130 / 44`.
  Combined document scroll height: 390 `7399px` -> `7280px`; 320 `7873px` ->
  `7720px`.
- No Activity horizontal overflow at 320, 390, or 1440. Combined document
  overflow is `false` at all three widths; standalone 320 still reports the
  pre-existing shared-shell `.persistent-safety` badge overflow (`338px`),
  which is outside Activity ownership and is resolved only by the combined
  shell safety row.
- The checkpoint's other route holds (Diagnostics anchor under the sticky
  header, Pipeline/Applications 320 workbench width, mixed Learning fixture)
  remain outside Activity ownership and were not edited. No shared shell or
  other route file changed on this branch.
- Captures for this comparison are in `combined-before/` and `combined-after/`
  (`mobile-390-top.png`, `narrow-320-top.png`, and the unchanged desktop
  capture), with measured values in `combined-metrics.json`.
- Checks on the combined branch after the refinement: pinned
  `npm --prefix apps/web ci --prefer-offline --no-fund --no-audit`, production
  build PASS, targeted Vitest `activity-ledger.test.tsx` (10) and
  `activity-audit-filter.test.tsx` (1) PASS, targeted ESLint PASS,
  `tests.browser.test_activity_layout_67` PASS at 1440, 390, and 320,
  `git diff --check` PASS.
- Original refs preserved unchanged: `MulattoTech/ui-67-activity-presentation`
  at `0d83fd987b31af68fea9fec50f5bacce913e65d5`,
  `MulattoTech/ui-secondary-df1e9c089d1c-desktop` at
  `46dc99ef4ddf667e206e8ec0a24875c20338b390`,
  `MulattoTech/ui-secondary-df1e9c089d1c-preview` at
  `b04013f9040935a1d7223b04dc0dca924a0b30c2`, and the original merged base
  `3d50846432dceaab0e0c8700c1a0bb7b4d7e75a0`. No publication or push occurred.

## Still visible issues and limits

- The audit filter operates client-side on the bounded audit events already
  loaded for the selected profile (the Activity view reads up to 100 events);
  it does not paginate or query older audit history beyond that loaded set.
- At `320px`, the pre-existing shared shell `.persistent-safety` badge still
  extends beyond the viewport; shared shell CSS is outside Activity ownership.
- Desktop Search history still has 12 columns inside its existing scrollable
  wrapper (slightly wider than the desktop content column); the mobile
  readability fix intentionally targets widths at `780px` and below.
- Captures and checks are synthetic local evidence only. No publication, push,
  PR, deployment, production verification, or real external submission was
  performed.
