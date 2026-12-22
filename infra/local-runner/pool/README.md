# B1 pool admission, lifecycle core and measurements — activation OFF

## Shared-pair decision update - 2026-12-22 00:38Z

Dylan selected `pr1893-main-pair` and accepted same-repository runner peer access
on the shared bridge; forks remain hosted and every runner is one-job ephemeral.
Candidate schema 2 binds this decision. The fixture-tested lifecycle acquires,
checks and releases shared references with exact ownership/release/job receipts;
it never deletes the shared pair. Live activation remains HOLD for the trusted
input adapter/receipts, operator release, live qualification and fresh audit.

Capacity now reserves 1.5 daemon CPUs plus an explicit 0.5 CPU / 256 MiB proxy.
Existing 8 CPUs + two runner CPUs + proxy + reserve = 12 CPUs. Total memory is
41,573,941,248 bytes of 42,061,246,464; four slots need a new capacity decision.
No incumbent limit changed in this update. See the decision document for refcount,
quarantine and conservative already-running-proxy accounting. The extended
window stops fresh task admission at 13:45Z and all work at 14:00Z on December 22.

## Earlier guarded-infrastructure checkpoint — 2026-12-22, task_cbf9431e9246

The coordinator narrowed this continuation to **guarded infrastructure and
input binding only**, after confirming the fixed-CIDR/shared-ownership conflict.
`launcher.py dry-run` verifies artifact binding and prints a non-executed runtime
plan; `launcher.py preflight` additionally inspects both local immutable images.
Both exit 2 with activation HOLD. Neither accepts credentials, registers runners,
creates resources, starts a listener or dispatches work. Real driver wiring,
single-job execution, stdout handling and remote cleanup remain NOT_RUN.

`artifact-binding.json` derives the runner digest and recipe hashes from the
merged PR #1899 receipt at `6be59ce2af3b50dfc075ccbc170a990e26661ea4`, and the
proxy digest from the sanitized receipt at `3e01c7013e6f8f6cefe2914120d4164353a84230`.
Its exact bytes are now committed at `evidence/proxy-qualification.json` (SHA-256
`5349fc8255077916fc99e6e16528ed3108e9c90023521c03ee18ed90187493f8`).
The original proxy branch remains unpublished; this authorized evidence copy
removes the local-object dependency without claiming that branch was merged.
Verification hashes checkout evidence and recipe bytes against the pinned
receipts; source commits record provenance, not a requirement for local Git
objects. An exported or shallow merged checkout can reproduce the binding.
Missing or changed evidence still fails closed.
Candidate `source_sha` identifies the merged recipe/evidence source, **not** a
claim that the image contains current application main. The image tag suffix
`e39331a` is not substituted for that recipe source. The four qualified recipe
hashes match both that Git revision and current files. No image was rebuilt.
`contract_sha256` hashes the exact binding manifest bytes, explicitly marked
artifact-binding-only; it is **not a newly qualified combined pool contract**.

`InputQualification` is the injection boundary for the final reviewed PR #1903
API and trusted operator receipt. No code from its open branch is imported or
copied. It is absent by default, reporting BLOCKED_DEPENDENCY even when artifact
and local image readback match. Recipe equality alone does not prove the broader
operator/workflow input rule, source delivery or runtime acceptance.

`journal.py` supplies an exclusive ownership directory, flushed atomic lease
records, strict non-secret schema, and quarantine on corruption/interrupted
writes. Unfinished journals and abandoned locks require external reconciliation;
the process cannot steal them or automatically retry remote mutations. Windows
directory metadata power-loss durability remains unqualified; this is not yet a
fully qualified crash-safe live adapter. The lock must reside in an operator-only
local directory; ACL provisioning and protection against a malicious local writer
are outside this implementation. No credentials may be placed there.

