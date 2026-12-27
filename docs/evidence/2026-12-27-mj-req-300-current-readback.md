# MJ-REQ-300 (#301) current readback — 2026-12-27

Requirement MJ-REQ-300 (Start Execution), issue #301 stays OPEN
(`state_reason: reopened`, updated 2026-12-25T23:23:09Z). This is a local
read-only evidence note, not canonical acceptance, independent review, a pull
request, or publication. No product source, test, fixture, canonical planning
record, issue, PR, setting, runtime, or external state was changed or run.

- Recorded at: 2026-12-27T08:35:19Z
- Worktree branch: `MulattoTech/refill-0157-mechanical-start-execution`
- Exact protected main / HEAD: `df945209f01db77d44d4b5dd5bbcfb3079d9cc63`
  (tree `2107338c53e624f697582def38747dd379f7768a`); live `main` matched this
  revision when read.
- Contract: `docs/spec/areas/delivery_control.md` `# 300. START EXECUTION`
  (starting line 1021): workspace inspection, implementation journal,
  persistent background processing, complete local mock end-to-end workflow,
  Docker deployment validation, and a recoverable repository state.

## Named dependencies and current status readback

- `#9` (`MJ-REQ-008`, Save Implementation Progress): OPEN/reopened, updated
  2026-12-25T22:47:37Z, unchanged `PARTIAL`. Its latest reopen comment records
  missing physical host restart/power-loss durability, RQ maintenance
  redelivery, named Redis interruption, and whole six-interruption/journal
  acceptance.
- `#156` (`MJ-REQ-155`, Continuous Pipeline): OPEN/reopened, updated
  2026-12-25T22:47:39Z, unchanged `PARTIAL`. Its latest reopen comment records
  missing form fill, validation, confirmation and tracking in one continuous
  flow, and sustained/live continuous operation `NOT_RUN`.
- `#301`'s latest reopen comment names reopened `#9` and `#156` as the
  dependencies that keep it open. It credits the recorded local synthetic
  journey (16 passed, 8 subtests passed), guarded mock confirmation with
  external submission disabled, workspace/architecture inspection, journal
  updates, and delivered code/docs/evidence. It does not claim whole-product
  release readiness.
- `#299` (`MJ-REQ-298`, Core Design Principle) is OPEN/reopened, updated
  2026-12-25T23:23:04Z, for the same reopened `#9`/`#156` pair. It is an
  overlapping sibling tracker, not an additional dependency named by `#301`;
  its scope remains Core Design Principle and does not require duplicating
  `#300` journey work.
- Current canonical readback at this revision:
  `planning/CAPABILITY_MATRIX.json` records `MJ-REQ-300` as `PASS` with the
  three existing evidence files below and a note limited to the recorded
  workspace/architecture inspection, journal/queue updates, and the local
  synthetic journey on its recorded source; it states that persistent-profile
  readmission/recovery, Compose/deployment, hosted checks and live-provider
  observations are tracked as non-blocking live verification items and that
  this PASS does not claim whole-product release readiness.
  `planning/REQUIREMENT_INDEX.json` carries the same `PASS` row, and
  `planning/IMPLEMENTATION_STATE.json` `release_readiness` remains `UNKNOWN`.
  The canonical matrix row itself does not name `#9`/`#156`; those named
  dependencies are recorded in the live issue readback above and in this local
  note without editing canonical planning.

## Local fixture evidence boundary

- `docs/evidence/2026-12-20-mj-req-300-start-execution.json` (blob
  `d698ec339705d27482bcc5548989fda9a737eb88`, SHA-256
  `3076b18ee52648951a37e939b27d8aab6c19b15197e2d303b524111c93f77811`) is
  byte-identical to the #1857 merge `b32fc48f7d46827431f5513f38a644263deb4718`.
  It records a local synthetic scope, 16 passed / 8 subtests passed on
  recorded source `2d933329d70057c9fcc43e17e81668d6d2da4170`, no real
  employer submission, and explicitly lists live-only observations:
  persistent Windows browser-profile readmission/recovery, Compose/deployment
  startup and installed-deployment observation, hosted acceptance checks, and
  bounded real-provider checks.
