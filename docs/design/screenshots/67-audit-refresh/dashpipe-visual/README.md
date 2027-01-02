# Fresh Dashboard and Pipeline matched visual comparison — aee5f116 vs c60fb22d (ctx_9eb9d2814758)

Four selected representative captures copied from the authorized fresh evidence
folder
`H:/DEV/Orca/workspaces/MJobs/ui67-dashpipe-visual-evidence-c60fb22d/best-two-pairs`
on the **exact redesign-only matched comparison**:

- **Before (parent) commit:** `aee5f11686c2106e2f5abf0511a9205a65380141`
  (tree `6fa2e4b8869a8c387fa1bc2c667b097bc38735e5`, `apps/web` tree
  `a3033b20467278171e0339f3f2a7c0823a8f1124`, detached worktree
  `H:/DEV/Orca/workspaces/MJobs/ui67-dashpipe-visual-before-aee5f`, clean)
- **After (redesign-only child) commit:**
  `c60fb22d3677e13083315bd771155ecc1bf2552b`
  (tree `5c3ed5183d7a0d775de1468cde6c70e9ea051ed5`, `apps/web` tree
  `55fffa4bb31a8af11a333c9a662f69127eb60a70`, detached worktree
  `H:/DEV/Orca/workspaces/MJobs/ui67-dashpipe-visual-after-c60fb`, clean;
  parent verified as `aee5f116...`)
- **Source dispatch / task:** `ctx_9eb9d2814758` / `task_7cb3e49947ab`;
  source README:
  `H:/DEV/Orca/workspaces/MJobs/ui67-dashpipe-visual-evidence-c60fb22d/README.md`.
- **Scope boundary:** local synthetic preview visual evidence only, covering
  Dashboard and Pipeline comparison on the redesign-only child `c60fb22d`
  versus its exact parent `aee5f116`. **This is separate from the combined
  preview/docs base `4657d5ec` and does not merge or include redesign-only
  changes; the frozen usability audit, structural review and
  Jobs/Automation/kit review remain separate.** No product acceptance,
  publication, push, deployment or final Impeccable/WCAG/screen-reader verdict
  is claimed.

## Source hashes, dimensions and copy verification

- **Source top-level hashes (verified):** `README.md`
  `7f824097fc10436ba99da5f3faf8ca8b0ebc356e0290705ec40d4e48c4bea9be`;
  `metadata.json`
  `7b879455a665e3650910e31b17c51be0d2e146b668da7a937d14603d274ed7e5`;
  `metadata-before.json`
  `bdac07a9967b93d3afe001da8e25952962c90bdd9f5be0e1ca65da0c13aef924`;
  `metadata-after.json`
  `f17e26e8d4cf92f63ae512f132380050a24eb9e1371a1d5c3ad5baff3473657f`;
  `capture.py`
  `d5d0abbf59bb274b72dc90194c6e3cd155c7e6de24b74f1ef965fadcf4a9bc52`.
- **12 source images vs 4 selected copies (exactly):** the source has **12
  inspected PNGs = 6 matched pairs** (Dashboard and Pipeline × desktop
  1440×900 light/dark plus mobile 390×844 light disclosure). All 12 original
  `before/`/`after/` PNG hashes match the source README SHA-256 table and are
  unique (12/12); `best-two-pairs/` contains byte-identical copies of the four
  1440×900 light desktop-overview images, and all 4/4 match their `before/` or
  `after/` originals. **`docs/design/screenshots/67-audit-refresh/dashpipe-visual/`
  tracks only those 4 selected 1440×900 light PNGs** (4/4 copy SHA-256 match
  source/`best-two-pairs`/originals, 4 unique hashes); the other 8 source
  images are not copied here. Exact hashes/bytes/dimensions and full source
  image records are in [manifest.json](manifest.json).
