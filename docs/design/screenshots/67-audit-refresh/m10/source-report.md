# M10 mobile source relationship graph — bounded local visual evidence

## Scope and boundaries

- **Issue/finding:** M10 "Source relationship graph clipped on mobile" in `docs/design/ui-audit.md` (item 67, stays open).
- **Exact revision tested:** `4657d5ec95800969523dab88a7f5960cb463bb0a` (detached HEAD in fresh isolated worktree `H:/DEV/Orca/workspaces/MJobs/ui67-m10-evidence-4657d5ec`).
  - Hash re-checked with `git rev-parse HEAD` immediately before package install, before build, and before the evidence run.
  - Tracked tree remained clean (`git status --short` empty; `git diff --stat` empty; `git diff --check` clean). Only gitignored `apps/web/node_modules`, `apps/web/dist`, `__pycache__`, and the evidence `outputs/ui67-m10-evidence-4657d5ec` directory exist.
- **No production changes** to `apps/web` source/CSS, shared focus implementation, or design docs. No commit, push, PR, publication, external request, or external data.
- **Evidence-only writes:** all custom scripts, reports, screenshots, temp SQLite DB, browser temp files, and npm cache are under this worktree's `outputs/ui67-m10-evidence-4657d5ec/`.

## Install and build

- `npm --prefix apps/web ci --no-audit --no-fund` (locked package-lock) → exit 0, 232 packages, no lockfile change.
- `npm --prefix apps/web run build` (`tsc --noEmit && vite build`) → exit 0, Vite 8.4.4, `dist/index.html`, `index-DZda8VuT.css`, `index-DGbi0Q2c.js`; only the existing >500 kB chunk warning.
- Python runtime: Python 3.12.10; Playwright 1.66.1 with headless Chromium 161.0.8219.4 from the existing environment. No `SOURCE_COLLECTION_FAILED` or Playwright import/version failure occurred, so the worktree-local pinned `.venv` fallback was not required.

## Fictional populated local fixture

- Isolated temporary SQLite database (`tmp/m10-evidence.db`) migrated and seeded with fictional data only: profile `Rowan Evidence` (`rowan@example.test`), 4 companies, 5 employer sources, 6 jobs, 6 postings, 6 routes, and 3 applications.
- Resulting graph: **30 nodes · 26 links**, covering all six node types and all five edge types.
- Ephemeral loopback FastAPI server served the built web bundle; every non-loopback request was aborted by the Playwright route guard. Zero external requests and zero page errors in all five runs. Server was stopped and SQLite engine disposed at the end.
- Mobile navigation used the real More sheet → Sources entry (`button.more-sheet-item[data-navigation-anchor="sources"]`); desktop used Main navigation → Sources. First-run wizard hidden for the fictional profile in localStorage.

## Headless checks and observations

Full machine-readable results: `m10-evidence-results.json` (180 checks: 166 passed, 14 failed across 3 distinct observations; no harness crash, clean exit 0).

### Passed behavior

- **Open/expand:** keyboard Tab reaches the disclosure summary with a visible 3px solid focus ring; Enter opens the graph. Summary shows `30 nodes · 26 links`.
- **Graph categories:** all six node type labels render inline inside nodes (`Company`, `Employer source`, `Feed posting`, `Canonical job`, `Application route`, `Application`); all 26 relationship buttons render the five edge type labels and endpoint labels; headings `Selected graph item` and `Relationships` are present.
- **Scroll/pan:** map is an `overflow: auto` region with `min-width: 1280px` SVG. Mobile client widths 260px (320) / 330px (390) vs scrollWidth 1304px; max horizontal pan 1044px / 974px. Desktop 1440 client width 1064px vs scrollWidth 1304px (max pan 240px).
  - Initial view shows the left Company column and keeps the Application column off-screen.
  - Keyboard ArrowRight pans the focused map; horizontal pointer-wheel pans it in every viewport/theme.
  - Programmatic max-right scroll makes the last Application node fully visible; `pan-right` screenshots confirm all rightmost nodes are reachable without clipping.
  - Page horizontal fit: document scrollWidth equals viewport width at 320, 390, and 1440; no page-level horizontal overflow.
- **Keyboard controls:** Tab from summary reaches role=region "Relationship map" with 3px solid outline; Tab reaches SVG `role=button` nodes with 3px stroke focus indicator; Space and Enter each select nodes and update `aria-pressed`/`Selected graph item`; Enter on the last relationship button selects the edge (`aria-pressed=true`, selected edge button, one 3px accent path, Relationship details).
- **Themes/contrast:** `data-theme` matches light/dark. Computed SVG text contrast: light min 6.48 (type) / 15.55 (label); dark min 7.74 / 12.23. Dark and light captures show readable node/relationship text.
- **Manual bottom clearance:** after manually positioning the last relationship above the fixed bar, it is hit-testable and visible; page end clears the fixed bottom nav (layout `padding-bottom: 76px`, footer above nav). Mobile bottom nav is fixed; topbar sticky.
- **No errors:** no page errors or external requests in any of the five scenarios.

### Observed failures / residual M10 gaps

