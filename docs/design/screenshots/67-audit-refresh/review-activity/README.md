# Fresh Review Queue and Activity state evidence (ctx_f4e813661b8c)

Representative sanitized captures from the authorized fresh headless synthetic
artifact folder for **Review Queue** and **Activity** only at exact combined
preview base `4657d5ec95800969523dab88a7f5960cb463bb0a`
(`fix(web): keep Profile section nav above fixed nav at 320px (item 67)`).

- **Source evidence root (only authorized fresh artifact folder used):**
  `H:/MJobs-Local/reports/ui67-review-activity-4657d5ec9-20261226`
- **Source dispatch / task:** `ctx_f4e813661b8c` / `task_cf08ea766484`
- **Exact preview tree:** `606457eca21748e836be9f72447443fbbc536a55`
- **Web tree at candidate:** `a27617b15f1330219aeba64ca3e73b7294ce3162`
- **Exact capture date (UTC):** `2026-12-26T08:29:00.965221+00:00`
  (`2026-12-26 02:29:00 America/Chicago`, UTC−06:00)
- **Build:** pinned `npm --prefix apps/web ci --no-audit --no-fund` and
  `npm --prefix apps/web run build` passed; `dist/index.html` SHA-256
  `fb8f0c6db7535045795ec9cb006e2b0027b8c89bf7349539f79ca0ca8232f990`;
  Playwright `1.66.1`, headless Chromium `161.0.8219.4`, Python `3.12.10`.
- **Source manifest:** `manifest.json`, 211,004 bytes, SHA-256
  `ad00dd9498a4d7eb71c4e15464bf9068da6400b762e833a7feb8f0d259d0a575`;
  **source README:** SHA-256
  `b7e04e2dca70154d2dc51a48a55dc459eb436f496dbc4a5e1563a8fb3ffab0e8`;
  **source harness:** SHA-256
  `b789fef1ba67e71e422e24d54b47d925624a224ba1bd5cf95249649f713fe21b`.
  Exact hashes and all 25 verified source capture entries are in
  [manifest.json](manifest.json).
- **Representative tracking:** 10 of 25 source captures copied here
  (`review-queue/` 5, `activity/` 5); 10/10 copy SHA-256 values match their
  exact source files, and all 25/25 source capture hashes were verified
  against the source manifest. Representative copies were visually inspected
  from source; tracked copies are byte-identical.
- **Base note:** these captures are on exact preview `4657d5ec` and do not
  include later focus-clearance, graph, Jobs or setup patches. This docs
  refresh changes only `docs/design/`.

## Evidence types — real fixture API vs mocked Activity GET vs controlled EventSource abort

| Route | Backend / evidence type | Request facts recorded in manifest |
|---|---|---|
| **Review Queue** (route tab showing `ApplicationReviewQueue` + its `DailyReviewInboxConnected` child) | **Real isolated loopback FastAPI app backed by per-state temporary SQLite database.** Blockers are derived by the actual `services.applications.review_queue.derive_review_blockers`; daily inbox is read from the actual `/profiles/fixture/daily-review-inbox` endpoint. | Only synthetic local route fulfillment is deterministic `GET /readiness` (degraded: 3 unavailable — queue, worker, scheduler). Zero aborted local requests, zero error entries, zero external/non-GET/HTTP/page errors; fixture SQLite bytes and row counts unchanged. |
| **Activity** (route tab showing `ActivityLedger` and its connected sections) | **Real isolated loopback FastAPI app with deterministic fictional localhost JSON supplied through Playwright route fulfillment for the Activity panel GETs** (`GET /operations`, `GET /operations/dead-letter-queue`, `GET /profiles/fixture/audit-history`, `GET /profiles/fixture/company-discovery/activity`, `GET /profiles/fixture/company-discovery/queue`, `GET /profiles/fixture/operations/progress`, `GET /profiles/fixture/search-history`, `GET /retention/policy`, `GET /retention/preview`, `GET /worker-health`, plus synthetic `GET /readiness`), **plus a controlled local abort of `GET /profiles/fixture/operations/progress/events`** once per Activity capture so the component falls back to the fulfilled progress GET. | The aborted progress event stream is the only console entry (`Failed to load resource: net::ERR_FAILED`) and the only non-200/aborted local request; still zero HTTP errors, zero page errors, zero external/non-GET requests. SQLite fixture bytes/counts unchanged. The `/readiness` JSON is deterministic synthetic degraded for both routes and is **not** a real local-service health claim. |

All data is fictional `.example.test` fixture data; navigation used the real
rendered UI (`cli.ui_navigation.navigate_to_tab`), wizard deferred, profile
`fixture` (`Morgan Example`), fresh context per capture, reduced motion,
`en-US`, `America/Chicago`, device scale factor 1, service workers blocked;
non-loopback and all non-GET/HEAD/OPTIONS requests aborted and recorded.

## Capture matrix and observed states

Source matrix: 3 states (`empty`, `populated`, `long-result`) × 3 viewports
(`1440×900`, `390×844`, `320×800`) × 2 routes = 25 PNGs including scrolled
child views; one theme per viewport (1440 light, 390 dark, 320 light), with
Activity `populated` using alternate themes (1440 dark, 390 light, 320 dark)
to avoid duplicating existing audit-refresh Activity captures. No Jobs or
setup captures are included.

