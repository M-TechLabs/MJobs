# B1 pilot fallback design decision

Status: design memo only, on `MulattoTech/b1-routing-fallback-pilot` at base
`2e5df0d91710ab34d25ba2440df65493b355119e`. No workflow, permission, token,
runner registration, repository setting, or live behavior changed.

## Decision

Use **Design A** for the smallest pilot consistent with the current approval:
keep every required integration shard on GitHub-hosted runners, and use a
separately named, manually approved, non-required `workflow_dispatch` run to
qualify local shards 0 and 2. It is a qualification/evidence run, not failover
and not a replacement status. If the local pool is offline or busy, the manual
run may stay queued, but it cannot hold the PR or merge queue; an operator owns
cancellation and the required hosted run remains authoritative. Do not route
required jobs to local in this pilot.

Design B can meet automatic fallback semantics in principle, but needs a new
broker/lease architecture and an explicitly approved network and authentication
boundary. It is not implementable under this task's permission and live-work
holds, and it has no current hosted-slot benefit: the hosted authoritative job
must hold a hosted runner while it waits for the local work. Keep B as a design
option only; do not add a workflow patch now.

## Designs compared

| Property | A. Manual local qualification | B. Hosted authoritative job with optional local lease |
| --- | --- | --- |
| Required PR and merge-queue jobs | Unchanged, hosted; existing names stay authoritative | One hosted job retains each existing required name and is the only status producer |
| Local execution | Separate, explicitly dispatched qualification job for shards 0 and 2 | Hosted job sends a lease request; local pool may execute the shard; hosted job runs the tests itself if no acceptable local result arrives by deadline |
| Pool offline/busy | Qualification is skipped/not dispatched or can remain queued; PR checks continue hosted | A bounded no-lease response or timeout falls through to hosted tests |
| Local loss after selection | Qualification may fail or queue; cannot block required checks | Expire the lease, reject late results, and run hosted tests inside the same hosted job |
| Result trust | Supplemental measurement only; never a merge signal | Hosted job validates source-bound runner/image receipt and test manifest before it may accept local results; otherwise it runs hosted tests |
| Cost and hosted capacity | Adds a non-required local run, no required-job savings | Holds a hosted runner while leasing/waiting, so it does not remove the hosted slot; it may reduce test CPU on that slot but not its occupancy |
| New capability needed | Existing manual dispatch and operator release after all runner gates; no additional workflow token scope is proposed | Broker reachable from hosted runner and local pool; per-run lease authentication, `id-token: write` or another approved short-lived credential, bounded receipt protocol, and a larger job execution timeout if fallback must fit after a local-result deadline |

## Design A protocol and what it proves

1. Keep `.github/workflows/integration.yml` required jobs on `ubuntu-24.04` for
   all events. This includes all PRs, `merge_group`, forks, template-enabled
   runs, and web/connected work. Do not add local runner labels to this workflow
   for the pilot.
2. Once the image, runner guard, admission and lifecycle gates are independently
   qualified and an operator explicitly releases a run, dispatch a separate
   non-required qualification workflow for only shards 0 and 2. Give these
   jobs distinct names such as `B1 qualification / shard 0` and
   `B1 qualification / shard 2`; never reuse `Integration / shard N`.
3. Pin the qualification to the requested PR **merge SHA**, PR head SHA and base
   SHA, shard index/count, exact workflow/source version, dependency/profile
   digests, runner image digest, dispatch `run_id` and `run_attempt`. For a PR,
   `github.sha` is the synthetic merge commit and differs from
   `github.event.pull_request.head.sha`; record both. A manual
   `workflow_dispatch` uses the last commit on its selected branch, so the job
   must explicitly fetch/checkout the supplied merge SHA and verify
   `git rev-parse HEAD` before tests. Never infer the target from the dispatch
   branch's current tip.
4. The root-owned job guard stays refusal-by-default. `workflow_dispatch` does
   not itself release the pool: operator release plus non-author image/runner
   qualification and exact-source approval are separate admission facts. Use
   the runner owner's one-job receipt schema and compare collected test names,
   outcomes, skips and exclusions with the hosted reference. Keep JUnit and
   receipt evidence under the dispatch run with bounded retention.
