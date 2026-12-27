# MJ-REQ-127 Windows debug-capture ACL receipt (issue #128 stays open)

Requirement MJ-REQ-127 (Credential Storage), issue #128. This is one
supplemental documentation record for an already authorized, scratch-only
Windows two-node ACL PASS and its reconciliation with current protected main.
It runs no tests and changes no product, test, canonical, index, matrix,
credential, host-setting, browser-profile, issue or PR state. Issue #128
remains **OPEN** and canonical acceptance remains **PARTIAL**. This is an
author evidence checkpoint, not an independent acceptance review or human
approval.

- Recorded at: 2026-12-27T05:46:31Z
- Fresh isolated branch base / current protected main:
  `06a4fd7ce3828c26f6d5f538cf12af95036d3705` (tree
  `81328818a2db1606888b685cb8bad84345a18b2a`; merge of PR #2308)
- Tested source base (`c74be`): `c74be0273a19d8bc6309da21f0fbbad6b9e07cea`
  (tree `bc95994d37718509a87ddcd161b8e691313876dd`; merge of PR #2309)
- Authorized run worktree HEAD:
  `34243d2366233831a856a4b3c9c8bcc25a3cd467` (tree
  `3c7d77b9604525b3c764c0def30cfee4f663ac68`), which differs from `c74be0273`
  only by the added local evidence note
  `docs/evidence/2026-12-27-mj-req-127-focused-candidate.md`. All product and
  test inputs for these two nodes are unchanged from `c74be0273`.

## Reconciliation of existing notes and ownership

- Live draft PR #2163 remains OPEN, draft, head
  `2f677be85d77525c2d3806ac87e3b6f3fd0e405f`, `mergeStateStatus: DIRTY`,
  `closingIssuesReferences` empty. Its stale `PASS` and canonical/derived
  changes were not used and PR #2163 was preserved untouched.
- Historical local note commit
  `57564b288e97197ff56f0e8ef83688e9b4297b74` (branch
  `MulattoTech/mjobs-128-windows-evidence-65bfc9c`, exact `b0853817a`/`65bfc9c2`
  receipts) was preserved untouched and remains an earlier standalone
  checkpoint, not current-main acceptance evidence.
- Later local-only reconciliation notes at `7d989b3ff`, `41b3052cc`,
  `2eac54907`, and `34243d236` were also preserved untouched and remain
  outside protected main.
- The focused-candidate note at `34243d236` recorded at 2026-12-27T03:24:30Z
  says the reserved Windows ACL proof remains NOT_RUN for the two debug-capture
  nodes below. That statement was true when recorded but is **superseded for
  those two nodes only** by the later separately authorized scratch-only pass
  recorded below; the note itself was not edited.
- No separate current-main evidence note for that two-node pass exists in
  protected main history, and no active dispatched writer claim overlapped this
  new documentation path. The only other non-completed #128 task record is the
  older blocked `task_569d4b4a7beb` from 2026-12-24 referencing stale PR #1915;
  it was not changed. This note writes only its unique new path.

## Exact authorized two-node Windows ACL PASS

The pass was reported by completed task `task_a54b7db437dd` (message
`msg_c49e0def973e`); the completed task record supports completion at
2026-12-27T04:10:37.804Z and the exact two-node pass result. The retained
sanitized runner receipt is at owner-worktree relative path
`.tmp/mjreq127-acl-runtime-ctx-ef0f2863ba5e-20261227/runner-receipt.txt`
(961 bytes, SHA-256
`508ED509DA37E580488DFE426D0A441110D235D4EBAB05AADE8C01F1C5BF2833`).
The earlier failed preflight receipt at
`.tmp/mjreq127-acl-preflight-ctx-ef0f2863ba5e-20261227/runner-receipt.txt`
(1456 bytes, SHA-256
`1391AEBAEC219CF56A009CE4262222A5D6496D240DF0915D2C89E5B126B6DC8C`) was
left unchanged; the passing run was a separately authorized corrected one-use
witness and was not retried afterward.

Executor-observed filesystem metadata, isolated from the bound task record:
the retained runner receipt file mtime was 2026-12-27T04:09:53.367Z when
inspected.

- Exact test nodes:
  - `tests/unit/test_mj_req_127_windows_private_files.py::test_debug_capture_directories_and_artifacts_have_private_acls`
  - `tests/unit/test_mj_req_127_windows_private_files.py::test_debug_capture_migrates_existing_broad_tree_without_removing_data`
- Exact test file blob at `c74be0273`, `34243d236`, and current main
  `06a4fd7ce`: `9a70c7b27d39e0aabc1e38c2b64eb2d5c8829312`.
- Sanitized command form (scratch basetemp path omitted/local-only):
  `python -B -m pytest -q -p no:cacheprovider -o tmp_path_retention_policy=all --basetemp=<retained-scratch-basetemp> tests/unit/test_mj_req_127_windows_private_files.py::test_debug_capture_directories_and_artifacts_have_private_acls tests/unit/test_mj_req_127_windows_private_files.py::test_debug_capture_migrates_existing_broad_tree_without_removing_data`
- Runtime: Windows CPython 3.12.10, pytest 9.0.3, existing pinned local virtual
  environment (no installs or dependency changes); command bounded to 120
  seconds; start gate showed 12634 MB available physical memory and 82.7%
  committed.
- Outcome: exit code 0, `timed_out=False`, stdout `.. [100%]` and
  `2 passed in 0.66s`, stderr empty. No matching Python, Pythonw, or icacls
  process remained according to the completed task record. The synthetic
  fixtures were created under the fresh retained scratch basetemp; no real
  credentials, operator files, browser profiles, host settings, or old
  evidence folders were opened.

The first node exercises private ACL admission and owner-only artifact ACLs
for synthetic debug-capture directories and artifacts; the second exercises
migration of a synthetic broad existing debug-capture tree while preserving
marker bytes and restoring owner-only ACLs. Both are offline fixture tests.

## Current-main scope compatibility

Between `c74be0273` and current protected main `06a4fd7ce`, the full protected
drift is 13 changed paths: `apps/api/resume_workspace_editor.py`,
`apps/web/package-lock.json`, `apps/web/package.json`,
`docs/reference/RESUME_WORKSPACE_EDITOR_API.md`, `services/documents/history.py`,
`services/documents/resume_workspace.py`,
`services/documents/resume_workspace_export.py`,
`services/documents/resume_workspace_preview.py`,
`tests/browser/test_cover_letter_settings_connected.py`,
`tests/browser/test_mounted_onboarding_discovery_300.py`,
`tests/integration/test_fresh_onboarding_discovery_300.py`,
`tests/integration/test_resume_workspace_language_379.py`, and
`tests/unit/test_cover_letter_history_edit_selection.py`. None of the actual ACL
source or test inputs changed: `services/applications/debug_capture.py`,
`services/documents/private_storage.py`, credential/profile/private-storage
source, pinned Python requirements, and target test path are unchanged. The
target test blob is identical at all three trees, so the receipt binds the
tested `34243d236`/`c74be0273` source and is scope-compatible with `06a4fd7ce`
for these two nodes only. It does not bind any other node or current-main
runtime behavior outside this scope.

## Why whole criteria remain unmet

- The two passed nodes support only the appropriate-file-permissions part for
  synthetic debug-capture artifacts. They do not prove normal-log exclusion of
  passwords, cookies, tokens, API secrets or session credentials, nor
  permissions on credential storage, operator `.env`/token/SMTP files, or
  browser-profile storage.
- Real provider requests, authenticated browser/profile behavior, deployed
  instances, deployed-host logs, provider-side logs, reverse-proxy/OS logs, and
  real operator credentials or profiles remain **NOT_RUN** and must not be
  represented as PASS from this synthetic receipt.
- Issue #128 remains OPEN (observed 6 comments, latest 2026-12-21T18:44:15Z),
  canonical `MJ-REQ-127` remains PARTIAL, stale draft PR #2163 remains
  untouched and conflicting, and independent non-author acceptance review,
  any scan, and publication remain separate pending gates. No test rerun,
  code/test/canonical/index/matrix edit, Docker, gitleaks, external validation,
  push, PR edit, or issue action occurred for this record.