| Route / state | Verified observed content |
|---|---|
| Review Queue `empty` | `0 known blockers`; “Nothing awaiting review”; daily inbox `0 items` / “No daily items” |
| Review Queue `populated` | `4 known blockers`: AUTH_REQUIRED/MOCK login, simulated CAPTCHA, FAIL preflight (2 missing questions), sensitive-question preflight; daily inbox `4 items` |
| Review Queue `long-result` | `26 known blockers` including one 20-question preflight detail and `60` question detail rows; daily inbox `25 shown` with bounded-batch note; 390 page 24,709px, 320 page 28,499px, zero overflow |
| Activity `empty` | Audit/search/discovery/queue/dead-letter/operations/workers zero; all empty messages; readiness list shows configuration/database/workers Ready and queue/worker/scheduler Unavailable (deterministic synthetic `/readiness`) |
| Activity `populated` | `22 recorded` audit events, `3` search runs, `5` discovery rows, `3` discovery queue rows, `2` dead letters, `2` recorded operations, `2` progress cards, `2` worker queues |
| Activity `long-result` | `60 recorded` audit events, `12` search runs, `12` discovery rows, `10` discovery queue rows, dead-letter count `9` with `8` rows shown (bounded-list note), `8` recorded operations, `8` progress cards, `5` worker queues; 390 page 15,169px, 320 page 16,476px |

Measured across all 25 captures: **0px document and owned-element horizontal
overflow** at 320/390/1440; intended internal scroll regions remain contained
(e.g. `Scrollable search history` 356/1225px, `Scrollable worker queue health`
356/620px, retention table 356/480px at 390); focus after navigation is
`MAIN#main-content` and `aria-current="page"` marks the actual selected
destination (Review Queue; desktop/panel Activity or mobile `More · Activity`);
`data-theme` matches requested theme; persistent
`Manual review only / External submission OFF` visible in every capture and
Review Queue footer retains `External submission remains OFF`.

## Representative tracked captures (10 of 25 verified source captures)

| Capture | Viewport / theme | Route / state / observed purpose |
|---|---|---|
| [review-queue/empty-390-dark.png](review-queue/empty-390-dark.png) | 390×844 dark | Review Queue empty: 0 blockers, empty message, active Review Queue bottom nav |
| [review-queue/populated-1440-light.png](review-queue/populated-1440-light.png) | 1440×900 light | Review Queue populated: 4 typed blockers and populated daily inbox count |
| [review-queue/populated-390-dark-inbox.png](review-queue/populated-390-dark-inbox.png) | 390×844 dark | Scrolled to populated `Daily matched jobs` child (4 items; review day/timezone/cutoff/batch scope) |
| [review-queue/long-result-320-light.png](review-queue/long-result-320-light.png) | 320×800 light | Review Queue long-result: 26 known blockers at 320 light, zero overflow |
| [review-queue/long-result-390-dark-long-details.png](review-queue/long-result-390-dark-long-details.png) | 390×844 dark | Scrolled to long 20-question preflight item; long title/IDs/questions wrap read-only |
| [activity/empty-390-dark-system.png](activity/empty-390-dark-system.png) | 390×844 dark | Scrolled to System & retention: Service health readiness list (queue/worker/scheduler Unavailable from synthetic `/readiness`) |
| [activity/populated-1440-dark.png](activity/populated-1440-dark.png) | 1440×900 dark | Activity populated alternate dark theme: 22 audit events, 1 active work, 2 dead letters |
| [activity/populated-390-light-operations.png](activity/populated-390-light-operations.png) | 390×844 light | Scrolled to Operations band top: Background operations progress card visible; recorded operations/dead-letter rows follow below fold |
| [activity/long-result-1440-light.png](activity/long-result-1440-light.png) | 1440×900 light | Activity long-result: 60 audit events, 3 active work, 9 dead letters, long audit subject visible |
| [activity/long-result-390-dark-audit-list.png](activity/long-result-390-dark-audit-list.png) | 390×844 dark | Scrolled to audit history region with internal scroll advanced; long subjects/type chips wrap |

Visual inspection notes: Review Queue captures show heading “Review application
blockers.”, active `Review Queue` destination, blocker badges/counts
(`0 known blockers`, `4 known blockers`, `26 known blockers`), readable
fictional company/title text, long wrapping, and the daily inbox child
day/timezone/cutoff/batch scope; Activity captures show heading “See what is
happening.”, active `Activity` destination (including mobile
`More · Activity`), populated/long counts, the Operations progress card and
the synthetic readiness availability list. Light/dark themes, persistent safety
wording and fictional `.example.test` data match the expected route states.

## Unresolved behavior and limits (preserved)

- **Existing open keyboard focus-clearance finding is not re-tested or
  closed here.** This evidence verified only post-navigation
  `MAIN#main-content` focus and the selected `aria-current` destination, not
  forward/reverse Tab focus-ring clearance.
- **Existing open M10 graph, Jobs quick-nav/validation/accessibility, setup
  and long-stack findings are outside this scope and untouched.** No focus or
  graph patch is included or implied.
- **Activity is mocked GET + controlled abort, not a real service-health
  claim:** deterministic fictional localhost JSON supplies the Activity panel
  GETs; `GET /profiles/fixture/operations/progress/events` is intentionally
  aborted locally once per Activity capture, causing the single console
  `Failed to load resource: net::ERR_FAILED` entry and fallback to the
  fulfilled progress GET; both routes share deterministic synthetic degraded
  `/readiness` (3 unavailable) for stable labels. The dead-letter long-result
  fixture sets `count=9` with 8 shown rows to exercise the bounded-list note.
- **No claims beyond scope:** local headless synthetic preview only; no screen
  reader, physical device, real browser zoom/200% matrix, complete
  WCAG/Impeccable audit, full test suite, hosted CI, deployment, publication,
  merge or acceptance closure. Review Queue has no independent screen-review
  GO recorded here; Activity slice history is unchanged. Source `scratch/` is
  debug-only and not copied; old evidence folders were not opened.
