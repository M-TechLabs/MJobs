# Fresh mounted token contrast evidence on exact local comparison 1e5b0c01 (ctx_1de9987ea848)

Representative sanitized captures from the authorized fresh artifact folder
`H:/MJobs-Local/reports/ui67-mounted-token-contrast-1e5b0c01-20261226` on
**exact local comparison commit**
`1e5b0c01a7b05247d2d84ebfa85da62c4b8f4f9a`
(parent `bb737034155fd38e2828c06694b005cb00bc878c`, tree
`62b2e2c380a8d5624d4a79247bc0dc046e1dfc7c`, `apps/web` tree
`425c1caf21cb43d8d14015980117baf8dccb0105`).

- **Source dispatch / task:** `ctx_1de9987ea848` / `task_e47f86dd7001`
- **Capture date (UTC):** `2026-12-26T09:29:51.972482+00:00`
- **Scope boundary:** local synthetic mounted-UI contrast evidence only, on the
  exact local comparison commit in a clean detached worktree. **Active combined
  UI work is separate and is not included or implied** by these captures or
  this docs continuation, and this evidence is not a merge/release/publication
  signal or final product acceptance.
- **Source files / SHA-256 (verified):** `README.md`
  `5d4768c1884dd774a92f7fa922cd9aa2956873aaca4a1cbf7d452480503f76dd`;
  `summary.json`
  `77eaef1ea4016753a6e7e85ca65550952e492e9788cca85f5c47a9b1d842cf60`;
  `measurements.json`
  `7e3bdd2a3e7947190950ffa865689a789d22ce6e22d45e018730190877cc4e5a`;
  harness `capture_contrast.py`
  `ccc29a819f7ecb8955972f76e935f806136f4636b52613779aa7a871154ac902`;
  `build_report.py`
  `d56c147228ec3be5a279e2fb47ba09aa7640c9d8cf66f1c223b8ac2debba9875`;
  `capture.log`
  `8e28a43be70e61d9d2e384bf1734cb4817afb43f79a0191664263d77bd160904`;
  `npm-ci.log`
  `9b607fea92a242388bdbc99914b9724aca168ffe194af1ff26b4a24a57389e1c`;
  `npm-build.log`
  `be42e72b0d281fa8f8db76ae03d74372c61044f917660000e550560da03b3e37`.
  README-listed hashes for `capture_contrast.py`, `measurements.json` and
  `summary.json` all match.
- **Source verification:** **48 PNGs** = 24 viewport + 24 full-page captures
  for **20 scenario/viewport/theme variants**, including the extra `jobs`
  opened-filters state per variant (5,525,099 bytes total). All **48/48**
  source PNG SHA-256 hashes computed and unique; no source screenshot manifest
  existed, so hashes are recorded in [manifest.json](manifest.json). **7**
  representative viewport copies tracked here (**7/7** copy SHA-256 match
  source, unique hashes) and visually inspected. Exact hashes and source checks
  are in [manifest.json](manifest.json).
- **Protocol/build/runtime:** clean detached worktree at exact `1e5b0c01`;
  pinned `npm --prefix apps/web ci --no-audit --no-fund --prefer-offline`
  (232 packages) and `npm --prefix apps/web run build` (typecheck + Vite)
  passed; built `dist/index.html` SHA-256
  `9000dc3003676e6fd7c1d6c998ff2f94460972c6582a540b923335e7bdfc2c1d`;
  Python `3.12.10`, Playwright `1.66.1`, headless Chromium `161.0.8219.4`,
  Node `v27.0.0-alpha.0.0.0`, npm `12.2.3`. Approved existing fictional loopback
  fixture `tests.browser.test_pipeline_layout_67._seed` (six jobs, `Morgan
  Example`, `app-data` PREPARED application) in fresh temporary SQLite
  `FIXTURE`; Review Queue incomplete uses temporary GET interception on
  `/profiles/fixture/applications/app-data` with synthetic 503; Review Queue
  empty uses temporary SQLite update `app-data.state='CONFIRMED'` (row
  preserved, no delete). Read-only audit: zero writes, non-loopback requests or
  page errors in all 20 variants; reduced motion, service workers blocked,
  loopback-only guard.

## Exact coverage and reported contrast results

- **Exact viewport coverage:** **390×844** and **1440×900**, each in **light
  and dark**, across **5 scenarios**: Jobs at-rest + opened filters,
  Applications, Review Queue warning, Review Queue incomplete (synthetic 503),
  and Review Queue empty. That is **20 captured variants** (Jobs contributes
  rest and opened-filters parts per viewport/theme).
- **Criterion:** WCAG 2.1 SC 1.4.3 Contrast (Minimum), **normal-text 4.5:1**
  threshold. The largest sampled font was 18px/700, below the 18.66px bold
  large-text cutoff, so no sampled row qualified as large text. Measurement
  used computed `color`/background chains with ancestor source-over
  compositing onto white, opacity multiplied into foreground, rendered-only
  visibility (excluding closed details/`content-visibility:hidden`), and
  disabled controls excluded from active failures (measured separately).
