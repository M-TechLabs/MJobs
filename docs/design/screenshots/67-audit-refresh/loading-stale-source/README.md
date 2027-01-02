# Fresh mounted loading and stale-source evidence on exact preview 4657d5ec (ctx_0e2450d607e0)

Representative sanitized captures for mounted **Jobs loading** and
**stale-source** states from
`H:/DEV/Orca/workspaces/MJobs/ui67-loading-stale-source-evidence/outputs/ui67-loading-stale-source-evidence-4657d5ec`
on exact combined preview base
`4657d5ec95800969523dab88a7f5960cb463bb0a`
(`fix(web): keep Profile section nav above fixed nav at 320px (item 67)`).

- **Source dispatch / task:** `ctx_0e2450d607e0` / `task_b1b0135becbc`
- **Exact preview tree:** `606457eca21748e836be9f72447443fbbc536a55`
- **Web tree at candidate:** `a27617b15f1330219aeba64ca3e73b7294ce3162`
- **Exact capture date (UTC):** `2026-12-26T08:57:01.650984+00:00`
  (`2026-12-26 02:57:01 America/Chicago`, UTC−06:00)
- **Source files / SHA-256:** `EVIDENCE_SUMMARY.md`
  `3a466f014c162f90b5d3ce30fac6426b45ed449200aa672b7ea0100a3dfc28fd`;
  `manifest.json`
  `ba782de9209c5fce4c5c6dfcd3f7a493bfe75c0f4df008dacb21c2c4c3bcafa8`;
  `provenance.json`
  `b3137fd4b9565ac66f51ba0c364d093a3fd6e874757fcaeed5fd0eaccca4de65`;
  `SHA256SUMS.txt`
  `1ed4988c3cddc23dc7ccaf8fa29b76693257d93a612bdd5aea9cdcfb20cca097`;
  harness `run_loading_stale_capture.py`
  `ffac9fcfa4b5eb4c2be735afc122b64d42c947006f3ff20ac6297329adfb6b7b`;
  `npm-ci.log`
  `ee73ee0f57b9bb819c293683d623afe152eb90fee380efa4c28f56ebedcd6f55`;
  `npm-build.log`
  `65738eb2fc8d1284ed84292248b4d33c7248f939c0099bca96ffaae050a39f93`.
- **Build/runtime:** fresh detached clone at exact `4657d5ec` (tracked tree
  clean before/after); pinned `npm --prefix apps/web ci --no-audit --no-fund
  --prefer-offline` and `npm --prefix apps/web run build` passed; built
  `dist/index.html` `fb8f0c6db7535045795ec9cb006e2b0027b8c89bf7349539f79ca0ca8232f990`,
  JS `04128eba...`, CSS `c31282b8...`; Playwright 1.66.1 headless Chromium
  `161.0.8219.4`, Python `3.12.10`.
- **Source verification:** 24 real mounted PNGs (`1,488,445` bytes) at
  320×800, 390×844, 1440×900 light/dark: mounted loading (6),
  mounted-loading-recovered (6), fixture stale Sources (6), simulated stale
  409 error (6). All **24/24** source screenshot hashes and **29/29**
  `SHA256SUMS.txt` entries verified. 12 representative copies tracked here
  (**12/12** copy SHA-256 match source, all unique; no duplicate source hashes);
  representative captures visually inspected. Exact hashes and source checks
  are in [manifest.json](manifest.json).
- **Network / safety audit:** all 474 browser requests were same-origin GET;
  zero external requests, zero non-read/write requests, zero page errors.
  The 24 console resource-status logs are expected fixture `/readiness` 503 and
  6 injected 409 stale `/sources` responses, not app errors. Fixture SQLite
  SHA-256 `c5f2405f075fc2eefc2bede5dd1a09e249b72d1b3eff09aab86fa8d05263544e`
  was byte-identical before/after and all table counts unchanged. Every capture
  has visible persistent `Manual review only / External submission OFF`,
  contextual safety banner, at least 5 visible disclosure elements, zero
  horizontal overflow, and viewport PNG dimensions.

