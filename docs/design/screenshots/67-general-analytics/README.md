# UI/UX item 67 — general Analytics presentation captures

Before and after captures for the bounded general Analytics presentation slice.
All data is sanitized synthetic fixture data inside an isolated temporary SQLite
`FIXTURE` database (`Alex Fixture` / `alex@example.test`, synthetic
`Harborlight Systems`, `Fieldnote Studio`, `Example Systems Inc.`,
`greenhouse · Harborlight Careers`, `lever · Fieldnote Board`, synthetic jobs,
applications, source observations and user-reported resume outcomes). No real
profile, employer, credential, application, job, or personal data appears in
any image or metrics file.

## Mounted boundary and owner paths

- `apps/web/src/main.tsx` already mounts the general Analytics screen at
  `#analytics.analytics-page`: `AnalyticsConnected` (`analytics.tsx`),
  `SourceAttributionAnalytics` (`source-attribution-analytics.tsx`), and
  `ResumeOutcomeAnalytics` (`resume-outcome-analytics.tsx`). All three import
  the independently scoped `apps/web/src/analytics.css`.
- `CampaignAnalytics` is mounted separately through `analyticsSlot` in the Saved
  Searches surface (`main.tsx`), not inside `#analytics`. Draft PR #2282 and
  held #156 commit `9f8a0ddd` own `campaign-analytics.tsx`,
  `campaign-analytics.test.tsx`, campaign CSS/tests and `saved-searches.css`;
  those files were excluded and left untouched.
- `main.tsx`, shared shell/navigation/locale catalogs, `style.css`, API,
  persistence, policy, chart metrics, denominators, claims and time windows
  were not changed.

## Capture setup

- **Before (`before/`):** clean `origin/main` baseline
  `02cfbbf46e6c8a5c927a4c238925e55d6155051b` built to `apps/web/dist` with
  pinned web dependencies (`npm ci --prefix apps/web`).
- **After (`after/`):** current working tree changes built to `apps/web/dist`
  with the same pinned dependencies.
- **Fixture:** an isolated temporary SQLite database in `FIXTURE` mode seeded
  with one synthetic profile (`Alex Fixture`), two sources
  (`greenhouse · Harborlight Careers`, `lever · Fieldnote Board`) and two
  company sources, four synthetic jobs (three attributed to both sources with
  salary and match data, one unattributed without salary or match), three
  synthetic applications (two `REAL`, one `MOCK`), two reported resume
  bindings/resume variants with five user-observed outcome events, and four
  discovery audit records. The rendered captures show 4 jobs discovered, 3
  applications created, average match 74.8 / 100 from 3 scores,
  interview/rejection/ATS success rates of 50.0% each (1 of 2), 0
  confirmations reported by you, 33.3% manual intervention (1 of 3), salary
  distribution USD YEAR 3 jobs `$86,000`–`$106,000` with `$93,000` median
  midpoint, source/company effectiveness 3 jobs / 3 with applications / 100.0%
  for each of the two sources and two company sources with 1 unattributed job,
  source attribution 4 jobs shown with 3 comparable discovery-speed jobs
  (`Fieldnote Board` 3 first observations, `Harborlight Careers` 0), and a
  2-application resume outcome sample with two `Resume variant` rows and
  5 observed events. An ephemeral FastAPI app on loopback served the built web
  app; every non-loopback request and every non-GET request was aborted and
  recorded.
- **Browser:** headless Chromium, device scale factor 1, light and dark themes.
  Desktop `1440x900`; mobile `390x844`. No persistent server, external request,
  write, live data, or deployment was used.
- **Capture harness (ignored, not committed):**
  `test-tmp/67-general-analytics/capture.py` with
  `--phase before|after --out docs/design/screenshots/67-general-analytics`.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `analytics-1440-light-top`, `analytics-1440-light-full` | Desktop light. Before mixes Jobs discovered / Applications created / Average match ahead of outcome rates in an uneven 4-column strip; after groups Outcomes first and Activity and match second above Supporting details. |
