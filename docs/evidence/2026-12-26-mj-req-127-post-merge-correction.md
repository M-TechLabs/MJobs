# MJ-REQ-127 post-merge evidence correction (issue #128 stays open)

Requirement MJ-REQ-127 (Credential Storage), issue #128. Disposition remains
**PARTIAL**. Issue #128 remained OPEN at recording (6 comments; last comment
2026-12-21T18:44:15Z). This is a scoped local evidence correction only:
no product or test source, canonical planning index, canonical acceptance
record, credential or host setting, issue, or publication was changed. It is
an author evidence correction, not an independent acceptance review or human
approval.

- Recorded at: 2026-12-26T08:25:03Z
- Isolated worktree branch: `MulattoTech/mjobs-128-postmerge-boundary`
- Exact current main / worktree base:
  `f9827e91ce3630dee3cd6060690285ff0f8e4134` (read from `origin/main`)
- PR #2273 head:
  `fcd686d85c53fcd61a9fc3d75ee62fea79cd75d6`
- PR #2273 merge commit:
  `f26c725357353ee19188afc96d8a9e14209c1c81`
- No credential, browser-profile, logging, mail, notification, or CLI path
  changed between `f26c72535` and `f9827e91c`; the 10 intervening changed paths
  are unrelated campaign-analytics, feed-provenance, and inbox files.

## Merged changes reconciled against earlier PARTIAL records

| Item | Merged receipt | Public links |
| --- | --- | --- |
| Debug capture private storage and migration | PR #2172 head `abcc096584c276b2c8b12ce17a19dbc7f877eb03`, merge commit `592c328c451bbf4312ce1cbc8d92441bde962ce2`, merged 2026-12-25T11:50:44Z; changes `services/applications/debug_capture.py`, `services/documents/private_storage.py` and related tests. Addresses the earlier default-permission gap for exercised capture paths. | [PR #2172](https://github.com/M-TechLabs/MJobs/pull/2172), [merge commit](https://github.com/M-TechLabs/MJobs/commit/592c328c451bbf4312ce1cbc8d92441bde962ce2) |
| Backup artifact permissions, RQ logs, uvicorn access logs | PR #2222 head `6b0de71be98c53e645bd69ce607f2b2fceed5da0`, merge commit `8ed3e28fe4ca656076830976ac8ee175315642b0`, merged 2026-12-25T18:53:19Z; hardens backup/restore permissions, RQ sanitizer and uvicorn access-log suppression. PR #2240 head `234fc7ed4c5fa9b640864ab99e05243148f60dbc`, merge commit `053f157e7fd4be8036e78a7f00cfcc42c6cb188d`, merged 2026-12-25T23:11:15Z; adds RQ/HTTP log-privacy and private-backup-artifact proofs. Addresses the earlier unreviewed backup/RQ/access-log gaps for exercised paths. | [PR #2222](https://github.com/M-TechLabs/MJobs/pull/2222), [merge commit](https://github.com/M-TechLabs/MJobs/commit/8ed3e28fe4ca656076830976ac8ee175315642b0); [PR #2240](https://github.com/M-TechLabs/MJobs/pull/2240), [merge commit](https://github.com/M-TechLabs/MJobs/commit/053f157e7fd4be8036e78a7f00cfcc42c6cb188d) |
| Credential diagnostic proof | PR #2233 head `e130e0482b661a3a18fbabb8fd7674d258697b16`, merge commit `fd1bcb3b420ed17bc2af0a2cb69123030ef9e677`, merged 2026-12-25T19:52:54Z; synthetic upstream-error redaction and credential-route logging proof. | [PR #2233](https://github.com/M-TechLabs/MJobs/pull/2233), [merge commit](https://github.com/M-TechLabs/MJobs/commit/fd1bcb3b420ed17bc2af0a2cb69123030ef9e677) |
| Value-free Gmail marker and credential HTTP/CLI error boundaries | PR #2273 head `fcd686d85c53fcd61a9fc3d75ee62fea79cd75d6`, merge commit `f26c725357353ee19188afc96d8a9e14209c1c81`, merged 2026-12-26T07:18:41Z; 11 files, +443/-56; `closingIssuesReferences` empty. `services/credentials/private_http.py` filters HTTPX/HTTPCore wire details during credential operations to a bounded status summary that retains only the allowlisted method, HTTP version, numeric status, and canonical `http.HTTPStatus` phrase when defined; `services/mailbox/gmail_verification.py` emits the constant `Gmail message listing provider=gmail.googleapis.com` only for the exact unmodified GET `_MESSAGES_ENDPOINT` route; CLI rejection and driver-error boundaries are value-free. | [PR #2273](https://github.com/M-TechLabs/MJobs/pull/2273), [PR head commit](https://github.com/M-TechLabs/MJobs/commit/fcd686d85c53fcd61a9fc3d75ee62fea79cd75d6), [merge commit](https://github.com/M-TechLabs/MJobs/commit/f26c725357353ee19188afc96d8a9e14209c1c81) |

