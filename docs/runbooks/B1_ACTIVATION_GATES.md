# B1 locked-down pool: activation gate matrix (Item 68, Refs #1783)

**Status: activation HOLD.** No gate below is passed by this document or by
`tools.local_runner.activation_receipts`. No runner was registered, no
container started and no setting changed while preparing it.

Snapshot 2026-12-22T21:16Z. `main` `dba1378a4`; PR #1907 head `bc4da2af0`;
PR #1903 pushed `721e95c6c`. Recheck before use.

## Fixed egress proxy: available, B1 not yet requalified

The earlier proxy `sha256:6bb2d7bd…` refused artifact-storage hosts with
`dns_too_many_answers`. The fixed image is
`sha256:b71e2460b4e3ac385822fe75345006898e74d8951d643b9a9783ebd1ba3b9d25`.
Evidence is in the campaign folder `fastlane/unprivileged-20261222`
(`qualification.json` `8ee34535…`, report `4651aa94…`), which is not in this
repository.

Checked here: the image exists locally; `policy.json` is identical to the
`6bb2d7bd` build; `main.go` changes only the raw DNS answer limit (16 to 64)
and adds logging. Read from the owner's records, not rerun: 64 checks passed in
each of two slots, including `productionresultssa0`-`19`, and live job
`158038878841` built and uploaded an artifact. Auditor GO records cover
registering the fast-lane runners and are not a B1 audit.

What does not carry over to B1:

- The qualified runner is the fast-lane image `sha256:7e92ed15…`, not the pool's
  JIT image.
- The proxy ran at 0.45 CPU; the pool requires 0.5.
- There is no proxy receipt in the pool's schema (`image_id`, `config_digest`,
  `binary_sha256`, CIDRs). The proxy owner or B1 must produce and audit one.
- Container names, owner labels and proxy alias differ from the shared pair.

Then, on the pool branch:

- `proxy_contract.py`: `IMAGE`, `config_digest`, `binary_sha256`.
- `launcher.py` `verify_proxy_receipt`: expected status and scope strings.
- `evidence/proxy-qualification.json`, `artifact-binding.json` (image and receipt
  digest) and `candidate.json` (`proxy_image_id`, `contract_sha256`).
- Rerun the JIT runner's proxy and launch checks with the new proxy and re-pin
  the runner receipt digest.
- Issue new ownership, input, qualification and release receipts.

`activation_receipts` refuses the old digest. It holds no expected replacement;
the new digest arrives through the reviewed binding.

## Matrix

| Gate | Requirement | Current evidence | Checkable without activation | Needs live window / approval | State |
| --- | --- | --- | --- | --- | --- |
| Artifact pins | Runner and proxy images match reviewed receipts | Runner image `sha256:65dcf04e74c75572720bd4bba150510adac14bb47571e608b3faf02e370a847d` (offline receipt `docs/evidence/2026-12-23-b1-jit-image-caa4be098/RECEIPT.json`; live NOT_MEASURED); `sha256:c4afc945…` (d34161e35 image), `sha256:c45de3f8…` and `sha256:b6b4cf9a…` are superseded and must not be pinned; receipt `a0f335bb…`; pool still pins old proxy `6bb2d7bd…`, binding `c86a8342…` | #1907 `launcher.py preflight` | Re-pin and fresh exact-head audit | **Blocked** |
| Proxy image | Proxy reaches artifact storage with deny checks intact | `b71e2460…` passed fast-lane qualification and a live upload | Source and policy comparison | B1 receipt, B1 requalification, independent audit | **B1 pending** |
| Input qualification | Trusted PASS receipt, independent approval, current-main comparison | #1903 comparison code and tests. No PASS receipt. External `MainIntegrationPolicy.json` has all three image pins `null`; `snapshot()` refuses it | Comparison and refusals | Full qualification by the operator; owner approval | **Blocked** (see #1903 interface) |
| Shared-pair ownership | Exact IDs, generation, owner label, group | Format and verifier added here. No receipt | Schema, approval and pin refusals | Pair must exist and be read back by exact ID | **Missing** |
| Operator release | Single-use, time-boxed, bound to pins and the other receipts | Format, verifier and nonce burn added here. The #1893 coordinator receipt covers the main-integration pair only, not B1 | Schema, window, binding, replay | Dylan approves each release | **Missing** |
| Job attribution | The job GitHub assigned is same-repo and ran on this lease's runner | Verifier added here over REST run/job objects; #1907 attributes after assignment. No live adapter | Refusal cases | A real assigned job | **Missing** |
| Job admission on the runner | A fork or `merge_group` job cannot run steps | The fast-lane image has a qualified `.sh` guard; neither pool image has one | Guard unit tests | Rebuild, requalify, re-pin, live rejection | **Missing** |
| Live JIT | stdin only, single use | Local synthetic contracts only (#1899) | Synthetic fixture | JIT credential from Dylan; bounded window | NOT_RUN |
| Registration | Exact ID/name/labels/group; removed by ID | No live adapter | Fixture state machine | Bounded window | NOT_RUN |
| Cleanup | Container and registration gone; TTL; interrupted controller quarantines; shared pair intact | Fixture tests in #1907 | Fixtures | Bounded window | NOT_RUN |
| Isolation | No host/LAN/metadata/DNS route; proxy only; read-only, non-root, no mounts | Image and proxy qualified separately (#1899 evidence) | Argument plan | Bounded window with negative probes | NOT_RUN |
| Capacity (2 slots) | All containers bounded; total within 12 CPU and VM memory | 29 running, 6.05 CPU, all capped (tailnet gateway 0.05). Planned 10.05 CPU, 41,641,050,112 of 42,061,250,560 B | Read-only preflight | Re-read before activation | Fits at snapshot |
| Fast lane drained | Zero fast-lane runners and containers | Teardown PASS 21:14:57Z; 0 repo runners at 21:16Z | Live readback | Re-read immediately before activation | Holds now; not durable |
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

Bake a root-owned, runner-unwritable job-started guard into the image. Reuse the
fast-lane pair qualified in `sha256:7e92ed15…`: `job-started.sh` (`99cf98c6…`)
calling `job-started.py` (`a227d6db…`). It rejects `merge_group` and fork pull
requests. Then rebuild, requalify, and re-pin the digest and recipe hashes.

## Decisions needed from Dylan

1. **Slots:** keep two. Four need 12.05 CPU of 12 and 45,936,017,408 B against
   42,061,250,560 B.
2. **Job admission:** repository-level runners plus the image guard
   (recommended; needs rebuild and requalification), or an organization runner
   group, which is a settings change and, pinned to `@refs/heads/main`, would not
   admit job definitions from PR heads.
3. **Approver and approval store:** where the release approval digest lives and
   who writes it. Recommended: Dylan writes it from their own terminal, accepted
   as procedural.
4. **Live qualification window:** approve it separately from activation and
   provide the JIT registration credential.
5. **Standing session length:** a release currently lasts at most 30 minutes,
   matching the existing #1893 operator gate. A standing pool needs either
   repeated approvals or a longer limit that you choose.

## Order

B1 proxy receipt and audit → guarded runner image rebuilt and requalified →
#1907 re-pinned, then it and this verifier reviewed and merged → #1903 B1
profile → input qualification → confirm fast lane drained and capacity →
`live-qualification` release → window → `activation` release.