**Post-review clarification addendum (docs-only):** This continuation (above
`ef596016`) leaves the baseline 12 PNG captures and their tracked
`manifest.json`/source provenance **unchanged**; it only records the boundaries
established by fresh review `ctx_aeb1385bd704` and the independently reviewed
local loading fix cited from `ctx_db6186b9e317`. The simulated captures remain
as synthetic-only probe evidence, not real-route behavior or product acceptance.
The byte-identical tracked `manifest.json` preserves the raw pre-review
`observed_findings_open` wording for provenance; this addendum supersedes that
wording for the synthetic-only profile-reset boundary.

## Real vs simulated (exactly)

| State | Real | Simulated / synthetic |
|---|---|---|
| **Mounted loading** | Built app at `4657d5ec`, mounted loopback FastAPI, and temporary fictional SQLite fixture are real. | Delay is **simulated at the browser transport layer**: same-origin `GET /jobs` is held in the Playwright route (4578–4781 ms observed across 6 captures, hard bound 10,000 ms), then released to prove recovery. Not a provider delay or server-side throttle. |
| **Stale-source fixture state** | Mounted Sources UI and read-only `GET /sources` from isolated loopback FastAPI are real. | Stale row is **synthetic fixture metadata** in temporary SQLite: `Northstar Synthetic Board`, `health_status=STALE`, `last_error=SOURCE_STALE_RESPONSE`, future `backoff_until=2030-01-01T00:00:00Z` (displayed 12/31/2029 6:00 PM local). Not a real provider failure/employer/fetch. |
| **Simulated stale response** | Built app at `4657d5ec`, isolated loopback fixture API/temp SQLite. | Same-origin `GET /sources` is **simulated in the browser route** with HTTP 409 `{"detail":{"code":"SOURCE_STALE","message":"Source response is stale. Refresh before collecting."}}`. No provider request or server error occurred. **Review `ctx_aeb1385bd704` established that a supported `GET /sources` only returns 200 in both FIXTURE and PERSONAL with no 409 path in its handler/helpers; this injected GET 409 is therefore an unsupported synthetic-only probe, not real route behavior.** |

The shell `Services degraded` state seen in captures is the fixture's real
`/readiness` 503 (unreachable Redis/workers/mock), incidental to these
captures and **not** new degraded-state coverage.

## Observed states and open UI issues (preserved)

- **Loading observation — temporary empty state instead of loading UI:**
  while the same-origin `GET /jobs` is held, Jobs renders
  `Showing 0 jobs on page 1` and the full empty state `No matching jobs yet.
  Clear your filters, load a fictional demo, or configure a public job board
  in Sources.` with `Manage sources` and `Capture a job` actions. There is
  **no** Jobs-list skeleton, **no** `aria-busy`, and **no** visible Jobs-list
  loading `role=status`/`aria-live` announcement (only the shell service
  status region exists on desktop). It therefore appears as a temporary empty
  state rather than the mockup's skeleton/`Loading records` state — **open UI
  observation retained**. After releasing the held `GET /jobs`, all 6 captures
  recover to **2 job cards** (`Cedar Labs / Platform Engineer`,
  `Brightline Works / Product Operations Lead`) and `Showing 2 jobs on page 1`;
  no page errors.
  **Separate local loading fix (cited as local evidence only):** independently
  reviewed local fix `2429b0e55191c257a326156d977344fe0707afb8` (parent
  `f857c7961850d20f755a9f0a927a519e23838f11`; scoped independent GO in review
  dispatch `ctx_db6186b9e317`) changes only `apps/web/src/jobs-screen.css`,
  `apps/web/src/main.tsx` and `tests/browser/test_jobs_initial_loading_67.py`,
  showing a visible 3-row `role=status` skeleton with `aria-busy` on initial
  hold, hiding the false empty/error/cards while held, releasing to 6 jobs,
  retaining 6 results during refetch then updating to 2 without skeleton,
  entering true empty only after release, keeping 503 ErrorState/Retry, and
  ignoring stale responses/profile-switch cleanup. This is **local evidence
  only — not published, merged, included in this composition/live code, or
  current product acceptance**; the `4657d5ec` empty-during-loading observation
  remains open on this baseline.