1. **Fixed bottom nav covers keyboard-focused relationship button (all 4 mobile scenarios).**
   - Repro: starting from the previous relationship button positioned just above the fixed bottom nav, pressing Tab to the last relationship button leaves the focused button underneath the nav because the browser treats its layout box as inside the viewport and does not account for the fixed overlay; CSS only gives `input:focus, textarea:focus` a bottom scroll margin, not buttons or graph controls.
   - 320×800: focused button rect `top=736.44, bottom=792.83`; fixed bottom nav `top=734.63, bottom=800`. `elementFromPoint` hits the nav's icon `<svg>`, not the button; computed focus ring is `3px solid`, but it is painted under the nav.
   - 390×844: button `top=780.31, bottom=836.70`; nav `top=778.63, bottom=844`; same obscured hit test.
   - Enter still activates the hidden focused button, so keyboard selection state passes, but focus visibility and pointer hit target fail fixed-navigation clearance. Captures: `m10-{320,390}-{light,dark}-last-relationship-focus.png`.
2. **Node labels overflow their 184px node boxes (identical at all viewports/themes).**
   - Four labels extend past the node box right edge even after the 27-character ellipsis truncation:
     - `Autonomy Simulation Engine…` +11.11px
     - `Community Health Data Coor…` +11.96px
     - `Embedded Controls Technici…` +5.67px
     - `Harborlight Autonomous Sys…` +9.66px
   - Two more intrude into the intended 8px right padding without crossing the border: `Senior Data Platform Engin…` (+6.60px past padding) and `greenhouse · northwind-labs` (+6.28px past padding).
   - Visible in `m10-320-*-graph.png`, `m10-390-*-graph.png`, and `m10-1440-light-desktop.png`; the ellipsis touches/crosses the card border.
3. **No dedicated legend element.**
   - `legend`, `[role=legend]`, `.legend`, and `.source-relationship-legend` count is 0 across all scenarios. Node types are conveyed by inline text inside each node; edge types appear only in the Relationships list. Counts are in the summary chip. If the M10 acceptance expects a legend, it is absent; if inline labels count as the legend, all six node types and five edge types are present and readable.

### Additional visual/UX observations

- At 1440×900 the map still needs 240px horizontal pan to reveal the Application column (`m10-1440-light-desktop.png` vs `m10-1440-light-pan-right.png`).
- The sticky mobile topbar is 252px tall at both 320×800 and 390×844, consuming roughly 30% of the viewport before the graph map; the map itself is ~600px tall.
- No visible scrollbar or explicit pan affordance appears inside the map in the mobile captures; touch/keyboard/pointer scrolling still reaches all columns. This is a discoverability note, not a functional scroll failure.

## Observed verdict

**PARTIAL — NO-GO for closing M10.** Mobile horizontal scroll/pan, responsive page fit, keyboard activation, light/dark rendering, and label/edge coverage work on exact preview `4657d5ec`. Residual node-label overflow (up to ~12px past node borders), missing dedicated legend, and the fixed bottom-nav keyboard focus occlusion keep M10 open.

## Screenshots (`screenshots/`)

Primary captures (320/390 light+dark and desktop comparison):

- `m10-320-light-graph.png` — 320×800 light, graph expanded at top, map at initial left column.
- `m10-320-dark-graph.png` — 320×800 dark, same.
- `m10-390-light-graph.png` — 390×844 light, same.
- `m10-390-dark-graph.png` — 390×844 dark, same.
- `m10-1440-light-desktop.png` — 1440×900 light desktop comparison, graph expanded at top.

Supporting captures:

- `m10-{320,390}-{light,dark}-pan-right.png` — map panned to max right showing Application nodes.
- `m10-{320,390}-{light,dark}-relationships.png` — selected edge, details/Relationships region manually scrolled clear of fixed nav.
- `m10-{320,390}-{light,dark}-last-relationship-focus.png` — keyboard Tab focus state showing the last relationship obscured by fixed bottom nav.
- `m10-1440-light-pan-right.png` — desktop panned right to show Application column.

## Reproduction

```powershell
$wt = "H:/DEV/Orca/workspaces/MJobs/ui67-m10-evidence-4657d5ec"
git -C $wt rev-parse HEAD   # must be 4657d5ec95800969523dab88a7f5960cb463bb0a
$env:npm_config_cache = "$wt/outputs/ui67-m10-evidence-4657d5ec/npm-cache"
npm --prefix "$wt/apps/web" ci --no-audit --no-fund
npm --prefix "$wt/apps/web" run build
$ev = "$wt/outputs/ui67-m10-evidence-4657d5ec"
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:TEMP = "$ev/tmp"; $env:TMP = "$ev/tmp"; $env:TMPDIR = "$ev/tmp"
Push-Location $wt; python "$ev/run_m10_evidence.py"; Pop-Location
```

## Limitations

- Fictional 30-node/26-link graph only; graph truncation (300 nodes/600 edges), empty/error states, and extreme label lengths were not exercised.
- Headless Chromium only; pointer-wheel and keyboard/scrollLeft panning were tested, not real touch-drag gestures or screen readers.
- Contrast values are computed from rendered SVG fill vs node rect fill, not a full WCAG/Impeccable audit; reduced-motion was not separately exercised for the chevron transition.
- This is a bounded evidence slice, not acceptance closure, promotion, or publication.
