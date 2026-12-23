# B1 database runner pilot: preparation only

This is the isolated #1907 runner lane for a **manual, non-required** B1 pilot.
It changes no workflow, routing, repository variable, approval store or runner
registration. The default entry point refuses. The `job` command and the pre-job
hook refuse unless a root-owned admission record matches the exact job, and nothing
writes that record yet. No new image has been built or qualified for this recipe.

The audited Phase 1 pair is **5 and 4** on application commit
`6178d2e884991c3fc4ad0f123439dbe8cf42e79b`, hosted run `51207269833` attempt 1.
The original 0/2 proof and old #1907 web runner remain historical evidence.
Dylan's conditional waiver of the three-minute savings target permits preparing
this bounded pilot; it is not live-window or standing-operation approval.

## Immutable inputs and image reconciliation

| Input | Exact identity | Role |
| --- | --- | --- |
| Base of this source branch | `2e5df0d91710ab34d25ba2440df65493b355119e` | Live main when isolated; not an image qualification |
| Aligned tools image | `sha256:539b5b5f28eff774e5d3b45134afedf0da11e87b00835a670d7cb5808d779bb0` | Audited PG17/Redis7 tools with candidate-aligned pypdf 7.2.0 |
| Runner template donor | `sha256:a6112eb2efc48e7a459fca36fc65997c41c71d5d9e4b04a8f92284a59631e310` | Actions runner files only; its old web qualification does not qualify this image |
| Proxy | `sha256:b71e2460b4e3ac385822fe75345006898e74d8951d643b9a9783ebd1ba3b9d25` | Fixed DNS raw-answer cap 64; all answers checked against deny CIDRs; unchanged allowlist |
| Proxy config | `sha256:04520fc6c9c6ec2c37b18522f6683f40cf81235deb0216a18aee971d71c2af38` | Expected digest to re-observe at 0.5 CPU / 256 MiB |
| Proxy binary | `c59f7d9df8817cda1b8fbfe16bd77e313f8c0674f1b44ecc8e47b03917e71be4` | Expected SHA-256 to re-observe |
| Profile | `0d799225232f029698bc6d8a5fddef2564c2351e05ea99d75f8b994d60b11606` | Exact `tools/ci/integration_timings.json` bytes |
| **Final pilot image** | **NOT_BUILT** | Must receive its own immutable ID, input binding, fresh qualification and audit |

`input-binding.json` records nine exact source inputs, all 58 pinned Python
versions and observed tool versions from the aligned image and paired proof.
The runtime refuses any dependency/workflow/profile drift before npm or tests.
Any workflow/profile change needs a refreshed binding and qualification; changing
the candidate to fit an old image or silently accepting drift is prohibited.
The eventual manual pilot workflow and its exact Git blob must additionally enter
the final release/input binding when the #1906 owner supplies it.

Historical `b6b4...`, `28c934be...` and `a611...` are not the final pilot image.
The superseded `6bb2d7bd...` proxy is not accepted. The private one-shot approvals
for `M-TechLabs/mjobs-runner-pilot` are for a different repository/workflow and
must never be used here. The item 74 approval checklist is a historical snapshot:
its old Phase 1 NO-GO does not replace the subsequent exact-head paired repeat,
and its image descriptions must not supply final pilot pins.

## Workflow interface v1 (reserved; still refuses live work)

The #1906 owner owns the manual workflow and the separate production fallback
lane. This folder edits neither. Manual dispatch inputs are:

| Name | Type and meaning |
| --- | --- |
| `requested_sha` | String: 40 lowercase hex, exact application source commit |
| `operator_release_sha256` | String: 64 lowercase hex, public identifier of an independently approved external receipt; **not itself approval** |

The fixed matrix is `shard: [5, 4]`. `run_id` and `run_attempt` come from
`github.run_id` and `github.run_attempt`, are positive integers, and are not
dispatch inputs. The workflow supplies `B1_REQUESTED_SHA`, `B1_SHARD` and
`B1_OPERATOR_RELEASE_SHA256` from those validated inputs/matrix. Template/dump
mode is false; Docker-dependent/template/dump work remains hosted. No arbitrary
command, pool size or resource override is a workflow input.

