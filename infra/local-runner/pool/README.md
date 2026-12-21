# B1 pool admission and measurements — activation OFF

This is an implemented **read-only preflight and measurement slice**, not a
standing runner pool. It performs no registration, container creation, workflow
dispatch, routing changes, cleanup, credential reads or settings changes.
There is deliberately no activation command until the dependencies below exist.

## Commands

From the repository root, using the existing Python environment:

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -m unittest discover -s infra/local-runner/pool -p 'test_*.py' -v
H:\DEV\MJobs\.venv\Scripts\python.exe infra/local-runner/pool/admission.py preflight
H:\DEV\MJobs\.venv\Scripts\python.exe infra/local-runner/pool/admission.py measure --run-id 50780495354
```

After coordinator direction at 18:49 UTC, preflight uses `candidate.json`:
two slots at 1 CPU / 2 GiB, maximum four slots, 512 PIDs and one-hour job TTL.
This is a candidate resource shape awaiting image qualification, not permission
to lower an existing qualified workload's limits. Image/proxy/contract digest
fields are null until their independent owner provides qualified immutable IDs.
Tags and invalid bounds are refused; even pinned IDs remain unverified here.
The tool always exits 2 for preflight: activation is blocked by environment or
unimplemented qualification/lifecycle dependencies. `measure` exits 0 on success.
It reserves two CPUs and four GiB in addition to all running container limits.
Unbounded existing containers block admission; current CPU/RSS samples cannot
prove reserved headroom. The two-inventory race check detects starts/stops,
but cannot detect concurrent resource-limit updates or guarantee future capacity.
A future launcher must serialize admission and revalidate immediately before
every creation. A capacity-only pass never proves image or network isolation.
Configured limits are diagnostic inputs, not qualification for any image.

Measurement records GitHub API job queue and wall times. Wall time includes
setup, checkout, installation, tests and upload; it is **not test-only duration**.
Queue time requires a job creation timestamp, never the workflow creation time.
Failed unassigned jobs and skipped jobs supply no execution sample. Unknown
runner labels remain unknown. There is no inferred speedup or automatic pairing.
Only compare matching source SHA, suite, shard count/index and test manifests.

## Observations on 2026-12-21

At 18:47:33 UTC the workstation reported 16 logical CPUs and 67,767,595,008
bytes RAM, but Docker reported **8 CPUs / 16,772,657,152 bytes RAM**.
Twenty-nine containers were running. Their configured limits plus the reserve
totalled 30.45 CPUs / 38,084,280,320 bytes; some had unbounded limits.
These are configured maxima, not measured consumption. Four qualified
workload containers alone require 12 CPUs / 17,179,869,184 bytes.
Preflight returned `BLOCKED_ENVIRONMENT` (exit 2). No existing container was
changed or stopped, and no Docker settings were changed.

Read-only API measurement at 18:48:02 UTC of hosted integration run
[50780495354](https://github.com/M-TechLabs/MJobs/actions/runs/50780495354),
attempt 1, source `0707f4d9086f1c28260a8967820168953068a698`:

| Shard | Job ID | Queue seconds | Job wall seconds |
| --- | --- | --- | --- |
| 0 | 156705497549 | 4 | 976 |
| 1 | 156705497647 | 3 | 531 |
| 2 | 156705497534 | 3 | 750 |
| 3 | 156705497629 | 3 | 839 |
| 4 | 156705497532 | 3 | 584 |
| 5 | 156705497585 | 3 | 713 |
| 6 | 156705497583 | 3 | 693 |
| 7 | 156705497592 | 4 | 701 |

No B1 local job has run. Local timings and local-versus-hosted comparison are
`NOT_RUN`. This historical hosted sample does not certify the current branch.

## Blocking dependencies and ownership

The coordinator supplied workload image
`sha256:f7ac35ea95403fd99cda3f7f9ff9c05449bf8811199b11bfbf34337f7dd13453`,
qualified only for source `4ba872985f6909bb7b431756099aa96b9e5c88b0`.
It is **not a JIT runner**: no JIT entrypoint, npm or nested Docker contract.
Current B1 base is `e39331a111b43dd5dcf5d53ba44c9c5d1a62364e`; that workload
image is therefore not current-source qualification. Its owner alone controls
image builds, scans and qualification. B1 does not rebuild or replace it.

Needed before implementing/activating the complete pool:

1. A separately qualified immutable JIT agent image: non-root, single-job exit,
   JIT supplied only through stdin, read-only rootfs and explicitly bounded
   writable tmpfs, no implicit image volumes, no host mounts/socket. The
   qualification must state startup paths, toolchain, browser dependencies,
   writable storage limits, and supported per-slot CPU/RAM limits.
2. Qualified per-job network isolation and egress proxy image/config. Each job
   needs a fresh isolated network, no access to other jobs, other host containers,
   Docker gateway, host/LAN/metadata addresses or arbitrary proxy destinations.
   A shared ordinary Docker bridge or a proxy environment variable alone is
   insufficient. Network negative tests and DNS/IP enforcement remain `NOT_RUN`.
3. A capacity envelope that fits Docker's actual allocation and preserves
   other workloads. Changing Docker allocation or stopping existing workloads
   is not authorized to B1. Do not silently reduce the qualified limits.
4. Operator-approved short-lived JIT registration and exact runner-group
   workflow restrictions, with crash-safe journals of returned IDs and cleanup
   by ID plus ownership proof. Required pool labels include `mjobs-local-pr` and
   `mjobs-local-pool`, in addition to self-hosted/linux/x64. Registration remains
   OFF; neither this README nor a diagnostic pass authorizes it.
5. A bounded hosted fallback/watchdog for eligible jobs, fresh exact-head review,
   and local CI-fast plus PostgreSQL/Redis pre-push checks. B3 owns PR fallback
   under `tools/local_runner/pr_fallback*` and `infra/local-runner/pr-fallback/`.
   Connected acceptance and release build validation require Docker and must
   remain hosted until a separately qualified isolated mechanism exists.

All existing workflows, required check names, protections and runner policy
pins are unchanged. Policy/checker routing changes would be premature without
an executable compatible runner and fallback contract.

## Relationship to PR #1783 and handoff

[Draft PR #1783](https://github.com/M-TechLabs/MJobs/pull/1783), exact reference
`b3de0325c5cb119273c1218c6b251112b59a02bd`, was inspected read-only for its
supervisor/Compose/entrypoint design. No code was copied from it and its branch,
files and ownership were not modified. This independent directory does not
replace or approve its activation. No dependency files were installed.

B1 task `task_7fede1c8d9f0` owns only these diagnostic/configuration files in this slice.
Full delivery remains **PARTIAL/BLOCKED_ENVIRONMENT**. The next action is for
the coordinator to resolve JIT image and resource/network qualification; then
implement the actual lifecycle and route only qualified workloads. Rollback
of this slice is ordinary removal of this directory; no runtime exists to
stop and no live runner was registered.
