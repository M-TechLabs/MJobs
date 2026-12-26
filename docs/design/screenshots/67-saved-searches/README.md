# UI/UX item 67 — Saved Searches list/editor presentation captures

Before and after captures for the bounded Saved Searches list/editor
presentation slice. All data is sanitized synthetic fixture data
(`Alex Fixture` / `alex@example.test`, `Remote platform roles`,
`Data engineering hybrid`, `Python remote snapshot`, synthetic
`America/Chicago` schedule window, and a synthetic Greenhouse tenant
`synthetic-saved-search-source`). No real profile, employer, credential,
search, source, schedule, or personal data appears in any image or metrics
file.

## Capture setup

- **Before (`before/`):** clean `origin/main` baseline
  (`02cfbbf46e6c8a5c927a4c238925e55d6155051b`), built to `apps/web/dist`
  with pinned web dependencies (`npm ci --prefix apps/web`).
- **After (`after/`):** current working tree Saved Searches presentation
  changes (`saved-searches-panel.tsx`, `saved-search-schedule.tsx`,
  `saved-searches.css`) built to `apps/web/dist` with the same pinned
  dependencies.
- **Fixture:** an isolated temporary SQLite database in `FIXTURE` mode seeded
  with the synthetic fixture profile, one enabled synthetic source, and three
  synthetic saved searches (one enabled scheduled search with an optional
  technology preference and location scope, one paused scheduled search with a
  local time window, and one view-only Jobs-filter snapshot). An ephemeral
  FastAPI app on loopback served the built web app; every non-loopback request
  and every non-GET request was aborted and recorded.
- **Browser:** headless Chromium, device scale factor 1, light and dark themes.
  Desktop `1440x900`; mobile `390x844`. No persistent server, external request,
  write, live data, or deployment was used.
- **Capture harness (ignored, not committed):**
  `test-tmp/item67-saved-searches/capture.py` with
  `--phase before|after --out docs/design/screenshots/67-saved-searches`.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `manager-1440-light-full`, `manager-1440-light-top` | Scheduled search profiles (Sources tab) at rest on desktop light. Before shows flat status/scope order, ungrouped editor disclosures, and an always-open single-column schedule drawer; after shows status before scope, joined secondary editor sections, and a compact two-column desktop schedule drawer. |
| `before/`, `after/` | `manager-390-light-full`, `manager-390-light-top` | Same surface on mobile light. Before keeps every schedule drawer and the create/edit form expanded between rows; after keeps explicit create/search/pause controls and run state visible at rest and discloses schedule/editor sections on demand. |
| `before/`, `after/` | `manager-1440-dark-full`, `manager-1440-dark-top`, `manager-390-dark-full`, `manager-390-dark-top` | Light/dark token treatment. Semantic Career Ledger tokens supply the surface, border, text, status chip, drawer, and disclosure treatment; no raw colors were added. |
| `before/`, `after/` | `quick-ledger-1440-light-full`, `quick-ledger-390-light-full` | Jobs tab saved-search quick ledger. Status now precedes scope; explicit Apply/Pause/Resume actions are grouped first on mobile into two columns with 44px touch targets. |
| `after/` | `schedule-open-390-light` | Mobile `Schedule` / `Hide schedule` disclosure opened by a real click, showing the schedule heading, description, enable toggle, interval, and local time window with the sticky shell visible. |
| `after/` | `editor-1440-light-top`, `editor-1440-light-secondary`, `editor-1440-light-policy`, `editor-390-light-top`, `editor-390-light-secondary`, `editor-390-light-policy` | Create/edit editor opened on mobile through `New search profile` and visible by default on desktop. Shows the grouped `Optional technology preferences` + `Campaign configuration and limits` block, document/automation policy copy, campaign limits, and the always-off external submission note. |

Tall mobile element screenshots can show the shared sticky shell stitched at
the scroll boundary; interactive schedule/editor captures use the real
viewport so the shell is seen as a user sees it.

## Presentation changes

- **List hierarchy:** both saved-search tables now order columns
  `Search and criteria`, `Status`, `Scope`, `Actions`, so run state
  (`Search enabled`, `Search paused`, `View only`) sits next to the search name
  before scope/updated metadata. Row state classes (`is-enabled`, `is-paused`,
  `is-view-only`) support scanning without changing row landmarks.