Each slot requires exactly seven runner/job labels: `self-hosted`, `linux`, `x64`,
`mjobs-local-pr`, `mjobs-local-pool`, `mjobs-b1-pilot`, plus `mjobs-b1-shard-5`
(slot 0) or `mjobs-b1-shard-4` (slot 1). `verify_labels(labels, slot)` accepts ASCII
case differences, but refuses missing, extra, duplicate or swapped labels. Selector
labels only route jobs; request and pair validation still enforce 0/5 and 1/4. The
future trusted adapter must check both authenticated registration readback and
assigned-job labels; mismatch quarantines. The old receipt verifier does not yet
allow the dedicated label and must be adapted and independently reviewed. This
dedicated label prevents another pool from satisfying the pilot workflow; it does
not prevent a base-label job from being assigned to a pilot runner. The independent
manual-workflow admission guard is still mandatory. No registration has been run.

Root-owned pre-job hook, installed in the image:

```sh
/opt/mjobs/b1/job-started.sh
```

Workflow command, refused without a matching admission:

```sh
/usr/local/bin/python -I /opt/mjobs/b1/runtime.py job \
  --requested-sha "$B1_REQUESTED_SHA" \
  --run-id "$GITHUB_RUN_ID" --run-attempt "$GITHUB_RUN_ATTEMPT" \
  --shard "$B1_SHARD" \
  --operator-release-sha256 "$B1_OPERATOR_RELEASE_SHA256"
```

## Two roles per slot (host side not yet built for this)

One image, two containers, never sharing a mount, socket or network.

| Role | Command | Name | Limits | Holds |
| --- | --- | --- | --- | --- |
| listener | `listen` | `b1-pilot-<generation>-<slot>` (runner name) | 0.5 CPU / 1 GiB | JIT config and job tokens; never fetches or runs app code |
| executor | `qualify` | same, plus `-exec` | 1.9 CPU / 4 GiB | one request; no config, token or admission |

Both: UID 1001, no extra swap, 512 PIDs, all capabilities dropped, nnp, labels from
`role_labels()`. Listeners and executors use two different internal networks, with
the fixed proxy on both and on egress. `create_command(role, ...)` and
`verify_container(row, role, ...)` hold the per-role bounds; `capacity()` counts all
four containers with the host reserve unchanged. The executor refuses to run if it
sees listener state, an admission or a credential variable.

1. Start the listener, write the JIT config to stdin and close it. `listen` verifies
   the root-owned hooks and runner template, runs `Runner.Listener run` once with the
   config only in that child's initial environment, then deletes the credential files.
2. GitHub assigns the job; the hook waits up to 300 seconds.
3. After authenticated readback and `attribute_assignment`, create
   `/opt/mjobs/b1/admission/admission.json` in that listener, root-owned, 0444.
4. Start the executor and send the request built from that admission
   (`request_id` = generation, `source_sha` = `requested_sha`).
5. From the stopped executor, read exit code, OOM state, `/evidence/runtime.json`,
   outputs and checkout.
6. Create `/opt/mjobs/b1/admission/result.json` in the listener, root-owned, 0444.
   `runtime.py job` waits for it until `stop_at`, then writes the receipt.

The admission has exactly these keys: `schema_version` (1), `kind`
(`b1-pilot-job-admission`), `repository`, `workflow_path`, `workflow_head_sha`,
`workflow_blob_sha`, `run_id`, `run_attempt`, `job_id`, `generation`, `slot`,
`shard`, `runner_name`, `requested_sha`, `source_ref`, `source_tree`,
`release_sha256`, `binding_sha256`, `stop_at` (integer UTC epoch seconds, at most
1800 ahead).

The result (at most 4096 bytes) has exactly: `schema_version` (1), `kind`
(`b1-pilot-executor-result`), `generation`, `slot`, `shard`, `run_id`,
`run_attempt`, `job_id`, `requested_sha`, `release_sha256`, `binding_sha256`,
`admission_sha256` (of the exact admission bytes), `executor_container_id`,
`executor_image_id`, `executor_network_id`, `executor_exit`, `oom_killed`, `status`,
`test_exit`, `source_tree`, `runtime_report_sha256`, `outcomes_sha256`.
`EXECUTED_PENDING_COMPARISON` needs exit 0, no OOM, test exit 0, the admitted tree
and both hashes. `FAIL_TESTS` needs exit 1, no OOM, a nonzero test exit, the tree and
the report hash. Anything else is `FAIL_SETUP`. A missing or late result gives a
`FAIL_SETUP` receipt with reason `deadline`; a complete but invalid one, reason `setup`.
A file that is unreadable, partial, oversized or not root-owned 0444 counts as missing.

