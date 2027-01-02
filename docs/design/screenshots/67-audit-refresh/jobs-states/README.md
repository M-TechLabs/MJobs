# Fresh Jobs detail, long-data and input-error evidence (ctx_5d1400bc7781)

Representative sanitized captures from the authorized fresh synthetic mounted
UI run by dispatch `ctx_5d1400bc7781` on exactly the reviewed preview base:

- **Exact preview base:** `4657d5ec95800969523dab88a7f5960cb463bb0a`
- **Exact preview tree:** `606457eca21748e836be9f72447443fbbc536a55`
- **Web tree:** `a27617b15f1330219aeba64ca3e73b7294ce3162`
- **Source evidence:** `H:/MJobs-Local/reports/ui67-job-detail-state-4657d5ec9-20261226`
  (`README.md` SHA-256 recorded in [manifest.json](manifest.json), source
  `manifest.json` hash `6f8168245badd94ada0d9e11d60e82af4a295ae7aa55f09e93ca552255d7fb22`)
- **Source matrix:** 24 scenarios = 4 groups (`selected-detail`, `long-data`,
  `filter-error`, `manual-error`) × 3 viewports (`1440×900`, `390×844`,
  `320×800`) × 2 themes (light/dark), **84 evidence PNGs**, all 84 source
  files hash-verified here. 14 representative captures are copied into this
  folder; the remaining source captures stay in the authorized source folder.
- **Runtime/build:** Python 3.12.10, Playwright 1.66.1, headless Chromium
  `161.0.8219.4`, Node v27.0.0-alpha.0.0.0; pinned `npm --prefix apps/web ci
  --no-audit --no-fund` and `npm --prefix apps/web run build` passed
  (`dist/index.html` SHA-256
  `fb8f0c6db7535045795ec9cb006e2b0027b8c89bf7349539f79ca0ca8232f990`).

**Base note:** these captures are on exact preview `4657d5ec`; they do not
include the separate later quick-nav/focus-clearance or M10 graph branches or
patches. This docs refresh changes only `docs/design/` documentation/evidence.

## Representative tracked captures (14 of 84 verified source captures)

All 14 tracked copies matched their source SHA-256; all 14 representative
source captures were visually inspected and selected tracked copies were
re-inspected byte-identically. All 84 source captures were hash-verified
against the source manifest (84/84).

| Capture | Viewport / theme | Purpose |
|---|---|---|
| [selected-detail-1440-light-top.png](selected-detail-1440-light-top.png) | 1440×900 light | Selected detail top/split pane; 808px pane with 14,759px internal content (page 1,970px) |
| [selected-detail-390-light-top.png](selected-detail-390-light-top.png) | 390×844 light | Mobile drill-in top with `Back to jobs`; detail pane 17,385px, document 17,996px |
| [selected-detail-390-light-apply.png](selected-detail-390-light-apply.png) | 390×844 light | Quick-nav `Prepare & apply` target top 16.2px under 252px sticky topbar → **235.77px hidden** |
| [selected-detail-320-dark-apply.png](selected-detail-320-dark-apply.png) | 320×800 dark | Quick-nav `Prepare & apply` target top 15.7px under 282px sticky topbar → **266.33px hidden** |
| [selected-detail-390-light-back.png](selected-detail-390-light-back.png) | 390×844 light | `Back to jobs` restores list and returns focus to selected job card |
| [long-data-1440-light-list.png](long-data-1440-light-list.png) | 1440×900 light | Long-data list row wraps with zero horizontal overflow |
| [long-data-390-dark-list.png](long-data-390-dark-list.png) | 390×844 dark | Long-data mobile list row wraps with zero horizontal overflow |
| [long-data-1440-light-detail-top.png](long-data-1440-light-detail-top.png) | 1440×900 light | Long-data detail title/meta wraps inside detail pane |
| [long-data-320-dark-source.png](long-data-320-dark-source.png) | 320×800 dark | Long-data `Source posting` quick-nav leaves `Source evidence` heading under sticky header (top 218.0px vs 282px) |
| [filter-error-390-dark-sheet.png](filter-error-390-dark-sheet.png) | 390×844 dark | Numeric `Minimum match score 150` in open Filters sheet; native `:invalid` with no `aria-invalid`; banner behind dialog |
| [filter-error-390-dark.png](filter-error-390-dark.png) | 390×844 dark | After `Show results` closes sheet: 422 `Action needs attention`, 0 jobs list, active `Minimum match: 150%` chip |
| [filter-error-390-dark-recovery.png](filter-error-390-dark-recovery.png) | 390×844 dark | Chip removal restores 6 cards but stale 422 banner remains (at/under sticky header on recovery) |
| [manual-error-390-dark-user-view.png](manual-error-390-dark-user-view.png) | 390×844 dark | Manual-capture JSON validation error user viewport after Save; alert is above viewport, no visible error near Save |
| [manual-error-390-dark.png](manual-error-390-dark.png) | 390×844 dark | Manual-capture alert scrolled into view: `Other source fields must be a JSON object.`; form/values preserved, zero network writes |

