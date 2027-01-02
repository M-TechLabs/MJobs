# Fresh workspace-library state evidence on exact preview 4657d5ec (ctx_22e6e0659a76)

Representative sanitized captures for **Documents, Career Stories, Contacts
and Learning** from the authorized fresh artifact folder
`H:/MJobs-Local/reports/ui67-workspace-library-state-4657d5ec-20261226` on
exact combined preview base
`4657d5ec95800969523dab88a7f5960cb463bb0a`
(`fix(web): keep Profile section nav above fixed nav at 320px (item 67)`).

- **Source dispatch / task:** `ctx_22e6e0659a76` / `task_132e94c3263d`
- **Exact preview tree:** `606457eca21748e836be9f72447443fbbc536a55`
- **Web tree at candidate:** `a27617b15f1330219aeba64ca3e73b7294ce3162`
- **Exact capture dates (UTC):** main run `2026-12-26T08:41:02.482947+00:00`;
  supplemental 320 run `2026-12-26T08:41:32.336094+00:00` (both
  `2026-12-26 02:41 America/Chicago`, UTC−06:00)
- **Source evidence hashes:** `README.md` SHA-256
  `ff73a5fc89219cd512674343952b2da3b7b40c9b9c1541f4ffa92e282962bcf7`;
  `manifest.json` SHA-256
  `ab36bca7a04d29a03e4de4b23de23501e65ad39f50829ac15ad2dd1613e770a5`;
  `supplemental-320.json` SHA-256
  `684ae63ed6ebf19e8e4f5b4b16509161cb1e442de556fa29aaf41e38ba1f558d`;
  `provenance.json` SHA-256
  `322c56808a42976ec276365163f98fb47e9e52b24451bfc0e76bb4fb0ec3e034`;
  `supplemental-320-provenance.json` SHA-256
  `5491fbea68fd56a527d43102fe0727804e66840ba1085b5ca06fbe1246a8ba6a`;
  `SHA256SUMS.txt` SHA-256
  `f078ab7b0952cd5952b895fc351a34ed767ba0af767431cc061fc82a07274b71`;
  harness `capture_library_states.py` SHA-256
  `712deb62c5931d0ccc5e40e15920754bb84222c5e3d6db46bcfee960a8a61572`;
  `npm-ci.log` SHA-256
  `bf099c21825c5f721240bcf055a3b4daae4b28813b91eb5cb2c3ee8187bc3f11`;
  `npm-build.log` SHA-256
  `6ba4a1bd4509a2cea81b62fbee13c952dd0a2c9a964dd50abff6a619486f9bcf`.
- **Build/runtime:** pinned `npm --prefix apps/web ci --no-audit --no-fund`
  and `npm --prefix apps/web run build` passed; built `dist/index.html`
  SHA-256 `fb8f0c6db7535045795ec9cb006e2b0027b8c89bf7349539f79ca0ca8232f990`;
  Playwright `1.66.1`, headless Chromium `161.0.8219.4`, Python `3.12.10`.
- **Source matrix:** **90 PNGs** = 80 main + 10 supplemental 320. Main:
  4 destinations × empty/populated × 1440×900/390×844 × light/dark (32
  scenarios, top/full plus populated expanded-full). Supplemental 320:
  Documents × empty/populated × 320×800 × light/dark (4 scenarios).
  All 90/90 source screenshot hashes verified against both source manifests and
  100/100 `SHA256SUMS.txt` entries verified. 14 representative copies tracked
  here (14/14 copy SHA-256 match source; hashes unique).
- **Exact provenance:** isolated temporary SQLite fixtures (`FIXTURE`,
  loopback FastAPI) for empty (`Morgan Example` with no library data) and
  populated (two uploaded files, three stories/four revisions, two contacts/
  two proposals, four manual jobs/matches and two prepared applications);
  real mounted built app, reduced motion, service workers blocked, all
  requests same-origin GET with zero external/non-GET requests; DB bytes/counts
  unchanged and servers stopped; 36 expected fixture `/readiness` 503 console
  entries classified (`Services degraded` / `Local services degraded`), zero
  unexpected console errors, zero page errors, zero unexpected API statuses;
  persistent `Manual review only / External submission OFF` visible in all
  scenarios. Full manifests/hashes: [manifest.json](manifest.json).

## Representative tracked captures (14 of 90 verified source captures)

