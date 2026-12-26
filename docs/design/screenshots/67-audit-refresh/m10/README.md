# M10 mobile source relationship graph — representative evidence (ctx_9fbb68440c82)

This folder tracks representative sanitized captures and a manifest for the
authorized new synthetic M10 report from dispatch `ctx_9fbb68440c82` on the
exact combined preview `4657d5ec95800969523dab88a7f5960cb463bb0a`. The
verbatim source report is [source-report.md](source-report.md); full hashes,
paths and exact summary metrics are in [manifest.json](manifest.json).

**Observed status: PARTIAL — NO-GO for closing M10.** The report confirmed
horizontal map pan, page fit, keyboard selection and theme readability, but
preserved three open findings: (1) fixed mobile bottom navigation covers a
keyboard-focused relationship button at both mobile widths/themes, (2) node
label text overflows its 184px box by up to ~12px even after 27-character
ellipsis truncation, and (3) there is no dedicated legend element. M10 stays
open.

## Exact source and scope

| Field | Exact value |
|---|---|
| Authorized report dispatch | `ctx_9fbb68440c82` (`H:/DEV/Orca/workspaces/MJobs/ui67-m10-evidence-4657d5ec/outputs/ui67-m10-evidence-4657d5ec`) |
| Exact preview / revision tested | `4657d5ec95800969523dab88a7f5960cb463bb0a` (detached worktree HEAD; tracked tree clean, no production changes) |
| Product source/executable bytes changed? | **No** — evidence-only writes under the source worktree's `outputs/`; this tracked docs refresh changes only `docs/design/` |
| Source report | `M10_EVIDENCE_REPORT.md`, SHA-256 `6b368d1bde438b43a2480b6cfe27f36336981502fc92d196e46f112671b80b44`; copied verbatim as [source-report.md](source-report.md) |
| Source machine results | `m10-evidence-results.json` (313,959 bytes), SHA-256 `12852140a165d98801688c4d00ad0fb3030ef5948ecfd5323fbcdf175ef6ffd5`; not copied in full, summary metrics recorded in [manifest.json](manifest.json) |
| Fixture | Fictional profile `Rowan Evidence` (`rowan@example.test`), 4 companies, 5 employer sources, 6 jobs, 6 postings, 6 routes, 3 applications; resulting graph **30 nodes · 26 links**, all six node types and five edge types |
| Exact scenarios | `320×800` light and dark, `390×844` light and dark, `1440×900` light; Playwright 1.66.1 headless Chromium `161.0.8219.4`; loopback-only server, non-loopback requests aborted; zero page errors/external requests. Desktop dark was **not** captured. |
| Checks | **180 checks: 166 passed, 14 failed** across 3 distinct observations (legend absent at all 5 scenarios, node-label fit failure at all 5, last-relationship fixed-nav clearance failure at 4 mobile scenarios) |

## Passed behavior recorded by the report

- Disclosure summary opens with keyboard Tab/Enter, visible 3px focus ring,
  `30 nodes · 26 links`; all six node type labels render inline and all 26
  relationship buttons render the five edge type labels/endpoints.
- Map is an `overflow: auto` region with SVG `min-width: 1280px`. Measured map
  client/scroll/max-pan widths: **260 / 1304 / 1044px at 320**,
  **330 / 1304 / 974px at 390**, **1064 / 1304 / 240px at 1440**. Initial view
  shows the left Company column and leaves the Application column off-screen;
  Keyboard ArrowRight and horizontal pointer-wheel pan it; max-right scroll
  makes the rightmost Application nodes fully visible (`m10-320-light-pan-right.png`,
  `m10-390-light-pan-right.png`, `m10-1440-light-pan-right.png` in the source
  set; representative desktop/320 pan-right captures are tracked here).
- Page horizontal fit passes at all five scenarios: document scroll width
  equals viewport width (`320`, `390`, `1440`); no page-level horizontal
  overflow. Keyboard Space/Enter select nodes and the last relationship
  (`aria-pressed`, selected edge/path, `Relationship details`). Manual bottom
  clearance after positioning the last relationship above the fixed bar
  passes; layout reserves `padding-bottom: 76px` so page end clears the nav.
- Computed SVG text contrast: light min type `6.48` / label `15.55`; dark min
  type `7.74` / label `12.23`. Light/dark captures show readable node and
  relationship text; persistent `Manual review only / External submission OFF`
  is visible.

## Open findings preserved (M10 remains open)

1. **Fixed bottom navigation covers the keyboard-focused last relationship
   button (all four mobile scenarios).** CSS only gives focused inputs/textareas
   a bottom scroll margin, not graph buttons. Starting from the previous
   relationship just above the fixed bar, Tab to the last relationship leaves
   it underneath the nav because the browser treats its layout box as inside
   the viewport and ignores the fixed overlay.
   - `320×800`: focused button `top=736.44, bottom=792.83`; fixed nav
     `top=734.63, bottom=800`; `elementFromPoint` hits the nav icon SVG, not
     the button; 3px focus ring is painted under the nav.
   - `390×844`: focused button `top=780.31, bottom=836.70`; fixed nav
     `top=778.63, bottom=844`; same obscured hit test.
   - Enter still activates the hidden button (selection state passes), but
     focus visibility and pointer hit target fail fixed-navigation clearance.
   - Representative captures: [m10-320-light-last-relationship-focus.png](m10-320-light-last-relationship-focus.png),
     [m10-390-dark-last-relationship-focus.png](m10-390-dark-last-relationship-focus.png).
     Full source set has all four `m10-{320,390}-{light,dark}-last-relationship-focus.png`.
