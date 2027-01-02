# UI/UX item 67 — Dashboard, Jobs and Applications core-route captures

Small before/after evidence selection for the three core routes (Dashboard,
Jobs, Applications) from reviewed local UI refs and recent synthetic captures.
All images are **local-preview evidence only**: headless Chromium rendering
locally built assets against synthetic, fictional loopback fixtures. This is
not deployed-app evidence, not publication or merge acceptance, and not a
final Impeccable, screen-reader or WCAG verdict. Original reports under
`H:\MJobs-Local\reports\` are preserved unchanged.

## Exact source refs

| Role | Ref | Relation |
|---|---|---|
| Baseline before (`before/`) | `62ac6d4574ce2de8cdbbc7e4a4de7caa90bf621f` | `main` merge for PR #2258 (2026-12-26T02:58:13Z). The report records a separate Vite build of the base in `dashboard-jobs-ccad31158a2c/before-bundle`; this commit is an ancestor of the after candidate and `git diff --name-only 62ac6d457 b89a4553c` is the 61-path list in `files.txt`. |
| After selected images (`after/`) | `b89a4553c4e47a2e362d91b0cac62b85e2bb5016` | Tree `2308c13f1fd654d0525a319da5b8901cd736826a`; branch `MulattoTech/ui-dashboard-jobs-integration-ccad31158a2c`. Three-route local integration candidate merging the exact route refs below. |
| Dashboard route ref | `1e5a0c0d41908d8e4e54904661733904fea93465` | `feat(web): lead Dashboard with ranked roles and optional setup`; ancestor of `b89a4553c`; branch `MulattoTech/ui-dashboard-refresh-1225`; review checkout `review-dashboard-67-1e5a0`. |
| Jobs route ref | `cc2675adca2d6ed0f083c760bed818b073e10421` | `fix(web): preserve mobile Jobs filter disclosure and focus during edits`; ancestor of `b89a4553c`; branch `MulattoTech/ui-jobs-refresh-1225`; preserves `4d2ad37319c4effd4397da1f270e56b2603e6e87` and `fcbbf30c2faf5a28d767574cfa77478755726943`. |
| Applications route ref | `1a521c13889c46e49abc31db4945d152896ca065` | `feat(web): add Applications progressive-disclosure shell (item 67)`; ancestor of `b89a4553c`; review checkouts `review-67-applications-disclosure` and branch `MulattoTech/ui-67-screen-audit-1225`. |
| Later four-route candidate (cross-reference only) | `797ad62de84bdd680411feec01bd38ffbeba57d5` | Tree `12771a7e14195628fcb4d3092254ec5857d7e890`; branch `MulattoTech/ui-four-routes-b9e3c9805c43`; first parent `b89a4553c`, adds Documents `5087c76cdd878cf32c06a0da273583910671d752`. Core-route screenshots in that report are after-only and use a different fixture; see Recorded gaps. |

Status wording: the integration report checkpoint recorded independent review
of the combined candidate as pending at capture time. The later reviewed UI
audit index snapshot (`c36d9ea8e` on `MulattoTech/ui-67-reviewed-audit-index`,
`docs/design/ui-audit.md` snapshot 2026-12-26T06:12Z, repository baseline
`02cfbbf46e6c8a5c927a4c238925e55d6155051b`) records Dashboard, Jobs and
Applications as **reviewed local** and staged in a **held local candidate**
(`797ad62de`), still unpublished and not final acceptance. This folder adds no
new review verdict and does not modify `docs/design/ui-audit.md`.

## Date, fixture, browser and scope

- **Date:** captured 2026-12-25 23:00–23:06 America/Chicago
  (`2026-12-26T05:00–05:06Z`); the report checkpoint was recorded at
  `2026-12-26T05:07:31.6167100Z`
  (`H:\MJobs-Local\reports\dashboard-jobs-ccad31158a2c\checkpoint.md`).
- **Fixture:** synthetic GET-only responses intercepted on loopback at
  `http://127.0.0.1:18801`; local built `apps/web/dist` assets served from
  disk. Active profile `fixture` = `Morgan Example`
  (`fixture@example.invalid`); second profile `second` = `Riley Sample`
  (`second@example.invalid`). Three fictional jobs: `Senior Product Designer`
  at `Fieldwork Studio` (`Greenhouse`), `Design Systems Lead` at `Northstar
  Labs` (`Lever`), `UX Researcher` at `Alder & Finch` (`manual`). Two
  synthetic sources, one `REVIEW_REQUIRED` application (`app-a` for Design
  Systems Lead), `operation_mode=FIXTURE`, `external_submission_enabled=false`;
  job cards render `Fictional demo`. No real account, resume, application,
  token or personal data appears in any image.