5. Do not accept this result in the required aggregate, use it to skip hosted
   shards, or count it as a required check. The only demonstrated outcome is
   exact-source local execution and equivalence evidence for the selected
   shards under the qualified pilot runner configuration. It does not prove
   automatic failover, merge-group routing, all-shard qualification, or reduced
   hosted queue occupancy.

A separate workflow-dispatch run is a branch-ref workflow run, not the original
`pull_request` or `merge_group` run. It must remain informational/non-required;
its success cannot repair a missing or cancelled required check on another run.

## Design B protocol (evaluation only)

A feasible shape would keep the named job on a GitHub-hosted runner for its
entire lifecycle. The job makes a bounded lease request to a broker, then either
validates a local worker result or runs the same test shard hosted. No separate
local job can create the required status. A hosted job's `timeout-minutes` must
cover the lease window plus a complete hosted fallback attempt; the current
35-minute shard timeout cannot be presumed sufficient after waiting on a local
worker. For an illustrative bound, allow 30 seconds to offer/claim a lease, up
to 25 minutes for a claimed local result, and a full 35-minute hosted fallback
plus setup margin (about 65 minutes total). Those values need measured review
before adoption. The existing `timeout-minutes` is an execution bound after a
runner starts; it is not a dependable short queue timeout for an unavailable
self-hosted runner.

**Lease identity/idempotency.** The broker must bind each request to a unique
key containing repository, workflow identity/version, `run_id`, `run_attempt`,
event, PR number if present, merge/source SHA, PR head SHA, base SHA, shard
index/count, dependency/profile digest and runner image digest. A retry of the
same request returns the same lease state; a new run attempt has a new key.
The capability is one-use and short-lived. Use compare-and-swap state transitions
`offered -> claimed -> result-accepted` or `offered/claimed -> expired/rejected`.
There is at most one accepted result per key.

**Result acceptance.** The hosted authority rejects and falls back to hosted
execution on a missing, duplicate, late, unsigned, malformed or mismatched
receipt; a mismatched run id/attempt, repository, event, SHA, PR head/base,
shard/count, workflow or dependency/profile/image digest; missing expected
collection/JUnit identities; changed test inventory; or any result not produced
under the qualified root-owned guard. A raw JUnit file or artifact name is not
proof that the correct runner ran the exact source. The worker must not receive
a long-lived GitHub token or publish an authoritative status. Prefer an
attested, source-bound receipt verified by the hosted job; the host alone
uploads the final JUnit/proof artifacts and produces the one check result.
Artifact storage and digest validation help transport data but do not establish
that the local runner or test output is trustworthy.

**Cancellation and races.** If the hosted job is cancelled or superseded, the
lease expires by TTL and the runner cleans its own resources. A new
`run_attempt` cannot consume an older lease. If the local result arrives at the
deadline, an atomic broker transition chooses exactly one outcome: accepted
before expiry, otherwise rejected and hosted fallback runs. A late result never
changes the check. If a worker is lost after claim, the host waits only to the
fixed deadline and then runs the hosted shard. A separate workflow-dispatch,
run cancellation, manually uploaded artifact or second check is not a fallback
for the original run.

**Network and credentials.** GitHub-hosted runners have public internet access
by default and no implicit reachability to this workstation's private pool. A
private broker requires an approved gateway/overlay/VNET architecture and
specific egress/ingress rules. The smallest credential proposal is a short-lived
OIDC token for a narrowly scoped broker (`id-token: write` on only this job,
with fixed audience and exact repository/workflow/ref/run claims), exchanged
for a one-lease capability; never forward `GITHUB_TOKEN`, JIT registration
material, a PAT or an app private key to the worker. The external broker and
its trust roots are still new infrastructure and require approval. If the
broker must inspect or mutate Actions state, separately request the precise
`actions: read` or `actions: write` scope; cancellation and workflow dispatch
require Actions write. Avoid cancellation/dispatch in Design B.

## Exact future prerequisites before any required routing

- Dylan explicitly approves the architecture, workload boundaries, privacy,
  network path and exact workflow token permissions. Until then: no `id-token`,
  Actions, or pull-request permission changes, no broker, no variables/secrets,
  no runner registration and no required local routing.
