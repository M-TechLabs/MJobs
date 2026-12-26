# B1 manual pilot acceptance and approval boundary

Current status: **PREPARATION / HOLD**. Lightweight tests can prove the refusal
contract and argument/receipt comparison logic. They cannot prove the new image,
live input/ownership receipts, JIT integration, artifact upload or cleanup.

## Fresh nonregistered qualification, after a shared Docker slot is granted

The coordinator grants one bounded build/qualification window; fresh capacity
admission must pass before the build and again before runtime. No registration,
token, workflow dispatch or live job belongs in this window. Preserve the old
images, all Phase 1 evidence and paused #1907 worktrees.

| Gate | Required evidence on final recipe/image | Current state |
| --- | --- | --- |
| Build | Exact recipe Git SHA/tree, LF source export, Dockerfile and COPY hashes, both locally resolved FROM IDs, network-none bounded build log, new image ID, inspect and installed versions | NOT_RUN |
| Dependency binding | All nine source files, 58 installed Python pins, pip check, Python/Node/npm/PG/Redis versions, locale, Chromium availability, runner Listener dependencies and version on Debian | NOT_RUN on new image |
| Root guard | Shell + Python path ownership/mode, ancestor non-writability, attempted overwrite/symlink replacement by UID 1001 refused, Python isolated imports, default entry point refusal and live hook refusal | NOT_RUN in Linux image |
| Capacity | Timestamped host CPU/free RAM, Docker CPU/RAM, all running exact IDs/caps, reserve math, zero registrations, fast-lane absence, current approved-shutdown observation | NOT_RUN fresh |
| Network ownership | Fresh exact internal/egress network IDs, unused approved CIDRs, inspected labels/membership and proxy ID; no unrelated resources modified | NOT_RUN |
| Proxy | Image, actual config_digest and binary_sha256, 0.5 CPU/256 MiB, DNS raw-answer cap 64, every-answer deny_cidrs, unchanged allowlist, CONNECT to productionresultssa0 through productionresultssa19 from **both** slots, saved logs before cleanup | NOT_RUN fresh |
| Negative network probes | Direct public/metadata/host egress fails; forbidden CONNECT destinations fail; both slots' peer, loopback DB and host reachability measured honestly | NOT_RUN |
| Container isolation | UID1001, caps all zero, nnp, per-role CPU and memory (listener 0.5/1 GiB, executor 1.9/4 GiB), no extra swap, 512 PIDs, separate role networks, no mounts/ports/socket/devices/host namespaces, root guard immutable, only lease-scoped disposable writable data | NOT_RUN on new image |
| Exact source/application | Full branches/tags, requested ref and SHA, clean checkout/tree, profile hash, dependency refusal controls, SPA built from requested SHA, output hashes, no baked checkout consumed | NOT_RUN on new image |
| DB behavior | PG17 and Redis7 loopback only, locale en_US.utf8, SCRAM positive/negative controls, seven disposable test DBs, clean test env without proxies, template=0/dump container empty | NOT_RUN on new image |
| Paired outcomes | Default 5/4; authenticated hosted baseline for same app SHA/profile; full collection identity/order/exclusion equality and JUnit name/outcome/skip reasons; failed shard stays failed separately | NOT_RUN on new image |
| Resources/deadline | Queue/build/setup/test/total times; per-container sampled peak CPU, memory, disk and throttling; OOM/state; external 35-minute deadline, timeout and interruption cleanup | NOT_RUN |
| Cleanup | Proxy logs and test evidence copied first; exact owned containers/networks absent; zero registrations; unrelated inventory preserved; slot released; cleanup failure quarantined | NOT_RUN |

Do not infer hosted parity from an exit code, counts alone, a model verdict or a
container-generated PASS string. The offline comparator returns comparison-only
PASS; the trusted collector must separately verify source/image/runtime identity,
limits, no OOM, logs and cleanup. Hash saved raw evidence and summarize failures.
Template/clone/dump equivalence is NOT_RUN and remains hosted in the pilot.
Previously observed Debian-vs-Ubuntu and Node patch-version differences remain
reported; equality of test outcomes does not establish identical environments.