## Job receipt

`/work/listener/_work/_b1-receipt/b1-pilot-receipt.json`, at most 16384 bytes,
created once. Artifact name
`b1-pilot-receipt-<run_id>-<run_attempt>-shard-<shard>`, holding only that file.
Keys: `schema_version`, `kind` (`b1-pilot-job-receipt`), `status`, `reason`,
`generation`, `slot`, `shard`, `run_id`, `run_attempt`, `job_id`,
`workflow_head_sha`, `workflow_blob_sha`, `requested_sha`, `source_tree`,
`release_sha256`, `binding_sha256`, `test_exit`, `runtime_report_sha256`,
`outcomes_sha256`. Unknown values are null; refusals carry no identity. No logs,
errors, commands, paths, environment or secrets. The observed fields come from the
host result. The executor exits nonzero on a failed finish or an incomplete runtime
report. No status is a PASS: the host must
verify the artifact digest from authenticated records, compare the bytes with its
own copy from the exact container and match every identity. Missing or invalid
evidence quarantines. The workflow has no upload step yet.

The host supervisor resolves the release from an external operator-controlled
store, validates the independent approval, purpose, expiry, nonce and final
binding, then consumes the nonce atomically **before first mutation**. Nothing
in workflow environment, JSON event data or a bare digest grants admission.
No approval nonce, JIT material or host credential is exposed as a job input.

The future host adapter must obtain run/job objects through authenticated GitHub
APIs and reuse/adapt `activation_receipts.attribute_job`, verifying:
`schema_version`, `kind`, `repository`, `run_id`, `run_attempt`, `job_id`,
`head_sha`, `event`, `workflow_path`, `runner_id`, `runner_name`,
`runner_group_id`, `release_sha256`. Additionally bind the exact approved manual
workflow path **and blob**, shard, lease generation, requested application SHA,
source tree, built-app hashes, final image and profile. GitHub `head_sha` identifies
the dispatched workflow revision; `requested_sha`/`app_sha` identify the checked-out
application. They can differ and must be recorded separately, not conflated.
Only `workflow_dispatch` is eligible for this manual pilot. Forks, pull requests,
pushes and merge groups stay hosted/refused by this pilot guard.

The job receipt is null before assignment. An unknown or mismatched assignment
quarantines the lease. Successful removal cannot be recorded without attribution,
artifact/log evidence and exact-ID cleanup. The hook rejects every job while no
host writes the admission record. No workflow input can stand in for it.

## Two-slot supervisor and nonregistered runtime contract

The supervisor is a trusted host adapter, not a process inside a job. The pure
functions in `contract.py` prepare arguments and check observations; they do not
grant a slot or perform Docker/GitHub mutations. The adapter remains to be wired
and qualified. Its required sequence is:

1. Own one campaign Docker slot and a fresh two-slot lease generation. Authenticate
   current input/profile and any relevant approval independently. Reject replay,
   duplicate slot/shard identities, concurrent leases and an unknown journal state.
2. Read current host/Docker inventory. Reject uncapped/duplicate running resources,
   host CPU >=70%, free RAM <12 GiB, or totals exceeding the Docker VM. Reserve
   1.5 CPU and 4 GiB RAM. Add two 1.9 CPU / 4 GiB executors, two 0.5 CPU / 1 GiB listeners and one 0.5 CPU / 256 MiB
   proxy. An already-running proxy is counted once only by exact verified ID.
   Keep operator-stopped incumbents stopped; never restore or resize them.
3. Recheck fixed image IDs, installed input/version binding, empty registrations,
   fast-lane teardown and free approved CIDRs. Create/verify one owned internal
   bridge reachable only through the fixed proxy. Proxy uses its separately owned
   egress bridge. Verify every network/container ID before proceeding.
