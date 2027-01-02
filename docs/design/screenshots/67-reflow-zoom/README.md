# Item 67 — 200% zoom-equivalent reflow evidence on focus candidate b7d8ce7c

Evidence-only 200% reflow check for **exact** shared focus candidate
`b7d8ce7c0247838ef4ffaa4830da7dd14a0a2318` at Dashboard, Jobs, Applications
and Settings. All images and measurements are **local, unpublished, headless
Chromium evidence** against a built local bundle, an ephemeral loopback FastAPI
server and a disposable synthetic SQLite fixture. No production, live provider,
hosted service, real user data, publication, PR, push or product-source edit is
involved.

## Exact source, branch and lineage

| Item | Exact value |
|---|---|
| Tested candidate commit | `b7d8ce7c0247838ef4ffaa4830da7dd14a0a2318` (`test(web): include Sources relationship focus boundary coverage (item 67)`) |
| Candidate parent | `514dc3f2da0673f21e35bf2ef8342c2308707fbc` (`fix(web): add mobile focus scroll padding clearance (item 67)`) |
| Candidate tree | `5c7b23ccf82e54d9e0f26238b814f598c475a31e` |
| Candidate `apps/web` tree | `b689bcb9c40d47ccc71b7c197f029e483036acc1` |
| Candidate branch | `MulattoTech/ui-67-focus-clearance` (local, unpublished) |
| Evidence branch | `MulattoTech/ui67-reflow-zoom-evidence`, based on `main` `f9827e91ce3630dee3cd6060690285ff0f8e4134` |
| Candidate vs main ancestry | `git merge-base b7d8ce7c f9827e91c` = `02cfbbf46e6c8a5c927a4c238925e55d6155051b`; candidate is **not** an ancestor of the evidence branch (`merge-base --is-ancestor` exit 1) |

**Lineage gap:** this is a docs-only evidence branch rooted on `main`, not on the
candidate. The exact candidate tree was exported with
`git archive --format=zip b7d8ce7c...` into a fresh temporary directory and
built there; the candidate commit itself is not in this branch's ancestry.
Only files under `docs/design/screenshots/67-reflow-zoom/` were added. No
product source, test, CI, settings, secret or existing evidence file was edited.

This folder fills the missing 200% reflow check on this exact candidate only.
It does **not** duplicate the candidate's focus-clearance test sweep, and it
does not claim final item-67 acceptance, all-screen coverage, 320px coverage,
merge readiness or release readiness.

## Precise fixture, mount and guard

- **Mode/mount:** candidate `create_app(..., operation_mode="FIXTURE")` on an
  ephemeral `127.0.0.1` loopback socket, serving the candidate's locally built
  `apps/web/dist`; permanent/temporary files stayed in a fresh OS temp
  directory and the server thread/socket/SQLite store were closed at test end.
- **Fixture seed:** exact candidate helper
  `tests.browser.test_pipeline_layout_67._seed(store)` on a disposable
  `Store("sqlite:///<temp>/fixture.db")`, `store.migrate()` then
  `bind_workspace_mode("FIXTURE")`.
  - Profile `fixture`: `PROFILE` copied from
    `tests.integration.test_spine.PROFILE` with `name="Morgan Example"` and
    `email="morgan@example.test"`; fictional facts/answers only.
  - Six fictional companies: `cedar`/Cedar Labs, `brightline`/Brightline Works,
    `fieldnote`/Fieldnote Studio, `harborlight`/Harborlight Systems,
    `northstar`/Northstar Metrics, `examplesys`/Example Systems Inc.; domains
    are `*.example.test`.
  - Six fictional jobs/routes/matches: Platform Engineer @ Cedar Labs
    (100, ACTIVE), Product Operations Lead @ Brightline Works (91, ACTIVE),
    Technical Writer @ Fieldnote Studio (64, CLOSED), Data Engineer @
    Harborlight Systems (82, ACTIVE), Senior Data Analyst @ Northstar Metrics
    (unscored, ACTIVE), Cloud Administrator @ Example Systems Inc. (52, ACTIVE,
    stale `profile_version`). Routes use `provider=greenhouse`,
    `tenant=synthetic`, URLs `https://jobs.example.test/<job-id>`.
  - One PREPARED application `app-data` (Senior Data Analyst, manual only,
    `document_version=1`, fact ids `python`/`sql`), two synthetic documents
    (`resume`, `cover-letter`), one FAILED `PREPARE` operation
    `op-failed-preparation` with synthetic error.
  - Browser storage per fresh context: `mjobs-profile=fixture`,
    `mjobs-theme=<theme>`, and
    `mjobs-first-run-wizard-hidden:fixture=1` (first-run wizard deferred;
    screenshots show the resulting `Resume first-run setup (3/10)` control).
