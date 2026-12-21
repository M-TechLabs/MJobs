# B1 pool admission, lifecycle core and measurements — activation OFF

This implements read-only preflight/measurement commands and a fixture-tested
lifecycle core, not an activated standing runner pool. No live adapter or
activation command exists yet. The core's adapter interfaces describe future
registration/container/cleanup operations; tests use only in-memory fixtures.
No workflow dispatch, routing, credentials or settings are changed.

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
fields bind independent qualification; the corrected runner digest and exact
source are now pinned, while proxy/combined-contract fields remain null.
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

Coordinator correction at 19:00 UTC resolves the image dependency: the image
**does consume stdin JIT** through fixtures-entrypoint -> mjobs-entrypoint ->
normalize_jit -> runner/run.sh (ephemeral/disableUpdate). Earlier guidance that
it was not a JIT image was incorrect and is superseded.

`candidate.json` now pins local Docker image
`sha256:20700fe77dabb072a0cb49c723e54b9a26c2057c20416843063a72995445aaf2`,
tag `mjobs-main-integration:e39331a`, qualified for exact source
`e39331a111b43dd5dcf5d53ba44c9c5d1a62364e` only. Receipt commit
`32adae2f264751e192fbc4d64faaa41948cc0518` contains
`docs/evidence/2026-12-21-runner-image-admission/README.md` in the image owner's
branch. Local image inspection confirmed uid/gid `1001:1001`, entrypoint
`/usr/local/bin/fixtures-entrypoint.sh`, source workdir and no declared volumes
or exposed ports. B1 does not build or mutate images. Main advancement requires
owner requalification before live use; this pin never authorizes stale source.

The image has no Docker/nested builder and intentionally no npm. Existing heavy
workflows cannot simply change runs-on and retain npm install/build or Docker
steps; they need separately reviewed use of the baked exact-source assets.

Needed before implementing/activating the complete pool:

1. Qualified bounded writable runtime contract for the pinned image. Existing
   qualification used writable containers; read-only-rootfs support is
   **NOT_ESTABLISHED**. Do not hide baked `/var/lib/mjobs-runner` binaries with
   tmpfs. The owner must specify startup preparation, runner work/diagnostics,
   source `outputs/ci`, fixture storage, bounded tmpfs/disk and supported
   CPU/RAM limits. JIT stays stdin-only; no host mounts/socket are permitted.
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

## Lifecycle core and its verification boundary

`lifecycle.py` supports a single owner with two default slots (hard maximum
four), per-job TTL, session stop, explicit refill and fresh lease identity for
every job. Admission requires exact-source/image/proxy/receipt pins, fresh
receipt expiry, affirmative writable/network qualification and an adapter
capacity/ownership check. The trusted adapter must independently verify these
claims; constructing a `Contract` object is not proof or authority.

Operation order: durable intent -> per-job network -> stopped container -> JIT
registration -> stdin start -> poll -> container removal -> runner removal ->
network removal -> verified slot release. Adapter ID returns are journalled
before the next operation. JIT is absent from lease records and repr output;
its temporary Python reference is cleared after start (not a secure-memory
erasure guarantee). Deadline expiry uses container-first cleanup. Ambiguous
mutation, journal, poll or cleanup results quarantine the pool and halt further
admission; the core never guesses resource identity, retries creation by name,
or deletes an unrelated object. Restart with unfinished durable leases blocks
replay for external recovery.

The adapter protocol still needs real implementations for exclusive lifetime
ownership, atomic durable journals, exact-ID cleanup/readback, resource and
isolation enforcement, JIT transport, and live polling. No Docker/GitHub driver
is wired up. Fixture tests prove state-machine order and failure handling only;
they do not prove real isolation, crash recovery, JIT secret disposal, single-job
runner behavior or live cleanup. Those integration checks remain `NOT_RUN`.

## Relationship to PR #1783 and handoff

[Draft PR #1783](https://github.com/M-TechLabs/MJobs/pull/1783), exact reference
`b3de0325c5cb119273c1218c6b251112b59a02bd`, was inspected read-only for its
supervisor/Compose/entrypoint design. No code was copied from it and its branch,
files and ownership were not modified. This independent directory does not
replace or approve its activation. No dependency files were installed.

B1 continuation task `task_6771f4cc7ae8` owns this pool directory. Full delivery
remains **PARTIAL/BLOCKED_ENVIRONMENT**. The next action is to consume the
writable-runtime and proxy qualification contracts, implement live adapters,
and route only qualified workloads after local B2 validation and independent
exact-head review. B2 PR #1898 remains held; no push/PR is authorized yet. Rollback
of this slice is ordinary removal of this directory; no runtime exists to
stop and no live runner was registered.

Local checkpoint verification, 2026-12-21 19:05 UTC: 24 unittest tests passed;
`tools.dev.prepush` passed diff/policy/secret scan in 11.2 seconds (automatic
Python/web selection skipped these paths; tests ran separately). Preflight
still reported `BLOCKED_ENVIRONMENT`, with 30 running containers and aggregate
configured limits plus reserve exceeding Docker's allocation. PostgreSQL/Redis
B2 integration, live adapters, network probes and independent review are
`NOT_RUN`. No hosted job or registry operation was triggered by B1.
