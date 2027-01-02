# UI/UX item 67 — final candidate audit evidence (`cc616f5a`) and setup-fit recheck (`b99836c1`)

Preserved, local-only audit evidence for the exact UI checkpoint
`cc616f5a4b1654774a175e641bd7db53af648db0` and the separate scoped setup-fit
recheck on its exact child `b99836c1a9854f84e14504aec9a336360540e2d4`. This folder
is a docs-only evidence preservation: no product code, runtime, browser rerun,
download, GUI, old evidence folder, Docker, publication or final acceptance
promotion is involved. It does not claim release, merge, publication, final
Impeccable acceptance or full WCAG/general acceptance.

## Authorized source reports

| Report | Exact source | Scope / counts |
|---|---|---|
| Final candidate audit | `H:/MJobs-Local/reports/ui67-final-candidate-audit-cc616f5a-20261226/` (`report.md`, `results.json`, `screenshots.txt`, `shots/`) | Independent local final-candidate usability/accessibility audit on exact `cc616f5a4b1654774a175e641bd7db53af648db0` (tree `fdd9d2196d28efdcccc53f22ed36b47bcdf2beab`, parent `a988fac1b6f8053cbd53785432c6006c2a5bb1b1`, protected base `8016a88fe7498d7e9376380f99172fd0871f7157`), started `2026-12-26T11:17:37Z`, finished `2026-12-26T11:22:05Z`. **48 captured states** = seven core routes (Dashboard, Jobs, Applications, Settings, Documents, Sources, Review Queue) × three viewports (320×800, 390×844, 1440×900) × two themes (light, dark) = 42, plus Jobs detail × three viewports × two themes = 6. **99 source PNGs** in `shots/` with SHA-256 in `screenshots.txt`. |
| Scoped setup-fit recheck | `H:/MJobs-Local/reports/ui67-setup-fit-recheck-b99836c1-20261226/` (`report.md`, `results.json`, `screenshots.txt`, `shots/`) | Independent scoped recheck on exact child `b99836c1a9854f84e14504aec9a336360540e2d4` (tree `f89afd9f8b0c9bfcf9b06ec0bba266dfa4b73bb4`, parent `cc616f5a4b1654774a175e641bd7db53af648db0`), started `2026-12-26T11:42:49Z`, finished `2026-12-26T11:44:02Z`. **30-case independent fix matrix** = 320/390/1440 × light/dark × Applications/Settings/Review Queue/Documents/Sources; **35 source PNGs** in `shots/` with SHA-256 in `screenshots.txt`. |

Exact report/results/inventory file hashes and every source screenshot hash are
bound in `manifest.json` (`source_reports` and `source_capture_inventories`).
The final-candidate report records 99 PNGs in `screenshots.txt` (the audit
harness's `aggregate.screenshots` counter is 97; the 99-entry inventory is the
authoritative capture list bound here).

### Harness and Impeccable boundary

The audit used the repository's **instructions-only Impeccable adaptation**
(`.agents/skills/impeccable/SKILL.md`, `reference/operate.md`,
`reference/craft-floor.md`) together with the tracked design guidance, and an
independent **custom headless Python/Playwright Chromium harness** against a
fictional loopback `FIXTURE` SQLite fixture (`logs/audit.py`,
`logs/fixture_seed.py`, probes; Chromium `153.0.8010.12`, Playwright `1.63.0`).
No external Impeccable engine, launcher or tool was installed, launched or
accessed. This evidence is not a full WCAG 2.2 AA or general acceptance audit.

## Finding status

- **Medium — RESOLVED on `b99836c1` (scoped recheck only):** on `cc616f5a`,
  fresh non-deferred compact first-run setup at 320×800 light overflowed
  horizontally by **55px** (`documentScrollWidth 375` vs `innerWidth 320`) on
  Applications, Settings, Review Queue, Documents and Sources (Dashboard
  overflow 0). On `b99836c1`, the independent 30/30 matrix reports `30/30 fit`,
  `30/30 keyboard`, `30/30 wrapFit`, `30/30 safety`, 0 overflow at 320/390/1440
  and 0 case errors. `b99836c1` changes only `apps/web/src/style.css` (git blob
  `cfc7522644f57280134f3ec868ecf12472630fc0`) and
  `tests/browser/test_setup_navigation_67.py` (git blob
  `0c3b29cbf587d9a935e166349080f85f9144a599`); the exact targeted pytest
  `test_sources_entry_and_route_scoped_setup` passed (`1 passed in 13.57s`).
  This scoped resolution is not a full-audit rerun, release decision or
  acceptance promotion.
