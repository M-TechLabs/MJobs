# Item 68: shared image-input qualification contract v1

`tools.local_runner.qualification_inputs` is the canonical read-only contract for
window and B1 preflight. This PR neither activates runners nor changes operator
files, workflow routing, admission/lifecycle code, or image source checks.

## Exact selection and encoding

`snapshot(repo, main_sha, operator_root)` reads committed Git blobs at a full
40-character SHA, never worktree bytes. The owner must verify that SHA is current
protected main using trusted GitHub metadata before and immediately before launch.
It includes every regular file below `infra/local-runner/`, with Git mode and
SHA-256 of raw blob bytes. An absent tree is the explicit entry
`infra/local-runner/: {state: ABSENT}`; arrival of the pending runner/pool trees
changes the hash and requires qualification. Symlinks/submodules are refused.

Only three workflow files are selected, all under `.github/workflows/`:
`local-runner-main-integration.yml`, `integration.yml`, and `ci.yml`. Missing files
fail closed. Extending window/B1 routing requires updating this versioned contract
and requalification; callers cannot supply a reduced workflow list.

Operator inputs are raw bytes at the fixed relative paths in `OPERATOR_FILES`:
the top-level MainIntegration policy, manifest, library, start, completion and
rearm scripts, and controller compose, policy and patch. The directory is supplied
by the trusted owner, currently the external `zoomies-main-integration-pair-operator`
bundle; it is never copied to or mutated by this module. The owner-selected root
is resolved once (allowing system directory aliases); symlinks inside it are refused.
The controller, runner and proxy immutable image pins come from
`MainIntegrationPolicy.json.image_pins`, using the existing `*_image_sha256` names.
Hashing the whole policy also covers its proxy allowlist. New runtime inputs require
an updated contract. No credentials or runtime state belong in these inputs.

The tree hash is SHA-256 of ASCII JSON with `sort_keys=True`, separators `(',', ':')`,
and `ensure_ascii=True`, containing exactly `schema_version: 1` and `components`.
Components contain repository path/mode/blob hashes, operator path/byte hashes and
the three image pins. Paths are case-sensitive POSIX strings; JSON key sorting is
lexicographic. No timestamps, absolute paths or main SHA enter the tree hash.
Operator line-ending changes intentionally invalidate qualification; Git checkout
line-ending conversion does not. The manifest itself is hashed, not trusted as a
substitute for hashing files. It must not include a receipt that hashes itself.

## Receipt and caller integration

After a successful full qualification, the owner attaches the `snapshot()` fields
to the trusted PASS receipt: `schema_version`, `qualified_main_sha`,
`qualified_input_tree_hash`, and `components` (including pins). Preserve all
existing run/image/source, lockdown, cleanup and owner evidence. The module does
not create PASS, authenticate receipts, or prove a claimed qualification happened.
Do not backfill an old PASS receipt with current hashes: requalify to establish
the binding. Read the exact same immutable inputs before/after qualification and
launch; refuse any race. The external operator bundle must remain owner-controlled.

Both window and B1 should import `compare_qualification(receipt, repo,
current_main_sha, operator_root, approval=owner_approval)` in their existing
admission path. `owner_approval` is a `QualificationApproval` loaded from a
separate authenticated, owner-controlled approval store, with the approved
`qualified_main_sha` and `receipt_sha256` of the complete PASS receipt. The owner
records these only after verifying the actual protected-main/source identity and
qualification evidence. `receipt_digest()` defines the digest as ASCII JSON,
sorted keys, compact separators, ASCII escaping, and no NaN/Infinity. Any evidence
field modification invalidates approval. Never construct approval from the
candidate receipt during preflight, store it alongside writable candidate inputs,
or accept a caller-supplied receipt digest as an approval. This library cannot
authenticate the owner/store or establish protected-main status from local Git;
that external trust boundary remains mandatory, as does fresh current-main
verification. Missing approval fails closed. Both the historical qualified commit
and current commit must exist locally as commits; their selected input trees are
recomputed, and the historical tree must match the approved receipt. A fake or
unbound SHA, even with the same current input hash, is rejected.

A mismatch,
missing input or malformed receipt raises `ValueError`; Git errors are wrapped as
`ValueError`. Filesystem read/resolution errors (`OSError`, including missing root)
also block and must be caught by the caller's fail-closed boundary.
`INPUTS_MATCH` permits reuse of this qualification only and explicitly returns
`activation: NOT_AUTHORIZED`. It is not admission. B1 PR #1901 at e4706706 remains
an activation-OFF scaffold; wire this function there when its source/image/lifecycle
gates are implemented. This PR exports and tests the reusable function; it does
not claim live B1 wiring or window execution.