- Runner owner delivers the final documented command/receipt schema and exact
  image, dependency, profile and guard digests, including receipt authenticity,
  exact source checkout, cleanup, lease TTL and crash behavior. Current pool
  README describes fixture-tested lifecycle interfaces, not a wired live
  GitHub/Docker driver.
- Verify exact event rules in workflow and root guard: only the explicitly
  approved same-repository PR shards can be eligible; default hosted; forks,
  `merge_group`, `push`, `schedule`, template-enabled jobs, web and connected
  acceptance stay hosted. A missing/unknown event field fails closed.
- Preserve `Integration / shard N`, the existing required aggregate, CI / required,
  audit-go exact-head gate, merge queue, current hosted concurrency, and
  concurrency cancellation behavior. No second status with the required name.
- For Design B, approve the hosted-to-private path and service ownership, OIDC
  audience/claim policy and secretless one-use lease protocol, hard deadline and
  total timeout, result signature/verification contract, cleanup and observability
  retention. Demonstrate that host cancellation/worker loss cannot leak a lease
  or result across runs. Show whether a hosted runner slot remains occupied and
  measure the actual capacity impact.
- Re-run negative tests and actionlint/policy checks on the exact candidate, then
  obtain independent non-author review before changing required routing. Normal
  hosted required checks remain the release authority.

## Negative-test matrix required before future activation

| Case | Expected behavior |
| --- | --- |
| Default variables unset/false; qualification not operator-released | Required jobs hosted; local guard refuses |
| Same-repo PR with correct exact-head audit GO and all approved gates | Design A may qualify only on explicit dispatch; Design B may request a lease only for approved shard 0/2 |
| Fork PR, missing/deleted head repo, mixed/unrecognized event, `merge_group` | Hosted only; no local lease/request; guard refuses |
| `postgres_template=true`, any Docker-service/Compose/connected job, web job, or shard outside 0/2 | Hosted only; no local request |
| Pool disabled, offline, unreachable, busy, full, stale image/profile/receipt | A: required checks still hosted, qualification not treated as required; B: no lease and host runs tests within bound |
| Pool changes state after route/offer; no worker claims by offer deadline | A: qualification may queue/fail without blocking required checks; B: reject unclaimed lease and host runs tests |
| Worker disappears before claim, after claim, or mid-test | B: fixed deadline expires, cleanup/lease expiry, hosted fallback; no pending local-only required job |
| Wrong repo/event/run id/attempt/merge SHA/head/base/shard/count/workflow/dependency/profile/image | Reject receipt, never mark success from local data; host executes tests |
| Missing/duplicate/stale/late result, malformed JUnit, wrong test inventory/skips/exclusions, signature/manifest/hash mismatch | Reject or ignore receipt and use hosted result; exactly one authoritative job result |
| PR synchronize/new run attempt races with an old lease/result | Old key expires/rejects; new run cannot reuse it; no duplicate accepted status |
| Hosted job cancellation races local completion | One atomic terminal lease state; late completion cannot alter a cancelled/superseded job; bounded cleanup |
| Artifact is from another workflow/run/repository or is replaced/duplicated | Reject; no cross-run artifact fetch without explicit token and run id; host uploads one final run-bound artifact |
| Hosted fallback itself fails/times out | Required job fails visibly; never convert timeout, missing evidence or API ambiguity to success |

## Official GitHub references

