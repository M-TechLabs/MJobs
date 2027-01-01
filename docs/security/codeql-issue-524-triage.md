# CodeQL triage for issue #524

## Live reconciliation 2026-12-28 (current; supersedes all earlier counts)

Protected main verified through `GET /repos/M-TechLabs/MJobs/branches/main`:
`467b6131b74d1247d3c0bea6b0b9deae3541d88e` (`protected: true`). The dispatched
worktree base was `69c77d8ec97c736602d3627be81e2d79c5c04e57`; live main advanced
by PR #2364 (issue #78 discovery/migration paths only, no overlap with the
files below) and the issue branch was fast-forwarded to the verified live main
before editing.

### Scan configuration and live inventory

- `GET /repos/M-TechLabs/MJobs/code-scanning/default-setup` reports
  `state: "not-configured"` (languages actions, javascript, javascript-typescript,
  python, typescript; `query_suite: "default"`, `threat_model: "remote"`). No
  CodeQL workflow exists under `.github/workflows/`; the attached analyses are
  local SARIF uploads under category `mjobs-524-local-python`
  (`analysis_key: "(default)"`) using CodeQL `2.27.6` with 43 Python rules.
- Latest default-branch analysis: `2490371708` at `refs/heads/main`, commit
  `03f41d96576e4fa8f7f601cbc9fbfbcb0a40f842`, created
  `2026-12-26T14:11:50Z`, `results_count: 7`, `rules_count: 43`, no analysis
  error. Those seven results are the five dismissed alerts (#45, #46, #47,
  #122, #137) plus the two open alerts (#160, #161).
- Live alert inventory (`GET .../code-scanning/alerts?state=all`, 130 alerts):
  **2 open**, **121 fixed**, **7 dismissed**. The analyzed commit `03f41d96`
  predates the merged PR #2302 remediation
  (`5693941fcb598bff12d7a61b4169022bd026b499`, 2026-12-26T23:26:18Z) and is 217
  commits behind live main. No fresh analysis of a post-#2302 commit has been
  attached yet.
- No ruleset, branch-protection, workflow, alert-state, or other security
  setting was changed. The active organization rulesets (`MJobs main history
  safety`, `MJobs verified pull-request integration`) and the repository
  release gate (`tools/ci/release_gate.py`, which rejects any open
  high/critical CodeQL finding) remain in place. Hosted `CI / required` remains
  the single required status.

### Open alert dispositions

| Alert | Rule / severity | Analyzed location | Disposition | Evidence and remaining gate |
|---:|---|---|---|---|
| #160 | `py/full-ssrf` / critical | source `apps/api/company_context_refresh.py:274` -> sink `services/discovery/sources/http_client.py:499` at `03f41d96` | **No confirmed vulnerability in the reviewed boundary; defense-in-depth remediation merged on main in PR #2302; CodeQL confirmation pending fresh scan.** | On `03f41d96` the route already called `_require_origin(source_url)` and `_identity_for_source_url(... source_url ...)` before provider or client creation, then reused the raw request value. PR #2302 changes `_require_origin`/`_authorize_refresh_source` to return the guard's validated URL and passes only that value to identity verification, `client_factory`, and `refresh_company_context`. Guards: `_website` -> `_parse_url` requires `https`, non-empty host, no user info, no fragment, port 443, no backslash/control/whitespace, rejects `localhost`/`.local`/`.localhost`/`.internal`, aggregator hosts and shared ATS hosts; `_require_origin` maps failures to 409 `COMPANY_CONTEXT_SOURCE_ORIGIN_NOT_FIRST_PARTY` before side effects; `_identity_for_source_url` requires the source host to be within the company's verified domain and IP literals fail `normalize_domain`; `refresh_company_context` re-validates `_source_url` and `_identity_for_source_url` before fetching and before persisting; the default no-factory path uses `PublicCompanyClient` with DNS-pinned globally routable address validation, same-origin checks, and redirect/robots limits. Custom `client_factory` is test/worker injection only (production mounts it as `None`) and receives only the guard-returned URL after identity and capability checks. Deterministic tests: `tests/unit/test_company_context_refresh_origin.py` (new `test_refresh_uses_origin_guard_result_without_client_factory` fails against `03f41d96`; hostile URL matrix and unverified-host refusal added; existing guard-result and shared-ATS tests) and `tests/integration/test_company_context_refresh_mount.py::CompanyContextRefreshMountTests::test_shared_ats_origin_and_capability_disabled_source_leave_rows_untouched`. **Gates:** fresh CodeQL analysis of a commit containing #2302 must confirm the alert no longer appears, or a maintainer records a reviewed disposition; independent hosted CI and non-author review are NOT_RUN. |
| #161 | `py/incomplete-url-substring-sanitization` / high (classified `test`) | `tests/unit/test_mj_req_127_output_sinks.py:106` at `03f41d96` | **Test-only correctness hardening; not a production sanitizer; remediated on main in PR #2302; CodeQL confirmation pending fresh scan.** | The analyzed line filtered log records with `"gmail.googleapis.com" in r.getMessage()`. Current main compares exact logger/message identity (`r.name == gmail.__name__ and r.msg == marker`, empty args), compares full URL component tuples (scheme, host, port, username, password, path, query, fragment) against `httpx.URL(...).copy_with(change)` for eight parametrized URL mutations, and asserts the exact expected log-message set. The new unrelated-logger probe containing the host substring guards that filter against substring regression. Production `gmail_verification` logging is unchanged and uses a fixed constant marker. **Gates:** fresh CodeQL analysis confirmation; no alert state changed; independent hosted CI and non-author review are NOT_RUN. |

### Recently resolved and dismissed alerts

- **#145-#148 (`py/path-injection`, fixed):** no longer reported in analyses
  `2391922121`/`2489175646`; merged PR #1830
  (`bd09fc785924a5f8666d4002277c3822e48c4011`) and PR #2260
  (`a263ff6cc25d9c5417b69d033fcae06da0fbf989`) hardened canonical application-ID
  grammar and persisted artifact-name validation before path inspection.
- **#149-#157 (`py/incomplete-url-substring-sanitization`, fixed):** merged
  PR #2288 (`314493fc3c07a72aaadb08bd3df4900b2ca739b7`) hardened URL/host checks
  in `tools/dev/local_cache.py`,
  `tests/integration/test_ats_migration_redirect_detection_78.py`,
  `tests/unit/test_deepseek_pr_review.py`, and
  `tests/integration/test_mj_req_127_secret_category_logs.py`; all are absent
  from analysis `2490371708` at `03f41d96` (which descends from #2288).
- **#158-#159 (`py/polynomial-redos`, fixed):** merged PR #2288 hardened the
  regular expressions in `services/documents/company_claim_sources.py` and
  `services/dedupe/route_redirects.py`; both are absent from analysis
  `2490371708`.
- **Dismissed alerts:** #45, #46, #47, #122 (`false positive`) and #137 (`used
  in tests`) retain their recorded dismissal comments from review `14f1c99d`;
  they were not silently dismissed and are included in the latest analysis's
  seven results.

### Issue #524 acceptance mapping at this revision

| Acceptance criterion | Status | Evidence and remaining gate |
|---|---|---|
| All present CodeQL alerts triaged individually | **Satisfied for the live open set in this ledger; provider state remains open** | #160 and #161 are individually triaged above; the five dismissed alerts retain recorded comments; 121 alerts are fixed. Fresh scan and maintainer disposition remain. |
| Remediations have deterministic tests and independent hosted CI | **PARTIAL: deterministic local tests pass; hosted CI and independent review NOT_RUN** | Targeted test results are recorded below on the exact tested revision. Hosted `CI / required`, fresh CodeQL analysis, and independent non-author review are gates handed to the lead; no CI was queued, triggered, rerun, or merged by this work. |
| Remaining accepted risks clearly documented, not silently dismissed | **Documented; owner disposition pending** | Supported-flow limits, custom-client injection boundary, local filesystem/DNS actor exclusions, and scan/engine limitations are recorded here and in `docs/evidence/2026-12-28-codeql-issue-524-triage.json`. Alerts #160 and #161 were not dismissed. |
| No actual external job application submission | **Satisfied** | External submission remains OFF; no submission path was exercised or changed; only synthetic fixtures and unit/integration tests ran. |

The original acceptance matrices were not changed or marked PASS. Issue #524
remains open pending fresh CodeQL analysis of the merged remediation and the
remaining publication gates; this triage document does not claim production
readiness.

## Historical snapshot 2026-12-06

Snapshot date: 2026-12-06
Base revision inspected: `6b12b477e8a80b2e191418d55126435ed5896d38` (`origin/main`)
Live open alert count: **55**. This is newer than issue #524's 38-alert snapshot from 2026-10-11.

Current rule totals: 47 `py/path-injection`, 2 `py/stack-trace-exposure`, 3 `py/incomplete-url-substring-sanitization`, 1 `py/clear-text-storage-sensitive-data`, 1 `py/command-line-injection`, and 1 `py/bind-socket-all-network-interfaces`. No `py/insecure-protocol` alert is present in this live set.

Disposition totals: **4 hardened in this PR; 1 confirmed disclosure tracked by PR #964; 50 documented false positives**. The false positives remain open in GitHub until an independent reviewer accepts the evidence and they are explicitly dismissed.

Every alert ID returned by `GET /repos/MulattoTech/MJobs/code-scanning/alerts?state=open` is listed below. Findings are scanner classifications; the dispositions below follow the actual source-to-sink flow and trust boundary. Four test-boundary hardenings are in this branch. Alert #64's confirmed disclosure is owned by open PR #964 and is not duplicated here. A "false positive" is a documented accepted scanner finding, not an alert silently dismissed in GitHub. The accepted findings should be dismissed as false positives only after independent review. Fixed findings remain on the default branch until the reviewed change is integrated and CodeQL reanalyzes it.

## Live reconciliation 2026-12-20 (supersedes the open-alert counts below)

Live `GET /repos/M-TechLabs/MJobs/code-scanning/alerts` at `main` `a498343fc3e06873d8659590a6db9ac0025d4aa2` returns **2 open alerts**, both `py/path-injection` (high) in `services/documents/reviewed_cover_letter.py`, from the local CodeQL 2.27.6 analysis `2391922121` of `32933a641654d49d9aefae9ffd5a1740a77b40ec`. Every other alert in the table below is now `fixed` (code changed or removed) or `dismissed` with a recorded review comment (#45, #46, #47, #95, #96, #122 false positive; #137 used in tests). The per-alert table below is the historical 2026-12-06 snapshot and is kept for its evidence.

| Alert | Reported sink | Source-to-sink flow (SARIF code flow) | Disposition |
|---:|---|---|---|
| #145 | `_is_reparse` -> `path.is_symlink()` (line 59 at the analyzed commit) | `application_id` URL path parameter of `POST /profiles/{profile_id}/applications/{application_id}/cover-letter-reviews` -> `materialize_reviewed_preview` -> `_validate_saved_artifacts` -> `configured_application_root` -> `_has_reparse_component` / `_saved_artifact_path` | **Hardened (this change).** Not exploitable through the supported flow, but a real latent gap: `_validate_saved_artifacts` applied the 64-hex identity grammar only inside its Windows branch, so on POSIX the function relied on its two callers. |
| #148 | `open_directory` -> `os.open(name, ..., dir_fd=...)` in `_read_confined_artifact_posix` (line 248) | Same source, via `application_root` into the POSIX descriptor walk | **Hardened (this change)**, same root cause. |

Trust-boundary evidence: the route first calls `store.application(application_id)` (unknown IDs return 404), and `materialize_reviewed_preview` rejects anything that is not exactly 64 lowercase hexadecimal characters before any lookup or path construction (existing test `test_approval_refuses_noncanonical_application_path_ids_before_lookup`). The other caller, `resolve_reviewed_cover_letter`, passes the `id` of a database row. The artifact-relative names come from server-generated database rows and are separately rejected for absolute, `..`, empty, backslash and alias components by `_saved_artifact_path` and by both confined readers. No request-controlled value therefore reached the filesystem in a supported flow, and no exploit was reproduced with synthetic data.

Change: `_validate_saved_artifacts` now enforces the identity grammar on every platform before any path inspection and builds the path from the reconstructed canonical component (`f"{int(application_id, 16):064x}"`), the same pattern already used by `materialize_reviewed_preview`. Regression test: `test_saved_artifact_validation_refuses_noncanonical_application_ids_on_every_platform` (13 hostile identifiers x both platform modes, asserting no path inspection and no reader call); it fails against the previous code in POSIX mode. This change does not alter alert states. The two alerts close only when a CodeQL analysis of the merged revision no longer reports them; a hosted/local rescan was NOT_RUN for this change (no CodeQL CLI on this host).

Residual limits (unchanged): protection against a local actor that can concurrently replace filesystem objects beneath the configured private output tree is outside these controls, as recorded in the earlier comments on #524.

## Per-alert dispositions

| Alert | Rule | Location | Disposition | Evidence |
|---:|---|---|---|---|
| #45 | `py/path-injection` | `tools/agent_dashboard/supervisor.py` | False positive; validated lane and confined log path. | Lane names must match `LANES`; log paths are static and `_confined_log_path` enforces the log root. Tests: `test_agent_dashboard.py`, `test_agent_dashboard_api.py`. |
| #46 | `py/path-injection` | `tools/agent_dashboard/supervisor.py` | False positive; validated lane and confined log path. | Lane names must match `LANES`; log paths are static and `_confined_log_path` enforces the log root. Tests: `test_agent_dashboard.py`, `test_agent_dashboard_api.py`. |
| #47 | `py/path-injection` | `tools/agent_dashboard/supervisor.py` | False positive; validated lane and confined log path. | Lane names must match `LANES`; log paths are static and `_confined_log_path` enforces the log root. Tests: `test_agent_dashboard.py`, `test_agent_dashboard_api.py`. |
| #57 | `py/incomplete-url-substring-sanitization` | `tests/integration/test_public_company_discovery.py` | Hardened in this PR. | The assertion now parses the URL and requires exact `https` scheme and hostname; the targeted discovery integration suite passed. |
| #64 | `py/stack-trace-exposure` | `tools/agent_dashboard/server.py` | Confirmed disclosure; covered by open PR #964. | PR #964 changes the same capture-history response and adds a synthetic API regression. This branch intentionally contains no overlapping code; do not treat #64 as resolved until #964 completes independent review and integrates. |
| #77 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #78 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #79 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #80 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #81 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #82 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #83 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #84 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #85 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #86 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #87 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #88 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #89 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #90 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #91 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #92 | `py/path-injection` | `services/documents/artifacts.py` | False positive; stored artifact paths remain root-confined. | `_safe_path` rejects absolute paths, `..`, backslashes, symlinks, and resolved paths outside the output root; quarantine restore revalidates managed layouts. Test: `test_document_artifacts.py`. |
| #93 | `py/path-injection` | `services/documents/generate.py` | False positive; generated names come from the fixed kind allowlist. | Only `resume` and `cover-letter` kinds pass the expected-kind check; filenames are fixed and written under generated staging directories. |
| #94 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #95 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #96 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #97 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #98 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #99 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #100 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #101 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #102 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #103 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #104 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #105 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #106 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #107 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #108 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #109 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #110 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #111 | `py/path-injection` | `services/documents/reviewed_cover_letter.py` | False positive; saved review artifacts are validated before access. | Relative paths reject absolute/parent/backslash forms and reparse components, then resolve beneath the application root; row scope and artifact hashes are checked. Test: `test_reviewed_cover_letter_prepare_binding.py`. |
| #112 | `py/path-injection` | `tests/unit/test_document_failure_status.py` | False positive; the path is pytest-owned temporary storage. | The untrusted-looking input is test data passed to a fixture whose writes are confined to `tmp_path`; it is not a production filesystem operation. |
| #115 | `py/path-injection` | `services/applications/browser_profiles.py` | False positive; application profile names are validated and pinned. | Application IDs are fixed-format identifiers; profile labels are allowlisted, roots are application-scoped, and symlinks/junctions fail closed. Tests: `test_manual_auth_path_security.py`, `test_browser_profile_configuration.py`. |
| #116 | `py/path-injection` | `services/applications/browser_profiles.py` | False positive; application profile names are validated and pinned. | Application IDs are fixed-format identifiers; profile labels are allowlisted, roots are application-scoped, and symlinks/junctions fail closed. Tests: `test_manual_auth_path_security.py`, `test_browser_profile_configuration.py`. |
| #117 | `py/path-injection` | `services/applications/browser_profiles.py` | False positive; application profile names are validated and pinned. | Application IDs are fixed-format identifiers; profile labels are allowlisted, roots are application-scoped, and symlinks/junctions fail closed. Tests: `test_manual_auth_path_security.py`, `test_browser_profile_configuration.py`. |
| #118 | `py/path-injection` | `services/applications/browser_profiles.py` | False positive; application profile names are validated and pinned. | Application IDs are fixed-format identifiers; profile labels are allowlisted, roots are application-scoped, and symlinks/junctions fail closed. Tests: `test_manual_auth_path_security.py`, `test_browser_profile_configuration.py`. |
| #119 | `py/path-injection` | `services/applications/browser_profiles.py` | False positive; application profile names are validated and pinned. | Application IDs are fixed-format identifiers; profile labels are allowlisted, roots are application-scoped, and symlinks/junctions fail closed. Tests: `test_manual_auth_path_security.py`, `test_browser_profile_configuration.py`. |
| #120 | `py/path-injection` | `services/applications/browser_profiles.py` | False positive; application profile names are validated and pinned. | Application IDs are fixed-format identifiers; profile labels are allowlisted, roots are application-scoped, and symlinks/junctions fail closed. Tests: `test_manual_auth_path_security.py`, `test_browser_profile_configuration.py`. |
| #121 | `py/path-injection` | `services/applications/browser_profiles.py` | False positive; application profile names are validated and pinned. | Application IDs are fixed-format identifiers; profile labels are allowlisted, roots are application-scoped, and symlinks/junctions fail closed. Tests: `test_manual_auth_path_security.py`, `test_browser_profile_configuration.py`. |
| #122 | `py/path-injection` | `services/applications/manual_auth.py` | False positive; manual-auth path inputs are ownership-checked. | The route requires a stored mock application in fixture mode, the latest matching auth attempt, a fixed-format application ID, and a contained existing browser profile. Test: `test_manual_auth_path_security.py`. |
| #133 | `py/stack-trace-exposure` | `apps/api/data_export.py` | False positive; exported error values are bounded reason codes. | Source metadata omits trace/exception/private fields and emits fixed validation reason codes; export failures map to fixed HTTP error codes with exception chaining suppressed. Tests: `test_source_metadata.py`, `test_data_export.py`. |
| #137 | `py/clear-text-storage-sensitive-data` | `tests/unit/test_acceptance_journey.py` | False positive; synthetic test evidence is temporary. | The alert is classified as test code; fixtures use synthetic identities and write only beneath pytest `tmp_path`. No resume, secret, credential, or real applicant value is present. |
| #138 | `py/incomplete-url-substring-sanitization` | `tests/unit/test_aggregator_bootstrap.py` | Hardened in this PR. | Source-versus-verification request classification now uses parsed exact hostnames instead of substring checks; the targeted aggregator suite passed. |
| #139 | `py/incomplete-url-substring-sanitization` | `tests/unit/test_aggregator_bootstrap.py` | Hardened in this PR. | Source-versus-verification request classification now uses parsed exact hostnames instead of substring checks; the targeted aggregator suite passed. |
| #140 | `py/command-line-injection` | `tools/feature_studio/control.py` | False positive; subprocess arguments are constrained and shell-free. | Repository names must match `REPO_NAME`, match the saved spec, and appear in the authenticated accessible-repository inventory; `subprocess.run` receives an argument list without a shell. |
| #141 | `py/bind-socket-all-network-interfaces` | `tests/unit/test_browser_fixture_loop_policy.py` | Hardened in this PR. | The fixture now creates a loopback-only socket; the non-loopback case uses a deterministic synthetic socket address, not an all-interface bind. |

## Acceptance and limitations

- No real job application submission was performed.
- No real resumes, applicant data, credentials, or secrets were used in the review or tests.
- The original requirement matrices were not changed or marked PASS.
- At snapshot time, all 55 alerts were open on the default branch. This ledger records triage; it does not claim that provider alert states changed.
- Focused local results: dashboard API/dashboard suites **33 passed, 30 subtests passed**; URL/socket/discovery suites **182 passed**; document/manual-auth/profile suites **52 passed, 2 skipped, 32 subtests passed**; source-metadata/export/Feature Studio suites **50 passed, 38 subtests passed**. The two skips were the browser-profile symlink and POSIX FIFO fixtures unavailable on this Windows host. Hosted exact-head CI and independent review remain required.

## Verification at the 2026-12-28 triage change

- `python -m pytest -q tests/unit/test_company_context_refresh_origin.py tests/unit/test_mj_req_127_output_sinks.py` -> **41 passed**.
- `python -m pytest -q tests/integration/test_company_context_refresh_mount.py` -> **6 passed**.
- `python -m pytest -q tests/integration/test_mj_req_127_secret_category_logs.py` -> **12 passed**.
- Failing-first check: the two guard-propagation tests were run against the
  analyzed commit `03f41d96` version of `apps/api/company_context_refresh.py`
  in an exclusive worktree; **2 failed** because the raw request URL reached
  identity verification and the refresh consumers. The file was restored to
  the current revision and all targeted tests pass again.
- `git diff --check` -> PASS.
- Ruff is not installed on this host (`No module named ruff`) -> NOT_RUN;
  changed test files follow existing import/style patterns.
- `gitleaks` was not run locally and no local binary was used. The CI secret
  scan and hosted `CI / required` remain NOT_RUN on the PR head.
- CodeQL rescan -> NOT_RUN; no CodeQL CLI or security-setting change was used.
  Fresh analysis of the exact merged/PR head is the remaining scanner gate.
