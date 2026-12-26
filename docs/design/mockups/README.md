# Career Ledger dashboard and Jobs mockup set (tracked)

Tracked record of the historical local design mockups used for the Career
Ledger direction v2 (`ui-direction.md`, 2026-12-19). The originals under
`H:\MJobs-Local\reports\ui-mockups\` remain unchanged; this folder tracks the
static mockup sources (HTML/CSS/Python stored LF-normalized by Git; originals
retain their original bytes) and copies their 39 screenshots byte-identically,
fixes the stale local references, and maps each mockup screen to current
candidate evidence. These are **historical design references**, not the
current product screen specification and not final acceptance.

## Suggested status at a glance

- **Tracked mockup set:** [dashboard.html](dashboard.html), [jobs.html](jobs.html) (job-list mockup), [mockup.css](mockup.css), [capture_mockups.py](capture_mockups.py), and 39 PNGs in [screenshots/](screenshots/).
- **Hashes and copy verification:** [mockup-manifest.json](mockup-manifest.json) records byte hashes for every tracked file and screenshot plus the matching external source hash. All 39 copied PNGs matched their source hashes.
- **Render check:** `python docs/design/mockups/capture_mockups.py --out <temp-dir>` from the tracked folder reproduced **39/39** screenshots byte-identically; every viewport measured equal document width and the page-error list was empty.
- **Open product finding:** the current combined UI candidate `4657d5ec95800969523dab88a7f5960cb463bb0a` is **local NO-GO / completion PARTIAL** because fixed mobile bottom navigation covers keyboard-focused controls at 320 and 390. That finding is in the implementation, not a mockup defect, and remains open until fresh corrected evidence appears. See [../ui-audit.md](../ui-audit.md) and [../screenshots/67-audit-refresh/keyboard/manifest.json](../screenshots/67-audit-refresh/keyboard/manifest.json).

## Stale references fixed in the tracked copy

| Stale reference found | Fix in tracked copy |
|---|---|
| `ui-direction.md` was only outside Git and referred to bare `dashboard.html`, `jobs.html`, `mockup.css`, `capture_mockups.py`, and screenshots without tracked paths | Added tracked [../ui-direction.md](../ui-direction.md) with links to this folder; original external `H:\MJobs-Local\reports\ui-direction.md` preserved unchanged |
| `jobs.html` had `location.href='../ui-mockups/dashboard.html?state=setup-zero'`, which only resolved at the original external location | Corrected to `location.href='dashboard.html?state=setup-zero'` in [jobs.html](jobs.html) |
| `capture_mockups.py` hard-coded `root=Path(r'H:\MJobs-Local\reports\ui-mockups')` and a fixed Chrome path | [capture_mockups.py](capture_mockups.py) resolves files from its own directory, accepts `--out` (default `screenshots/`), and uses `CHROME_PATH` when set, otherwise installed Chrome when present, otherwise Playwright Chromium |
| No tracked mapping from dashboard/Jobs mockups to approved/current screens | State-mapping table below; current candidate captures in [../screenshots/67-audit-refresh/](../screenshots/67-audit-refresh/README.md) |
| Audit index indexed old preview snapshots and lacked a tracked direction/mockup reference | [../ui-audit.md](../ui-audit.md) now records the current candidate, current findings, mockup/direction links, and remaining gaps |

The external source files were not edited. Original mockup quotes and copy in
the HTML/CSS are preserved apart from the corrected dashboard link; where the
current product differs from the historical mockup, the difference is recorded
below rather than hidden by rewriting the mockup.

## Mockup-to-screen mapping

| Mockup | Historical states in this set | Current candidate evidence | Mapping status and known divergence |
|---|---|---|---|
| [dashboard.html](dashboard.html) | `default` (light/dark 1440×900, 390×844), `no-profile`, `setup-zero` / setup 0-of-10, `blocked` (1/10), `degraded`, `more-active`, expanded setup, More sheet | [../screenshots/67-audit-refresh/dashboard/](../screenshots/67-audit-refresh/dashboard/) populated, empty (profile-only), and no-profile at 1440×900, 390×844, 320×800 light/dark; fresh mounted setup/More/degraded representatives in [../screenshots/67-audit-refresh/setup-state/](../screenshots/67-audit-refresh/setup-state/README.md) (setup-zero 0/10, expanded 10 steps, setup-blocked actual **3/10**, More sheet, real-503 degraded, browser-aborted simulated unavailable); historical slice captures [../screenshots/67-core-routes/README.md](../screenshots/67-core-routes/README.md) and [../screenshots/67-profile/README.md](../screenshots/67-profile/README.md) | **Visual direction reference, not exact screen spec.** Current Dashboard shares the ink spine, ruled rows, teal action and persistent safety flag, but candidate copy/layout differs: current heading is “Your opportunities at a glance.” with a role-ranked “Next in this search” ledger and optional setup summary, whereas the mockup shows “3 matches ready for your review” with mockup task rows, a 3/10 setup strip, and fictional source-activity copy. Current empty/no-profile states also differ from the mockup’s state copy. **Mounted setup-blocked is actual 3/10** (`Next: Review extracted facts`) rather than the mockup’s illustrative 1/10; real-503 degraded and browser-aborted simulated unavailable are distinct; actual More sheet has 18 visible destinations with Settings as the AI Settings alias. Current-candidate `setup-zero/expanded/blocked/degraded/More` evidence now exists in `setup-state/`. |
| [jobs.html](jobs.html) | `default` (light/dark 1440×900, 390×844), `detail` (mobile and desktop), `empty`, `loading`, `source-error`, `degraded`, `input-error`, `long-data` | [../screenshots/67-audit-refresh/jobs/](../screenshots/67-audit-refresh/jobs/) populated, empty, and no-profile at 1440×900, 390×844, 320×800 light/dark; fresh mounted Jobs detail/long-data/input-error representatives in [../screenshots/67-audit-refresh/jobs-states/](../screenshots/67-audit-refresh/jobs-states/README.md); fresh loading/stale-source representatives in [../screenshots/67-audit-refresh/loading-stale-source/](../screenshots/67-audit-refresh/loading-stale-source/README.md); real-503 degraded Jobs capture in [../screenshots/67-audit-refresh/setup-state/](../screenshots/67-audit-refresh/setup-state/README.md); historical slice evidence [../screenshots/1840/README.md](../screenshots/1840/README.md) and [../screenshots/67-core-routes/README.md](../screenshots/67-core-routes/README.md) | **Visual direction reference, not exact screen spec.** Current Jobs uses the search-first filter deck, provider/route metadata rows and a selected-detail pane; the mockup shows a four-column split list/detail with mockup fictional jobs, salary and match columns. Current empty copy is “No matching jobs yet.” with “Manage sources” and “Capture a job” actions; the mockup empty state says “No job records for this profile yet” with “Choose a source”. Current no-profile Jobs shows “Start with a profile.” with “Set up my profile” / “Load fictional demo”. Fresh selected-detail/long-data/input-error captures cover mockup detail/long-data/input-error concepts, with open quick-nav sticky-header clipping, long-stack, validation/accessibility findings preserved at exact preview `4657d5ec`; fresh loading/stale-source captures cover loading/source-error concepts with open empty-during-loading (no skeleton/aria-busy/Jobs loading announcement) at exact preview `4657d5ec`; local loading fix `2429b0e5` is cited only as separate independently reviewed local evidence (not included/published/current acceptance); simulated initial GET /sources 409 is unsupported and its profile-selector reset is synthetic-only (generic alert synthetic-condition only; legitimate source action POST 409 is handled locally retaining profile/setup). Current `jobs` slice review ref is `cc2675adc`; current assembled candidate adds later layout/route content beyond the mockup. |

The 19-destination shell/navigation mapping remains documented in
[../ui-direction.md](../ui-direction.md) and implemented in the shared
Career Ledger shell. Only Dashboard and Jobs had dedicated static mockups in
the local mockup set; no separate mockup set was found for the other
destinations in tracked design docs.

## Visual comparison performed (2026-12-26)

Visually inspected mockup captures: `dashboard-desktop.png`,
`dashboard-mobile.png`, `dashboard-dark-desktop.png`,
`dashboard-no-profile-mobile.png`, `jobs-desktop.png`, `jobs-mobile.png`,
`jobs-empty-mobile.png`. Visually inspected current candidate captures:
`../screenshots/67-audit-refresh/dashboard/empty-1440-light.png`,
`empty-390-dark.png`, `jobs/empty-1440-light.png`, `no-profile-390-light.png`,
`populated-390-dark.png`, plus selected audit captures (Dashboard/Jobs at
1440 light and 390 dark, and the keyboard-finding screenshots).

- **Shared direction confirmed in both sets:** dark ink spine/rail, quiet
  paper/green-gray canvas, deep teal primary action and selected records,
  ruled record rows with tabular metadata, persistent
  `Manual review only / External submission OFF`, and labeled fictional data.
- **Divergences recorded, not silently reconciled:** mockup Dashboard uses
  “3 matches ready for your review” and a setup strip with Continue/Later;
  candidate Dashboard uses “Your opportunities at a glance.”, optional
  “Resume first-run setup (3/10)”, role-ranked records and metric rows.
  Mockup Jobs shows a 24-listing split list/detail with salary columns;
  candidate Jobs shows the current six-job synthetic fixture with provider
  metadata, search/filter deck, and separate selected-detail behavior.
  Mockup empty/no-profile copy differs from candidate copy as noted above.
  Candidate at 390/320 uses a stacked sticky header and fixed bottom nav,
  whereas the mockup captures show the earlier shorter header/mockup nav.
- **Mockup review limit:** this comparison establishes that the historical
  mockups are identified, reachable, and directionally aligned/mapped with
  current screens; it does not establish that the current implementation
  matches every mockup state or is accepted. Fresh mounted candidate captures
  now map setup-zero, expanded setup, blocked (actual 3/10), More sheet,
  degraded/unavailable, Jobs selected detail/mobile detail, long-data,
  filter/manual input-error, loading and stale-source states via
  [setup-state/](../screenshots/67-audit-refresh/setup-state/README.md),
  [jobs-states/](../screenshots/67-audit-refresh/jobs-states/README.md) and
  [loading-stale-source/](../screenshots/67-audit-refresh/loading-stale-source/README.md).
  Baseline `4657d5ec` loading is observed as a temporary empty state without
  skeleton/busy/Jobs loading announcement; that issue stays open here, while
  local loading fix `2429b0e5` is cited only as separate independently
  reviewed local evidence (not included/published/current acceptance).
  Simulated initial GET /sources 409 is unsupported by the real route and its
  profile-selector reset is synthetic-only (generic alert synthetic-condition
  only); late injected synthetic GET 409 preserves profile/cards, and
  legitimate source action POST `/company-sources/{id}/refresh` 409 is handled
  locally retaining profile/setup. None of these captures includes or implies
  a new focus, graph, loading, profile-reset or stale-action patch.

## Reproduction

```powershell
npm --prefix apps/web ci --no-audit --no-fund
python docs/design/mockups/capture_mockups.py --out <new-temp-dir>
```

The script fetches only local `file://` mockup HTML and aborts HTTP/HTTPS
requests; it writes to `--out` so the tracked captures are not overwritten.
The committed screenshots remain the original 2026-12-19 captures.
