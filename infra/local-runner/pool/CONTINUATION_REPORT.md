# Activation interface remediation — task_605cb4f557e3, 2026-12-22

Local-only follow-up to published 2318ac538; activation HOLD, no push or heavy
gates. See `ACTIVATION_INTEGRATION.md` for current interfaces and remaining work.
Qualification now consumes caller-authenticated current main and checks the
result echo. Shared launch no longer pretends a job is assigned before JIT
registration: nullable journal attribution is obtained and persisted by tick,
with mismatch, duplicate, refusal or unattributed completion quarantining the
pool. Release composition constructs the exact contracts and consumes the nonce
before journal recovery. It is not a live Docker/GitHub adapter.

Qualification remains an explicitly operator-driven window; production contract
checks are unchanged. The separately owned receipt verifier, live adapters and
baked guarded image rebuild/qualification/re-pin remain outstanding. Existing
image recipe/pins were not changed and must not be represented as guard-qualified.
Light validation: 77 tests run, 76 passed and one Windows symlink skip; touched
Python ruff and repository policy PASS. No live operations or heavy fixtures.

The gateway/fixture capacity blockers below are historical: read-only receipt
`H:/DEV/MJobs-campaign/handoffs/B1-capacity-task_61160e031c61.json` observed capacity
only PASS at 20:31:47Z with 29 containers, 10.05 projected CPU and 41,641,050,112 B.
That observation is not a fresh reservation or activation approval.

---

# Resume reconciliation — task_f97ab0d3ed96, 2026-12-22

This section supersedes the historical capacity/window statements below. The
resume directive and its fast-lane CORRECTION were read in full. Activation is
**HOLD**, auto-merge remains off, and no live resource or setting was changed.

Read-only Docker inspection at about 20:15Z found 29 running containers: the 28
bounded incumbents total **6.0 CPU / 32,715,571,200 B**, plus the dashboard tailnet
gateway at **unbounded CPU / 67,108,864 B**. The earlier 8.0 CPU receipt is historical.
The directive reports 22 caps lowered with 28/28 preserved; this task did not
repeat that operation or independently certify its before/after preservation.
No qualified shared proxy image was present among running containers, so the
additional proxy reservation is appropriate for this observation.

Bounded arithmetic is 6.0 incumbents + 2 runners + 0.5 shared proxy + 1.5 reserve
= **10.0 CPU**, but the uncapped gateway prevents a capacity PASS. Memory including
the gateway, runners, proxy and 4 GiB reserve is **41,641,050,112 B**, below the
directive ceiling **42,061,246,464 B**. Docker reports 42,061,250,560 B (4 KiB more);
the comparison here retains the lower directive ceiling. Idle usage does not
bound the gateway's CPU. Dylan must resolve this separately; no cap was changed.
Sanitized current preflight is `evidence/resume-capacity.json`, bound to the
admission source SHA-256. Its exit 2 is intentional: BLOCKED_ENVIRONMENT / OFF.

Capacity now offers an exact-ID accounting seam for a running shared proxy.
It requires a unique full container ID, running state, pinned image, owner-label
readback, and exact CPU/memory/swap limits. Every incumbent stays in reservations;
only the additional proxy reservation is removed. This proves arithmetic only,
not authentic ownership, topology, isolation or operator release. No CLI input
enables this seam: the trusted live adapter remains unimplemented pending receipt
qualification. Names and labels alone never authorize a discount.

| Activation gate | Current status and owner action |
| --- | --- |
| Bounded capacity | BLOCKED_ENVIRONMENT: unbounded gateway; Dylan decision required |
| Fast-lane exclusion | HOLD: unprivileged fast lane is being rebuilt separately; drain and tear it down before B1, combined budget about 14 CPU |
| Artifact binding and local immutable image readback | MATCH from read-only launcher preflight; not runtime qualification |
| PR #1903 input adapter | BLOCKED_DEPENDENCY: open at 721e95c6c4b5501725f0fcb1d858b8b36886d839 when checked; separately owned |
| Trusted input/operator receipt | REQUIRED_NOT_SUPPLIED; adapter must authenticate inputs, not just recipe hashes |
| Shared pair ownership/release/job attribution | REQUIRED_NOT_SUPPLIED; exact IDs, generation, restricted group and per-job receipts still needed |
| Live JIT, registration, job, cleanup, isolation | NOT_RUN; explicit Dylan approval and independent preactivation qualification needed |
| Windows power-loss journal durability | NOT_QUALIFIED; unchanged limitation |
| Four slots | NEW_DECISION_REQUIRED even if arithmetic fits; only two are approved |
| Independent review | Fresh exact-head review required; old-head GO does not transfer |