| `before/`, `after/` | `analytics-1440-dark-top`, `analytics-1440-dark-full` | Desktop dark token treatment for the grouped summary and supporting details. |
| `before/`, `after/` | `analytics-390-light-top`, `analytics-390-light-full` | Mobile light. Before shows two-column narrow cards with volume metrics first; after shows single-column ruled rows starting with Outcomes, then Activity and match, then Supporting details. |
| `before/`, `after/` | `analytics-390-dark-top`, `analytics-390-dark-full` | Mobile dark token treatment. |
| `before/`, `after/` | `analytics-390-light-summary`, `analytics-390-dark-summary` | Scrolled mobile viewport showing the activity group immediately after outcomes. The first viewport (`*-top`) shows outcomes first. |

Tall mobile full-page element captures can show the shared sticky bottom
navigation stitched at the scroll boundary; viewport captures (`*-top`,
`*-summary`) show the shell as a user sees it.

## Presentation changes

- **Outcomes first, grouped visually:** the Analytics summary is split into a
  labelled `Outcomes` group (Interview rate, Rejection rate, ATS success rate,
  Confirmations reported by you, Manual-intervention rate), then an
  `Activity and match` group (Jobs discovered, Applications created, Average
  match). Each group uses a ruled surface grid built from semantic tokens.
  Metric names, values, numerators/denominators, basis descriptions and the
  confirmation/ATS caveat text are unchanged.
- **Supporting details below:** Jobs/Applications timelines, Source
  effectiveness, Company-source effectiveness, Salary distribution and the
  causation/attribution note sit inside a separated `Supporting details`
  region after the high-value outcomes. Timeline ordering, list semantics and
  displayed counts are unchanged.
- **Mobile reading order:** at `<=780px`, each summary item becomes a
  single-column ruled row with the label and value on the first line and its
  basis description beneath, in DOM order. Outcomes precede activity; both
  precede supporting details. Section order across the three mounted general
  Analytics components remains the `main.tsx`-owned `AnalyticsConnected` ->
  `SourceAttributionAnalytics` -> `ResumeOutcomeAnalytics` order and was not
  changed.
- **Keyboard and chart semantics:** existing chart/timeline `<ol>` labels and
  `aria-hidden` visual bars are preserved. Every horizontally scrollable table
  wrapper retains `tabIndex={0}` and now exposes `role="region"` with a unique
  truthful `aria-label` (`Scrollable source table`,
  `Scrollable company source table`, `Scrollable salary table`,
  `Scrollable discovery observations table`, `Scrollable job attribution table`,
  `Scrollable resume version table`). No tabs exist in the general Analytics
  boundary; existing controls and the date-window form remain unchanged.
- **Truthful labels:** all existing outcome basis, attribution, salary,
  observational and user-report limitations stay visible and unchanged. The
  added group labels describe grouping only and introduce no new metrics or
  claims.
- **Heading treatment:** the new `Outcomes`, `Activity and match` and
  `Supporting details` headings use the existing Career Ledger heading type
  (16px title weight, text colour, sentence case) with normal heading spacing;
  there is no uppercase transform, eyebrow letter-spacing or negative
  eyebrow-style margin.
- **Light and dark treatment:** the grouped surface uses existing semantic
  Career Ledger tokens only; no raw colors were added. Measured text contrast
  minimums in the captures are `5.24:1` light and `7.74:1` dark (group heading
  light `14.07:1`, dark `14.99:1`).

## Measured changes (`before-metrics.json` -> `after-metrics.json`)

- Summary visual order (`1440` and `390`, light and dark):
  `Jobs discovered, Applications created, Average match, Interview rate,
  Rejection rate, ATS success rate, Confirmations reported by you,
  Manual-intervention rate` -> `Interview rate, Rejection rate,
  ATS success rate, Confirmations reported by you, Manual-intervention rate,
  Jobs discovered, Applications created, Average match`.
- Keyboard-scrollable labelled table regions: `0 of 6` -> `6 of 6`
  (`role="region"`, `tabindex="0"`, non-empty `aria-label`); all six have
  non-zero dimensions and remain inside their table-scroll wrappers.
