# B1 pilot fallback design decision

Status: disabled-by-default manual workflow candidate on
`MulattoTech/b1-routing-fallback-pilot`, based on
`2e5df0d91710ab34d25ba2440df65493b355119e`. Required workflow routing,
permissions, tokens, runner registration, repository settings and live behavior
are unchanged.

## Decision

Use **Design A** for the smallest pilot consistent with the current approval:
keep every required integration shard on GitHub-hosted runners, and use a
separately named, manually approved, non-required `workflow_dispatch` run to
qualify local shards 5 and 4. It is a qualification/evidence run, not failover
and not a replacement status. The workflow is disabled by default. If the local
pool is offline or busy, a selected manual run may remain queued; the trusted
supervisor must own the live release window and cancellation behavior. Those
paths are NOT_RUN and no fast-fail or automatic fallback is promised. Required
hosted checks remain authoritative and are not blocked by this separate run.

Design B can meet automatic fallback semantics in principle, but needs a new
broker/lease architecture and an explicitly approved network and authentication
boundary. It is not implementable under this task's permission and live-work
holds, and it has no current hosted-slot benefit: the hosted authoritative job
must hold a hosted runner while it waits for the local work. Keep B as a design
option only; do not add a Design B workflow patch now.

## Designs compared

| Property | A. Manual local qualification | B. Hosted authoritative job with optional local lease |
| --- | --- | --- |
| Required PR and merge-queue jobs | Unchanged, hosted; existing names stay authoritative | One hosted job retains each existing required name and is the only status producer |
| Local execution | Separate, explicitly dispatched qualification job for fixed shards 5 and 4 | Hosted job sends a lease request; local pool may execute the shard; hosted job runs the tests itself if no acceptable local result arrives by deadline |
| Pool offline/busy | Qualification is disabled/not dispatched by default or can remain queued; PR checks continue hosted; queue and cancellation behavior are NOT_RUN | A bounded no-lease response or timeout falls through to hosted tests |
| Local loss after selection | Qualification may fail or queue; cannot block required checks; supervisor recovery is NOT_RUN | Expire the lease, reject late results, and run hosted tests inside the same hosted job |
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
   non-required qualification workflow for only shards 5 and 4. Give these
   jobs distinct names such as `B1 qualification / shard 5` and
   `B1 qualification / shard 4`; never reuse `Integration / shard N`.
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
| Same-repo PR with correct exact-head audit GO and all approved gates | Design A may qualify only on explicit dispatch; Design B may request a lease only for approved shard 5/4 |
| Fork PR, missing/deleted head repo, mixed/unrecognized event, `merge_group` | Hosted only; no local lease/request; guard refuses |
| `postgres_template=true`, any Docker-service/Compose/connected job, web job, or shard outside 5/4 | Hosted only; no local request |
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

The manual candidate is `.github/workflows/b1-local-shard-qualification.yml`.
It is `workflow_dispatch` only, defaults `pilot_enabled` to false, and has empty
workflow permissions. Hosted admission rejects an unsafe repository, ref,
workflow ref, run identity, or malformed requested SHA/release digest. The
digest is only an opaque identifier; validation that it names an approved
release and that source/image/profile/receipt are trusted remains the external
root runtime's fail-closed responsibility.

The non-required local matrix contains only shards 5 and 4, with `max-parallel`
2 and `MJOBS_CI_POSTGRES_TEMPLATE=0`. Every job requires the six base labels
`self-hosted`, `linux`, `x64`, `mjobs-local-pr`, `mjobs-local-pool`, and
`mjobs-b1-pilot`, plus a fixed matrix label (`mjobs-b1-shard-5` or
`mjobs-b1-shard-4`). No dispatch input controls a runner label, command, ref,
template, or shard set. The local job invokes the root runtime through the
absolute `/usr/local/bin/python` path and passes SHA, run ID, attempt, shard and
public release digest as quoted environment-backed arguments. It has no
Actions-write or OIDC permission. Required integration routing and names remain
unchanged and hosted.

The root hook/runtime remains the sole same-repo/source/release admission,
nonce-consumption and authenticated-receipt authority. The workflow never
receives the nonce, credentials or JIT material. Local tests can validate the
dispatch envelope and reject missing or malformed fields, but cannot prove the
external release resolver, runner admission or authenticated receipt path; those
remain `NOT_RUN` until the trusted adapter and release are separately qualified.
An absent/offline/busy pool may leave the manually selected local job queued.
Queue timeout, supervisor cancellation, lease cleanup and release-window
behavior depend on the trusted supervisor and are `NOT_RUN`; this design makes
no fast-fail, hosted-fallback or unattended-cancellation promise. Since this is
a separate non-required workflow, it does not block or replace hosted required
checks.

After the runtime step, an `always()` upload step uses only the pinned
`actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02` action and
the exact runner-owner path `/work/listener/_work/_b1-receipt/b1-pilot-receipt.json`.
The action uses `if-no-files-found: error`; no workspace glob, logs, environment,
secrets, nonce, JIT data or unrestricted archive are collected. A missing or
missing receipt file makes the upload fail. The runner contract requires exactly
one UTF-8 JSON object no larger than 16,384 bytes with a closed schema and
whitelisted values; invalid or oversized content is quarantined by the
supervisor after retrieval, and receipt presence is not PASS. A hook refusal
before a runner job starts or container loss may prevent upload and must be
recorded as `NOT_RUN` separately.

The fixed artifact name is
`b1-pilot-receipt-<github.run_id>-<github.run_attempt>-shard-<matrix.shard>`.
Live collection must use authenticated GitHub readback to resolve the workflow
run, exact attempt, attributed job ID and matching single shard artifact, then
verify the artifact digest and receipt fields against that job. Artifact/log
retrieval, digest parity, and exact job binding through the live supervisor are
`NOT_RUN`; a locally valid workflow definition does not prove them.

The repository policy pins this workflow by exact path and SHA-256 while keeping
existing local-runner pins and rejection rules. Focused tests cover disabled
default, unsafe repository/ref/workflow ref, invalid run identity, missing and
malformed SHA/digest, fixed shard-to-label mapping, stable non-required names,
empty permissions, opaque digest pass-through, hosted integration routing,
exact bounded artifact path/name/action/failure behavior, and rejection of
modified bytes or a copy at another path.

Local checks on this candidate: `python -m pytest -q
tests/unit/test_b1_local_shard_qualification.py tests/unit/test_public_ci_tools.py`
passed (75 tests and 76 subtests); `python -m tools.ci.check_repository` passed;
`actionlint` passed with only the five runner-specific labels exempted from its
unknown-label lint; and `git diff --check` passed. Hosted CI, independent review
of this updated head, runner release/admission, supervisor offline-pool,
cancellation and live-window behavior, and any GitHub dispatch are `NOT_RUN`.

This candidate is local and unpublished. It is not live-ready: adapter/release
qualification, fresh exact-head independent review, operator approval and an
explicit live window remain required. GitHub manual dispatch requires the
workflow to exist on default `main`, so future use first requires an authorized
reviewed PR and merge. No dispatch, runner registration, settings change, Docker
work, publication or activation is included here.