Coordinator notified via msg_417dacf9c972 of the gateway blocker and exact #1903
interface dependency. No separately owned files were changed. GitHub reported
zero registered runners; no B1 runner names or local job run ID exist to report.
Current main dba1378a4fd9e55f4306bb8b9ae6df8cf214d9b7 has no incoming pool changes;
PR is mergeable, so no unnecessary base merge/rebase was performed.

Focused Windows Python 3.12 verification: 71 tests run, 70 passed, one Windows
real-symlink test skipped; deterministic link-refusal test passed. Scoped ruff
passed. Non-integration prepush passed policy, secret scan and diff; automatic
Python/web selection skipped these paths, so the focused suite ran explicitly.
Live fixtures, full regression and new-head hosted checks are NOT_RUN locally.
Publication requires running <18, queued <=15 and no active branch run, then one
non-force push; review, required checks and activation remain separate gates.

---

# Historical shared decision continuation - task_031e758f8b32

Dylan's 00:38Z decision supersedes the earlier unresolved topology and 2 CPU
reserve discussion below. Shared pair pr1893-main-pair is selected, peer access
accepted for same-repository one-job ephemeral runners, forks hosted. Candidate
schema 2 and binding manifest record decision dylan-2026-12-22T00:38Z; receipt
and both image digests remain unchanged. New binding SHA-256:
c86a8342418dc2c7473b64749f916afbc3e9b76f225a50207c291b9453847fb1.

Capacity now includes the shared proxy explicitly: 8 existing + 2 runners + 0.5
proxy + 1.5 daemon reserve = 12 CPU. Memory is 32,715,571,200 existing + 4 GiB
runners + 256 MiB proxy + 4 GiB reserve = 41,573,941,248 <= 42,061,246,464 bytes.
Read-only preflight at 00:44:16Z found the same 28 running incumbents and returned
CAPACITY_ONLY_PASS / BLOCKED_DEPENDENCY / activation OFF. No container limits,
settings or live resources were changed. Four slots require a new decision.

Shared lifecycle requires exact pair IDs, generation, ownership/operator release
receipts, restricted group, job attribution and explicit peer-boundary acceptance.
Durable acquisition intent precedes reference acquisition; membership/refcount
readback precedes polling; runner/container cleanup precedes reference release.
No shared network/proxy deletion is exposed; any mismatch or ambiguous operation
quarantines refill. The extended journal fields reject old records for external
reconciliation. Legacy per-job fixture behavior remains but is not the standing
candidate. The CLI remains read-only; actual trusted receipt validation and live
Docker/GitHub adapters are not enabled by fixture tests.

The pending PR1903 adapter/trusted receipt, fresh new-head audit, operator release
and live qualification remain gates; the earlier GO applies only to 5357221f.
The window is extended to 13:45Z fresh-task cutoff / 14:00Z hard stop December 22.
No heavy fixture test is rerun here; prior B2 receipts below are historical.
Focused verification: 67 tests run, 66 passed and one Windows real-symlink test
skipped; deterministic link refusal executes. New cases cover two shared leases,
reference release ordering, fork/unknown-source refusal, ownership/receipt drift,
duplicate attribution, membership/refcount mismatch, acquisition/release ambiguity,
timeout, restart quarantine and four-slot refusal. Scoped lint, policy and diff
checks passed. Two unchanged legacy test files retain import-order lint findings.
At 00:46:05Z publication was blocked: 20 running + 4 queued + expected 15 = 39,
and old-head branch CI/Integration runs were active. No push, labels, auto-merge
or merge action was taken; new-head independent review is requested separately.