The filtered Gmail log path is therefore a constant, exact-route-gated marker
plus bounded HTTP status summaries whose phrase, when defined, comes from
canonical `http.HTTPStatus` (for example `GET HTTP/1.1 200 OK` or
`503 Service Unavailable`), not from a server-supplied reason phrase; they
exclude URL, message ID, query, token, cookie, extras, tracebacks, and
response body. The synthetic tests use `httpx.MockTransport` and in-process
fixtures; they do not make a live Gmail or deployed-provider request.

## Existing independent GO ctx_0592852fef68

- Existing Orca dispatch `ctx_0592852fef68` (`task_76518edefeb3`,
  follow-up of `ctx_40d6e4f2420f`; Codex `gpt-6-luna` medium; completed
  2026-12-26T04:54:01.890Z) is a **code-review GO** for held local
  `fcd686d85c53fcd61a9fc3d75ee62fea79cd75d6` against parent
  `302f57cd10b9d47acd41e1b2ae3f5e0224f16a8f`. It is an Orca dispatch record,
  not a GitHub review or PR comment; PR #2273 had 0 GitHub reviews/comments.
- The GO found the marker limited to the exact Gmail listing GET with no
  variable request or response data, HTTP 503 summaries and webhook
  suppression intact, and focused local tests passing: output sinks 25,
  secret-category integration 12, shared transport/webhook 14 plus 6
  subtests; the later main `62ac6d4` merge did not touch those inputs.
- At that time it recorded open gates: hosted group `51895331780` failed on
  the pre-fix queue head `d4190a0` for a missing marker, no hosted CI covered
  `fcd686d85`, the author pinned Gitleaks receipt stopped at `302f57c`, and
  PR #2273 still pointed at `302f57cd` with empty `closingIssuesReferences`.
