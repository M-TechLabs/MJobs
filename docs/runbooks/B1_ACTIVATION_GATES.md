# B1 locked-down pool: activation gate matrix (Item 68, Refs #1783)

**Status: activation HOLD.** No gate below is passed by this document or by
`tools.local_runner.activation_receipts`. No runner was registered, no
container started and no setting changed while preparing it.

Snapshot 2026-12-22T20:50Z. `main` `dba1378a4`; PR #1907 head `bc4da2af0`;
PR #1903 pushed `721e95c6c`, local unpushed `5aa6abefe`. Container and runner
observations are from 20:22Z. Recheck before use.

## Open dependency: fixed egress proxy image

Reported by Claude on 2026-12-22 at 20:50Z, not reproduced here: the qualified
proxy (`mjobs-main-integration-proxy:qual-e393-20261221-cidr10-254-90`, locally
`sha256:6bb2d7bd…`) denies `productionresultssa0`, `5`, `10` and
`19.blob.core.windows.net` with `dns_too_many_answers` and likely caused
`upload-artifact` `ECONNRESET`. The fast-lane owner (`ctx_945d0581bcc8`) is
fixing the proxy's DNS answer limit, with every address still checked against
`deny_cidrs`. B1 uses the same image. No allowlist widening or bypass.

B1 waits for the new digest, its full requalification evidence (including the
`productionresultssa0`–`19` probe and saved proxy logs) and an independent audit.
Then, on the pool branch:

- `proxy_contract.py`: `IMAGE`, `config_digest`, `binary_sha256`.
- `launcher.py` `verify_proxy_receipt`: expected status and scope strings, if the
  new receipt's differ.
- `evidence/proxy-qualification.json`, then `artifact-binding.json` (image and
  receipt digest) and `candidate.json` (`proxy_image_id`, `contract_sha256`).
- Rerun the JIT runner's proxy and launch checks
  (`egress_allowlist_proxy_qualified`, `egress_proxy_env_inherited_by_runner`)
  and re-pin the runner receipt digest.
- Any shared pair and its ownership, input, qualification and release receipts
  must be new. None has been issued.

`activation_receipts` refuses the superseded digest outright. It holds no
expected replacement; the new digest arrives through the reviewed binding.

## Matrix