- **Explicit controls:** the manager header always labels the primary create
  control `New search profile` (instead of switching to `Creating search`), and
  row actions lead with the explicit search/pause controls (`Collect …`,
  `Pause search` / `Resume search`) followed by `Edit search`, `Schedule` /
  `Hide schedule`, and `Delete search`. The Jobs quick ledger leads with
  `Apply` / `Clear`, `Pause` / `Resume`, `Edit`, `Delete`. Controls stay
  visible; no control is hidden behind a menu.
- **Progressive disclosure that helps:** on `<=780px` viewports, schedule
  drawers and the secondary create/edit editor start collapsed while the list,
  run state, and explicit controls remain visible at rest. `Schedule` /
  `Hide schedule` and `New search profile` / `Hide form` / `Show form` retain
  `aria-expanded`, keep keyboard focus on the toggled control, and reopen
  before editing; an unsaved schedule draft still forces its drawer open.
  Desktop contracts are unchanged: schedules and the editor section remain
  open by default, preserving the existing browser-suite landmarks.
- **Grouped secondary editor sections:** the optional technology and campaign
  configuration/limits disclosures are styled as one joined surface with a
  shared border and inset body; the `Start with an example` helper remains a
  separate compact surface. Schedule and policy precedence copy is unchanged
  and stays visible: schedules queue local discovery only and never send a
  provider request; document/automation preferences do not enable the saved
  search schedule; external submission is always off and user review is always
  required.
- **Light and dark treatment:** the schedule drawer uses the semantic surface
  token with a contrasting inset window fieldset, and editor disclosures use
  the semantic surface token so they separate from the page background in both
  themes. Status chips, focus outlines, borders, and text use existing
  Career Ledger tokens only.
- **Focus and reduced motion:** disclosure summaries, saved-search name
  buttons, and schedule/editor toggles retain visible `3px` keyboard focus.
  `@media (prefers-reduced-motion: reduce)` disables disclosure/name
  transitions and smooth scroll; no new animation was introduced.
- **Mobile controls:** row actions use a two-column grid with `44px` minimum
  touch height, the primary `Collect …` action and single-action view-only rows
  span the full width, and editor actions stack full-width on mobile. No
  horizontal overflow was measured at `390px` or `1440px` in either theme.

## Measured changes (`before-metrics.json` -> `after-metrics.json`)

- Saved Searches manager section height: desktop `3505px` -> `3283px`
  (`-6.3%`); mobile `5371px` -> `2122px` (`-60.5%`).
- Full document scroll height on Sources: desktop `9356px` -> `9134px`
  (`-2.4%`); mobile `13935px` -> `10686px` (`-23.3%`).
- Saved-search table region height: desktop `1200px` -> `985px` (`-17.9%`);
  mobile `1822px` -> `916px` (`-49.7%`).
- Mobile editor wrapper at rest: `2517px` full form -> `166px` compact header
  (`New search profile` opens the same three disclosure sections, all open).
- Desktop editor wrapper: `1667px` -> `1660px`; all three contract
  disclosures stay open by default.
- Jobs quick ledger height: desktop `687px` -> `687px` (unchanged); mobile
  `1182px` -> `1350px` (`+14.2%`) from the explicit two-column `44px` touch
  action grid.
- Horizontal overflow at `1440px` and `390px`: `false` before and after in
  light and dark.
- Run state/control checks after: `New search profile`, `Save search`,
  `Search enabled`, `Search paused`, `View only`, `Pause search`,
  `Resume search`, and `Collect …` all present/visible; at mobile rest the
  editor form is disclosed on demand (create control visible) and opens all
  three editor disclosures with policy and external-submission copy visible.
- Capture run safety: `0` external requests, `0` non-GET writes, `0` page
  errors.

## Ownership, mounted boundary, and exclusions

- **Base / workspace:** `MulattoTech/ui-67-saved-search-list` at clean
  `origin/main` `02cfbbf46e6c8a5c927a4c238925e55d6155051b` before edits.
- **Mounted boundary verified:** `apps/web/src/main.tsx` already mounts
  `SavedSearchQuickLedger` in the Jobs screen and
  `SavedSearchesManagerSection` in Sources with the existing editor form and
  `CampaignAnalytics` slots. `main.tsx` was **not** changed; the editor form
  markup and its `start with an example` / optional technology / campaign
  configuration sections remain owned by `main.tsx`, and only their local
  presentation container/class styling in `saved-searches.css` and the
  dedicated Saved Searches components was changed.