---

# B1 guarded infrastructure and capacity continuation

Task `task_cbf9431e9246`, dispatch `ctx_a268c7cd2ba0`, 2026-12-22 UTC.
Base `18089cf5defcfce72183eac507e7a886337784bb`; branch
`MulattoTech/b1-pool-live-launcher`. Coordinator decision
`msg_4f0d378900f7` narrows implementation to independent input binding and
guarded infrastructure pending the network decision. No live adapter activation,
network/proxy creation, JIT registration, runner start or workflow dispatch.

## Delivered and verified

- Read-only launcher dry-run/preflight; immutable image metadata readback;
  qualified recipe/evidence comparison; reviewed input-qualification injection
  boundary that fails closed when unavailable; exact bounded runner create plan.
- Exclusive journal ownership, atomic/flushed records, strict lease-only schema,
  interrupted-write/corruption quarantine and refusal to steal abandoned locks.
  Windows directory metadata power-loss durability is not qualified.
- Candidate artifact pins derived from PR #1899's merged receipt and the proxy
  owner's sanitized receipt copied byte-for-byte onto this branch. Binding-only hash is explicitly distinct
  from a qualified combined pool contract. Broader PR #1903 input qualification
  is BLOCKED_DEPENDENCY, with no import/copy from that open branch.
- Design proposal in `NETWORK_OWNERSHIP_PROPOSAL.md` compares shared leases and
  separately qualified per-job topology, including peer isolation and proxy cost.

## Approved incumbent capacity change

At 00:05:35 UTC, applied only `docker update --cpus --memory --memory-swap`
by exact inspected ID to 28 existing containers. No stop/delete/restart/recreate,
Docker/VM/daemon setting change or unrelated process termination occurred.
Inventories/labels identified persistent services, no active test fixtures.
Gitea runner process inventory showed its idle daemon stack, no job subprocess.
Multiple CPU/RSS samples informed caps: saved first-sample stats show 41–42%
of one CPU on two Micro workers, which received 0.6 CPU ceilings; bounded service memory
ceilings were preserved except two low-usage services (roughly 52/74 MiB RSS)
reduced from 2 GiB to 1 GiB. Formerly unbounded memory received 512 MiB or 1 GiB
ceilings, including 1 GiB for Grafana at approximately 458 MiB and Sprout at
approximately 205 MiB. These samples are not a future peak-load guarantee.

| Evidence | Before | After |
| --- | --- | --- |
| Running containers | 28 | 28 |
| Sum configured CPU ceilings | 25.45, plus unbounded incumbents | 8.0, all bounded |
| Sum configured memory ceilings | 29,494,345,728 B, plus unbounded incumbents | 32,715,571,200 B, all bounded |
| Reserve plus incumbents CPU | 27.45 | 10.0 |
| Reserve plus incumbents memory | 33,789,313,024 B | 37,010,538,496 B |
| Add two pool slots | 2 CPU / 4,294,967,296 B | same |
| VM allocation | 12 CPU / 42,061,246,464 B | unchanged |
| Capacity result | BLOCKED_ENVIRONMENT | CAPACITY_ONLY_PASS |

All exact IDs, StartedAt timestamps and RestartCount values were unchanged;
all previously healthy containers remained healthy in immediate and delayed
inspection. Containers without healthchecks were running; full service user
flows were NOT_RUN. Seven pre-existing worker RestartCount=1 values were preserved, not introduced
by the update. `--memory-swap` was normalized equal to the explicit memory limit
on all 28 incumbents (no additional swap allowance). Live container limits are not persisted into Compose
files and can revert upon a later recreation; admission must always remeasure.

Private receipts (never staged):
`%TEMP%/mjobs-b1-capacity-task_cbf9431e9246/` contains before/after/delayed raw
inspect JSON, before/second/after stats, proposed/applied caps by exact ID,
update log, capacity summary and pinned preflight JSON. Raw inspect may contain
service environment secrets and must remain local. Restoring prior limits is a
separate operator action using those receipts; no rollback ran.

