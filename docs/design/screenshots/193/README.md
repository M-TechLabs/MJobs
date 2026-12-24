# #193 [MJ-REQ-192] Job Actions screenshots and WCAG contrast audit

Comparable before and after captures for PR #1912 (`MJ-REQ-192` — Job Actions UI slice). All data is fictional; no real resume, job application, account, token, or personal data appears in any image.

## Sources

- **Before** (`before/`): built from `dba1378a4fd9e55f4306bb8b9ae6df8cf214d9b7` (`origin/main` base of PR #1912).
- **After** (`after/`): built from `147c39e59499c1c9f28b28c9023509b55214b863` (last commit changing rendering on this branch; tree `cf0598bee6acc8c7a54a0803bc4d0f9bbe4bfc97`).
- **WCAG audit** (`contrast-audit.json`): full per-element contrast measurements, horizontal overflow checks, and keyboard `Tab` `:focus-visible` outlines for all four theme/viewport cells.

## How the captures were produced

- Isolated FastAPI server on `http://127.0.0.1:<ephemeral-port>/` serving built `apps/web/dist` against a disposable SQLite fixture database in FIXTURE mode. Every non-loopback request was aborted.
- Synthetic profile **Alex Fixture** (`fixture`) and synthetic job **Senior Systems Engineer** at **Example Infrastructure** with three saved routes (`manual`, `greenhouse`, `job-board`).
- Headless Chromium via Playwright (`deviceScaleFactor: 1`). Viewports: desktop `1280×800` and mobile `390×844`. Themes: `light` and `dark` (`data-theme` and `prefers-color-scheme` matched).
- External submissions remain **OFF**.

## Files

| Folder | Images | Notes |
|---|---|---|
| `before/`, `after/` | `job-detail-top-{light,dark}-{desktop,mobile}.png` | Top of the job detail pane. `after/` shows the new above-the-fold `Jump to` quick-action bar (`Track & note`, `Company preference`, `Resume`, `Cover letter`, `Prepare & apply`, `Source posting`). |
| `before/`, `after/` | `job-actions-{light,dark}-{desktop,mobile}.png` | `Prepare and apply` section. `after/` shows the new separated, flush-left `Generate Resume` and `Generate Cover Letter` review-first shortcuts. |
| `.` | `contrast-audit.json` | 14 checks/cell (`before`) and 24 checks/cell (`after`, 96 total across light/dark desktop/mobile). 0 contrast failures, 0 horizontal overflow; keyboard `Tab` `:focus-visible` verified (`3px solid rgb(22, 93, 204)` light / `rgb(167, 217, 204)` dark). |