- **Browser/viewports:** headless Chromium (Playwright 1.66.1 per the
  checkpoint), light system theme, Playwright default device scale factor (1),
  desktop `1440x900`, mobile `390x844`. The capture script asserts
  `scrollWidth == viewport width` and records no page errors; the
  before/combined capture logs list `errors []` for every selected state.
  No desktop GUI, real user settings, external requests or submissions.
- **Scope:** distinguished **local preview only** — local unpublished refs,
  synthetic fixture, no deployed app, no publication/PR/merge, no permission
  or settings changes, no old evidence folders accessed, no Documents or
  shell audit artifacts duplicated here.

## Selected before/after pairs

All links are relative to this folder. The `Source files` names are the
unchanged files in
`H:\MJobs-Local\reports\dashboard-jobs-ccad31158a2c\`; the copied files are
byte-identical to them and to that report's `screenshots.csv`.

| Route | Viewport | Before | After | Source files (before / after) |
|---|---|---|---|---|
| Dashboard | Desktop 1440x900 | [before/dashboard-1440-light.png](before/dashboard-1440-light.png) | [after/dashboard-1440-light.png](after/dashboard-1440-light.png) | `before-dashboard-1440-light.png` / `combined-dashboard-1440-light.png` |
| Dashboard | Mobile 390x844 | [before/dashboard-390-light.png](before/dashboard-390-light.png) | [after/dashboard-390-light.png](after/dashboard-390-light.png) | `before-dashboard-390-light.png` / `combined-dashboard-390-light.png` |
| Jobs | Desktop 1440x900 | [before/jobs-1440-light.png](before/jobs-1440-light.png) | [after/jobs-1440-light.png](after/jobs-1440-light.png) | `before-jobs-1440-light.png` / `combined-jobs-1440-light.png` |
| Jobs | Mobile 390x844 | [before/jobs-390-light.png](before/jobs-390-light.png) | [after/jobs-390-light.png](after/jobs-390-light.png) | `before-jobs-390-light.png` / `combined-jobs-390-light.png` |
| Applications (disclosure state) | Desktop 1440x900 | [before/applications-disclosure-1440-light.png](before/applications-disclosure-1440-light.png) | [after/applications-disclosure-1440-light.png](after/applications-disclosure-1440-light.png) | `before-applications-disclosure-1440-light.png` / `combined-applications-disclosure-1440-light.png` |
| Applications (disclosure state) | Mobile 390x844 | [before/applications-disclosure-390-light.png](before/applications-disclosure-390-light.png) | [after/applications-disclosure-390-light.png](after/applications-disclosure-390-light.png) | `before-applications-disclosure-390-light.png` / `combined-applications-disclosure-390-light.png` |

SHA-256 of the selected files (matching the source report's
`screenshots.csv`):

```text
before/applications-disclosure-1440-light.png  FFFEA1CCF2163D50E99EECEF37C2F116D915E372E236D2EABC8DFFD8E3134568
after/applications-disclosure-1440-light.png   60524B83ED2B369CE62B318FC8C69B8C8C6E4926017300CAC2C9D888F3A0B989
before/applications-disclosure-390-light.png   069AA07FF38E49310D32BC589C049A48E783741E4083E804D575F5E55173B8E9
after/applications-disclosure-390-light.png    6DBC8F16B0F75D0C006E75D918B299CF77D5F58FCDF2E0CF4A505C56A4B403AE
before/dashboard-1440-light.png                165B8FBA7998DFD0EF6A6A44A96B25A0159FA39811CA78A465713CB8DD4361BE
after/dashboard-1440-light.png                 37756BE3422BC21104782566B76F35722506F94BAA1D95EAD804029FDC0B34F6
before/dashboard-390-light.png                 4A06F9824B4903890769791CF4088747343E381F4DA66C8DBAEB7686A8061C5B
after/dashboard-390-light.png                  7064A03B77EB3BA685BB756ACDA95D6D3EC6BEE97E1DD4CB374BBE0AAD24ECFC
before/jobs-1440-light.png                     7CC18A376C9D7748F2B81F06481F304B4CF511C807892A8D3F72D0E1FF4AD16F
after/jobs-1440-light.png                      98A1FB6CAA393DC1FBBBD2C728E6BCFD552AD047C95DB3AFD038D246D09EAC21
before/jobs-390-light.png                      96B95F4AF32CA563FCACB803F0A937D72198FCBCA59F65D456F24E4B30C5C927
after/jobs-390-light.png                       6E98A3AAF84838269ED06F189D424F80FB4C869463621AA7582FF14E1E56BF86
```

### What each pair shows

- **Dashboard:** before opens with the old `Dashboard overview` metric layout;
  after opens at scroll 0 with the optional `Setup 2/10` strip, the scoped
  summary and ranked roles (`Next in this search`) ahead of source activity
  and the metric definitions. At desktop, the standalone Dashboard report
  `dashboard-67-b03e60929750` (`7ba322bd2` → `1e5a0c0d4`) has the same after
  image and a different before desktop image because `62ac6d457` added the
  `Confirmations reported by you` metric row
  (`apps/web/src/dashboard-metrics.tsx:47`) on main after `7ba322bd2`; both
  are prior-state baselines. The selected pair uses `62ac6d457` for strict
  ancestry to `b89a4553c`.
- **Jobs:** before opens with the expanded `First-run setup` checklist and
  pushes the Jobs list below the fold; after opens with the compact `Setup
  2/10` summary, the search-first Jobs filter deck and the fictional 3-job
  list with `Filters` on demand. The standalone Jobs report
  `ui-jobs-refresh-1225` (`7ba322bd2` base for before, with `after`
  captures taken on the `fcbbf30c2` state at 22:32 local and later
  `cc2675adc` regression captures `after-mobile-role-*` at 22:54) uses a
  different fictional fixture (`Alex Fixture`, 7 jobs: Harbor Health etc.).
  The selected pair is the integrated capture whose `b89a4553c` includes the
  final `cc2675adc` focus fix.
- **Applications:** the selected state is the progressive-disclosure state:
  the first-run setup is collapsed, `Log an application completed outside
  MJobs` is collapsed behind a disclosure button with the chevron and
  `Pipeline workbench` is reachable sooner; before shows the
  external-application fields expanded inline. The default Applications
  capture at desktop 1440 (expanded first-run setup at scroll 0, before the
  external-application section is centered) is pixel-identical before/after
  (both hash
  `94C70935221F00C19ECA482F21AB669F2D77F97295F6C3C4115DCB57650C2841`); the
  report's selected inspected captures are this disclosure pair plus the
  after-only `combined-applications-expanded-{1440,390}-light.png` (not
  copied). No standalone Applications report exists; the only before/after
  chain is this integration report.

## Chain verification performed

- `git merge-base --is-ancestor` confirms `62ac6d457`, `1e5a0c0d4`,
  `cc2675adc` and `1a521c138` are all ancestors of `b89a4553c`.
- `git diff --name-only 62ac6d457 b89a4553c` lists 61 paths, exactly matching
  `H:\MJobs-Local\reports\dashboard-jobs-ccad31158a2c\files.txt`; the after
  commit's parents are `77163a398` (Dashboard + Jobs) and `1a521c138`
  (Applications).
- Cross-report hash checks: Dashboard after desktop and mobile hashes equal
  `dashboard-67-b03e60929750/after-{1440,390}-light.png`
  (`37756BE3…`, `7064A03B…`); Dashboard before mobile equals
  `dashboard-67-b03e60929750/before-390-light-landing.png` (`4A06F982…`).
- Copied images were verified byte-for-byte against the primary report
  (`Get-FileHash` equals `screenshots.csv`); all 12 selected images were
  visually inspected and show only the fictional fixture (`Morgan Example`,
  `Fictional demo`, `example.invalid`). Original report files were not
  modified.

## Recorded gaps (linked, not manufactured)

- **Applications isolated ref:** no standalone Applications report directory
  or isolated `1a521c138` before/after exists. The selected pair comes from
  `dashboard-jobs-ccad31158a2c` baseline `62ac6d457` vs combined candidate
  `b89a4553c` (which contains `1a521c138`), with the shared synthetic
  three-job fixture.
- **Four-route after-only captures:** `ui-four-routes-b9e3c9805c43` (merge
  `797ad62de`, checkpoint 2026-12-26T05:32:37Z) contains after-only
  `after-{1440,390,320}-light-{dashboard,jobs,applications}.png` captured
  with a different fixture (one fictional resume; Dashboard/Jobs/Applications
  use empty jobs/application states) and **no** matching core-route before
  images (its before bundle only covers Documents states). It is linked here
  as the current reviewed-candidate cross-reference, not used to fabricate a
  comparison.
- **Jobs standalone capture timing:** `ui-jobs-refresh-1225` before/after
  captures were taken before the final `cc2675adc` commit; only the
  `after-mobile-role-{active,cleared,replaced}-390.png` regression captures
  postdate it. Selected images use the integrated `b89a4553c` after state
  that contains `cc2675adc`.
- **Dashboard standalone baseline:** report `dashboard-67-b03e60929750` used
  `7ba322bd2` (parent of `1e5a0c0d4` and older than `62ac6d457`); the
  selected pair uses `62ac6d457` for a strict ancestor chain. See the
  desktop baseline hash note above.
- **States not copied:** dark theme, 320px, keyboard/focus, expanded,
  compact and landing states remain in the preserved original reports. For
  core routes, 320px light images exist only as after-only captures in the
  four-route report with the empty-state fixture.

## Preserved original reports (not modified)

- `H:\MJobs-Local\reports\dashboard-jobs-ccad31158a2c\` — primary selection
  source: `checkpoint.md`, `capture.py`, `screenshots.csv`, `files.txt`,
  `before-bundle/`, `before-*` and `combined-*` captures, before/pair/combined
  capture logs.
- `H:\MJobs-Local\reports\dashboard-67-b03e60929750\` — standalone Dashboard
  report: `checkpoint.md`, `capture.py`, `baseline/`, before/after 1440 and
  390 light/dark, landing, keyboard, expanded, contrast/keyboard logs.
- `H:\MJobs-Local\reports\ui-jobs-refresh-1225\` — standalone Jobs report:
  `README.md`, `capture_jobs.py`, `verify_jobs_headless.py`,
  `verify_jobs_mobile_disclosure.py`, before/after captures and verification
  JSON.
- `H:\MJobs-Local\reports\ui-four-routes-b9e3c9805c43\` — four-route
  integration report: `checkpoint.md`, `capture.py`, `layout.json`,
  `screenshots.csv`, after-only light core-route captures, Documents
  before/after captures (not duplicated).
- Shell/stage/mobile/secondary reports (`ui-shell-e8a584dac4f7`,
  `ui-stage-4c7c6077b199`, `ui-mobile-c79a0c879a23`,
  `ui-secondary-df1e9c089d1c`) were not used for core-route evidence and are
  not duplicated. `docs/design/ui-audit.md` (on
  `MulattoTech/ui-67-reviewed-audit-index` at `c36d9ea8e`) and the
  `67-documents`/`67-shell` evidence folders are untouched and not copied.

## Limits

Local preview evidence only; no final Impeccable review, screen-reader
session, comprehensive WCAG certification, full suite, hosted check, push,
PR, deployment, submission or acceptance change is claimed. All referenced
refs remain local and held.