- **Reported result:** **0 failures across all 20 variants**; every sampled
  non-disabled active text element met the 4.5:1 normal-text criterion.
  - **Light minimum: 5.430:1** — Jobs `.job-card .job-ledger-chip` “Remote”
    (`#4f6168` on `#e8ece9`, 12px/500), at both 390 and 1440 light.
  - **Dark minimum: 5.966:1** — `.app-topbar .persistent-safety` (`#76d0b1`
    on `#24423a`, 12–13px), at both 390 and 1440 dark.
- **Other reported observations:** 0 sampled background gradients, 0 sampled
  rows with foreground alpha `< 1` or effective opacity `< 1`; Applications
  visible disabled bulk controls measured separately at 5.061 light / 5.600
  dark (exempt inactive controls); `aria-hidden` incidental labels (nav count
  badges, ledger/queue column headings) measured and pass.
- **Per-scenario minimums (all 0 failures):** Jobs rest 5.430 light / 5.966
  dark; Jobs filters open 6.356 light / 8.297 dark (390) and 5.863 light /
  9.491 dark (1440); Applications 5.863 light / 5.966 dark; Review Queue
  warning/incomplete/empty 5.863 light / 5.966 dark. Full per-variant data live
  in the source `summary.json`/`measurements.json` recorded by hash above; the
  compact table is in [manifest.json](manifest.json).

## Representative tracked captures (7 of 48 verified source captures)

| Capture | Viewport / theme | Purpose |
|---|---|---|
| [jobs/jobs-390-light.png](jobs/jobs-390-light.png) | 390×844 light | Jobs rest: mobile light; light minimum 5.430 `Remote` chip visible in ledger list; safety visible |
| [jobs/jobs-390-dark.png](jobs/jobs-390-dark.png) | 390×844 dark | Jobs rest: mobile dark; dark minimum 5.966 persistent safety visible |
| [jobs-filters-open/jobs-filters-open-1440-light.png](jobs-filters-open/jobs-filters-open-1440-light.png) | 1440×900 light | Jobs opened filters: desktop expanded filters with labels/hints/legend measured ≥5.863 |
| [applications/applications-1440-light.png](applications/applications-1440-light.png) | 1440×900 light | Applications: Prepared status chip, disabled bulk controls (reported separately), empty detail state |
| [review-queue-warning/review-queue-warning-1440-light.png](review-queue-warning/review-queue-warning-1440-light.png) | 1440×900 light | Review Queue warning: 1 known blocker, `Document validation` chip, details/action |
| [review-queue-incomplete/review-queue-incomplete-390-dark.png](review-queue-incomplete/review-queue-incomplete-390-dark.png) | 390×844 dark | Review Queue incomplete: synthetic 503 error state, 0 known blockers, error title/body and safety |
| [review-queue-empty/review-queue-empty-390-light.png](review-queue-empty/review-queue-empty-390-light.png) | 390×844 light | Review Queue empty: 0 known blockers, empty state and footer |

Visual inspection notes: the selected viewport captures show the measured
surfaces clearly in light and dark at both 390 and 1440 — Jobs rest list with
the `Remote` status chip and persistent safety, expanded desktop filter labels,
Applications status/disabled controls, Review Queue warning/blocker chip,
incomplete 503 error alert, and empty state. Captures retain the fictional
fixture text, persistent `Manual review only / External submission OFF`, and
theme appearance; they are representative viewport images, while the source
also contains full-page captures alongside them (`*-full.png`).

## Out of scope / limits and non-claims

- **Not audited / not claimed:** focus geometry, loading states, Documents
  regressions, other routes/states, hover/active/transitional colors, non-text
  control boundaries/icons (WCAG SC 1.4.11), Applications board view, mobile
  filter groups collapsed at rest, screen-reader behavior, zoom/reflow,
  Windows High Contrast, Safari/Firefox.
- **No broad acceptance:** no full unit/integration/browser suite, Docker or
  hosted CI was run; no final **all-screen** or **WCAG/Impeccable acceptance**
  is claimed. This is local synthetic preview evidence on exact local
  comparison `1e5b0c01` only, not a merge/release/publication signal.
- **Separate work:** active combined UI work is separate and not included or
  implied by this evidence; this docs continuation adds only representative
  captures/manifest/README and runs no browser rerun, product code edit,
  Docker or publication. Existing docs and source refs remain preserved.
- Exploratory/side artifacts not copied here: the source's full 48 PNGs,
  `measurements.json`, `summary.json`, scripts and logs remain at the
  authorized local source root with hashes recorded in [manifest.json](manifest.json);
  only the 7 representative PNGs above are tracked in this folder.