- Those exact-head hosted gates are now satisfied post-merge:
  PR-head run [51911399391](https://github.com/M-TechLabs/MJobs/actions/runs/51911399391)
  (`CI - fast`, `pull_request`, success), including
  [secret scan](https://github.com/M-TechLabs/MJobs/actions/runs/51911399391/job/160497290192),
  [Python unit](https://github.com/M-TechLabs/MJobs/actions/runs/51911399391/job/160497342909),
  [web build](https://github.com/M-TechLabs/MJobs/actions/runs/51911399391/job/160497342940),
  and [CI / required](https://github.com/M-TechLabs/MJobs/actions/runs/51911399391/job/160499065248);
  merge-group run [51912285541](https://github.com/M-TechLabs/MJobs/actions/runs/51912285541)
  on `f26c72535` (success for all 20 listed jobs), including
  [secret scan](https://github.com/M-TechLabs/MJobs/actions/runs/51912285541/job/160500115963),
  [Python unit](https://github.com/M-TechLabs/MJobs/actions/runs/51912285541/job/160500187570),
  [integration shard 0](https://github.com/M-TechLabs/MJobs/actions/runs/51912285541/job/160500238806),
  [PostgreSQL and Redis](https://github.com/M-TechLabs/MJobs/actions/runs/51912285541/job/160505632603),
  and [CI / required](https://github.com/M-TechLabs/MJobs/actions/runs/51912285541/job/160507001374);
  push runs on `f26c72535` [51914551851](https://github.com/M-TechLabs/MJobs/actions/runs/51914551851)
  (`CI - fast`, success) and [51914551754](https://github.com/M-TechLabs/MJobs/actions/runs/51914551754)
  (`Secret scan - reviewed history`, success); and current-main `f9827e91c`
  push runs [51920292121](https://github.com/M-TechLabs/MJobs/actions/runs/51920292121)
  (`CI - fast`, success) and [51920292073](https://github.com/M-TechLabs/MJobs/actions/runs/51920292073)
  (`Secret scan - reviewed history`, success).

The existing GO remains a code-review GO for the #2273 change, not a new
acceptance PASS for the whole requirement.

## Latest targeted post-merge tests

Run in this isolated worktree on Windows 11, Python 3.12.10, against exact
main `f9827e91c` (target files byte-identical to `f26c72535`):

- `python -m pytest -q --tb=no -p no:cacheprovider tests/unit/test_mj_req_127_output_sinks.py`
  -> `25 passed in 1.57s`
- `python -m pytest -q --tb=no -p no:cacheprovider tests/integration/test_mj_req_127_secret_category_logs.py`
  -> `12 passed in 11.86s`

These are synthetic, in-process `httpx.MockTransport` and temporary SQLite
fixture tests only. No secret or token values were printed, no live provider
traffic was generated, and no Docker, ACL, host-setting, or source change was
made. They were the latest targeted post-merge tests for this review; this
evidence-only note does not rerun tests.

## Synthetic Windows versus hosted Linux receipts

- Hosted Linux CI on `f26c72535` passed the Linux unit inventory, Linux
  integration shards, PostgreSQL/Redis job, web build, compose mock E2E,
  secret scan, and `CI / required`. Windows-only ACL/readmission nodes are
  deliberately in `tools/ci/hosted_skip_contract.json` (for example the
  browser profile Windows ACL nodes, Windows private-file ACL nodes, and
  browser profile ACL integration nodes) and were skipped by hosted Linux.
- Windows-native receipts are prior local synthetic Windows runs:
  2026-12-24 acceptance evidence at tested commit
  `5820be83133d027230d484868a88b258e98fb6ee` (Windows targeted unit 619
  passed/22 skipped; targeted integration 69 passed/15 skipped; real
  Chromium ACL lifecycle 10 passed; opt-in readmission 1 passed/2 subtests)
  and the 2026-12-25 independent review at tested commit
  `7bb85e75f22b588663216669df0097ffe03ac55c` (Windows 78 passed/3 skipped/35
  subtests; readmission and launcher 7 passed/8 subtests). Both used
  synthetic temporary files/profiles only, not an operator profile or real
  credentials.
- Those Windows receipts predate merged PR #2166 (head
  `08ba2065ee424b33445efe0f208f3317828c1b54`, merge commit
  `2f817353b3919af9d52a51a82e45e4eb2602fd85`, 2026-12-25T10:47:29Z) and
  #2172/#2222/#2233/#2240/#2273. `services/applications/browser_profiles.py`,
  `services/applications/browser_profile_acl.py`, and the specific cited
  browser credential/ACL tests
  (`tests/integration/test_mj_req_127_browser_session_lifecycle.py`,
  `tests/integration/test_browser_profile_acl_windows.py`,
  `tests/integration/test_named_browser_profile.py`,
  `tests/unit/test_browser_profile_privacy.py`,
  `tests/unit/test_browser_profile_acl.py`,
  `tests/unit/test_browser_profile_metadata.py`, and
  `tests/browser/test_windows_browser_profile_readmission_127.py`) are
  unchanged between the cited Windows receipt commits and `f26c72535`.
  However, merged #2166 landed after those receipts and changed browser/profile
  test fixtures and tests: it added `tests/answer_review_fixtures.py`,
  modified `tests/integration/mock_admission_review_fixture.py` and
  `cli/verification_fixture.py`, and changed
  `tests/browser/test_mock_profile_acl_diagnostics_156.py`,
  `tests/browser/test_mock_profile_readmission_156.py`, and
  `tests/integration/test_mock_browser_profile_refusal_172.py` via
  `8d4799bd98a3a053a4fb2b01e468dc4eedaf9f30`, so broader browser-test or
  fixture claims are not unchanged. `services/documents/private_storage.py`
  only gained the additive `restrict_directory_path_to_current_user` helper
  in #2172, while `tests/unit/test_mj_req_127_windows_private_files.py` gained
  debug-capture ACL test nodes in #2172. If strict
  exact-`f26c72535`/`f9827e91c` Windows-native evidence is required, a fresh
  Windows ACL/readmission run remains a gate; it was not run here.

## NOT_RUN: genuine deployment, provider, and deployed logs

- No live Gmail, OpenAI, Anthropic, or ntfy request, real mailbox credential,
  real provider credential, real operator `.env`, notification token file,
  SMTP password file, or real browser profile was opened or used.
- No actual deployed instance, deployed-host log collection, provider-side
  logs, reverse-proxy logs, cloudflared logs, or OS logs were verified.
- The successful `MJobs deployment candidate` workflows on `f26c72535`
  ([run 51914551631](https://github.com/M-TechLabs/MJobs/actions/runs/51914551631/job/160507295955))
  and `f9827e91c`
  ([run 51920292114](https://github.com/M-TechLabs/MJobs/actions/runs/51920292114/job/160525703063))
  validate a non-pushed image candidate (`push: false` in
  `.github/workflows/mjobs-deployment-candidate.yml`) and upload the artifact
  `mjobs-deployment-candidate` whose `candidate.json` records the result
  `CANDIDATE_VALIDATED_NOT_DEPLOYED`; they are not an actual deployment or a
  deployed-provider credential/log check.
- Therefore actual deployed-provider checks and deployed logs remain
  **NOT_RUN** and must not be represented as PASS from synthetic receipts.

## Active records requiring coordinator reconciliation (not edited here)

- `planning/CAPABILITY_MATRIX.json` row `MJ-REQ-127` remains `PARTIAL` with a
  2026-12-25 note listing debug-capture, backup, RQ, and access-log gaps that
  are now merged and covered by the receipts above. It needs owner-managed
  correction without changing the existing `PARTIAL` acceptance.
- `planning/agent_handoffs/MJ-REQ-127.json` still names the old
  `finish-128-acceptance-gaps` branch/head `0b7322a30c57c50a5994f96e774c305c66b051c2`
  and blockers resolved by merged PRs #2088 and #1951.
- Issue #128's six comments are dated through 2026-12-21 and cite older
  #1895-era gaps; the issue remains open.
- Conflicting draft PR #2163 was not used; it remains open/conflicting on an
  older base and must not be merged as the current review record.

## Remaining genuine gates

1. Fresh independent non-author acceptance review/decision on exact
   post-#2273 main `f9827e91c` (the existing `ctx_0592852fef68` GO is a
   code-review GO whose cited hosted gates are now met) and integration-owner
   acceptance decision; canonical acceptance stays `PARTIAL` until then.
2. Coordinator-owned reconciliation of issue #128, the planning matrix,
   evidence/handoff records, and stale draft #2163; issue #128 stays open.
3. Actual deployed-provider, deployment, and deployed-log checks remain
   NOT_RUN and require a separately authorized environment/credentials, or
   must be recorded as a limitation rather than a PASS claim.
4. If strict exact-main Windows-native browser ACL/readmission evidence is
   required, run it on `f9827e91c`; hosted Linux CI skips those Windows-only
   nodes.
