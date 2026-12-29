# MJ-REQ-147 (#148) — Apply Through All Sources Submit-Once Proof (Fake Hiring System Only)

**Date:** 2026-12-25
**Base (`origin/main`):** `e7cf19454125a1d992d8d18e18d1939ec9b7e114`
**Scope:** `Refs #148, stays open` (MJ-REQ-147 — Apply Through All Safety)

> **Boundary notice:** This proof was executed **exclusively against the local fictional mock hiring system (`fixtures/mock_server.py`)** on `127.0.0.1` with all outside network access blocked. **No claim is made about real ATS vendors, third-party job boards, or live external employer submissions.** `external_submission_enabled` remained `False` throughout every check.

## Product gaps found and repaired

1. **Missing ATS and ad-platform tracking query parameters in URL canonicalization (`services/dedupe/signals.py`):**
   - `TRACKING_QUERY_KEYS` stripped `ref`, `source`, `campaign`, `tracking`, `trk`, and the `utm_` prefix, but left `gh_src`, `lever-source`, `fbclid`, `gclid`, `msclkid`, `li_fat_id`, `mc_cid`, and `mc_eid` in `canonical_application_url()`.
   - Added those exact non-identifying tracking keys while preserving functional query keys (such as `gh_jid`, `job_id`, and `foo`).
2. **Duplicate submission guard missed verified ATS aliases with opaque requisitions (`services/applications/submission_admission.py`):**
   - `_duplicate_submission_exists()` compared only `route_underlying_key()` across a profile's applications. Two duplicate canonical jobs at the same employer whose verified ATS routes carried different opaque requisition labels pointing to the same canonical destination (e.g., `boards.greenhouse.io/acmetwo/jobs/123?utm_source=dice` vs `job-boards.greenhouse.io/acmetwo/jobs/123?gh_src=hiringcafe`) were not recognized as duplicates.
   - Updated `_duplicate_submission_exists()` to also select `m.routes.c.job_id`, batch-qualify the current and candidate routes via `qualify_route_authority()`, and compare a submission-only destination key (`_submission_destination_key()`): `canonical_destination_key()` for providers that already normalize opaque requisitions (such as Greenhouse, Lever, Workday), `AshbyApplicationAdapter().normalize_route(..., {"provider": "ashby", "url": url, "tenant": tenant})` for verified Ashby routes whose stored opaque requisition differs from the URL requisition, and exact loopback origin + surface (`apply` or `native/<provider>`) + URL requisition for verified `mock-ats` routes whose stored opaque requisition differs from the URL requisition. Unverified routes, distinct origins/ports, distinct native surfaces, and different employers/requisitions remain separate, and `canonical_ats_identity()` / public route projection contracts stay unchanged.

No safeguard was weakened and external submission was not enabled.

## Owner condition coverage (fake system only)

| Condition | Proof | Result |
| --- | --- | --- |
| Several job boards with different URLs and tracking params point to one employer posting | `tests/unit/test_dedupe_signals.py`, `tests/integration/test_submit_once_all_sources_148.py`, `tests/browser/test_submit_once_all_sources_148.py` (Dice, HiringCafe, RemoteRocket, company page) | PASS (fake/synthetic only) |
| Local fake hiring system receives exactly one submission | `tests/browser/test_submit_once_all_sources_148.py` (`submit_requests == 1`, `/_test/request-counts` `submit == 1`, receipt `submission_count == 1`) | PASS (fake system only) |
| Double clicks, two workers at once, timeout after server accept, app restart | `tests/browser/test_submit_once_all_sources_148.py` (concurrent `POST /applications` `ALL_DISTINCT`, concurrent `POST .../mock-run`, `threading.Barrier(2)` worker race, `route.abort("timedout")` after forwarding once + receipt `ReadTimeout`, `Store.engine.dispose()` reopen) | PASS (fake system only) |
| Unclear outcome held for owner, never resent | `tests/browser/test_submit_once_all_sources_148.py` (dropped submit without receipt -> `SUBMISSION_UNCONFIRMED`, `NO_VERIFIED_RECEIPT`, `RECONCILIATION_REQUIRED` on retry, no browser launched, `submit == 0`) | PASS (fake system only) |
| Different postings with similar titles at same employer not merged | `tests/integration/test_submit_once_all_sources_148.py` (`Platform Engineer` vs `Platform Engineer II`, `NO_SAFE_TARGET`, `SEPARATE`, `_duplicate_submission_exists == False`) and browser proof (`job_a` and `job_b` remain 2 jobs) | PASS (fake/synthetic only) |
| All outside network access blocked | Python `socket.socket.connect` / `socket.create_connection` loopback-only guard (verified blocking `203.0.113.10:443`) + Playwright `page.route("**/*", ...)` aborting any non-local origin (`blocked_sockets == []`, `blocked_urls == []`) | PASS |