- [Choose a runner](https://docs.github.com/en/actions/how-tos/write-workflows/choose-where-workflows-run/choose-the-runner-for-a-job) — `runs-on` selects a runner matching all requested labels; it has no built-in alternate-runner fallback.
- [Self-hosted runners](https://docs.github.com/en/actions/reference/runners/self-hosted-runners) and [Actions limits](https://docs.github.com/en/actions/reference/limits) — a job with no matching self-hosted runner remains queued until the 24-hour queue limit; hosted job execution is bounded separately.
- [Workflow events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows) — `pull_request` uses the merge branch/SHA; `workflow_dispatch` uses the last commit on the selected branch/tag. Dispatch does not resume or replace the original PR run.
- [Private networking for hosted runners](https://docs.github.com/en/actions/concepts/runners/private-networking) — private access requires explicit API gateway/OIDC, WireGuard overlay or VNET design; it is not automatic LAN reachability.
- [`GITHUB_TOKEN` authentication](https://docs.github.com/en/actions/tutorials/authenticate-with-github_token) and [workflow permissions](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#permissions) — token is job-specific and expires with the job/effective maximum; scopes should be least-privilege; `actions: write` permits run cancellation.
- [REST API workflow dispatch](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event) and [cancel run](https://docs.github.com/en/rest/actions/workflow-runs#cancel-a-workflow-run) — both operations require Actions repository permission `write` for fine-grained tokens.
- [Workflow artifacts](https://docs.github.com/en/actions/concepts/workflows-and-actions/workflow-artifacts) and [store/share data](https://docs.github.com/en/actions/tutorials/store-and-share-data) — artifacts pass files between jobs/runs; fetching from another run needs an explicit token and run ID, and artifact transport is not a runner attestation.

## Local validation and state

Design review only; no tests, actionlint, workflow edits, permission changes,
runner operations, dispatches, publishing or live checks performed. Existing
required workflows remain unchanged and hosted by default. This memo is uncommitted
and does not authorize implementation or activation.

## Manual qualification workflow feasibility and blocker

The three current manual workflows do not provide the required exact PR-merge
source and source-bound receipt contract without a workflow change:

- `.github/workflows/local-runner-pilot.yml` is a shell smoke test only.
- `.github/workflows/local-runner-main-integration.yml` pins a protected-main
  workload (`expected_main_sha == github.sha`) and reads its baked source; it
  does not check out a requested PR merge commit or emit the runner owner's
  source-bound receipt.
- `.github/workflows/local-runner-benchmark.yml` pins historical SHA and
  expected manifests for shards 1/2, not current-main PR merge SHA shards 0/2
  and not the runner owner's receipt interface.

Therefore none is already admitted for the requested qualification. I did not
add a workflow candidate: the runner owner has not yet documented the command,
input names, receipt schema/signature, runner label/route identity or exact
operator-release signal. Guessing these would break the agreed guard/receipt
boundary and could create an apparently successful but unauthenticated result.
There is also no workflow-level way to fail fast on an absent self-hosted pool
before GitHub assigns the job; an explicitly dispatched non-required local job
can remain queued for the platform queue limit. This cannot block required
checks while all current required jobs stay hosted, but it must be explained to
the operator who starts a qualification.

The candidate contract to unblock is:

1. Publish a new, separate `workflow_dispatch` workflow on the default `main`
   branch first (GitHub only exposes manual dispatch for a workflow present on
   the default branch). Future dispatches must select `refs/heads/main`, so the
   workflow definition itself is the reviewed default-branch version; do not
   dispatch a PR branch's workflow copy. No existing required workflow is
   changed.
2. Inputs are explicit PR number, exact lowercase 40-hex PR head SHA, base SHA,
   synthetic PR merge SHA, and shard choice limited to `0` or `2`. Do not accept
   a caller-supplied runner label, template toggle, workflow path, command,
   repo, arbitrary ref or shard count. `workflow_dispatch`'s `github.sha` is
   the selected branch tip (main), not the requested PR merge SHA; admission
   must validate the PR against unauthenticated public PR metadata (fail closed
   on API/rate-limit/unknown data), fetch the exact merge SHA and verify it
   before invoking the runner command. Verify repository `M-TechLabs/MJobs`,
   PR open/non-draft/base main, same-repository non-fork head, current head/base/
   merge SHAs, exact `audit-go:<head SHA>`, and no template option.
3. Keep it visibly non-required with distinct status names
   `B1 qualification / shard 0` and `/ shard 2`; no `Integration / shard N`
   name, no required aggregate dependency, no output consumed by existing CI.
   Required integration and CI jobs remain on hosted runners for PR, queue,
   fork, web, template and all other workloads.
4. Before the candidate can be encoded, #1907 owner must provide the exact
   machine-readable runner admission interface: requested source-SHA field,
   `run_id`, `run_attempt`, shard field, approved-release proof, pool/image and
   dependency/profile digest pins, local command, receipt schema and signature
   verification. A workflow boolean or user input is not operator approval.
   The workflow passes this interface unchanged to the root guard and rejects
   any missing/extra/ambiguous value; it must not invent local env names or
   receipt fields.
5. Only after runner image/guard qualification, fresh non-author GO, operator
   release and exact live window may a human dispatch this supplemental job.
   Its failure, queueing or absence is `NOT_RUN`/qualification failure, never a
   reason to alter the hosted required outcome. Do not auto-retry or convert an
   ambiguous/missing receipt to PASS.

Before any future dispatch, the candidate and its deterministic tests must
prove rejection of unsafe workflow/ref, PR fork/repo/base/status, stale/wrong
head/base/merge SHA, missing or stale exact-head audit GO, invalid/duplicate
shard, unapproved operator release, stale run attempt, missing pool/runner
receipt, wrong image/dependency/profile digest and malformed/duplicate receipt.
For an absent pool, the only safe promise for this non-required design is that
required hosted checks remain unaffected and the qualification is not counted;
there is no tested fast-fail or automatic hosted reroute.

**Exact next dependency:** obtain the #1907 owner's published guard command and
receipt contract plus the operator-release representation. Then implement the
separate disabled-by-default workflow and local policy tests on this branch,
review them, and publish through an authorized ordinary PR. The file must land
on default `main` before it can be manually dispatched. No part of that publish,
dispatch, registration or activation is authorized in this task.

## Update: local manual workflow candidate and verified interface

The runner owner subsequently supplied the v1 command and receipt contract, and
confirmed the exact selector labels. The previous feasibility blocker is
partially resolved; the currently prepared local candidate is
`.github/workflows/b1-local-shard-qualification.yml`.

- It is `workflow_dispatch` only and has an explicit `pilot_enabled=false`
  default. The hosted admission job checks repository, `refs/heads/main`, exact
  workflow ref, positive run ID/attempt and strict SHA/digest formats. It treats
  the operator digest only as an opaque public identifier.
- The non-required local matrix is fixed to shards `[5, 4]`, max parallel 2,
  template disabled (`MJOBS_CI_POSTGRES_TEMPLATE=0`), and the exact six labels
  `self-hosted`, `linux`, `x64`, `mjobs-local-pr`, `mjobs-local-pool`,
  `mjobs-b1-pilot`. It passes `requested_sha`, `GITHUB_RUN_ID`,
  `GITHUB_RUN_ATTEMPT`, shard and operator digest to
  `/opt/mjobs/b1/runtime.py job` as quoted environment-backed arguments. It
  has no user command, template, ref, label or shard-count input and no
  Actions write/OIDC permission. Existing required integration workflow stays
  hosted and unchanged.
- The root hook/runtime remains the sole authority for same-repo/source/release
  admission, nonce consumption and authenticated receipt validation. It is
  documented to reject until its trusted adapter and release are ready. The
  workflow does not receive the nonce, credentials or JIT material. A formatted
  but unapproved digest is not an approval; it must be refused by the root
  resolver. This external refusal path is not locally executable and remains
  `NOT_RUN`.
- GitHub policy permits a local-runner workflow only by exact filename and
  exact SHA-256 pin. The coordinator approved adding this one workflow path and
  content pin while preserving all earlier pins. Before edit, the active Orca
  worker roster was inspected and the active worktrees had no changes to
  `tools/ci/check_repository.py` or `tests/unit/test_public_ci_tools.py`.
- Focused deterministic tests cover disabled default, unsafe repository/ref/
  workflow ref, malformed IDs/SHA/digest, fixed shard/label/name/perms contract,
  opaque digest pass-through, unchanged hosted required integration routing,
  and rejection of changed bytes or an identical workflow under another path.
  An absent local pool cannot be detected from workflow code before GitHub
  assigns a self-hosted job; the qualification can remain queued, but it is
  separate and cannot block required hosted checks. Do not represent that as a
  tested fast fail.

The candidate is committed locally at
`9cd7ed7cec16e16fe03f194c9c0870b0e4d61c5f`, unpublished and disabled by
default. It is not live-ready: root adapter/release approval, independent review
and an explicit live window remain required. GitHub does not permit manual
dispatch until the workflow file is present on default `main`; it must first
pass a normal reviewed PR and merge. No dispatch, registration, settings change,
Docker work or activation occurred.
