# Standing pool network ownership decision — design only

Activation HOLD; Dylan's choice and fresh independent review are required.
No networks, proxies or runners were created for this proposal.

| Decision | Shared pair with controller leases | Separately qualified per-job topology |
| --- | --- | --- |
| Existing evidence | Matches the shared-workload-pair reference, subject to exact runtime readback | Not qualified by current reference |
| CIDRs | One internal 10.254.90.0/28 and egress 10.254.90.16/28 | Needs distinct non-overlapping subnets per concurrent slot and new proxy source-CIDR qualification; fixed pair cannot be reused concurrently |
| Resource cost | One additional 0.5 CPU / 256 MiB proxy | One proxy per slot: additional 1 CPU / 512 MiB for two slots |
| Peer boundary | Runners share bridge: peer communication is not prevented by destination allowlisting | Separate runner bridges can remove direct runner peers; requires executed isolation tests |
| Teardown | Remove runner only, then release its lease; shared resources remain controller-owned | Remove runner, verify registration absent, remove exact owned proxy and both networks |

Proposed ownership: retain existing qualified operator label
`io.mjobs.zoomies.pilot=pr1893-main-pair` for the shared reference. Never relabel,
adopt or delete that live pair merely because its name matches. A future new
pool-owned generation would need separately reviewed labels binding controller
instance, pool generation, qualification receipt hash and expiry; runner labels
add a fresh random lease ID. Durable receipts bind those labels to exact Docker
IDs, GitHub runner ID, repository/group, approved route labels, and operator
release. IDs plus recorded ownership/readback are necessary for deletion;
labels alone are insufficient authority.

Shared variant: one controller holds lifetime ownership and serializes lease
creation, capacity admission, membership checks and refcounts under a durable
lock. Each lease records operator release, GitHub job/run/attempt and Zoomies
assignment receipt. A runner must have exactly the internal network attachment;
only the proxy may also join egress. An unexpected member, missing attribution,
expired release, lost lock, controller restart or readback discrepancy quarantines
admission. Never delete the shared proxy/network while a lease is active or its
state is ambiguous. Crashed-controller recovery reconciles exact runner/container
IDs and authoritative job receipts before any cleanup or ownership transfer.

Per-job variant: use an approved subnet allocator, policy/source-CIDR revision
and image requalification before creating anything. The current lifecycle
`Adapter` stores only one network ID and has no proxy resource ID or cleanup
operation; implementing this variant requires extending that protocol, durable
lease schema and ordered teardown tests for the proxy and both networks. Persist intent before every
network/proxy/container/registration mutation and the returned ID before the next
operation. An uncertain response quarantines the slot and pool; do not retry by
name. TTL cleanup stops/removes the exact owned runner container first, verifies
GitHub registration removal (including already-gone ephemeral runners), removes
the owned proxy, then verifies empty owned networks before deletion. Verify zero
lease leftovers before reuse. Fresh lease identities prevent replay.

Recommendation: retain HOLD until the required peer-isolation semantics are
decided. A shared pair may only be selected with an explicit acceptance of its
peer-access boundary, or newly qualified enforcement that prevents peer traffic.
The current per-job lifecycle must continue rejecting shared scope; the proposal
does not authorize changing that validation. If no-other-job access is mandatory,
prefer separately qualified isolated topology, with reviewed source-CIDR policy.

Not proven: runner-to-runner isolation, host/LAN/metadata/DNS negative suite,
live GitHub group restrictions, single-job completion/unregistration, stdout
credential safety, power-loss recovery, job resource peaks and source-delivery
parity. Operator/GitHub/Zoomies receipts provide attribution, not network isolation.

The current capacity-only PASS covers two runner slots, not an additional proxy.
Existing ceilings total exactly 8 CPUs; adding even the shared 0.5 CPU proxy plus
the 2 CPU reserve and 2 CPU runners exceeds the 12 CPU VM. Activation therefore
requires a fresh capacity allocation including proxy cost; do not hide that cost
inside the daemon reserve. Four slots also require a new capacity decision.

The runner receipt also records that `nodejs.org` is absent from the proxy
allowlist. The image pre-seeds Node 24.24.0; a live setup-node cache hit and jobs
requiring other downloads remain unproven. Do not widen the allowlist implicitly.