Visual inspection notes: selected-detail captures show the long stacked detail
pane and the sticky mobile header covering the top of quick-nav targets; the
320/390 quick-nav captures show the target section content starting directly
under the sticky header; `Back to jobs` restores the list/focus; long-data
rows wrap cleanly with no horizontal page scroll; filter-error sheet shows
the banner absent inside the dialog and present after closing, with the stale
banner remaining after recovery; manual-error user view shows no error near
Save while the scrolled view shows the validation message. Persistent
`Manual review only / External submission OFF` is visible in all captures.

## Write/submission audit (all 24 scenarios)

Every scenario passed the automated write audit in `manifest.json.write_verdict`:
Selected-detail/long-data scenarios made exactly two local non-GET requests —
`POST /profiles/fixture/jobs/<job>/view` → `201` (only DB diff
`profile_job_views +1`) and read-only
`POST /profiles/fixture/jobs/<job>/resume-alignment-preview` → `200` (zero DB
diff); filter-error/manual-error scenarios had zero non-GET requests and zero
DB row diffs; no `/jobs/manual` POST, saved capture, application preparation,
disposition change, settings/credential change or submission occurred; zero
external requests and zero page errors. Expected console/network errors only:
filter GET `min_match_score=150` → `422`; detail decision-brief GET → `409` is
a fixture-data limitation (no persisted posting/snapshot lineage) rendering
built-in error with `Try again`, not a product defect. `.persistent-safety`
and safety copy were present in all 24 scenarios; document horizontal overflow
was zero in all 24.

## Observed findings preserved OPEN at exact preview 4657d5ec

1. **Selected Jobs detail is still a very long stack (M8 area).** At 1440×900
   the sticky detail pane is 808px tall with 14,759px internal content (page
   1,970px); on mobile the detail pane is 17,385px at 390×844 (document
   17,996px) and 19,901px at 320×800 (document 20,543px), with **46 `h2`/`h3`
   heading entries (42 unique labels)** — see “Heading-count reconciliation”
   below. Native drill-in, list and quick-nav structure work, but the long
   stacked detail behavior flagged by the audit is **not fixed**.
2. **Mobile quick-nav jumps land under the sticky topbar.** At 390×844
   `Prepare & apply` target top is 16.2px vs topbar bottom 252px (**235.77px
   hidden**); at 320×800 target top 15.7px vs 282px (**266.33px hidden**);
   desktop target top 32.5px with 0px covered. At 320×800 long-data `Source
   posting` leaves `Source evidence` heading at top 218.0px vs header bottom
   282px. The target still receives DOM focus (`SECTION
   #job-application-actions-section`); this is a separate open mobile
   clipping/reveal observation from the existing keyboard-focus finding.
   Evidence: [390 apply](selected-detail-390-light-apply.png),
   [320 apply](selected-detail-320-dark-apply.png),
   [320 long-data source](long-data-320-dark-source.png).
3. **Mobile drill-in recovery verified.** Selecting a job renders
   `jobs-workspace.has-detail.is-mobile-detail`, hides list/top Jobs controls,
   focuses the 44px `Back to jobs` button and preserves safety text;
   activating `Back to jobs` removes the class, restores the list and returns
   focus to the selected `.job-card` row (`data-job-id` verified at 390/320).
4. **Long-data wrapping holds with a recorded ink-over-padding note.** Long
   company/title/location fit card cells and detail pane (`overflow-wrap`
   rules) with zero pane/document horizontal scroll; Job description `<pre>`
   wraps (`white-space: pre-wrap`, `overflow-wrap: anywhere`) with zero
   horizontal scroll, while text ink extends 2.89–3.27px past the `<pre>`
   content edge into pane padding (still inside pane border/viewport, no
   clipping/truncation; recorded not hidden). `Other user-entered source
   fields` native disclosure opens with keyboard Enter, keeps visible focus on
   `SUMMARY`, and long JSON wraps with zero horizontal overflow.