- Horizontal overflow at `1440px` and `390px`: `false` before and after in
  both themes (`documentScrollWidth == innerWidth`).
- Page height: desktop `3155px` -> `3188px` (`+1.0%`); mobile
  `4809px` -> `4865px` (`+1.2%`) from the group headings and ruled row spacing.
- Capture run safety: `0` external requests, `0` unexpected requests, `0`
  non-GET writes, `0` page errors in both phases.
- Contrast minimums (light/dark): summary value `15.55:1` / `12.23:1`,
  summary description `5.24:1` / `7.74:1`, note `5.86:1` / `9.49:1`, group
  heading `14.07:1` / `14.99:1`.

## Ownership, dirty files, and exclusions

- **Base / workspace:** `MulattoTech/ui-67-general-analytics` at clean
  `origin/main` `02cfbbf46e6c8a5c927a4c238925e55d6155051b` before edits.
- **Files owned/changed in this slice:**
  - `apps/web/src/analytics.tsx`
  - `apps/web/src/analytics.css`
  - `apps/web/src/source-attribution-analytics.tsx`
  - `apps/web/src/resume-outcome-analytics.tsx`
  - `apps/web/src/analytics.test.tsx`
  - `apps/web/src/source-attribution-analytics.test.tsx`
  - `apps/web/src/resume-outcome-analytics.test.tsx`
  - `tests/browser/test_analytics_presentation_67.py` (new)
  - `docs/design/screenshots/67-general-analytics/` (sanitized captures,
    metrics, README)
- **Excluded and not changed:** Campaign Analytics `#2282/#156` files,
  `campaign-analytics.tsx`, `campaign-analytics.test.tsx`,
  `saved-searches.css`, Campaign configuration/funnel data, `main.tsx`, shell,
  navigation, locale catalogs, `style.css`, shared UI components, API,
  persistence, policy, external submission. No PR, push, deployment, or real
  data was used; all work is held locally.

## Checks executed (final corrective tree)

- `npm ci --prefix apps/web` — pinned `package-lock.json`, 232 packages; no
  lockfile changes.
- `npm --prefix apps/web run typecheck` — PASS.
- `npm --prefix apps/web run build` — PASS (TypeScript + Vite).
- Targeted ESLint on changed `src/analytics.test.tsx` — PASS.
- Targeted Vitest: `src/analytics.test.tsx` — 7 tests PASS (includes
  sentence-case/no-eyebrow CSS assertions).
- Targeted headless Chromium: `tests/browser/test_analytics_presentation_67.py`
  — 1 passed (1440/390, light/dark, outcome-first grouping, mobile
  single-column order, computed heading style, six labelled keyboard-scroll
  table regions, timeline semantics, truthful labels, contrast, overflow, zero
  external requests/writes/page errors).
- `python -m py_compile tests/browser/test_analytics_presentation_67.py` — PASS.
- `git diff --check` — PASS.

The initial slice checks (`source-attribution-analytics.test.tsx` 3,
`resume-outcome-analytics.test.tsx` 8, and the existing analytics and
resume-outcome browser contracts) were executed on parent `138cba651`; this
corrective pass reran only the changed presentation checks on the exact local
corrective commit.

## Known limitations / notes

- Supporting details remain visible on both desktop and mobile rather than
  collapsed, preserving existing truthful content and existing browser
  contracts; the improvement is grouping, order and mobile row readability.
- The three mounted general Analytics component order is owned by `main.tsx`
  and was not changed; Source attribution and Resume version outcomes remain
  the following mounted sections.
- Presentation copy remains English as on baseline; locale catalogs and the
  shared shell were not changed.
- The mobile sticky bottom navigation appears once at the full-page capture
  seam as a headless screenshot artifact, not as duplicate in-page navigation.
- No PR, push, deployment, or external submission was performed; this is a
  local committed slice held for re-review, with the exact SHA recorded in the
  worker report.