See [the topology decision proposal](NETWORK_OWNERSHIP_PROPOSAL.md) and
[this continuation's report](CONTINUATION_REPORT.md). Historical checkpoints
below describe earlier states and do not override this activation HOLD.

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
H:\DEV\MJobs\.venv\Scripts\python.exe infra/local-runner/pool/proxy_contract.py
```

After coordinator direction at 18:49 UTC, preflight uses `candidate.json`:
two approved slots at 1 CPU / 2 GiB, a four-slot structural ceiling requiring a
new decision, 512 PIDs and one-hour job TTL.
This is a candidate resource shape awaiting image qualification, not permission
to lower an existing qualified workload's limits. Image/proxy/contract digest
fields bind independent qualification. Runner/source/proxy/combined-contract
pins now identify the qualified artifacts and binding-only manifest; activation
review and combined-contract qualification remain outstanding.
Tags and invalid bounds are refused; even pinned IDs remain unverified here.
The tool always exits 2 for preflight: activation is blocked by environment or
unimplemented qualification/lifecycle dependencies. `measure` exits 0 on success.
It reserves 1.5 daemon CPUs and four GiB in addition to all running container
limits, plus one explicitly accounted 0.5 CPU / 256 MiB shared proxy.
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

The coordinator's 19:28 UTC decision supersedes the earlier tentative image
admission. Existing integration image
`sha256:20700fe77dabb072a0cb49c723e54b9a26c2057c20416843063a72995445aaf2`,
tag `mjobs-main-integration:e39331a`, **has working stdin JIT but is incompatible
with B1's read-only-rootfs/tmpfs contract**. The supplied verification verdict
was 44/44 checks PASS / `VERIFIED_WITH_GAPS`; it is not B1 runtime acceptance.
Under read-only rootfs, run.sh emitted a copy error then exited 0 without
starting Runner.Listener; tmpfs over its directory hid the baked binary and
exited 127. Other reported gaps include fixtures starting before JIT input,
unbounded listener/termination behavior and overly permissive normalization.
These findings were supplied by the coordinator; B1 did not reproduce them or
start test containers. This artifact may remain a writable integration/workload
image, not this pool's read-only JIT runner. Both configuration admission and
the lifecycle core explicitly reject its digest, even with positive flags.

The historical candidate cleared runner/source pins; the current candidate
pins the merged dedicated recipe/evidence source as described above. The replacement dependency is
[PR #1899](https://github.com/M-TechLabs/MJobs/pull/1899), dedicated ephemeral JIT
runner: supplied local contract uses read-only rootfs and tmpfs
`/var/lib/mjobs-jit` (1024m), `/tmp` (64m), `/run` (16m), stdin-only JIT and one
Runner.Listener. At 19:28 UTC the PR was OPEN/BLOCKED at
`4d73edd0f3d533db2ea7520b8499c0c952ffa3c5`; audit HOLD fixes, approval and merge
remain prerequisites. No candidate digest is inferred from that preliminary
head. B1 must consume the final reviewed receipt/digest and source binding after
the gate; it may not build images or treat configuration flags as approval.

The old workload image intentionally omits npm and has a Docker CLI without a
socket/daemon. It cannot supply nested builds. Existing heavy workflows cannot
simply change runs-on and retain npm install/build or Docker steps; their runtime
dependencies need separate review. Connected/release Docker work stays hosted.

Historical prerequisites below: PR #1899 has since merged and Dylan selected the
shared model; current remaining activation gates are listed above. Earlier list:

1. Approved/merged dedicated image PR #1899, its final exact digest and qualified
   writable/runtime contract. Do not adapt the old integration image by mounting
   tmpfs over baked runner binaries. JIT stays stdin-only; no host mounts/socket
   are permitted. Runtime-kind and image checks fail closed pending this handoff.
2. Coordinator-approved network ownership/attribution model for the pool. The
   qualified proxy contract below is **shared-workload-pair only**; it does not
   establish per-job network isolation or authorize this lifecycle to create
   or delete shared resources. Do not invent a per-job variant. B1 live network
   checks remain `NOT_RUN`; the proxy owner's isolated qualification is distinct.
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

## Qualified shared proxy reference — live apply held

`proxy_contract.py` records and validates the exact shared contract from evidence
sanitized evidence commit `3e01c7013e6f8f6cefe2914120d4164353a84230`, copied
byte-for-byte into `evidence/proxy-qualification.json` on this branch.
Proxy image `sha256:6bb2d7bd4c23c94b766555bdbec81a197fa1c0e936368ae288385c986d5908b3`
was inspected locally: uid/gid 1002:1002, `/mjobs-egress-proxy`, no Cmd, declared
ports or volumes. This is an immutable reference, **not an applied pool pin**:
candidate `proxy_image_id` is pinned and `contract_sha256` identifies the
artifact-binding manifest, not a qualified combined runtime contract.

Separately from the artifact receipt, the merged operator design reference
(`18089cf5:infra/local-runner/pool/proxy_contract.py`) includes shared names and owner label
`io.mjobs.zoomies.pilot=pr1893-main-pair`, internal ingress `10.254.90.0/28`,
egress `10.254.90.16/28`, internal-only runner attachment, exact four workload
proxy environment keys, read-only non-root proxy limits (0.5 CPU, 256 MiB,
256 PIDs), and the qualified allowlist. Runtime sizing is also documented in merged PR
#1899 `jit-runner/README.md`; names, owner labels and runtime sizing are not
asserted by the artifact receipt. `reference_provenance` explicitly separates
these design fields from receipt-backed fields, and activation remains HOLD.
Validation rejects any proposal change,
including mutable tags, host mounts, extra runner networks, changed CIDRs,
policy widening, live-apply flags or fabricated per-job proxy identities. It
also rejects overlapping supplied incumbent subnets without adopting them.
It does not inspect the live network inventory or prove runtime policy itself.

Attribution stays with the shared operator label plus the operator/GitHub/
Zoomies runner-to-job receipts. No per-job proxy receipt interface exists.
`Contract.network_scope` now accepts shared-workload-pair only with the explicit
Dylan decision and validated shared ownership/release fields. The core refuses
forks/unknown repository attribution and duplicate job receipt reuse. Receipts
must be authenticated by the trusted adapter; constructing a dataclass is not
proof. The accepted shared bridge permits peer access; per-job proxy topology
is deferred and no peer-isolation claim is made.

## Lifecycle core and its verification boundary

`lifecycle.py` supports a single owner with two default slots (hard maximum
four), per-job TTL, session stop, explicit refill and fresh lease identity for
every job. Admission requires exact-source/image/proxy/receipt pins, fresh
receipt expiry, affirmative writable/network qualification and an adapter
capacity/ownership check. The trusted adapter must independently verify these
claims; constructing a `Contract` object is not proof or authority.

Shared operation order: durable intent and pair/job receipts -> shared lease
acquisition -> stopped container -> JIT registration -> stdin start -> membership
check/poll -> container removal -> runner removal -> shared reference release ->
verified slot release. Shared networks/proxy are never deleted by this lifecycle. Adapter ID returns are journalled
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
approved PR #1899 runtime contract and shared-network ownership model, implement live adapters,
and route only qualified workloads after local B2 validation and independent
exact-head review. B2 PR #1898 merged at 19:40:33 UTC; local validation/publication
evidence is recorded below. Activation remains held. Rollback
of this slice is ordinary removal of this directory; no runtime exists to
stop and no live runner was registered.

Local checkpoint verification, 2026-12-21 19:05 UTC: 24 unittest tests passed;
`tools.dev.prepush` passed diff/policy/secret scan in 11.2 seconds (automatic
Python/web selection skipped these paths; tests ran separately). Preflight
still reported `BLOCKED_ENVIRONMENT`, with 30 running containers and aggregate
configured limits plus reserve exceeding Docker's allocation. PostgreSQL/Redis
B2 integration, live adapters, network probes and independent review are
`NOT_RUN`. No hosted job or registry operation was triggered by B1.

Continuation at 19:12 UTC: 31 tests passed, including shared-contract mutation,
resource weakening, subnet overlap and shared/per-job lifecycle refusal cases.
No proxy/network/container was created or changed; qualification receipts are
read-only references and activation remains OFF.

## Post-resize read-only check, 2026-12-21 19:13 UTC

The separately authorized Docker/WSL restart completed before this check.
Docker client/server 29.9.3 responded on `desktop-linux`; Docker Desktop reported
12 CPUs and 42,061,246,464 bytes of usable VM RAM (about 39.2 GiB from the
configured 40 GB), replacing the historical 8 CPU / 16 GB observations above.
The first inventory showed 30 running/13 stopped containers; during recovery
the preflight's stable before/after inventory contained 28 running containers.
`docker ps` showed restarted services, with the services exposing healthchecks
reporting healthy. This is Docker/container recovery evidence, not product
acceptance. B1 did not restart or reconfigure the VM or any container.

At 19:13:39 UTC, `admission.py preflight` returned `BLOCKED_ENVIRONMENT`:

- Candidate remains two slots, maximum four, **1 CPU / 2 GiB per job**;
  no upward adjustment is justified by the unqualified writable/runtime shape.
- Existing running-container ceilings plus the two-CPU/four-GiB reserve totalled
  27.45 CPUs and 33,789,313,024 memory bytes. The candidate adds two CPUs and
  4,294,967,296 memory bytes. Memory now fits the reported VM allocation;
  aggregate CPU ceilings still exceed it and some incumbents are unbounded.
- These maxima are not observed CPU/RSS consumption and do not establish
  current CPU saturation. Strict capacity admission remains closed pending a
  coordinator-approved resource allocation; B1 must not resize or stop incumbents.
- No transient Docker failure occurred during these checks. Remaining runtime,
  shared-network ownership, current-main requalification, B2 and review gates
  remain held. No containers, registrations, services or publications were started.

Only this evidence documentation changed; executable/configuration bytes and
the prior 31-test result are unchanged. This live preflight supersedes the older
VM capacity observation, not any unexecuted qualification gate.

Continuation at 19:29 UTC: 33 fixture tests passed, including explicit rejection
of the incompatible image in both config and lifecycle admission. Runtime kind
must be `ephemeral-jit-readonly`; a successful container exit is not evidence of
a started listener or completed GitHub job. Publication, real adapters and live
resources remain held pending the approved image dependency and coordinator gates.

## B2 integration and publication handoff, 2026-12-21 19:42 UTC

Rebased without conflicts onto approved main
`06d85745231007e36db9ad919a894a7090ffc37e`. Preserved the pre-rebase history at
local branch `b1-pool-pre-b2-rebase-20261221`; no force push or shared branch edits.
Executable revision `619079840c9a5a7c66a912ac839c80a62b2c0e13` passed:

- `H:\DEV\MJobs\.venv\Scripts\python.exe -m unittest discover -s infra/local-runner/pool -p 'test_*.py' -v`: **33 passed**.
- `H:\DEV\MJobs\.venv\Scripts\python.exe tools/dev/prepush.py --integration`:
  **PASS**, 28.2 seconds total; diff/policy/secret scan PASS; automatic Python/web
  selection SKIP (the 33 relevant tests above ran explicitly).
- Disposable PostgreSQL 17 + Redis 7 integration: four targets, **16 passed,
  18 subtests passed**, 7.97 seconds test time / 17.8 seconds fixture phase.
  Fixture `mjobs-prepush-011e6ff0b3c4` was disposed by the approved B2 guard.

B2's publication blocker is resolved for this code. A draft PR may publish after
fresh A1 hosted-job admission; no automatic merge is authorized. The actual
standing pool remains incomplete: no live adapters/activation, no routing
workflow changes, no registered runners and no local performance comparison.
Image PR #1899, shared-resource ownership/attribution, capacity and independent
exact-head review remain separate gates. This validation entry changes only
documentation, not the tested executable bytes.