Keep protected-main/workflow-ref/source guards, no PR/fork/merge_group jobs,
read-only rootfs/tmpfs, proxy, named owner through teardown, complete cleanup and
10 PM stop unchanged. Maintain existing trusted receipt provenance and image
inspection checks; equal hashes of untrusted inputs do not establish authorization.

## Local-only Git object reads

Each read resolves `.git`/linked-worktree `commondir` metadata without loading Git
configuration, then reads the local object database through a temporary bare view.
That view has no repository config, remotes, replacement refs, shallow file or grafts.
All inherited `GIT_*` variables are removed; global/system config, replacements,
lazy fetch, prompting and protocols are explicitly disabled. No `fetch`, `show`,
checkout, filters, diff drivers or hooks are used. Missing objects fail rather than
being fetched. Object stores with `info/alternates` or `info/http-alternates` are
unsupported and refused. Ordinary and linked worktrees are supported, not bare
repositories. The installed Git executable, host process environment outside
`GIT_*`, owner-selected repository and object storage remain trusted infrastructure;
this is not an isolation boundary against a compromised host or concurrent writes.

## Workflow-invoked code excluded from the image-input hash

The three workflow YAML files are hashed, but this is **not a transitive workload
source hash**. At base `06d857452`, their direct repository entry points outside
the selected runner tree are:

- Main integration: `tools/ci/run_shard.py` (invoked as a module), the selected
  `tests/integration/**` suite and its imported application code; it also reads
  `apps/web/dist/index.html` and the hashed `integration.yml` environment.
- Integration: `tools/ci/changed_scope.py`, `tools/ci/run_shard.py`,
  `tools/ci/test_summary.py` and `tools/ci/shard_evidence.py`.
- CI: `tools/ci/changed_scope.py`, `tools/ci/unit_shard_evidence.py`,
  `tools/ci/coverage_gate.py`, `tools/ci/provider_task_matrix.py`,
  `tools/ci/test_summary.py`, `tools/ci/check_repository.py`,
  `tools/ci/sibling_gates.py`, `tools/site/build.py`,
  `tools/verification/agent_skills.py`, `tools/verification/catalogue.py`,
  `tools/verification/progress.py`, `tools/verification/progress_dashboard.py`,
  `tools/verification/reference_provenance.py`, and `apps/browser-companion/package.py`.
  Its npm scripts come from `apps/web/package.json` and
  `apps/browser-companion/package.json`; their scripts, frontend sources and tooling
  are excluded, as are pytest suites, coverage targets, Ruff/Mypy targets/config,
  `requirements.lock` and `.github/*requirements.txt`.

Transitive imported code and data under `tools/**`, `apps/**`, `services/**`,
`tests/**`, planning/spec files, dependency manifests and built artifacts are
excluded unless explicitly selected above or under `infra/local-runner/**`.
The comparison module itself must come from a separately reviewed owner-pinned
tool version; arbitrary workload code must not implement its own approval check.
Third-party actions are referenced by the hashed YAML, not vendored into this hash.

These exclusions allow ordinary application/test changes without requalifying the
runner image. They also mean INPUTS_MATCH makes **no claim** that workload scripts,
dependencies, artifacts or test behavior are identical or qualified. Protected-main
review, exact workload checkout/SPA/dependency checks and all existing source/run
guards still cover that changing workload. A build recipe that bakes an excluded
input into the runner/controller image must add it to the selection (and requalify),
or retain a separate verified source/image binding. Do not use this hash to bypass
that binding. New routing/scripts require owner review of this inventory; a new
workflow cannot be admitted merely because the existing three files still match.

## Current baked-source limitation (verified at base 06d857452)

The main-integration workflow checks `/opt/mjobs-main-integration/source` HEAD
against `expected_main_sha`, requires a clean non-shallow checkout and the prebuilt
SPA, and executes integration shards there. It has no checkout step. Thus an old
source image cannot run a newer main even when this comparison returns INPUTS_MATCH.
Do not remove or replace the source guard with an image-input hash check.

The operator needs a separately reviewed source-delivery design: supply an exact
verified current-main checkout and its SPA in the workload source location while
preserving read-only isolation and existing dependency/build/source checks. Until
that exists, the source-bound workload image must be refreshed and independently
verified for the requested SHA; its changed runner pin invalidates this contract.
PR #1899's dedicated JIT entrypoint prepares runner tmpfs, not this workload source.
This comparison decouples the qualification identity from main SHA, but cannot on
its own make today's baked-source workload reusable across commits.