- **Network guard:** every non-loopback request was aborted; every
  non-GET/HEAD/OPTIONS request was aborted and recorded, except an exact
  read-only `POST /profiles/fixture/jobs/job-*/resume-alignment-preview` route.
  Observed on all captured routes/themes: **0 external requests, 0 blocked
  writes, 0 read-only preview POSTs, 0 page errors**.
- **Build (pinned):** lockfile `apps/web/package-lock.json` SHA-256
  `C6A6F03DBF4B10754B65B8F00434D753A45ACBE3FAD37A588C8ECB8A4D96A866`;
  `npm --prefix apps/web ci --no-audit --no-fund` added 232 packages;
  `npm --prefix apps/web run build` (`tsc --noEmit && vite build`) passed
  (vite 8.4.4). Built assets: `dist/index.html`
  `6E868A40559A9B618378B6483CF570CE84088DA76F0A453901926F899B90191B`,
  `dist/assets/index-CakAzmyb.css`
  `F299B45BA5215C6F9A2FBF72FBE6FF733ABF80565E168C6C174BAC469BD9CD05`,
  `dist/assets/index-CYyaLddw.js`
  `04128EBAE69E0C9A463DC1D84D923B4663E3A51B3B40C343B3269196EAAAEFAD`.
- **Runtime actually used:** Node `v27.0.0-alpha.0.0.0`, npm `12.2.3`,
  Python `3.12.10`, Playwright `1.66.1`, Chromium `161.0.8219.4`,
  FastAPI `0.168.4`, uvicorn `0.58.0`, SQLAlchemy `2.1.10`. No
  `SOURCE_COLLECTION_FAILED`, Playwright import or version error occurred, so
  no worktree-local `.venv` was created and global Python was not changed.

## Viewport, zoom-equivalent and test reduction

- **200% zoom representation:** each route/theme uses a fresh headless Chromium
  context with **720×450 CSS px viewport at device scale factor 2**, producing
  1440×900 physical screenshots. This is the CSS layout viewport equivalent of
  **200% browser zoom on a 1440×900 physical viewport** and is explicitly
  labeled as an equivalent CSS viewport, **not** a claim that the real browser
  zoom UI control/menu was clicked. Theme is applied through
  `color_scheme` + `mjobs-theme`; `prefers-reduced-motion: reduce` and
  `service_workers="block"` are set.
- **Reduced targeted test:** only Dashboard, Jobs, Applications and Settings
  were mounted; light and dark viewport captures for each (8 cases), light
  full-page captures for each (4), one exploratory short-height probe
  (390×320 CSS light Dashboard), and bounded actionability checks. No full
  suite, no Tab/focus sweep, no stateful save/submission/credential action, no
  source edit. Route headings, landmark/geometry metrics, interactive control
  counts, key-action trial clicks, and safe client-only interactions are
  recorded in [metrics.json](metrics.json); hashes are in
  [manifest.json](manifest.json).

## Results at 200% zoom-equivalent (720×450 CSS px)

All eight route/theme cases reported `document.scrollWidth - innerWidth = 0`,
zero elements extending past the viewport width, zero horizontally overflowing
scroll regions, all visible interactive controls within viewport width, and
matching DOM/visual heading order.