| Gate | Requirement | Current evidence | Checkable without activation | Needs live window / approval | State |
| --- | --- | --- | --- | --- | --- |
| Artifact pins | Runner and proxy images match reviewed receipts | Runner `sha256:b6b4cf9a…`, receipt `a0f335bb…`; proxy `sha256:6bb2d7bd…`, receipt `5349fc82…`; binding `c86a8342…` | #1907 `launcher.py preflight` | Fresh exact-head audit of `bc4da2af0` | **Blocked**: proxy superseded |
| Proxy image | Proxy reaches the artifact-storage hosts with deny checks intact | None for a fixed image | Fixed image's probe and tests | New digest, full requalification, independent audit | **Waiting** |
| Input qualification | Trusted PASS receipt, independent approval, current-main comparison | #1903 comparison code and tests. No PASS receipt. External `MainIntegrationPolicy.json` has all three image pins `null`; `snapshot()` refuses it | Comparison and refusals | Full qualification by the operator; owner approval | **Blocked** (see #1903 interface) |
| Shared-pair ownership | Exact IDs, generation, owner label, group | Format and verifier added here. No receipt | Schema, approval and pin refusals | Pair must exist and be read back by exact ID | **Missing** |
| Operator release | Single-use, time-boxed, bound to pins and the other receipts | Format, verifier and nonce burn added here. The #1893 coordinator receipt covers the main-integration pair only, not B1 | Schema, window, binding, replay | Dylan approves each release | **Missing** |
| Job attribution | The job GitHub assigned is same-repo and ran on this lease's runner | Verifier added here over REST run/job objects; #1907 attributes after assignment. No live adapter | Refusal cases | A real assigned job | **Missing** |
| Job admission on the runner | A fork or `merge_group` job cannot run steps | Neither pool image sets `ACTIONS_RUNNER_HOOK_JOB_STARTED` | Guard unit tests | Rebuild, requalify, re-pin, live rejection | **Missing** |
| Live JIT | stdin only, single use | Local synthetic contracts only (#1899) | Synthetic fixture | JIT credential from Dylan; bounded window | NOT_RUN |
| Registration | Exact ID/name/labels/group; removed by ID | No live adapter | Fixture state machine | Bounded window | NOT_RUN |
| Cleanup | Container and registration gone; TTL; interrupted controller quarantines; shared pair intact | Fixture tests in #1907 | Fixtures | Bounded window | NOT_RUN |
| Isolation | No host/LAN/metadata/DNS route; proxy only; read-only, non-root, no mounts | Image and proxy qualified separately (#1899 evidence) | Argument plan | Bounded window with negative probes | NOT_RUN |
| Capacity (2 slots) | All containers bounded; total within 12 CPU and VM memory | 29 running, 6.0 CPU; `mjobs-dashboard-tailnet-gateway` has no CPU cap. Planned 10.0 CPU, 41,641,050,112 of 42,061,250,560 B | Read-only preflight | Dylan decides the gateway | **Blocked** |
| Fast lane drained | Zero fast-lane runners and containers | 0 repo runners, 0 matching containers at snapshot | Live readback | Re-read immediately before activation | Holds now; not durable |
| Independent review and release | Non-author GO on exact head, then operator release | Earlier #1907 GO does not transfer to `bc4da2af0` | Review | Coordinator and Dylan | Pending |

## What the verifier does

`tools.local_runner.activation_receipts` checks four strict JSON receipts and
composes the pool `Contract` and `SharedPair` values:

1. `b1-shared-pair-ownership`
2. `b1-operator-release` (`live-qualification` or `activation`, at most 30 minutes)
3. `b1-live-qualification` (every entry of `REQUIRED_CHECKS` must be `PASS`
   with an evidence digest)
4. `b1-job-attribution` (derived from GitHub run and job objects)

The first three need an `Approval` holding the whole-receipt digest, loaded from
a store the candidate cannot write. Live qualification binds the qualified input
tree, images, artifact binding and shared pair, so an unrelated `main` commit
does not force a new live window; current `main` is checked by the input
comparison on each composition. `activation_contract` also requires zero
fast-lane runners and containers, a current-main input comparison, and an input
receipt whose runner and proxy pins are the B1 images.

Limits: it authenticates nothing by itself, does not read evidence files behind
their digests, and does not call GitHub or Docker. Passing values to it is not
proof they were observed. Agents on this workstation run as the same Windows
user and GitHub account as the owner, so a local approval file is a procedural
control, not a security boundary.

## Required changes on other owners' branches

### PR #1907 (pool)

`bc4da2af0` (unreviewed here) takes `current_main_sha` for input comparison,
attributes jobs after assignment, keeps the qualification window operator-driven
and calls `activation_contract` and `consume_release` through `prepare_pool`.
Remaining:

1. `prepare_pool` imports this receipt module, which is not on `main`; it fails
   closed until this branch is reviewed and merged.
2. No live adapter or qualification window harness exists.
3. Re-pin the proxy image and evidence as listed above.

### PR #1903 (input qualification)

1. Its pins and operator files describe the main-integration pair (controller,
   workload runner, proxy). B1 has no controller and uses the JIT runner image.
   Add a B1 profile; do not place B1 pins in the main-integration policy.
2. The new B1 consumption text admits only protected-`main`
   `workflow_dispatch`. B1 is meant to serve same-repository PR checks. Keep
   image-input reuse separate from event admission.
3. Independent approval binding exists only in unpushed commits; pushed head
   `721e95c6c` does not have it.
4. Its input tree includes all of `infra/local-runner/**`, so qualify after the
   final #1907 and image changes merge.

### JIT runner image (merged #1899; changing it breaks #1907's recipe pins)

Bake a root-owned, runner-unwritable job-started guard into the image: a `.sh`
hook (GitHub documents `.sh` and `.ps1`) that admits only `push` to `main`,
`workflow_dispatch`, and same-repository non-fork `pull_request`, and rejects
`merge_group`. The fast-lane campaign's unpublished `job-started.py` has this
admission logic; whether the runner accepts a `.py` hook path directly is
unverified. Then rebuild, requalify, and re-pin the digest and recipe hashes.

## Decisions needed from Dylan

1. **Gateway CPU:** cap `mjobs-dashboard-tailnet-gateway`, or stop it for the
   window. Until then capacity is blocked. Recommended: a small cap.
2. **Slots:** keep two. Four fit CPU exactly (12.0) but need 45,936,017,408 B
   against 42,061,250,560 B, about 3.9 GB over.
3. **Job admission:** repository-level runners plus the image guard
   (recommended; needs rebuild and requalification), or an organization runner
   group, which is a settings change and, pinned to `@refs/heads/main`, would not
   admit job definitions from PR heads.
4. **Approval store:** where the release approval digest lives and who writes it.
   Recommended: Dylan writes it from their own terminal, accepted as procedural.
5. **Live qualification window:** approve it separately from activation and
   provide the JIT registration credential.
6. **Standing session length:** a release currently lasts at most 30 minutes,
   matching the existing #1893 operator gate. A standing pool needs either
   repeated approvals or a longer limit that you choose.

## Order

Gateway decision → fixed proxy audited and re-pinned → #1907, this verifier and
image changes reviewed and merged → #1903 B1
profile → input qualification → drain fast lane → `live-qualification` release →
window → `activation` release.