- **Build/runtime provenance:** each side ran pinned `npm ci` followed by
  `npm run build` in `apps/web`; shared `package-lock.json` SHA-256
  `c6a6f03dbf4b10754b65b8f00434d753a45acbe3fad37a588c8ecb8a4d96a866`.
  Before assets `index-CQcYaQye.css` / `index-m9WMXJ5T.js`, dist index
  `1638f32a774d5b286264a10bdce55517c39596adb3ccf36c75d4a7910b1e2ba2`;
  after assets `index-BD1FZCbc.css` / `index-rfDoAxux.js`, dist index
  `99cbfb4b0c3e3df79f8eb79c56abca99ea53c86623f24022116fa7ae06220c72`.
  Python `3.12.10`, Playwright `1.66.1`, bundled headless Chromium; device
  scale factor 1, reduced motion, service workers blocked; no browser UI or
  GUI dialogs, no Docker, no host service.

## Fixture, safety and network checks

- **Fixture (identical before/after; metadata equality verified):** fictional
  profile `fixture` = `Morgan Example` (`fixture@example.invalid`), second
  profile `Riley Sample`; six fictional `.example.invalid` jobs (Cedar Labs,
  Brightline Works, Fieldnote Studio, Harborlight Systems, Northstar Metrics,
  Example Systems Inc.; scores 100, 91, 82, 64, 52 and unscored); six matches,
  routes and postings; two configured sources (`Harborlight Careers` healthy,
  `Cedar Labs Board` degraded with synthetic timeout); one `PREPARED` synthetic
  application with resume + cover letter documents and one failed synthetic
  preparation operation; workspace mode `FIXTURE`,
  `external_submission_enabled=false`. Full row values are recorded in
  [manifest.json](manifest.json) and the source metadata.
- **Safety labels:** persistent `Manual review only` and
  `External submission OFF` are visible in all four selected PNGs (top-right
  header); Pipeline metadata also confirms `Queue acceptance is not employer
  submission or confirmation.` and `No new source collection or employer
  submission.` in the rendered DOM. Each selected side's metadata records
  `manualReviewOnly=true` and `externalSubmissionOff=true`.
- **Network/write audit:** all 12 source state captures had **0 non-loopback
  requests, 0 non-GET requests, 0 page errors, 0 console errors, 0 failed
  responses**; each capture made 27 local GET requests (static assets,
  loopback fixture reads and a synthetic loopback `GET /readiness` with status
  `ready` used only to avoid an irrelevant degraded Redis/worker badge — no
  live-service readiness is claimed). No horizontal overflow on any captured
  state (`scrollWidth <= clientWidth`; selected pairs 1440/1440). Seeding wrote
  only the temporary fixture database before browser start; no persistent
  application data was touched.

## Four selected 1440-light PNGs (of 12 verified source images)

| Selected copy | Side / hash | 1440×900 light pair |
|---|---|---|
| [dashboard-desktop-overview-light-before.png](dashboard-desktop-overview-light-before.png) | Before `aee5f116`; SHA-256 `a5936f2cf84bdbc46c5b74d4f20f9fb3d3fe1e556c84d3782ddb90ba8d60b7ba`; 136,376 bytes | Dashboard desktop overview, scroll 0, setup deferred |
| [dashboard-desktop-overview-light-after.png](dashboard-desktop-overview-light-after.png) | After `c60fb22d`; SHA-256 `a84a9744e30cd181d494afbfaef07914fbbcc5a973d88a4357b551f17de25bef`; 139,450 bytes | Same Dashboard state after redesign-only composition |
| [pipeline-desktop-overview-light-before.png](pipeline-desktop-overview-light-before.png) | Before `aee5f116`; SHA-256 `ab0928dc8b6f929c7e9d61465ad9b40959c1b0979b68012ee43bbf3a3724b9fe`; 127,531 bytes | Pipeline desktop overview, scroll 0, setup deferred |
| [pipeline-desktop-overview-light-after.png](pipeline-desktop-overview-light-after.png) | After `c60fb22d`; SHA-256 `b043ff475bb1003dbfcf83d4d7af98adc0f333437f24c27ae35283c8a78becc1`; 126,678 bytes | Same Pipeline state after redesign-only composition |

All four selected viewport captures were visually inspected; each shows the
same fictional fixture, persistent safety label, no overflow and the narrow
changes below. Dimensions verified 1440×900 for all four; four hashes unique.