| Route | Viewport 1440×900 light/dark | Light full-page | CSS doc height | Sticky topbar | Fixed bottom nav | Visible interactive controls | Headings DOM order matches visual | Safety status |
|---|---|---|---:|---:|---|---:|---|---|
| Dashboard | [light](dashboard-200-1440x900-light.png), [dark](dashboard-200-1440x900-dark.png) | [light full](dashboard-200-1440x900-light-full.png) | 3336 px | 232 px | 385–450 px (65 px) | 21 | yes | visible + hit-self |
| Jobs | [light](jobs-200-1440x900-light.png), [dark](jobs-200-1440x900-dark.png) | [light full](jobs-200-1440x900-light-full.png) | 2456 px | 252 px | 385–450 px (65 px) | 42 | yes | visible + hit-self |
| Applications | [light](applications-200-1440x900-light.png), [dark](applications-200-1440x900-dark.png) | [light full](applications-200-1440x900-light-full.png) | 3538 px | 252 px | 385–450 px (65 px) | 35 | yes | visible + hit-self |
| Settings | [light](settings-200-1440x900-light.png), [dark](settings-200-1440x900-dark.png) | [light full](settings-200-1440x900-light-full.png) | 6625 px | 252 px | 385–450 px (65 px) | 43 | yes | visible + hit-self |

### Reading order and reflow observations

- At 720 CSS px the candidate's `@media (max-width: 780px)` mobile layout is
  active (single column, mobile fixed bottom navigation, More sheet for
  Settings). No horizontal page overflow, clipped sidebar, or wide table/grid
  spill was observed on these four routes in either theme.
- Observed heading reading order (DOM order equals visual top-to-bottom order
  in every case):
  - **Dashboard:** `Your opportunities at a glance.` → `Next in this search` →
    `Recent source activity` → `No sources configured yet` → `Dashboard
    metrics` → `Workspace totals` → metric rows → `Selected profile outcomes` →
    `Task reminders`.
  - **Jobs:** `Find your next opportunity.` → `Jobs` → `Saved searches` → `No
    saved searches yet` → `Collect jobs for this search` → `Recently viewed` →
    `Suggested job titles` → `Preview Dice jobs`.
  - **Applications:** `Track application progress.` → `Applications` → `1
    logged application` → `Not tracked 1` → `Your paper trail.` → `Log an
    application completed outside MJobs` → `Pipeline workbench` → readiness
    groups/rows (`Needs scoring`, `Cloud Administrator`, `Senior Data
    Analyst`, `Needs review`, `Data Engineer`, `Technical Writer`, `Ready to
    prepare`, `Platform Engineer`, `Product Operations Lead`).
  - **Settings:** `Configure workspace settings.` → `Workspace & AI settings`
    → `AI task configuration` → `No-AI fallback modes` → `Provider
    credentials` → `AI cost controls` → `Profile AI usage` → `AI evaluation
    history` → `No saved evaluations`.
- **Landmark order caveat (existing candidate shell, not changed here):** the
  DOM order has `Skip to main content` then the mobile bottom navigation
  (`nav.mobile-bottom-nav`) before `main#main-content` (which contains
  `header.app-topbar` and the route content) and `footer`; visually the bottom
  navigation is fixed to the bottom. Headings inside main match visual order,
  but a physical screen-reader reading-order audit remains incomplete.
- **Short viewport window:** at 450 CSS px viewport height the sticky topbar
  occupies 232–252 CSS px and the fixed bottom nav 65 CSS px, leaving about
  133–153 CSS px of unobscured scrolling content at rest. Content remains
  scrollable with zero horizontal overflow; this is recorded as a
  usability/reading-space observation, not a reflow failure by itself.
- Full-page PNGs place the fixed bottom navigation at the initial viewport
  band during Playwright full-page compositing; that is a capture artifact, not
  the page's normal scrolled layout. Viewport captures and DOM geometry are
  authoritative for fixed shell positions.

### Actions inspected at 200%

Representative key actions were checked with Playwright actionability trial
clicks and safe client-only interactions (no saves/submissions; all trial
clicks succeeded for all 44 route/theme action checks):