- **Fixture stale-source state:** Sources shows `Northstar Synthetic Board`
  with visible `Stale` chip (`status-chip-stale`), `Global sources 1 review
  required` summary, and a visible `role=status` backoff alert `Backoff until
  12/31/2029, 6:00:00 PM: SOURCE_STALE_RESPONSE`. Desktop navigation uses the
  real `Workspace tools` disclosure; mobile uses the real `More pages` sheet
  (`More · Companies` active).
- **Simulated initial GET /sources 409 — unsupported route probe; profile
  reset is synthetic-only:** fresh review `ctx_aeb1385bd704` established that
  a supported `GET /sources` returns 200 in both FIXTURE and PERSONAL with no
  409 path in its handler/helpers. Under the browser-route initial GET 409,
  `refresh()`'s `Promise.all` discards its resolved reads, leaving the local
  profile option list empty so the active profile selector falls back to
  `Select a profile` (setup displays `3/10 Next: Create profile`). **This
  profile selector/setup reset is a synthetic-only finding/artifact of
  injecting an unsupported route status, not a real product regression; it is
  not retained as an open product finding.** The generic top-level `role=alert`
  `Action needs attention / Error: Source response is stale. Refresh before
  collecting.` while the 2 existing Job cards remain is observed under this
  synthetic probe and is retained only as a synthetic-condition observation.
  A **synthetic late** injected `GET /sources` 409 (also unsupported) preserves
  the valid active profile (`Morgan Example`) and 6 cards with only the error
  banner. By contrast, the legitimate supported source action
  `POST /company-sources/{id}/refresh` can return 409 in FIXTURE
  (`Company website review requires a personal workspace`) and in PERSONAL
  conflicts (e.g. `MONITOR_ACTIVE_OPERATION`); it is not an initial-load
  request and its 409 is handled locally as an action error without clearing
  profile/setup (source verification status 409 is likewise handled locally).
  No deterministic legitimate Jobs/refresh regression was found and no code
  change was made for this boundary; the dedicated stale-source health warning
  lives on Sources.

## Review boundaries and local loading evidence

- **Fresh source-refresh boundary review `ctx_aeb1385bd704` (read, not rerun):**
  established the unsupported `GET /sources` 409 boundary and reproduced both
  authorized synthetic loopback FIXTURE scenarios at 390×844
  (`initial-409-jobs`: empty profile options/`Select a profile` while Jobs cards
  stay; `late-409-jobs`: profile `Morgan Example` and cards preserved with only
  the banner). The worker created local branch
  `MulattoTech/ui67-jobs-source-refresh` atop `2429b0e5...` and made **no code
  edits or new commit**; that branch head remained
  `2429b0e55191c257a326156d977344fe0707afb8`.
- **Exact Jobs loading review `ctx_db6186b9e317` (read, not rerun):** scoped GO
  on exact `2429b0e55191c257a326156d977344fe0707afb8` (parent
  `f857c7961850d20f755a9f0a927a519e23838f11`) with only `jobs-screen.css`,
  `main.tsx` and `tests/browser/test_jobs_initial_loading_67.py` changed;
  pinned `npm ci`/build, ESLint, `git diff --check`, targeted Vitest
  (jobs-screen 4/4, jobs-pagination 4/4, jobs-filters 7/7,
  jobs-manual-collection-workspace 5/5) and targeted headless loopback tests
  at 320/390/1440 passed. Verdict was exact-scoped GO with no concrete findings
  and explicitly **nothing written to existing evidence, published or broadly
  accepted**. It remains local evidence only, not included in this composition
  or claimed as current product acceptance.

## Representative tracked captures (12 of 24 verified source captures)