5. **Filter numeric validation/recovery/accessibility issue.** Entering `150`
   in `Minimum match score (%)` leaves native number `:invalid` (no
   `aria-invalid` set), triggers `GET /jobs?...min_match_score=150` → `422`,
   shows global `Action needs attention` with `Error: Request rejected (422).
   Check the fields and try again.`, and drops list to `Showing 0 jobs` with
   active `Minimum match: 150%` chip. On mobile the banner renders behind the
   open Filters dialog (alert center hit-test resolves dialog controls), so it
   is not visible inside the sheet; it becomes visible only after `Show
   results` closes the sheet. Removing the active chip restores all 6 cards
   and clears the active filter **but the stale 422 banner remains** (all
   viewports; at 320/390 recovery it sits at/under the sticky header).
   Evidence: [sheet](filter-error-390-dark-sheet.png),
   [after close](filter-error-390-dark.png),
   [recovery](filter-error-390-dark-recovery.png).
6. **Manual-capture JSON validation/accessibility issue.** Submitting
   `["not-an-object"]` in `Other source fields (JSON)` fails client-side with
   `Other source fields must be a JSON object.` (zero network writes, zero DB
   diff), form stays open with values preserved. Immediately after Save the
   alert is above the viewport at every tested size (top −329px at 1440,
   −791.5px at 390, −881.5px at 320), so the user viewport shows no visible
   error near Save; after correcting JSON to `{"synthetic": true}` and Cancel
   the form closes and all 6 cards remain, **but the stale error banner
   remains**. No capture was saved. Evidence:
   [user view](manual-error-390-dark-user-view.png),
   [alert view](manual-error-390-dark.png).

## Heading-count reconciliation (46 entries, not 38)

The earlier `38 h2/h3 headings` figure was not supported by the source
manifest and is **withdrawn**. The exact definition used by the source harness
(`capture_jobs_states.py:388`) is:

```
page.locator('.jobs-detail-pane h2, .jobs-detail-pane h3').all_inner_texts()
```

It counts **DOM heading entries** (no visibility filter; no deduplication) and
stores the array as `metrics.section_headings`. All six `selected-detail`
scenarios in source `manifest.json` (SHA-256
`6f8168245badd94ada0d9e11d60e82af4a295ae7aa55f09e93ca552255d7fb22`) have
exactly **46 entries / 42 unique labels** (compact-array SHA-256
`3efd9a4d40a15141a1593b74fbfe990d07806ecdef24ae723f5124ece31712be`):
`selected-detail-1440-light`, `selected-detail-1440-dark`,
`selected-detail-390-light`, `selected-detail-390-dark`,
`selected-detail-320-light`, `selected-detail-320-dark`. The four extra
entries are duplicates: `Company preference` ×2, `Saved versions` ×3, and
`Story revisions for Platform Engineer` ×2. The ordered 46 verified entries
and per-scenario counts/hashes are recorded in
[manifest.json](manifest.json) under `heading_count_reconciliation`; claim
**46 heading entries / 42 unique labels** (with that definition), not 38.

## Copy verification and limits

- Copied hashes: 14/14 representative copies match exact source SHA-256;
  source manifest/README hashes and all 84/84 source screenshot hashes were
  verified and recorded in [manifest.json](manifest.json); representative
  captures were visually inspected from source and tracked copies.
- Local synthetic preview evidence only; no screen reader, physical device,
  200% zoom or full WCAG/Impeccable audit; only targeted headless scenarios
  were run (no full suites/hosted CI); six-job fixture supplies minimal detail
  data (Decision brief 409 is a fixture-data limitation); mockup
  `input-error` search submit has no direct product equivalent because current
  Jobs filters live without a submit action; long-data job is deliberately
  extreme fictional `.example.test` data.
- Mockup `loading` and dedicated stale-source error states remain unmapped by
  fresh candidate captures and are listed as still-missing artifacts in
  [../../../ui-audit.md](../../../ui-audit.md).
- **No new focus or graph patch is included or implied**; all findings above
  remain open at exact preview `4657d5ec`, and publication/merge/deployment/
  acceptance closure is not claimed.
