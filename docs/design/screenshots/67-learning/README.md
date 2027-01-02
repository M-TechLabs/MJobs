# UI/UX item 67 — Learning presentation captures

Before and after full-page captures for the bounded Learning presentation
slice. All data is sanitized synthetic fixture data (`Morgan Example`;
scored-job evidence at `Northwind Sample Labs`, `Contoso Demo Systems`, and
`Fabrikam Test Works`; Python, SQL, Kubernetes, and TypeScript). No real
resume, application, account, credential, token, local filesystem path, or
personal data appears in any image.

## Sources

- **Before (`before/`):** clean `origin/main` baseline
  `02cfbbf46e6c8a5c927a4c238925e55d6155051b`, which is the parent of the
  target commit, built to `before-site/` and captured before the presentation
  edit.
- **After (`after/`):** exact commit
  `87cd74144e43d332e5b5ba746b227fcd43ccda66` (`Refine Learning presentation
  and separate evidence from suggested plan (item 67)`), head of source
  branch `MulattoTech/ui-67-learning-presentation`. Evidence captures were
  produced 2026-12-25 23:47 CST immediately before that commit at 23:49:03
  CST. The commit changed only `apps/web/src/skill-gap-heatmap.tsx`,
  `apps/web/src/learning-screen.css`, and
  `apps/web/src/skill-gap-heatmap.test.tsx`.
- **Fixture:** worktree-local synthetic Vite harness
  `apps/web/.ui67-harness/main.tsx` at `http://127.0.0.1:18841/index.html`
  with query `state=populated&theme=light`, rendering `SkillGapHeatmap` with
  shared `style.css` tokens. Exact synthetic data: profile `Morgan Example`;
  `profile_version` 64×`a`; 8 scored jobs examined; 2 missing requirements
  metadata; 4 skills (`Python` 8 jobs/4 gaps, `SQL` 7/3, `Kubernetes` 5/2,
  `TypeScript` 3/0); evidence jobs `Senior Data Platform Engineer` at
  `Northwind Sample Labs`, `Backend Services Developer` at
  `Contoso Demo Systems`, `Analytics API Engineer` at `Fabrikam Test Works`,
  and `Operations Data Analyst` at `Northwind Sample Labs`. Headless
  Chromium, device scale factor 1, light theme. Desktop `1440x900`; mobile
  `390x844`; full-page captures. All non-loopback requests were aborted.
- **Original raw captures (preserved, untracked, not committed):**
  `H:\DEV\Orca\workspaces\MJobs\ui-67-learning-presentation\.ui67-evidence\`
  containing `before/`, `after/`, `before-site/`, `after-site/`,
  `capture.py`, `audit.py`, `checkpoint-report.md`, `after/audit.json`,
  `before/metrics.json`, and `after/metrics.json`, plus the harness under
  `apps/web/.ui67-harness/`. This folder copies four representative images
  byte-for-byte unchanged.

## Files

| Folder | Image | Notes |
|---|---|---|
| `before/`, `after/` | `full-light-desktop.png` | Full-page light desktop at `1440x900` (full heights `1902px` -> `1405px`). Shows deterministic skill evidence first, reported history labels, and optional learning plan below as a secondary action. |
| `before/`, `after/` | `full-light-mobile.png` | Full-page light mobile at `390x844` (full heights `3289px` -> `2370px`). Shows the stacked mobile layout with closed counts and evidence disclosures. |

## Measured changes

From the original `before/metrics.json` and `after/metrics.json`:

- Full-page height: desktop `1902px` -> `1405px`; mobile `3289px` -> `2370px`.
- Deterministic ledger section height desktop `1344px` -> `848px`. First skill
  row in the plan-ready state: desktop top `716px` -> `493px`, height
  `308px` -> `177px`; mobile top `995px` -> `657px`, height `592px` -> `352px`.
- Horizontal overflow is `0` and page errors and external requests are `0`
  for every captured viewport, theme, and state in both phases.
- Original `after/audit.json` records `190/190` checks passed, including
  evidence-before-plan order, closed-by-default disclosures, focus rings,
  keyboard plan generation, contrast, reduced motion, and all
  loading/error/empty/no-profile/plan states.

## Verification notes

- Images were copied without re-encoding; SHA-256 hashes match the preserved
  originals: before desktop `7d33530ceb3dbc15da184ebd8ea7f1965709854286ff06a76242d5d08850becf`,
  after desktop `0e9fd65738d8c5741cc125473adeabeb36c29e96f295b9a3344aa4a193bea803`,
  before mobile `5de16269cc6b22db8ec001d27059dabbcf0e19ca3bb68622d67c8740f0e0beec`,
  after mobile `df01705af1ed063ee881f944b7e650d8905172d35ecce8c552c859375dc4d62b`.
- Visual check: fictional `Morgan Example` fixture only; no real personal
  data, tokens, local paths, or external URLs appear in any image.
- This is a docs-only copy: no runtime, rebuild, new capture, or publication
  was performed, and canonical `ui-audit.md` was not touched.