| Capture | Viewport / theme | Purpose |
|---|---|---|
| [mounted-loading-390-light.png](mounted-loading-390-light.png) | 390×844 light | Held GET /jobs: Showing 0 jobs + No matching jobs yet empty state; no skeleton/aria-busy/announcement |
| [mounted-loading-390-dark.png](mounted-loading-390-dark.png) | 390×844 dark | Same held-GET empty-during-loading state, dark |
| [mounted-loading-1440-light.png](mounted-loading-1440-light.png) | 1440×900 light | Same held-GET loading empty state on desktop |
| [mounted-loading-recovered-390-light.png](mounted-loading-recovered-390-light.png) | 390×844 light | After GET /jobs release: 2 job cards, Showing 2 jobs on page 1 |
| [mounted-loading-recovered-390-dark.png](mounted-loading-recovered-390-dark.png) | 390×844 dark | Recovered 2 job cards, dark |
| [mounted-loading-recovered-1440-dark.png](mounted-loading-recovered-1440-dark.png) | 1440×900 dark | Recovered desktop 2 cards with setup 5/10 Next: Upload resume |
| [sources-stale-source-390-light.png](sources-stale-source-390-light.png) | 390×844 light | Fixture STALE Sources: Stale chip + backoff alert (SOURCE_STALE_RESPONSE) |
| [sources-stale-source-390-dark.png](sources-stale-source-390-dark.png) | 390×844 dark | Same fixture STALE Sources state, dark |
| [sources-stale-source-1440-light.png](sources-stale-source-1440-light.png) | 1440×900 light | Desktop Sources STALE row + backoff alert + Global sources 1 review required |
| [simulated-stale-response-error-390-light.png](simulated-stale-response-error-390-light.png) | 390×844 light | Synthetic-only unsupported GET /sources 409 probe: generic Action needs attention banner; 2 job cards remain; profile reset is synthetic-only |
| [simulated-stale-response-error-390-dark.png](simulated-stale-response-error-390-dark.png) | 390×844 dark | Same synthetic-only unsupported 409 generic alert, dark |
| [simulated-stale-response-error-1440-light.png](simulated-stale-response-error-1440-light.png) | 1440×900 light | Desktop synthetic-only 409 generic alert (profile Select a profile + setup 3/10 are synthetic-only); 2 cards remain |

Visual inspection notes: loading captures show the Jobs empty state and
`Showing 0 jobs` while held, with safety banner and theme intact; recovered
captures show real 2-card list; fixture stale Sources captures show the
Northstar Synthetic Board row, amber `Stale` chip, red backoff alert with
`SOURCE_STALE_RESPONSE`, and Source health dashboard; simulated 409 captures
show the generic red `Action needs attention` banner while Job cards remain,
header theme matches light/dark, and `.example.test` / fictional fixture text
is used throughout.

## Limits and non-claims

- Headless Chromium mounted-loopback captures only; no real device, touch,
  screen reader, 200% zoom, or full WCAG/Impeccable audit.
- Loading is observed through a bounded browser-intercepted hold of the local
  `/jobs` request; no real slow network/provider condition was used.
- Stale-source real state is synthetic fixture metadata, not a real source
  collection failure; the simulated stale response is a browser-level 409
  fulfillment on an **unsupported** GET /sources route; its initial profile
  selector/setup reset is synthetic-only, while legitimate source action POST
  `/company-sources/{id}/refresh` 409 is handled locally and retains
  profile/setup. Shell `Services degraded` is incidental real fixture readiness
  503, not new degraded-state coverage.
- The cited loading fix `2429b0e5...` is separate local evidence only (scoped
  independent review GO), not published/merged, not in this composition/live
  code, and not current product acceptance; baseline captures/provenance stay
  intact at `4657d5ec`.
- No provider traffic, credentials/settings change, external submission,
  source/docs edit by the evidence task, publication, merge or acceptance
  closure. Exploratory working artifacts (`probe_mounted.py`,
  `probe-results.json`, `summarize_facts.py`, `write_final_hashes.py`,
  `inspect_console.py`, `tmp/`) are not evidence and were not copied. This
  docs continuation changes only `docs/design/`.