- **Low — Desktop Documents intentional anchor caveat preserved:** at
  1440×900 Documents arrival on `cc616f5a` (and unchanged on `b99836c1`),
  `scrollY=247`, static `.app-topbar` is `top=-247` (topbar safety text is out
  of view), while the sticky desktop sidebar still shows `Manual review only /
  External submission OFF`; there is no safety-wording loss or clipped
  content, mobile Documents keeps a sticky topbar, and the `b99836c1`
  `style.css` change is inside the mobile `max-width:780px` compact-setup block
  only. Not changed or widened here.
- **M10 — HELD:** the relationship-graph issue remains held/open; the graph is
  present in Sources but was **not opened or tested** and no M10 retry ran.
- **Real zoom — NOT_RUN:** no real browser zoom UI/shortcut or full 200% matrix
  was exercised; the separately reviewed CSS 200% reflow receipt remains
  separate and was not widened or promoted.
- **Other limits:** no full unit/integration/browser suites, hosted CI,
  screen reader/physical AT, physical device/soft keyboard, High Contrast,
  Safari/Firefox, all non-core destinations or complete state matrix; prior
  findings reconciliation on `cc616f5a` records Sources primary-nav entry,
  route-scoped compact setup, Jobs validation error association/placement,
  duplicate `Prepared` label and mobile bottom-nav focus rings as
  fixed/reconciled, with bottom-nav DOM order retained/documented residual.

## Tracked representative captures (10 PNGs)

Only a small, readable subset of already-inspected PNGs is copied here. Full
source inventories (99 + 35 PNGs) remain in the authorized report directories
and are hash-bound in `manifest.json`.

| Route / purpose | Tracked path | Source capture |
|---|---|---|
| Dashboard 1440×900 light | [captures/dashboard-1440-light.png](captures/dashboard-1440-light.png) | final candidate `shots/dashboard-1440-light.png` |
| Jobs 1440×900 light | [captures/jobs-1440-light.png](captures/jobs-1440-light.png) | final candidate `shots/jobs-1440-light.png` |
| Jobs detail 1440×900 light | [captures/jobs-detail-1440-light.png](captures/jobs-detail-1440-light.png) | final candidate `shots/jobs-detail-1440-light.png` |
| Applications 1440×900 light | [captures/applications-1440-light.png](captures/applications-1440-light.png) | final candidate `shots/applications-1440-light.png` |
| Settings 1440×900 light | [captures/settings-1440-light.png](captures/settings-1440-light.png) | final candidate `shots/settings-1440-light.png` |
| Documents 1440×900 light (low anchor caveat) | [captures/documents-1440-light.png](captures/documents-1440-light.png) | final candidate `shots/documents-1440-light.png` |
| Sources 1440×900 light | [captures/sources-1440-light.png](captures/sources-1440-light.png) | final candidate `shots/sources-1440-light.png` |
| Review Queue 1440×900 light | [captures/review-queue-1440-light.png](captures/review-queue-1440-light.png) | final candidate `shots/review-queue-1440-light.png` |
| Setup 320×800 light — before (`cc616f5a`) | [setup-320/before-applications-320-light-cc616f5a.png](setup-320/before-applications-320-light-cc616f5a.png) | final candidate `shots/setup-fresh-320-applications-light.png` |
| Setup 320×800 light — after (`b99836c1`) | [setup-320/after-applications-320-light-b99836c1.png](setup-320/after-applications-320-light-b99836c1.png) | setup-fit `shots/verified-320-light-Applications.png` |

**Matched 320px setup before/after:** both Applications captures are
320×800 light, fresh non-deferred `Setup 5/10` state. The `cc616f5a` before
shows `Continue setup` clipped and actions extending past the 288px panel
(`right=375` vs panel right 304; 55px document overflow); the `b99836c1` after
shows wrapped actions inside the panel (`max right=287` at 320, 44px minimum
button height, strip height 108.59px, overflow 0).

## Counts and hash validation

- Source captures referenced: **134 PNGs total** = 99 final-candidate audit
  (`48` states + interactions/full-page) + 35 setup-fit recheck (`30` matrix
  verified + 5 focus/expanded captures).
- Tracked representative copies: **10 PNGs** (8 route/detail captures + 2
  matched 320px setup before/after captures).
- All 10 tracked copies are byte-identical to their source shots and match the
  bytes/SHA-256 in each source report's `screenshots.txt`; all 99 + 35 source
  inventory entries were verified against the authorized report files when
  this manifest was generated. See [manifest.json](manifest.json).

## Boundaries

Secondary-route worker pending results and the protected-main composition are
separate and are not included. Older exact-tree captures remain dated and
distinct; historical docs were not overwritten and no product, test, capture,
ref or publication changes are part of this evidence folder.
