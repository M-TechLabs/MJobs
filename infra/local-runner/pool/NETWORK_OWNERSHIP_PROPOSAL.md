# Standing pool shared-pair decision - 2026-12-22 00:38Z

Dylan selected shared pair `pr1893-main-pair`: internal `10.254.90.0/28`,
egress `10.254.90.16/28`, qualified proxy image `sha256:6bb2d7bd4c23c94b766555bdbec81a197fa1c0e936368ae288385c986d5908b3`.
He explicitly accepts that runners on this bridge may reach each other. Only
same-repository, one-job ephemeral JIT runners may use it; forks remain hosted.
This is a topology decision, not operator activation release. Activation HOLD
persists for the reviewed input adapter/trusted receipt, live qualification,
operator release and fresh exact-head audit. No resources were created here.

## Shared lease ownership

The existing owner label is `io.mjobs.zoomies.pilot=pr1893-main-pair`. Names and
labels alone never authorize adoption or deletion. `SharedPair` binds a fresh
generation, exact internal/egress/proxy Docker IDs, ownership receipt hash,
operator release hash, restricted runner group and the explicit decision/peer
acceptance. Every lease additionally records its operator/GitHub/Zoomies job
attribution receipt hash; duplicate receipt reuse is rejected. The adapter must
authenticate these receipts and read back exact ownership, route labels, group
restrictions and same-repository non-fork assignment. Caller-supplied fields
and hash syntax alone do not prove those facts; no live adapter is enabled.

One controller holds lifetime ownership under an exclusive durable lock and
serializes admission, membership checks and reference updates. The core records
shared identities and attribution before `acquire_shared`; the adapter compares
its authoritative refcount with the active count before durably acquiring the
lease. Two slots attach only to the same internal network; the proxy alone may
also join egress. `check_shared` must verify exact identity, generation, members
and reference count before polling. Unknown membership or ambiguous operations
quarantine the pool and halt refill; restart with unfinished leases blocks replay.

Cleanup order is owned runner container removal/readback, exact GitHub runner
registration removal/readback, durable `release_shared` with the expected remaining
refcount, then durable lease completion. The lifecycle never removes the shared
proxy or networks, even when refcount reaches zero. Controller teardown requires
separate operator authority and proven empty membership. Interrupted release or
journal failure preserves quarantine; never guess or retry resource creation.
Existing journal records lacking the extended shared fields fail closed for
external reconciliation rather than being silently rewritten or replayed.

## Approved capacity

Dylan lowered daemon CPU reserve to 1.5 and explicitly budgets one shared proxy
at 0.5 CPU / 256 MiB. With unchanged incumbent limits:

- CPU: 8 existing + 2 runner slots + 0.5 proxy + 1.5 reserve = 12 of 12 CPUs.
- Memory: 32,715,571,200 existing + 4,294,967,296 runners + 268,435,456 proxy
  + 4,294,967,296 reserve = 41,573,941,248 of 42,061,246,464 bytes.
- Remaining memory headroom is 487,305,216 bytes; this is limit accounting, not
  a measured full-job peak or evidence of runtime safety under maximum load.

Preflight counts every running incumbent and also reserves the proxy separately.
If the proxy is already running, this deliberately double-counts it until an
independently verified exact-ID ownership adapter can account for it once; no
container is discounted by name/label. Two slots are the approved candidate;
configuration and shared lifecycle reject scaling beyond two without a new
decision. The generic capacity calculator can diagnose four slots but cannot
authorize them. No incumbent limits or host settings changed in this follow-up.

## Deferred work and remaining boundaries

Per-job topology is deferred, not built. It would require distinct nonoverlapping
subnets, source-CIDR/policy and image requalification, plus additional per-job
proxy/network identities and teardown operations. The legacy per-job fixture
path is retained for compatibility; the standing-pool candidate selects shared
scope only. Peer isolation is explicitly not claimed for the selected bridge.

Host/LAN/metadata/DNS negative qualification, live group restrictions, single-job
completion/unregistration, stdout credential safety, power-loss recovery, job
peaks and source-delivery parity remain unproven. The artifact receipt does not
prove operator ownership; those references remain separated in proxy_contract.
`nodejs.org` is absent from the allowlist; the image pre-seeds Node 24.24.0, and a
live setup-node cache hit and jobs needing other downloads remain unproven.

Once the local pool is live and B3/#1906 is merged, Dylan permits qualified
same-repo PR and merge_group checks (including required checks) to run locally;
forks remain hosted. This change does not enable routing or alter workflows.
The session window is extended: no fresh task admission after 13:45Z and hard
stop 14:00Z on 2026-12-22. Those times do not grant activation authority.