## Narrow observed changes (selected Dashboard and Pipeline 1440-light pairs)

- **Navigation/shell (both selected pairs, DOM metadata):** rendered navigation
  items change **19 → 18** — the duplicate `AI Settings` workspace-tools button
  is gone after; `Settings` remains the visible destination with the
  `AI Settings` alias. Daily-work order is unchanged.
- **Dashboard:** before leads with `Dashboard overview` → standalone scope strip
  (`Awaiting review` numeric `0`) → `Dashboard metrics` first. After leads with
  `Next in this search`, integrates the scope strip into the ranked-roles ledger
  header, shows the five ranked roles and `Recent source activity` first, and
  moves `Dashboard metrics` below; the `Awaiting review` cell becomes a
  `Review queue` action instead of numeric `0`. The same five ranked roles and
  same 12 metric cards remain; setup is deferred in both captures.
- **Pipeline:** same counts (`Needs scoring: 2`, `Needs review: 2`,
  `Ready to prepare: 2`), six rows, grouping, one application history row,
  `Unknown score — not treated as zero`, prepare/open actions and
  disclaimer/header copy. Before stage counts are non-interactive `SPAN` text
  and six blocker lists are inline (9 visible reason texts, open blockers 6);
  after stage counts are `BUTTON` filter pills (`aria-pressed="false"`) and
  blockers move into six native closed-by-default
  `Readiness details · N reason(s)` summaries (open blockers 0, reason texts
  still present in DOM/metadata). Desktop overview height changes
  1,685 → 1,677 px; Dashboard 2,247 → 2,059 px; both have zero horizontal
  overflow.

The source report additionally describes mobile disclosure and desktop-dark
pairs and broader observations; those other 8 source PNGs were not copied and
are not separately re-inspected here. Treat this page as narrow matched-pair
documentation, not a full redesign acceptance or full route audit.

## Scoped keyboard follow-up 0554080 (local citation only — not merged)

Independent review `ctx_ce22c1f24524` recorded **Scoped GO** for the prior
selected-Jobs-row keyboard-focus finding on exact local commit
`055408026946b419b43cb099dee4b9141d27494c`
(tree `2d74793f5cbc1f293918c9e2b05b617ee7b95306`, parent
`c60fb22d3677e13083315bd771155ecc1bf2552b`; only
`apps/web/src/job-card.css` and
`tests/browser/test_jobs_selected_row_focus_67.py` changed). Review verified
clean detached checkout, offline `npm ci`/build, 48 matched Python pins,
Playwright 1.63 headless loopback regression **4/4 cases** at **390×844 and
667×375 light/dark**, `External submission OFF`, zero outside requests/page
errors, and visually inspected all 12 fresh review PNGs: Enter on `Back to
jobs` restores role1 with a visible **3px solid inset ring at −3px offset**
(contrast **5.09 light / 6.90 dark**), pointer return keeps focus without
`:focus-visible`, blur removes focus, and both preserve only the 1px selection
accent.

This is an **exact local follow-up only**: it is **not merged** into the
composition/product, not published, and author/frozen branches remain
untouched. It does not resolve or claim resolution of any other audit finding
(other keyboard/focus, M10 graph, Jobs, Documents, loading/stale-source or
contrast items remain as separately recorded), and candidate-wide acceptance
and publication remain outside scope.

## Out of scope / limits and non-claims

- Only Dashboard and Pipeline matched local preview evidence; not deployed-app
  evidence, not final Impeccable/WCAG/screen-reader verdict, not a full-suite
  or CI result, and not merge/publication/acceptance.
- No real providers, personal data, external requests, external submissions,
  Docker containers, long-lived host processes or product/docs edits were made
  by the evidence task. This docs continuation copies four representative PNGs
  plus manifest/README, verifies hashes/links, and ran no browser repeat, GUI,
  Docker, product edit, push or publication.
- The frozen usability audit, structural review, Jobs/Automation/kit review,
  older reviewed evidence and canonical acceptance remain untouched; see
  [../README.md](../README.md) and [../../../ui-audit.md](../../../ui-audit.md).