| Route | Key actions checked (all trial-click OK in light and dark) | Safe interaction result |
|---|---|---|
| Dashboard | Open jobs; Review queue; first ranked job row; Manage sources; Refresh metrics | `Open jobs` opened the Jobs screen; page overflow remained 0. |
| Jobs | Search jobs input; Filters; first job card; Search tools and history; Capture a job; Refresh matches | `Filters` toggled (`aria-expanded=true`) and opened a `720×387` CSS-px dialog at `left=0, top=63, bottom=450` with `scrollWidth=718`, `clientWidth=718`, `overflowX=0`, page `overflowX=0` in both themes. |
| Applications | Log external application; List view; Board view; first application row; external-application disclosure; Prepare application documents | List/Board view toggles set `aria-pressed=true`; Board view kept page `overflowX=0` with no internal horizontal scroll regions; external-application disclosure toggled `true` → `false`, revealed the company field, and kept `overflowX=0`. |
| Settings | Profile & backups; Save AI task settings; Job parsing provider select; Preview AI work plan; Save AI cost policy | Changing `Job parsing provider` locally to Ollama enabled its model field, then restoring Disabled disabled it; no save request or write occurred. |

### Safety status

`.persistent-safety` was visible and hit-tested at its center in **all 8**
route/theme cases, with exact text `Manual review only` / `External submission
OFF`. Jobs and Applications also rendered the inline banner `Real applications
require your own manual review and submission. This workspace cannot submit to
an external employer.` Settings' scope strip rendered `External apply OFF ·
Review only`. Screenshots show fictional data only (`Morgan Example`,
`morgan@example.test`, fictional companies/jobs).

## Soft keyboard-like short height (supported-path check)

The candidate web source has **no dedicated soft-keyboard/short-height
handling** found by source search (`visualViewport`, `dvh`/`svh`/`lvh`, or a
short-height `@media (max-height: ...)` rule are absent from `apps/web/src`).
Because that behavior is not already supported, no physical soft-keyboard
claim is made. One explicitly exploratory headless probe is included: at
390×320 CSS px, light Dashboard, the 232 CSS px sticky topbar plus 65 CSS px
fixed bottom nav (`top=254.625`) leave only `22.625` CSS px between them;
`overflowX=0`, safety remains visible and hit-testable, and there were zero
page errors/writes. Screenshot:
[exploratory-short-height-390x320-dashboard-light.png](exploratory-short-height-390x320-dashboard-light.png).
This is an exploratory limitation observation, not a required supported feature
claim.

## Scope limits and evidence differentiation

- **What this is:** fresh fictional screenshots from the exact candidate build
  plus DOM/layout/action metrics in headless Chromium 161.0.8219.4, captured
  2026-12-26 02:29–02:30 America/Chicago (`08:29–08:30Z`). It specifically
  fills the candidate's missing 200%
  reflow evidence at Dashboard, Jobs, Applications and Settings.
- **Screenshot-only/automation audit, not a physical assistive-technology
  audit:** no physical screen reader (NVDA/JAWS/VoiceOver/TalkBack), magnifier,
  switch, voice control, touch device, real soft keyboard, physical display or
  actual browser zoom UI/keyboard shortcut was exercised. Reading-order
  findings are DOM/geometry-based inside main, not a screen-reader traversal;
  focus behavior remains owned by the candidate's existing focus test, not
  duplicated here. No WCAG 2.2 AA conformance is claimed.
- **Not exercised:** other routes/destinations, 320px narrow-width matrix,
  loading/empty/error/no-profile states, expanded first-run wizard, physical
  device/browser matrix, contrast/theme token audit, screen-reader/AT,
  full-page dark captures (dark viewport captures and matching geometry are
  present; light full-page captures are provided for document review).
- **No production/live/hosted/publication:** all data is fictional and local;
  no production API, live provider, hosted preview, external submission,
  credential/settings change, old evidence folder access, or PR/push/merge was
  used. No product source bytes were changed by this evidence work.

## Files

- [metrics.json](metrics.json) — full per-route/theme geometry, reading-order
  headings, action trial-click and interaction results, safety hit tests,
  request/page-error audit, fixture metadata, tool versions and timestamps.
- [manifest.json](manifest.json) — SHA-256 and byte sizes for every committed
  evidence artifact.
- 8 viewport PNGs (four routes × light/dark, 1440×900 physical), 4 light
  full-page PNGs, and the labeled exploratory short-height PNG listed above.