## Commands executed (one at a time, headless, Python 3.12.10)

| Command | Result |
| --- | --- |
| `python -m pytest -q -p no:cacheprovider tests/unit/test_dedupe_signals.py` | `11 passed, 4 subtests passed in 0.44s` |
| `python -m pytest -q -p no:cacheprovider tests/integration/test_submit_once_all_sources_148.py` | `6 passed, 9 subtests passed in 3.85s` |
| `python -m pytest -q -p no:cacheprovider tests/integration/test_route_identity_projection_147.py` | `1 passed in 2.35s` |
| `python -m pytest -q -p no:cacheprovider tests/browser/test_submit_once_all_sources_148.py` | `3 passed in 41.28s` (prior commit `3903ec393`; browser inputs unchanged) |
| `python -m pytest -q -p no:cacheprovider tests/integration/test_restored_tracking_evidence_150.py` | `6 passed, 33 subtests passed in 3.39s` |
| `python -m pytest -q -p no:cacheprovider tests/integration/test_apply_through_all_safety_147.py` | `6 passed in 8.04s` |
| `python -m pytest -q -p no:cacheprovider tests/unit/test_apply_through_all_safety_147.py` | `8 passed in 1.09s` |
| `python -m pytest -q -p no:cacheprovider tests/unit/test_dedupe_sustain_216.py` | `8 passed in 0.47s` |
| `python -m pytest -q -p no:cacheprovider tests/unit/test_dedupe_policy.py` | `23 passed in 3.15s` |
| `python -m pytest -q -p no:cacheprovider tests/integration/test_ambiguous_submission_145.py` | `2 passed in 11.30s` |

Environment: `Python 3.12.10`, `pytest 9.2.0`, `playwright 1.66.1`, `fastapi 0.168.4`, `httpx 0.29.0`, `SQLAlchemy 2.1.10`, `uvicorn 0.58.0`. No Docker Desktop, no long-lived host process, no external network calls, and no external application submission.

## What stays unproven

- **Real ATS vendors and live employer sites:** Proven against `fixtures/mock_server.py` only. Real Greenhouse, Lever, Ashby, Workday, and other vendor endpoints, live redirects, bot/rate-limit behavior, and external submissions remain `NOT_RUN` (`external_submission_enabled: false`).
- **PostgreSQL multi-process race:** Executed on SQLite (`BEGIN IMMEDIATE`) with two concurrent worker threads. Multi-process PostgreSQL `FOR UPDATE` contention was not run locally (no Docker Desktop).
- **Unverified aggregator routes with differing or missing requisitions:** Non-verified routes whose `requisition` field differs from a `mock-ats` route are intentionally not auto-merged solely by URL; verified ATS alias collapsing requires persisted `company_ats_tenants` evidence.
- **Secret scan (gitleaks):** Not run locally because Docker Desktop is prohibited in this session; rely on the hosted CI secret-scan job.
- **Formal acceptance / issue closure:** This PR is a draft slice (`Refs #148, stays open`); acceptance matrices and `#148` issue comments/closure remain with Lead after merge.
