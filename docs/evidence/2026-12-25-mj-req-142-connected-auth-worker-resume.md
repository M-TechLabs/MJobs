# MJ-REQ-142 (#143) connected authentication and worker-resume evidence

## Scope

Validated the user-visible manual MOCK sign-in and resumed worker path in the real MJobs web app using only isolated synthetic data and the local fictional ATS fixture. No live provider, external application submission, or real credential was used. This records local behavior only; it does not change the canonical acceptance ledger or assert real-provider coverage.

## Exact source and commands

- Current base: `8e1369f0f28d182f16c3013d5b995b04c897cb45` (`origin/main`). The tested worktree revision was `1eaff5b16387eceef613da886154e5bce7ac2cac`, containing that base plus this evidence change.
- Web build on the current base: `npm --prefix apps/web run build` — PASS (TypeScript check and Vite production build; Vite emitted its existing large-chunk advisory).
- Connected browser proof on the current base: `python -m pytest -q tests/browser/test_manual_auth_worker_resume.py` — 3 passed in 34.84s.
- The browser suite was initially skipped because `apps/web/dist/index.html` was absent. After installing only the locked web dependencies with `npm --prefix apps/web ci --ignore-scripts`, the build completed and the browser cases ran.

## Observed behavior

The headless browser exercised the built web app, local API, isolated SQLite state, and local mock ATS after PR #2228's mock-adapter changes were merged to main. It confirmed that an expired session records `AUTH_REQUIRED` without a submit request; manual sign-in uses the owned persistent fixture profile; and a separate explicit dry-run admission completes the worker while preserving the original blocked attempt. It also verified that a lost resume acknowledgment is recovered without a duplicate admission, and an abandoned owned sign-in session fails closed with `BROWSER_PROFILE_UNSAFE` while retaining the authentication barrier. All provider and application submission counters remained at zero for submission.

## Limits

No real ATS, hosted environment, production database, hosted CI, or external submission was exercised. No implementation defect reproduced on this source revision, so this evidence change contains no product-code modification. The prior combined acceptance record dated 2026-12-25 captured failures on an older source revision; these results supersede that local worker-resume observation only for the exact source revision above.
