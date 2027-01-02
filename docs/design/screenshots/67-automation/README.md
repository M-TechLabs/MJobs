# UI/UX item 67 — Automation presentation captures

Before and after full-page captures for the Automation presentation slice.
All data is sanitized synthetic fixture data (`Morgan Example`,
`Example Systems`, `Paused Labs`, `Harbor Works`, `Greenhouse Feed`,
`Lever Board`, `Remote Platform Roles`, `Local Data Roles`, source ids
`ashby` / `greenhouse` / `lever`, and synthetic counts and limits). No real
profile, employer, credential, application, token, local filesystem path, or
personal data appears in any image.

## Sources

- **Before (`before/`):** clean `origin/main` baseline
  `02cfbbf46e6c8a5c927a4c238925e55d6155051b`, which is the parent of the
  target commit, captured before the presentation edit.
- **After (`after/`):** exact commit
  `36a2d4495a48dfa40ce20f01d1f0fc94fbe06c3d` (`Refine Automation presentation
  and disclosures (item 67)`), head of source branch
  `MulattoTech/ui-67-automation-isolated`. Evidence captures were produced
  2026-12-25 23:25-23:29 CST immediately before that commit at 23:31:11 CST.
  The commit changed only `apps/web/src/automation-screen.tsx`,
  `apps/web/src/automation-screen.css`, and
  `apps/web/src/automation-screen.test.tsx`.
- **Fixture:** local synthetic harness at
  `http://127.0.0.1:18831/.ui67-harness/index.html` with query
  `state=populated&theme=light`, rendering the Automation screen component
  with shared `style.css` tokens. Headless Chromium, device scale factor 1,
  light theme. Desktop `1440x900`; mobile `390x844`; full-page captures. All
  non-loopback requests were aborted; no live backend, real profile, or
  external submission was used.
- **Original raw captures (preserved, untracked, not committed):**
  `H:\DEV\Orca\workspaces\MJobs\ui-67-automation-isolated\.ui67-evidence\`
  containing `before/`, `after/`, `capture.py`, `audit.py`,
  `checkpoint-report.md`, `after/audit.json`, `before/metrics.json`, and
  `after/metrics.json`. This folder copies four representative images
  byte-for-byte unchanged.

## Files

| Folder | Image | Notes |
|---|---|---|
| `before/`, `after/` | `full-light-desktop.png` | Full-page light desktop at `1440x900` (full heights `2588px` -> `2374px`). Shows grouped `Automation global switches` beside `Limits` and collapsed `Automation rules`, the `Count scope and definitions` disclosure, source policy, schedules, and company schedule action column. |
| `before/`, `after/` | `full-light-mobile.png` | Full-page light mobile at `390x844` (full heights `4979px` -> `4753px`). Shows mobile disclosure and safety layout, source policy, and company schedule rows without horizontal overflow. |

## Measured changes

From the original `before/metrics.json` and `after/metrics.json`:

- Full-page height: desktop `2588px` -> `2374px`; mobile `4979px` -> `4753px`.
- `Automation rules` (`270px` section height, top `801px` in before) becomes a
  closed disclosure summary; `Company discovery schedule` section height
  `400px` -> `279px` (top `2132px` -> `2039px`).
- Horizontal overflow is `0` at both viewports in both phases; page errors
  are `0`; external requests are `0`.
- Original `after/audit.json` records `61/61` checks passed, including
  1440x900 and 390x844 light/dark, exact localized refusal and manual
  alternative, closed-by-default native disclosures, focus rings, operable
  switches/pause/pagination, reduced motion, and contrast.

## Verification notes

- Images were copied without re-encoding; SHA-256 hashes match the preserved
  originals: before desktop `cdc6f6ea41a4a945bb3eb18144158ac26f615618736ca0612405bdb355848cb7`,
  after desktop `1f91aa29e5dfbb52ce609f9f2fbc6492b3aeda869a7f8b1de249b6987ffa070f`,
  before mobile `a3ebc1dee561d9832bfb4228a6000e6f9ee00bf902e5bf4c6da6974a6be1eb29`,
  after mobile `c6882fb5bb13fe0d8ca3ea4d2c10f73e8f425c1bf45fbf30415e69f0bc63729f`.
- Visual check: fictional fixture labels only; no real personal data,
  tokens, local paths, or external URLs appear in any image.
- This is a docs-only copy: no runtime, rebuild, new capture, or publication
  was performed, and canonical `ui-audit.md` was not touched.