- `docs/evidence/2026-12-13-mj-req-294-300-local-execution.json` (blob
  `5221332d7b1fa4d8194b1815f2c1f0f35c380e55`; SHA-256
  `d4fbf71a3378af9fa07dd34571389ace13927a84eb4738593cc099625530eae2`) and
  `docs/evidence/2026-12-13-mj-req-300-start-execution-evidence.json` (blob
  `3ea11cbe9c24a46559dfde1ec843d6a8ee9ecca7`; SHA-256
  `cfa7753557264f61c948c362ff880082c2119bfc1ef45326a53ef6e61bec830c`) are
  also byte-identical to `b32fc48f7`; they are historical synthetic scope
  records, not native archive or deployed-restart proof.
- On current main, the old #301 receipt's `tested.source_sha256` matches only
  2 of 8 paths (`tests/integration/test_source_ats_failure_continuity.py` and
  `tests/browser/test_full_application_e2e_encrypted_session_295.py`); the six
  changed paths are the three source files
  `services/applications/mock_adapter.py`,
  `services/applications/browser_profiles.py` and `workers/tasks.py`, plus the
  three tests `tests/integration/test_mock_fixture_context_boundary_295.py`,
  `tests/integration/test_mock_browser_profile_refusal_172.py` and
  `tests/integration/test_product_outcome_sustain_300.py`. No web path appears
  in `tested.source_sha256`. Its recorded source hashes therefore stay bound
  to that historical run and are not relabeled as current-main proof.

## Existing #301 synthetic archive-to-CLI probe and unrun gates

- The existing local probe record is on the unmerged local branch
  `MulattoTech/mjobs-1226e-301-archive-lineage` at `c81822066`
  (`docs/evidence/2026-12-26-mj-req-300-archive-lineage.md`, based on protected
  main `76769c0e`). Its separate corrected synthetic archive-to-fresh-CLI
  fixture passed only for synthetic scope: exact file-level dirty inventory,
  stage-0 and worktree patch equality, raw-byte SHA-256 equality, and fresh
  CLI recovery preserving HEAD, branch, owner, checkpoint and next action
  while keeping `safe_to_resume_immediately` false for genuine dirty work.
  The earlier exit-1 probe result remains a distinct preserved historical
  result, and no actual archive restoration was performed.
- That probe's six consulted source inputs are unchanged at current main
  `df945209f` (blob SHA and SHA-256 both match the prior record, and none is
  among the 48 paths changed since `03f41d965`):
  `tools/agent_context.py`, `tests/unit/test_agent_context.py`,
  `tests/unit/test_agent_context_handoff_preview.py`,
  `tests/unit/test_handoff_archive.py`,
  `tests/unit/test_progress_journal_recovery.py`, and
  `tests/integration/test_process_restart_recovery_sustain_275.py`.
- Current readback still distinguishes unrun gates from local fixture
  evidence: owner-operated native archive and Codex reconnect continuity
  remain `NOT_RUN`; intended-deployment restart identity/service+volume and
  durable operation/application/scheduler readback without duplicate effects
  remain `NOT_RUN`; sustained scheduling and bounded real-source receipts
  remain `NOT_RUN` or outside this local fixture scope. The synthetic archive
  probe and the #1857 local synthetic journey do not establish those gates.
  No current evidence document attributes native archive/reconnect or
  deployed-restart proof to the local fixture evidence.

## Decision and limits

No new speculative test was added, and the #295 backup CLI output test was not
duplicated; the prior owner `ctx_4d514a042455` found no remaining disjoint
synthetic source gap. This readback confirms the named `#9`/`#156` dependencies
and the unrun native archive/reconnect, deployed-restart and sustained/live
gates remain distinct from the recorded local fixture evidence. `#301` and
requirement `MJ-REQ-300` remain OPEN/PARTIAL for literal execution-gate
acceptance; release readiness remains `UNKNOWN`. No runtime, host, container,
cleanup, Docker, browser, network, test, scan, canonical planning, issue/PR, or
publication action was performed. `Refs #301, stays open`.