2. **Node labels overflow their 184px node boxes identically at all five
   scenarios** even after 27-character ellipsis truncation:
   - `Autonomy Simulation Engine…` **+11.11px** past box
   - `Community Health Data Coor…` **+11.96px** past box
   - `Embedded Controls Technici…` **+5.67px** past box
   - `Harborlight Autonomous Sys…` **+9.66px** past box
   - Two more intrude into the intended 8px right padding without crossing the
     border: `Senior Data Platform Engin…` (+6.60px past padding) and
     `greenhouse · northwind-labs` (+6.28px past padding).
   - Visible in the graph captures; the ellipsis touches/crosses the card
     border. See [m10-320-light-graph.png](m10-320-light-graph.png),
     [m10-390-dark-graph.png](m10-390-dark-graph.png),
     [m10-1440-light-desktop.png](m10-1440-light-desktop.png).
3. **No dedicated legend element.** `legend`, `[role=legend]`, `.legend` and
   `.source-relationship-legend` count is 0 in all scenarios. Node types are
   inline inside nodes; edge types appear in the Relationships list; the
   summary chip shows counts. If M10 acceptance expects a dedicated legend it
   is absent; if inline labels count, all six node types and five edge types
   are present and readable.

Additional notes from the report: at `1440×900` the map still requires 240px
horizontal pan to reveal the Application column; the sticky mobile topbar is
**252px tall** at both 320 and 390, consuming roughly 30% of the viewport
before the ~600px graph map; no visible scrollbar or explicit pan affordance
appears inside the map in mobile captures (discoverability note, not a
functional scroll failure).

## Representative tracked captures (9 of 18 verified source captures)

Only these representative sanitized captures are copied into tracked docs;
the other nine source captures remain in the authorized source evidence folder
and all 18 source paths/hashes are recorded in [manifest.json](manifest.json).
Every tracked copy matched its source SHA-256, and copies were visually
inspected.

| Capture | Width × height / theme | Purpose |
|---|---|---|
| [m10-320-light-graph.png](m10-320-light-graph.png) | 320×800 light | Initial graph view; node-label clipping visible; disclosure focus ring |
| [m10-320-dark-graph.png](m10-320-dark-graph.png) | 320×800 dark | Same at dark theme |
| [m10-390-light-graph.png](m10-390-light-graph.png) | 390×844 light | Initial graph view at the second mobile width |
| [m10-390-dark-graph.png](m10-390-dark-graph.png) | 390×844 dark | Same at dark theme |
| [m10-1440-light-desktop.png](m10-1440-light-desktop.png) | 1440×900 light | Desktop comparison; Application column off-screen |
| [m10-1440-light-pan-right.png](m10-1440-light-pan-right.png) | 1440×900 light | Desktop pan-right showing Application column |
| [m10-320-light-pan-right.png](m10-320-light-pan-right.png) | 320×800 light | Mobile pan-right showing rightmost Application nodes reachable |
| [m10-320-light-last-relationship-focus.png](m10-320-light-last-relationship-focus.png) | 320×800 light | Open focus finding: last relationship under fixed bottom nav |
| [m10-390-dark-last-relationship-focus.png](m10-390-dark-last-relationship-focus.png) | 390×844 dark | Open focus finding at 390 dark |

Visual inspection notes: the 320 light graph visibly shows truncated node text
ending at/over the card border (`Harborlight Autonomous Sys…`); the focus
captures show the focused relationship row disappearing beneath the bottom bar
(only a blue focus-ring sliver at the nav edge); pan-right captures show the
Application nodes visible after horizontal scroll; dark and light captures
keep the persistent safety wording and readable text. All data is fictional
fixture data (`Rowan Evidence`, `.example.test` domains, fictional companies
and listings); no real account, resume, application, credential or personal
data appears.

## Limits and boundaries

- Fictional 30-node/26-link graph only; graph truncation (300 nodes/600
  edges), empty/error states and extreme label lengths were not exercised.
- Headless Chromium only; pointer-wheel and keyboard/scrollLeft panning were
  tested, not real touch-drag gestures or screen readers; reduced-motion was
  not separately exercised for the chevron transition.
- Contrast values are computed from rendered SVG fill vs node rect fill, not a
  full WCAG/Impeccable audit.
- This is a bounded evidence slice from `ctx_9fbb68440c82`, not acceptance
  closure, promotion, publication or release. M10 remains open; the current
  320/390 keyboard focus finding also remains open across the assembled
  candidate.