| Capture | Viewport / theme | Route / state / purpose |
|---|---|---|
| [documents-empty-390-light-top.png](documents-empty-390-light-top.png) | 390×844 light | Documents empty arrival: **open mobile sticky-header occlusion**; PageHeader `Resumes and cover letters` covered, `Document library` visible |
| [documents-populated-390-dark-top.png](documents-populated-390-dark-top.png) | 390×844 dark | Documents populated arrival: same open occlusion (metrics strip top clipped under 282px topbar) |
| [documents-populated-320-dark-top.png](documents-populated-320-dark-top.png) | 320×800 dark | Documents populated 320 arrival: same open occlusion |
| [documents-populated-1440-light-top.png](documents-populated-1440-light-top.png) | 1440×900 light | Documents desktop comparison: static topbar, `Resumes and cover letters` visible |
| [documents-populated-1440-dark-expanded-full.png](documents-populated-1440-dark-expanded-full.png) | 1440×900 dark (full) | Documents populated expanded: file checksums/compatibility disclosures, generated documents, archive |
| [career-stories-empty-390-light-top.png](career-stories-empty-390-light-top.png) | 390×844 light | Career Stories empty: `Career story bank`, `Saved stories 0 stories`, `No career stories yet` |
| [career-stories-populated-1440-dark-top.png](career-stories-populated-1440-dark-top.png) | 1440×900 dark | Career Stories populated: 3 stories/4 revisions, pending/approved chips, editor and history |
| [career-stories-populated-390-dark-expanded-full.png](career-stories-populated-390-dark-expanded-full.png) | 390×844 dark (full) | Career Stories populated expanded: revision/fingerprint disclosures, linked facts, allowed uses, recommendations |
| [contacts-empty-1440-dark-top.png](contacts-empty-1440-dark-top.png) | 1440×900 dark | Contacts empty: `Professional contacts`, `Saved contacts 0`, `No professional contacts yet`, empty proposals |
| [contacts-populated-390-dark-expanded-full.png](contacts-populated-390-dark-expanded-full.png) | 390×844 dark (full) | Contacts populated expanded: Riley Sample/Casey Demo duplicate-review contacts, links/history, two proposals |
| [contacts-populated-1440-light-expanded-full.png](contacts-populated-1440-light-expanded-full.png) | 1440×900 light (full) | Contacts populated expanded: split list/detail, duplicate-review chip, proposals table |
| [learning-empty-1440-dark-top.png](learning-empty-1440-dark-top.png) | 1440×900 dark | Learning empty top: `Skill gap heatmap`, `No scored jobs to summarize.` (byte-identical full duplicate excluded) |
| [learning-populated-390-light-full.png](learning-populated-390-light-full.png) | 390×844 light (full) | Learning populated: 4 scored jobs examined, AWS/Linux/Azure/Python gaps, optional learning plan |
| [learning-populated-1440-dark-expanded-full.png](learning-populated-1440-dark-expanded-full.png) | 1440×900 dark (full) | Learning populated expanded: heatmap counts/evidence disclosures, reported-history bars, learning plan |

Visual inspection notes: Documents mobile arrival hides the PageHeader
`Resumes and cover letters` and description behind the 282px sticky topbar
while `Document library` begins below it; desktop Documents shows the heading
above the inventory strip; expanded Documents/Career Stories/Contacts/Learning
captures show native disclosures expanded with fictional `.example.test` /
`example.invalid` data; Career Stories shows story bank/revisions/fingerprints;
Contacts shows duplicate-review chips, linked records/history and proposal
states; Learning shows heatmap gaps, evidence disclosures and optional plan;
safety text and theme match. Full-page captures composite the fixed bottom
navigation at the original viewport seam (Playwright full-page artifact); use
top/viewport captures and DOM metrics for fixed-shell layout judgment.

## Open layout finding on base 4657d5ec — Documents mobile heading overlap

**Status: OPEN on exact preview 4657d5ec.** A separate root comparison is
independently active; no root fix, patch, or closure is included or claimed
here.

- **Affected scenarios:** all four 390 Documents scenarios
  (`documents-{empty,populated}-390-{light,dark}`) and all four 320 Documents
  scenarios (`documents-{empty,populated}-320-{light,dark}`), empty and
  populated, light and dark.
- **Measured on arrival after real mobile More sheet → Documents navigation:**
  `scrollY=449`, route section `#documents` top `-0.5`, sticky `.app-topbar`
  rect `top=0, bottom=282`. The PageHeader title `Resumes and cover letters`
  and its description are completely covered by the sticky shell; the top of
  the inventory strip is clipped or the title absent before `Document library`
  begins. Supplemental 320 summary: **0/4 passed, 4/4 failed**
  `content_starts_below_topbar`; main summary: **28/32 passed**, the four
  failing scenarios being only those 390 Documents cases.
- **Desktop comparison at 1440×900:** same navigation yields `scrollY=259`,
  static topbar bottom `-129.5`, route top `0`; PageHeader title visible and
  `content_starts_below_topbar=true`.
- **Root-cause observation reported by source (no fix made):**
  `navigationAnchor('Documents')` is `documents`; `main.tsx` calls
  `scrollIntoView({block:'start'})`; `documents-screen.css` gives
  `#documents-upload` a `scroll-margin-top` but not `#documents`. On mobile the
  sticky shell covers the anchored section top. This is an observation only;
  the root comparison is independently active and untouched here.
- **No other destination layout issue observed** at 390/1440 for Career
  Stories, Contacts or Learning, or desktop Documents: document and route-root
  horizontal overflow are `0` in every base/expanded scenario; exact
  labels/disclosures/safety are present; `.record-header` elements at ≤780px
  are intentionally screen-reader-only clipped, not text clipping.

## Stale/duplicate exclusions

- Only the authorized fresh artifact folder above was used; no old evidence
  folder or prior-base capture was opened/copied. Source README confirms prior
  exact-4657d5ec captures cover other routes (Jobs, setup, M10 graph, Review
  Queue/Activity), and prior captures for these four routes were on older
  bases; none are copied here.
- Among the 90 source PNGs, the only byte-identical duplicate groups are two
  Learning empty 1440 top/full pairs (`learning-empty-1440-dark-top/full` and
  `learning-empty-1440-light-top/full`, each pair same SHA-256). Only
  `learning-empty-1440-dark-top.png` is copied; the identical full duplicate
  and identical light top/full pair are **not** copied. All 14 tracked copies
  have unique SHA-256 values.
- **Unfinished loading/stale-source scan not incorporated:** those pending
  states remain as previously recorded; this composition adds only the
  authorized fresh Documents/Career Stories/Contacts/Learning captures above.

## Limits and non-claims

- Local synthetic headless preview evidence only; no screen reader/physical
  device/200% zoom/full suite/hosted CI/deployment/publication/merge or
  acceptance closure.
- Source task made no app/docs edits, provider/submission traffic, persistent
  state writes or repository/user-data deletes; this docs continuation changes
  only `docs/design/`. Documents mobile heading overlap remains open; no
  broad screen acceptance is claimed.