- **Existing writers and held branches reconciled:** dirty worktrees and
  held UI branches (`MulattoTech/ui-67-*`, `MulattoTech/review-67-*`) were
  inspected without editing them. No dirty file or active worktree overlapped
  `saved-searches-panel.tsx`, `saved-searches-panel.test.tsx`,
  `saved-search-schedule.tsx`, or `saved-searches.css`. Held-branch diffs for
  the Saved Searches panel, schedule, and test files were empty against
  `origin/main`; the only held UI branch differences touching `main.tsx` were
  unrelated screens and were left untouched. `saved-searches.css` is shared
  with held #156 Campaign Analytics work: branch
  `MulattoTech/mounted-156-run-readback`
  (`9f8a0ddd1`, `feat(campaign): show persisted continuous-flow run readback
  (Refs #156, stays open)`) adds 58 lines of `.campaign-run-flow*` rules to
  this same file. Those held #156 changes were excluded and left untouched;
  this slice edits only Saved Searches selectors and leaves the baseline
  Campaign Analytics and SearchProfileSuggestions blocks unchanged. Merging
  this slice with held #156 requires reconciling both additions in the shared
  `saved-searches.css`.
- **Files owned/changed in this slice:**
  - `apps/web/src/saved-searches-panel.tsx`
  - `apps/web/src/saved-search-schedule.tsx` (responsive wrapper markup only;
    labels, validation, scheduler payload, and disabled/error semantics
    unchanged)
  - `apps/web/src/saved-searches.css` (Saved Searches selectors only)
  - `apps/web/src/saved-searches-panel.test.tsx` (direct assertions)
  - `apps/web/src/saved-search-schedule.test.tsx` (unchanged; verified)
  - `tests/browser/test_saved_search_presentation_67.py` (new)
  - `docs/design/screenshots/67-saved-searches/` (sanitized captures, metrics,
    README)
- **Excluded and not changed:** Campaign Analytics `#156/#2282` files,
  CampaignConfigurationEditor semantics/tests, Jobs filters, Pipeline,
  Automation, shared `main.tsx`, app shell/navigation/locale catalogs,
  `style.css`, shared UI components, API/persistence/policy code. No PR,
  branch push, deploy, real data, or broad test suite was used.

## Checks executed (final working tree)

- `npm ci --prefix apps/web` — pinned `package-lock.json`, 232 packages; no
  lockfile changes.
- `npm --prefix apps/web run typecheck` — PASS.
- `npm --prefix apps/web run build` — PASS (TypeScript + Vite).
- Targeted ESLint on changed TypeScript files (`eslint src/saved-searches-panel.tsx
  src/saved-search-schedule.tsx src/saved-searches-panel.test.tsx` in
  `apps/web`) — PASS.
- Targeted Vitest, one file at a time:
  - `src/saved-searches-panel.test.tsx` — 6 tests PASS.
  - `src/saved-search-schedule.test.tsx` — 8 tests PASS.
- Targeted headless Chromium, one file at a time:
  - `tests/browser/test_saved_search_presentation_67.py` — 1 passed
    (1440/390, light/dark, grouped editor disclosures, schedule/policy
    precedence copy, keyboard focus, reduced motion, contrast, quick ledger,
    overflow, zero external requests/writes/page errors).
  - `tests/browser/test_saved_search_schedule.py` — 2 passed (existing
    desktop schedule contracts).
  - `tests/browser/test_saved_search_delete.py` — 1 passed (existing manager
    edit/delete landmarks).
- `python -m py_compile tests/browser/test_saved_search_presentation_67.py` —
  PASS.
- `git diff --check` — PASS.

## Known limitations / notes

- Existing browser contracts keep schedule drawers and all editor disclosures
  open by default on desktop; mobile defaults collapse schedule drawers and the
  editor header only, so desktop flows and existing schedule/seed/campaign
  tests are unchanged. An unsaved schedule draft still keeps its drawer open.
- The editor form and its three native disclosures remain in `main.tsx` and
  are not re-mounted or reordered; secondary sections are visually grouped by
  local CSS because `main.tsx` is out of scope. Their `open` defaults and native
  disclosure behavior are preserved.
- `apps/web/src/saved-searches.css` also carries held #156 Campaign Analytics
  CSS (`.campaign-run-flow*`) on `MulattoTech/mounted-156-run-readback`
  (`9f8a0ddd1`); that held change is excluded from this standalone slice and
  must be reconciled alongside the Saved Searches selector changes.
- Presentation copy remains English as on baseline; locale catalogs and shared
  shell were not changed.
- No PR, push, deployment, or external submission was performed; this is a
  local committed slice with the exact commit recorded in the worker report.