4. Use `create_command(role, ...)` only with the **new qualified pilot image ID**, not its
   tools base. Inspect the created container before starting: UID/GID 1001,
   1.9 CPU, 4 GiB memory and identical swap limit (no extra swap), 512 PIDs,
   all capabilities dropped, no-new-privileges, no restart, no host ports,
   binds/volumes/tmpfs/host mounts, devices, socket, host IPC/PID/network or extra
   host aliases. Runtime command and entry point are fixed. Do not reuse a container.
5. Send one bounded JSON request on stdin, close it, start both slots and enforce
   the 35-minute per-container deadline externally. Record queue/start timestamps,
   periodic CPU/memory/disk peaks and throttling, not just process exit zero.
6. Copy runtime logs, JUnit/collection, app/source hashes, inspect/state and proxy
   logs before cleanup. Compare full hosted manifests and JUnit identities,
   outcomes, exclusions and skip reasons for the **same application SHA/profile**.
   Save per-shard failures even if the attempt fails overall. Do not retry tests.
7. Stop/delete only exact IDs in this lease and prove absence. Preserve unrelated
   resources and operator shutdowns. Release the campaign slot. Ambiguous cleanup
   or assignment remains quarantined rather than recorded as successful removal.

The nonregistered stdin request is an object with exactly these fields:

```json
{
  "request_id": "<32 lowercase hex lease generation>",
  "mode": "qualification",
  "repository": "M-TechLabs/MJobs",
  "source_sha": "<40 lowercase hex application commit>",
  "source_ref": "refs/heads/<same-repository branch naming exactly that commit>",
  "profile_sha256": "0d799225232f029698bc6d8a5fddef2564c2351e05ea99d75f8b994d60b11606",
  "slot": 0,
  "shard": 5,
  "run_id": 51207269833,
  "run_attempt": 1,
  "postgres_template": false
}
```

Second slot uses `slot: 1, shard: 4` with the same generation/source/baseline; every
other slot/shard combination is refused.

Host denial evidence takes its address from `host_probe_target()` on an inspected,
owned network (never an endpoint `Gateway`, which is blank on internal networks),
then `probe_denied()` inside the container. Only `PASS` counts; `REFUSED`,
resolution and other errors are `NOT_PROVEN`. A blocked or timed-out address does
not by itself prove that the host listens there.
Here run IDs only correlate a hosted comparison; they do **not** imply this
container was assigned a GitHub job. Duplicate/unknown fields and extra input
are refused. The container command is `qualify`, not `job`.

`runtime.py` fetches all same-repository branches/tags through the proxy, requires
the requested branch to name the exact SHA, checks a clean/full checkout, verifies
all bound dependencies/profile and actual installed versions, builds the SPA from
that checkout, and starts PG17/Redis7 on loopback. Each request has new disposable
data under `/work/<generation>`; reuse is refused. Tests use the pinned hosted
environment with no inherited credentials/proxy variables and fixed
`python -m tools.ci.run_shard --suite integration --index N --count 8 --hosted`.
Output `EXECUTED_PENDING_COMPARISON` is not qualification PASS. Container-generated
measurements are untrusted observations until host-owned evidence validates them.

The DB design uses writable disposable container storage, not the old web runner's
1 GiB tmpfs/read-only root. Root-owned code remains immutable to UID 1001. Fresh
write-path, peer/database access, leak and disposal probes are required. If the
shared two-runner bridge exposes peer services, report that fact and require the
explicit peer-access decision; do not claim per-slot network isolation from labels.

## Reuse and acceptance boundary

Reusable code, not imported approvals: the aligned Phase 1 database/bootstrap
sequence; fixed DNS64 proxy and source hashes; root-owned shell/Python hook pattern;
stdin-only `jit_config.py`; `activation_receipts` verification, nonce consumption
and post-assignment attribution; old #1907 exact-ID journal/lifecycle; #1903
input comparison; and the paused live adapter's authenticated Docker/GitHub calls.
The latter four require adaptation and independent review for this manual pilot,
new workflow/image/limits and writable storage. None is certified by this change.

See [ACCEPTANCE.md](ACCEPTANCE.md) for the next nonregistered qualification and the
separate live-window approval request. Generate a hash-bound offline plan with
`python infra/local-runner/db-runner-pilot/qualification.py`; it intentionally emits
`NOT_RUN`, `runner_image: null`, and `activation: HOLD`.