`admission.py preflight` remains exit 2 by design: CAPACITY_ONLY_PASS,
BLOCKED_DEPENDENCY, activation OFF, image/proxy/binding PINNED_NOT_VERIFIED.
`launcher.py preflight` separately reports artifact_binding MATCH,
image_readback MATCH, input_qualification BLOCKED_DEPENDENCY, activation HOLD.
The two-slot CPU budget does not include a new proxy; activation needs additional
reviewed allocation for that proxy and cannot infer four-slot headroom.

## Verification and remaining gates

Windows Python 3.12 environment `H:/DEV/MJobs/.venv/Scripts/python.exe`:

- `-m unittest discover -s infra/local-runner/pool -p 'test_*.py' -q`:
  45 passed, including absent input adapter, recipe/binding drift, image contract
  mutation, exact runtime flags, exclusive journals and recovery quarantine.
- `-m ruff check` on launcher/journal/test_launcher: PASS after import ordering
  and explicit exception-type fixes; initial five lint findings were corrected.
- `-m tools.dev.prepush --integration`: PASS, 18.1 seconds; repository policy,
  secret scan (zero findings), diff check. Automatic Python/web target selection
  SKIP; the pool's 45 tests ran explicitly. B2 PostgreSQL/Redis fixture
  `mjobs-prepush-e962b560c896`: 16 passed plus 18 subtests in 5.44 seconds;
  disposal confirmed. Fixture required 1.5 CPU / 768 MiB; it fitted with the
  2 CPU / 4 GiB reserve because no B1 runner or proxy was active.

The final documentation/lint edits do not change B2 integration code, targets,
dependencies or fixture inputs. Pool tests reran after executable lint edits.
Full application regression, live JIT/job/cleanup, all network isolation probes,
trusted input receipt and fresh independent DeepSeek exact-head review remain
NOT_RUN. No readiness or full live-launcher completion is claimed.

Publish only after fresh hosted running+queued+15 <25 admission. No manual merge,
auto-merge, settings, secrets, rulesets or routing change is authorized here.
Coordinator receives exact commit and publication/audit status through worker_done.
Work completed before the 03:45Z stop/04:00Z hard cutoff.

## Independent audit remediation — task_a8b3150a0ca4

The initial audit of 2967a5a62 returned HOLD. This follow-up embeds the exact
sanitized proxy receipt from 3e01c7013e6f8f6cefe2914120d4164353a84230, SHA-256
5349fc8255077916fc99e6e16528ed3108e9c90023521c03ee18ed90187493f8. No upstream
proxy branch publication or merge is implied. The copied receipt is sanitized
with local paths replaced by placeholders; no credential fields or secret values
were introduced. Source evidence remains historical, not a new live qualification.

Candidate binding SHA-256 is
5fe70508c19b0bf35baf00739e362f8af5a21ce9c1962a8184a57bd6db2ee3a9. Runner and proxy
image IDs are unchanged. Checkout receipt/recipe hashes now suffice without local
Git objects, including exported and shallow merged trees. Proxy status, exact
qualification scope/shared-only hold, config digest, binary hash and CIDRs are
validated separately from operator design fields. The broader PR1903 adapter
is unchanged and unavailable; activation remains HOLD.

Quarantined journal recovery revokes in-process ownership and blocks subsequent
save/recovery while retaining the lock for external reconciliation. Added tests
cover export reproducibility, missing evidence, mutated proxy qualification,
preflight readback failure, quarantine write denial, wrong filenames and links.
Real symlink creation is denied on this Windows host: that test is SKIP; a
separate deterministic link-detection rejection test executes on every host.
Focused follow-up suite: 53 tests run, 52 passed and one real-symlink test skipped.
Ruff and repository policy passed; read-only launcher preflight reported artifact
binding MATCH and image readback MATCH, with input qualification still blocked.

The 18.1-second prepush integration run (16 tests + 18 subtests) above is
historical evidence, not rerun by the independent audit or this remediation.
No fixture/container/network was created in this follow-up. Tests, lint, policy,
secret scan, diff and provenance are rerun for the new head and reported in the
coordinator handoff. Publication remains blocked by the stated hosted budget and
audit HOLD; fresh exact-head independent review is required.
