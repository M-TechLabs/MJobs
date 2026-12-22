# B1 activation integration — task_605cb4f557e3

Activation remains HOLD. This local change does not create a Docker/GitHub live
adapter, register a runner, qualify an image or approve a release. It implements
the pool-side interfaces requested by the separately owned activation-gate report
at local commit e70168840. That receipt verifier is not yet integrated here.

## Input comparison

The caller supplies freshly authenticated `current_main_sha` to `launcher.plan`.
`InputQualification.verify(root, current_main_sha, binding)` must authenticate the
trusted input receipt and compare inputs at that main revision. The result must
echo exactly `current_main_sha`, return `INPUTS_MATCH` and `NOT_AUTHORIZED`.
The image-recipe `source_sha` remains a historical artifact binding, never the
current-main argument. A string echo alone does not authenticate GitHub: the
reviewed adapter owns that trust boundary. The read-only CLI still has no adapter.

## Job attribution after registration

`Pool.launch` accepts no alleged job receipt or repository hint. GitHub has not
assigned a job yet. Shared leases journal a null receipt through registration and
startup; `tick` calls `attribute_job(lease)` after ownership/member checks. A
trusted adapter must query exact runner/run/job identities and refuse disallowed
events, foreign repositories, forks and ambiguous responses. None means no job
assigned yet; a digest means authenticated attribution. The first digest is
persisted before polling/cleanup, cannot change, and cannot be reused by another
lease, including an already removed one. Lost attribution quarantines the pool.

Exit or timeout without attribution conservatively quarantines even a possibly
idle runner, retains ownership and requires external recovery; it never marks
that lease removed or releases its shared reference. This conservative behavior
does not claim idle-runner cleanup qualification. The runtime TTL remains
required. Observational attribution cannot prevent a job's first steps: the
image's runner-unwritable job-start guard is a separate mandatory activation gate.

## Qualification window is operator-driven

Keep production `Contract.validate` strict: writable/network qualification flags
must both be true. There is no bypass flag or automatic one-lease qualification
mode in this pool. Dylan must separately approve a bounded operator-driven
window using purpose `live-qualification`, after fast-lane drain and fresh
capacity/input/ownership verification. The window consumes its approved release
before its first mutation, runs one ephemeral lease with the reviewed guarded
image, records actual JIT/registration/job/isolation/cleanup evidence and then
stops. Do not manufacture qualification booleans to enter the standing pool.
The separately reviewed window harness and live approval remain missing.

## Activation composition and release consumption

`activation.prepare_pool` is the future trusted runtime integration entry point.
It calls `activation_contract` with authenticated observations/approvals, builds
`SharedPair` and `Contract` from its returned values, validates the contract, and
calls `consume_release` before `Pool` even acquires journal ownership. The caller
must construct its adapter without side effects. Any refusal prevents recovery
or runtime calls; any failure after consuming a release requires reconciliation,
never nonce rollback or retry with a replacement identity. The default import
fails closed until the separately owned receipt module is integrated. Fixture
authority injection is not a user-selectable trust mechanism or proof of release.

Outstanding live adapter work: authenticated GitHub main/run/job reads, trusted
approval-store intake, capacity and fast-lane observations under ownership lock,
exact-ID Docker resource readback, JIT transport and cleanup. No live command
exposes `prepare_pool`; synthetic composition tests are not runtime qualification.

## Image and remaining dependencies

The pinned #1899 image still lacks the baked root-owned `.sh` job-start hook.
Its recipe has deliberately not been changed in this light-only task: changing
it invalidates the current artifact binding and requires an authorized image
rebuild, complete qualification, fresh evidence and re-pinning before use. No
new image digest or receipt can truthfully be supplied without those operations.
Coordinate image ownership and the heavy qualification window before that work.

Also required: #1903 B1 input profile and trusted receipt; integrated reviewed
activation-receipt verifier; operator/ownership/job receipts; independent review
of this new head; fresh capacity and fast-lane drain; live qualification approval.
Four slots still need a separate decision. The previous capacity-only PASS was
a momentary observation, not an activation release or a durable reservation.