Use the existing reviewed bounded fixture/proof supervisor only after adapting
its immutable recipe/request and evidence bindings; do not bypass its slot,
preflight, ownership or deadline controls. The new `create_command`/inspect
helpers are not a complete Docker supervisor and their output is not an
authorization to execute. Any required inputs unavailable from the pinned local
images stop the build; no egress widening or unpinned downloads.

## Final composite binding and receipt reuse

Freeze **new** values after build/qualification and workflow-owner integration:

- Exact pilot source commit/tree and recipe/COPY hashes, new runner image ID,
  final tools/donor IDs, fixed proxy image/config/binary/source hashes, complete
  dependency/profile hashes, manual workflow path + Git blob, controller/adapter
  source hashes, requested app SHA/tree and hosted comparison run/attempt.
- Two-slot limits and timeout, network topology/CIDRs, exact shared-pair generation
  and resource IDs, runner group/labels, fresh authenticated main/input comparison,
  and independently approved input/ownership receipts.
- New operator release purpose `live-qualification`, nonce, issuer, issue/expiry,
  final binding hash, input/ownership receipt hashes, slots=2, explicit peer-access
  terms and approved job/workflow identity. Do not silently inherit the historical
  `decision_id`, owner, group, label set or window length from the web pool.

Only digest references are sent through the workflow. The full approved receipt
and consumption state remain outside the job in the trusted supervisor store.
`activation_receipts` is reusable verifier code, not an existing pilot approval.
Its historical hardcoded decision/owner, old contract sizes and current-main
composition require a reviewed pilot adaptation. The `live-qualification` purpose
must allow a null result only for the qualification being performed; it must not
be treated as activation authority. No missing input/ownership/PASS record is
represented by a made-up digest or an approval boolean.

## Exact later request to Dylan (not requested or exercised by this commit)

After the final composite binding, nonregistered evidence, manual workflow and
trusted adapter pass independent non-author review, request **one manual,
non-required live qualification window**, not activation or continuous operation:

1. Approve the named final source/workflow/blob/image/config/input/ownership
   binding and independent audit reference, the operator identity and external
   digest-only approval store/consumption mechanism. Fill in real values first.
2. Approve two ephemeral slots, each a 0.5 CPU / 1 GiB listener and a 1.9 CPU /
   4 GiB executor on separate internal networks, shared proxy 0.5 CPU / 256 MiB,
   exact group/labels/network ownership and measured peer-access terms. Keep
   the 1.5 CPU / 4 GiB host reserve and fresh admission checks.
3. Name UTC start/end, registration cutoff, maximum one dispatch with matrix
   5/4, 35-minute per-shard deadline, no automatic reruns, bounded registration
   count and teardown deadline. Resolve the historical <=1800-second release
   versus <=2100-second workload deadline explicitly: approval validity governs
   admission; whether a started job may finish after cutoff must be approved,
   never silently extended. Standing session length is not granted by this window.
4. Approve the existing credential mechanism/permissions needed solely for
   stdin JIT registration, authenticated job attribution, artifact upload and
   log download; never put tokens in source, argv, evidence or workflow inputs.
5. Require before return: same-repository manual job identity, exact checked-out
   app and output attribution, successful real artifact upload and authenticated
   job-log download, productionresultssa0-19 probes, retained proxy logs,
   fork/merge-group refusal before steps, JIT replay refusal, interruption/TTL
   quarantine controls and exact cleanup. Attribute a real job only after GitHub
   assigns it; no job can be fabricated in a preregistration receipt.
6. Keep required checks and production routing unchanged. Repository settings,
   variables, secrets and any subsequent activation need separate explicit
   approval if actually necessary. Stop after the one window and report results.

Live API calls, job registration, upload/download and authenticated attribution
are **NOT_RUN** here. The root hook and `runtime.py job` refuse without a
root-owned admission record; no trusted adapter writes one yet and no window is approved. A separate
production routing/fallback lane cannot make this manual pilot live.
