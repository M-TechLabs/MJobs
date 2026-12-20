# MJobs Stage 1 local CPU runners (MulattoTechBox) — runbook

**Status: implementation files plus build-only validation. NO runners are registered, NO runner containers have been started, and NO Windows service / scheduled task / autostart / Docker or WSL settings were created or changed. Do not register a runner or start a runner/proxy container until Dylan gives an explicit yes.**

This directory implements Phase 3 Stage 1 (item 63): a hosted-canonical, local-optional advisory path for the CI-fast jobs only. Required `CI / required` and its `python`, `web`, `repository` jobs remain on hosted `ubuntu-24.04`.

**Advisory workflow is DEFERRED as a template:** the reviewed content lives at [`workflows/ci-local-advisory.yml.template`](workflows/ci-local-advisory.yml.template) and is **not** an active `.github/workflows/` file. Once restored it triggers **only** on `push` to `main`, `merge_group` and `workflow_dispatch` from `main`; it is **never pull_request, pull_request_target, workflow_call or any fork/PR-reachable event** (see [Public repository threat model](#public-repository-threat-model-and-self-hosted-safeguards)). On 2026-12-19 an earlier pull_request-triggered advisory run `50451668691` on PR #1783 queued against the unregistered `[self-hosted, mjobs-local]` runner; Dylan decided **Cancel run + defer workflow**, and MWorker cancelled only that advisory run (Actions queued=0/in_progress=0 at decision). On 2026-12-20 10:00 CT Dylan decided to **revive PR #1783 only with safeguards**: self-hosted jobs are restricted to `merge_group`/main-push/`workflow_dispatch`, and this PR enforces that by test and by `tools/ci/check_repository.py`. While deferred, no file under `.github/workflows/` targets `self-hosted`/`mjobs-local`, so no local jobs queue on PR #1783 or elsewhere before registration. After registration, restore the workflow in a separate small PR. Do not add its checks to rulesets, `CI / required`, sibling gates, or any aggregator.

The policy allow-list in `tools/ci/check_repository.py` is a **lint/reviewer aid, not a runtime security control**: a workflow file in a PR is PR-controlled code. The boundary is that no pull_request/fork job targets the self-hosted runner (checked by `check_repository` on hosted `CI / required`), GitHub's fork-PR approval policy `all_external_contributors`, and human/process review. The repository ruleset does **not** currently require approving reviews or code-owner review (see [live repository facts](#live-repository-facts-verified-2026-12-20)), so review of workflow changes is a process convention, not a ruleset-enforced control.

## Layout

| Path | Purpose |
|---|---|
| `workflows/ci-local-advisory.yml.template` | **DEFERRED template** for the non-required local advisory workflow; after registration, restore the workflow in a separate small PR by copying this template to `.github/workflows/ci-local-advisory.yml` only after explicit Dylan registration yes and runners are online. |
| `config/runner.json` | Stage 1 profiles, limits, watchdog values, network/proxy env. |
| `compose.yaml`, `compose.scale2.yaml` | Internal runner network, allow-list proxy, reference manual runner service; scale-to-2 override. |
| `image/Dockerfile`, `image/entrypoint.sh`, `image/normalize_jit.py` | Pinned Ubuntu 24.04 / Python 3.12 / Node 24.24.0 / actions-runner 2.339.1 image and stdin-JIT entrypoint. |
| `image/requirements.lock.txt`, `versions.lock` | Hash-pinned Python lock and dependency-drift/version manifest. |
| `proxy/Dockerfile`, `proxy/squid.conf`, `proxy/allowlist.py` | Allow-list Squid CONNECT gateway on the `--internal` runner network + normal bridge. |
| `keys/node-release-keyring.kbx.b64` | Pinned Node.js release-key keyring (public key material, not a secret). |
| `scripts/runner_supervisor.py` | Foreground supervisor: JIT launch, attach, watchdogs, cleanup, offline reconcile by prefix. |
| `scripts/Start-LocalRunner.ps1`, `scripts/Set-LocalRunnerPat.ps1` | Windows Credential Manager PAT storage and stdin handoff (no PAT in argv/logs). |
| `scripts/check_dependency_drift.py` | Fail-closed PR dependency hash check against baked `versions.lock` (baked at `/opt/mjobs/`). |
| `scripts/check_image_staleness.py`, `scripts/Invoke-ImageScan.ps1` | 25-day staleness alarm and Trivy/Grype HIGH/CRITICAL scan gate. |
| `scripts/build_runner_image.py`, `scripts/Build-LocalRunnerImage.ps1`, `image-build.example.json` | Builds the pinned image and writes build metadata (`built_at`, `digest`, `image`, `runner_version`, `manifest`) to `H:\MJobs-Local\runner\image-build.json`. |
| `scripts/test_egress_negative.py` | Probe-container negative egress test for host/LAN/Portainer-neighbour/raw-gateway denial and proxy allow-list/HTTPS controls, printing PASS/FAIL per check. |

## Deferred activation (after explicit Dylan registration yes and runners online)

The advisory workflow is intentionally inactive so GitHub cannot queue `[self-hosted, mjobs-local]` jobs before a runner exists (PR #1783 advisory run `50451668691` was cancelled for that reason; Actions showed queued=0/in_progress=0 after cancellation). Activation is a separate explicit step after registration; **after registration, restore the workflow in a separate small PR.**

1. Confirm Dylan's explicit **yes**, runners registered and online, and the pre-registration checklist complete:
   ```powershell
   gh api repos/M-TechLabs/MJobs/actions/runners --jq '{total_count, runners: [.runners[] | {id,name,status,busy,labels:[.labels[].name]}]}'
   ```
2. Restore the workflow in a separate small PR by copying the reviewed template into active workflows:
   ```powershell
   Copy-Item infra\local-runner\workflows\ci-local-advisory.yml.template .github\workflows\ci-local-advisory.yml
   ```
3. Checker/allow-list: `LOCAL_RUNNER_ALLOWLIST` in `tools/ci/check_repository.py` already keeps the three reviewed entries (`('ci-local-advisory.yml', 'local-python')`, `('ci-local-advisory.yml', 'local-web')`, `('ci-local-advisory.yml', 'local-repository')`) ready, so no checker or allow-list edit is needed when restoration uses those exact file and job ids. `check_local_runner_template` requires the `.template` to exist and any restored active copy to match it byte-for-byte; if the file/job ids or workflow content change, update the template, allow-list and tests together. Verify:
   ```powershell
   python -m tools.ci.check_repository
   python -m pytest -q tests/unit/test_local_runner.py tests/unit/test_local_runner_policy.py
   ```
4. Commit/push that separate small PR only after step 1, and confirm no local jobs queued before registration. While deferred, `python -m tools.ci.check_repository` PASSES with zero active workflows targeting `self-hosted` or `mjobs-local`.

## Stage 1 decisions implemented

- **Topology / rollout:** one ephemeral JIT runner by default at `--cpus=2` (profile `stage1_single`); measure desktop usability for ~24h before scaling; after explicit approval, scale to 2 × (`--cpus=3 --memory=4g --memory-swap=4g --pids-limit=2048 --shm-size=512m`, profile `stage1_dual` / `MJOBS_RUNNER_SLOTS=2` / `compose.scale2.yaml`). No `.wslconfig` or Docker Desktop setting change is required or made.
- **Runner auth (R2):** no reusable registration token. The supervisor calls `POST /repos/M-TechLabs/MJobs/actions/runners/generate-jitconfig` at each launch using a dedicated fine-grained PAT (repo `M-TechLabs/MJobs`, Administration read/write only, stored in Windows Credential Manager target `mjobs-local-runner-pat`; env/stdin are supported explicit alternatives). The single-use JIT config is passed to the attached `docker run -i` container on stdin, never host argv/env files/logs. Inside the container, the entrypoint normalizes `.runner` to `disableUpdate=true`/`ephemeral=true`, exports the single-use JIT config as `ACTIONS_RUNNER_INPUT_JITCONFIG` only to `exec ./run.sh`, and actions-runner's `Runner.Listener` reads, masks and removes that environment variable (`CommandSettings` clears `ACTIONS_RUNNER_INPUT_*`) before jobs run. The supervisor removes the JIT runner by ID and reconciles offline `mjobs-local-*` entries by prefix only; active names use the JIT-returned runner name, not only the requested container name.
- **Egress/LAN (R4):** `mjobs-runners-internal` is an `--internal` bridge with no external route; the allow-list Squid proxy is attached to it and to normal `mjobs-runners-egress` with no published ports. Runner/job env sets `HTTPS_PROXY`/`HTTP_PROXY` and `NO_PROXY=localhost,127.0.0.1,::1`. Squid denies link-local/RFC1918/loopback/host-gateway destinations after DNS resolution (`dst` ACLs, IPv4+IPv6) and allows CONNECT only to the listed GitHub/artifact/npm/PyPI domains on 443. Runtime verification is still required before go-live.
- **Negative egress test (addition 3):** `scripts/test_egress_negative.py` runs a short-lived, read-only, non-registered probe container on the internal network and requires direct host/LAN connection failures plus proxy denial of host/LAN/private/example targets while allow-listed GitHub/PyPI/npm CONNECT controls succeed; exact how-to-run is below. Current status: **NOT_RUN** (no probe container started before Dylan's explicit yes).
- **Hardening:** read-only rootfs, non-root UID/GID 1001, `--init` (Docker's tini PID1; entrypoint `exec`s `run.sh`), `--cap-drop=ALL`, `no-new-privileges:true`, default seccomp, no Docker socket, no privileged, no host bind mounts/H: mounts, per-launch labeled named volume at `/var/lib/mjobs-runner`, `HOME=/var/lib/mjobs-runner/home`, no repository secrets/environment/write permissions, no `actions/cache`, no published ports. Rootfs has baked dependencies; per-job writes live in the ephemeral volume and die with it.
- **Supply chain:** digest-pinned `ubuntu:24.04@sha256:b70dd…` base, Node 24.24.0 `SHASUMS256.txt` verified with detached `SHASUMS256.txt.sig` via pinned Node release keyring (fingerprint `5be8a3f6c8a5c01d106c0ad820b1a390b168d356`) plus tarball SHA-256, actions-runner v2.339.1 SHA-256 verified, `pip install --require-hashes`, auto-update disabled by JIT normalization, apt manifest baked to `/opt/mjobs/apt-manifest.txt` and combined `/opt/mjobs/manifest.txt`. Image scan/rebuild owner is **agents (MWorker/agents)**; Dylan approves changes.
- **Dependency drift (R8):** local Python and Repository advisory jobs run the baked `/opt/mjobs/check_dependency_drift.py --lock /opt/mjobs/versions.lock --root .` step before tests; any changed/new/missing `requirements*`, `.github/*requirements*`, `pyproject.toml`, or image lock hash fails closed. Text hashes are computed after normalizing CRLF/CR to LF, and explicit `eol=lf` `.gitattributes` entries cover the dependency txt/toml/lock files, so fresh Windows CRLF and Linux LF exports pass identically (tested for both).
- **Disk watchdog (R5):** supervisor polls workspace usage and Docker VM free space every 15s; workspace hard limit is 8 GiB (config range 8–10 GiB), VM free-space floor is 10 GiB (inside Docker VM via `df`/`du` in container, not only H:), host H: floor is 100 GiB. Exceeding workspace limit kills and removes container/volume/runner; prelaunch free-space measurement failures (unknown VM or H: value) fail closed and refuse launch; low VM/host space refuses launches, and low or unknown VM/host measurements during a run log `ALERT:` lines. A fixed-size backing store is listed as a future improvement.

## Safety constraints (do not bypass)

- **NO registration, runner container start, Windows service, scheduled task, autostart, or host Docker/WSL/Windows setting change until Dylan explicitly says yes.** All commands below are operator procedures; this implementation PR did not run them.
- No runner labels other than `mjobs-local`; the runner selector is exactly `[self-hosted, mjobs-local]`.
- Never run two supervisor instances at once; offline reconciliation and per-prefix cleanup assume one owner.
- Never run broad `docker system prune`/`image prune`/`volume prune`; clean only named `mjobs-local-*` containers, `mjobs-ws-*` volumes, and `mjobs-ci-runner:*` tags you created.
- Never approve a fork pull-request run that touches `.github/`, `tools/ci/`, `package*.json`, lockfiles, `requirements*`, or `pyproject.toml` (R1 operator rule).

## R1 fork approval and operator rule

- **Required repo setting:** fork-PR contributor approval is **`all_external_contributors`** (changed and read back 2026-12-19 from `first_time_contributors`; read back again 2026-12-20 during the safeguards revival, value unchanged). Verify read-only before any go-live:
  ```powershell
  gh api repos/M-TechLabs/MJobs/actions/permissions/fork-pr-contributor-approval
  # expect approval_policy == "all_external_contributors"
  ```
- **Operator rule:** never approve a fork PR workflow run touching `.github/`, `tools/ci/`, `package*.json`, lockfiles, `requirements*`, or `pyproject.toml`. Review workflow/tooling/lockfile diffs before any approval. When an unreviewed fork PR is pending approval, optionally stop the supervisor first (there is no autostart to disable).
- Same-repo branches remain PR-controlled code, which is why no pull_request job may target the self-hosted runner at all; the job `if:` guard (main-only refs) is hygiene on top of the trigger restriction, not the security boundary.

## Public repository threat model and self-hosted safeguards

`M-TechLabs/MJobs` is a **public repository**: anyone can fork it and open a pull request, and a workflow file or test in that PR is attacker-controlled code. A self-hosted runner executes jobs on Dylan's workstation (Docker Desktop VM), so the Dylan-approved 2026-12-20 10:00 CT revival of PR #1783 is conditional on these safeguards:

1. **Fork and pull_request jobs never schedule on the self-hosted runner.** Only workflows whose every trigger is `push` (exactly `branches: [main]`), `merge_group` or `workflow_dispatch` may name `self-hosted`/`mjobs-local`. There is **never pull_request, pull_request_target, pull_request_review(_comment), workflow_call (a reusable workflow a PR workflow could call), workflow_run, issue_comment, issues or schedule** on a self-hosted workflow. Fork PR code can therefore not cause a job to be created for the runner: no workflow triggered by a PR names the runner label, and a job that names no self-hosted label can only run on GitHub-hosted runners. Required `CI / required` and its `python`/`web`/`repository` jobs stay on hosted `ubuntu-24.04` for PRs.
2. **Fork-PR contributor approval is `all_external_contributors`.** Every workflow run from a first-time or other outside contributor needs maintainer approval. Verify read-only (do not change from this repo):
   ```powershell
   gh api repos/M-TechLabs/MJobs/actions/permissions/fork-pr-contributor-approval
   # expect {"approval_policy":"all_external_contributors"}
   ```
   Verified 2026-12-20. The operator rule in [R1](#r1-fork-approval-and-operator-rule) still applies to hosted fork runs.
3. **No secrets on self-hosted jobs.** `check_repository` rejects any `secrets` reference, `environment`, write permission, `container`/`services`, cache action or cache input on a local job; the workflow token is `contents: read`, checkout uses `persist-credentials: false`. The only credential is the supervisor's JIT config delivered on stdin to an attached `docker run -i`, never in a workflow.
4. **Ephemeral, minimal runner scope.** Single-use JIT runners (no reusable registration token), non-root read-only containers on an `--internal` network behind the allow-list egress proxy, no Docker socket, CPU/memory/disk/idle TTL limits, prefix-only cleanup (see R2-R9).
5. **Review path and required checks (as actually configured).** `.github/CODEOWNERS` lists `@MulattoTech` for `.github/workflows/**`, `tools/ci/**` and `infra/local-runner/**`, but the ruleset sets `require_code_owner_review=false` and `required_approving_review_count=0`, so CODEOWNERS is advisory and no approval is enforced by GitHub. What the ruleset does enforce on `main` is: pull request required, `CI / required` (hosted) required, review threads resolved, merge queue, no deletion/force-push, no bypass actors. The local advisory result is non-required and never acceptance evidence; no auto-merge from local results. Independent non-author review of workflow/runner changes remains a process rule (AGENTS.md / PR publication policy), not a GitHub-enforced one.
6. **Automated enforcement.** `python -m tools.ci.check_repository` and `tests/unit/test_local_runner_policy.py` fail the build if a self-hosted label (including via matrix/expression/reusable workflow) appears in a workflow or `*.template` with a pull_request/pull_request_target/workflow_call/other fork-reachable trigger, if a push trigger is not main-only, or if a job guard permits another event. This is a lint/reviewer aid, not a runtime security control: PR-controlled workflow edits are caught by this check running on hosted `CI / required` and by CODEOWNERS review, and reviewers must never approve a PR that relaxes `tools/ci/check_repository.py` or these tests together with a self-hosted label.

**Merge queue is live, so `merge_group` is an active trigger** (ruleset rule `merge_queue`, verified 2026-12-20). Once the workflow is restored, the effective local triggers are therefore `merge_group` (merge-queue commits, ref `refs/heads/gh-readonly-queue/main/*`), push to `main` and manual `workflow_dispatch` from `main`. Dylan's 2026-12-20 10:00 CT decision explicitly authorizes the self-hosted runner for exactly these events. **Residual risk:** a `merge_group` run executes the merged result of a queued PR *before* it lands on `main`. With approvals off, a PR that passes `CI / required` and is added to the queue by someone with merge permission can run its own workflow/test content on the runner; the controls are who may enqueue (write access), the process-level independent review before enqueue, the no-secrets/no-write/read-only-container/egress-proxy runner design, and that outside-contributor PRs need `all_external_contributors` approval before any hosted workflow runs. Do not register runners or restore the workflow until Dylan has accepted this residual risk or enabled ruleset review requirements (see activation gate below).

## Live repository facts (verified 2026-12-20)

Read-only `gh api` checks of `M-TechLabs/MJobs` (public, Organization-owned) on 2026-12-20. These are facts, not requirements this PR sets; this PR changes no repository setting, secret or ruleset.

| Control | Actual state |
|---|---|
| Fork-PR contributor approval (`actions/permissions/fork-pr-contributor-approval`) | `all_external_contributors` - enforced: every outside contributor's workflow run needs maintainer approval |
| Default workflow token permissions | `read`; `can_approve_pull_request_reviews=false` |
| Merge queue (ruleset `MJobs verified pull-request integration`, rule `merge_queue`) | **Live**: `merge_group` events fire (grouping `ALLGREEN`, merge method `MERGE`, up to 5 entries) |
| Required status check | `CI / required` (hosted); `strict_required_status_checks_policy=false` |
| Required approving reviews / code-owner review | **Off**: `required_approving_review_count=0`, `require_code_owner_review=false`, `require_last_push_approval=false` |
| Review thread resolution | Required |
| Dismiss stale reviews on push | On (moot while no approval is required) |
| Branch deletion / non-fast-forward on `main` (ruleset `MJobs main history safety`) | Blocked; no bypass actors on either ruleset |
| Self-hosted runners registered | 0 (none until Dylan's explicit yes) |

Consequences: outside-contributor approval is enforced at the Actions fork-approval layer, **not** by a required reviewer. Review of workflow/tooling/runner changes before they can reach the merge queue is a process rule only. Verification command set (read-only):

```powershell
gh api repos/M-TechLabs/MJobs/actions/permissions/fork-pr-contributor-approval
gh api repos/M-TechLabs/MJobs/rulesets
gh api repos/M-TechLabs/MJobs/rulesets/<id>
```

**Activation gate (before registering a runner or restoring the workflow):** re-read these facts; Dylan must explicitly accept the residual risk in the [merge_group note](#public-repository-threat-model-and-self-hosted-safeguards) above or first enable ruleset review requirements. Agents must not change these settings.

## R1-R9 status table (Stage 1 implementation evidence)

| Item | Control implemented | Current evidence / status |
|---|---|---|
| R1 | Fork-PR approval `all_external_contributors` plus operator rule in runbook | **DONE/READBACK PASS (read-only)**: `approval_policy=all_external_contributors`; operator rule above. |
| R2 | Single-use JIT configs only; dedicated fine-grained PAT via Windows Credential Manager (or explicit env/stdin); JIT on stdin then inside-container `ACTIONS_RUNNER_INPUT_JITCONFIG` to run.sh; JIT-returned runner name tracked; API cleanup; no reusable token | **IMPLEMENTED / unit tests PASS**; no registration/JIT API call made; live JIT smoke **NOT_RUN** pending Dylan's yes. |
| R3 | Deny-by-default exact `(workflow file, job id)` allow-list, exact parsed runs-on/guard, triggers/secrets/environment/permissions/cache/external-uses checks, bypass tests, CODEOWNERS, lint-aid disclaimer | **PASS (policy + unit tests)**; `check_repository` PASS; documented as lint/reviewer aid not runtime control. |
| R4 | Internal runner network + allow-list Squid proxy deny private/link-local/host-gateway after DNS, no published ports; port/tcp-2375 audit commands; negative egress test script probes host/gateway/127.0.0.1/LAN/Portainer-neighbour/raw gateway, non-allow-listed domains, and allow-listed HTTPS endpoints | **Proxy build + `squid -k parse` PASS**; static allow-list tests PASS; negative runtime test **NOT_RUN** (exact how-to-run below); host port/tcp-2375 audit **NOT_RUN** (read-only commands documented). |
| R5 | 15s workspace watchdog: 8 GiB hard limit kill+remove, 10 GiB Docker-VM free floor (in-container `df`), 100 GiB host floor (checked before launch and during runs), fail-closed unknown prelaunch measurements, `ALERT` logs, fixed-size backing store future note | **IMPLEMENTED / unit tests PASS**; live container watchdog **NOT_RUN**. |
| R6 | Exact job guard on every local job: `push`/`workflow_dispatch` only on `refs/heads/main`, `merge_group` only on `refs/heads/gh-readonly-queue/main/*`; no `pull_request` expression; workflow `on:` limited to `push: {branches: [main]}`, `merge_group`, `workflow_dispatch` | **PASS (workflow policy + bypass tests)**. |
| R7 | Non-required advisory workflow template (merge_group/main-push/workflow_dispatch only, never pull_request) (deferred outside `.github/workflows/` at `infra/local-runner/workflows/ci-local-advisory.yml.template`), name `Local CPU runner advisory`, trigger/hygiene restrictions, required CI untouched, unlisted pending check cannot block | **PASS (static + unit tests)**; template present, no active local-runner workflow, restoration/parity tested; not referenced by ruleset/CI-required/verified-review. Advisory run 50451668691 cancelled; workflow deferred until runners registered, then restore in a separate small PR. |
| R8 | Fail-closed dependency-drift step against baked `versions.lock`; CRLF/CR->LF stable hashing + explicit `.gitattributes` eol=lf entries; hash-locked Python install; LF/CRLF export tests | **PASS** static/drift tests and Docker build `pip install --require-hashes` + `pip check`; live local job **NOT_RUN**. |
| R9 | Non-root UID 1001, read-only rootfs, HOME on ephemeral volume, `--init`, PID1 entrypoint `exec run.sh`, idle/busy/startup TTLs, unique `mjobs-local-*` names, prefix-only offline reconcile | **IMPLEMENTED / unit tests + Dockerfile build PASS**; live container smoke **NOT_RUN**. |

Residual risks are accepted for **Stage 1 only**, conditional on R1-R9 being complete and independently verified (DeepSeek GO now, Claude final pre-registration security check later, Dylan explicit yes) before any runner registers. Claude remains out of item 63 implementation/tests until that final pre-registration check.

## Pre-registration checklist (all must be true; none are claimed by this PR)

- [ ] Dylan's explicit **yes** to register/start runners/containers.
- [ ] Fork approval confirmed `all_external_contributors`; R1 operator rule acknowledged.
- [ ] Independent DeepSeek GO now and Claude final pre-registration security review of the concrete compose/workflow/checker changes before merge/registration (Claude kept out of implementation/tests).
- [ ] Image built from `infra/local-runner/image/Dockerfile` with `image-build.json` metadata and scanned with Trivy or Grype; zero HIGH/CRITICAL (or documented accepted exception); image age <25 days; manifest recorded.
- [ ] Proxy built from `infra/local-runner/proxy/Dockerfile`; runtime smoke (including `test_egress_negative.py`) proves allowed GitHub/npm/PyPI egress and denial of `host.docker.internal`, `gateway.docker.internal`, raw private IPs, RFC1918/LAN/host gateway and all non-listed domains.
- [ ] Docker Desktop `tcp://localhost:2375` without TLS is verified OFF/absent; published port audit reviewed and accepted.
- [ ] Pre-registration host checks: Docker Desktop WSL2 engine, H: free >=100 GiB, Docker VM free >=10 GiB, no conflicting supervisor/runner.
- [ ] Disk watchdog smoke: workspace-in-container limit and VM-free-floor refusal verified; `--init`, PID1 `exec run.sh`, non-root UID 1001, read-only rootfs and HOME-on-volume verified.
- [ ] JIT flow smoke with mocked/real API confirms no PAT/JIT in argv/env files/logs and JIT runner cleanup works.
- [ ] Dependency drift step fails on a changed `requirements.txt` and passes on matching main.
- [ ] `CI / required` remains hosted and local advisory checks are absent from ruleset/sibling/verified-review lists.
- [ ] Advisory workflow remains deferred as `infra/local-runner/workflows/ci-local-advisory.yml.template` only; no `.github/workflows/ci-local-advisory.yml`, and no queued local jobs before registration.
- [ ] After registration, restore the workflow in a separate small PR (copy template to `.github/workflows/ci-local-advisory.yml`), run `python -m tools.ci.check_repository` PASS, and record activation.
- [ ] Explicit go-live decision recorded; rollback procedure reviewed.

## Build image, proxy, and networks (operator procedure; containers/registration still require Dylan's explicit yes)

Run from the repository root. The runner and proxy `docker build` commands were validated in this implementation as build-only checks (no container was started and no runner was registered); the `docker compose`, manifest-extraction, runner start, and registration commands have **not** been executed:

```powershell
# Build the pinned runner image and write image-build.json metadata. This starts
# no container and pushes nothing.
python infra\local-runner\scripts\build_runner_image.py --tag mjobs-ci-runner:local
# Windows PowerShell wrapper with the same behaviour:
# .\infra\local-runner\scripts\Build-LocalRunnerImage.ps1 -Tag mjobs-ci-runner:local
# Exact metadata path written by default:
#   H:\MJobs-Local\runner\image-build.json
# Schema/template: infra\local-runner\image-build.example.json

# Report image age from metadata: "runner image age: N days" or "not built yet".
python infra\local-runner\scripts\check_image_staleness.py --image mjobs-ci-runner:local

# Scan and fail on HIGH/CRITICAL findings; record the apt/pip manifest too.
.\infra\local-runner\scripts\Invoke-ImageScan.ps1 -Image mjobs-ci-runner:local
docker run --rm --pull=never --network none --read-only --cap-drop=ALL `
  --security-opt no-new-privileges:true --entrypoint /bin/cat `
  mjobs-ci-runner:local /opt/mjobs/manifest.txt > H:\MJobs-Local\runner\reports\manifest.txt

# Build/start only the proxy and networks first (compose has no published ports).
Set-Location infra\local-runner
docker compose build egress-proxy
docker compose up -d egress-proxy
```

The image bakes `/opt/mjobs/versions.lock`, `/opt/mjobs/check_dependency_drift.py`, `/opt/mjobs/manifest.txt` and `/opt/mjobs/apt-manifest.txt`. Rebuild when base/Node/runner/security updates or Python dependency files change; **cadence: monthly, at most 30 days; HIGH/CRITICAL advisory rebuild within 7 days**. Owner: **agents (MWorker/agents)**; Dylan approves changes. `build_runner_image.py` (and `Build-LocalRunnerImage.ps1`) records `built_at` (ISO UTC, defaulting to the image's own Created timestamp so `--no-build` metadata refreshes never reset image age), `digest` (RepoDigest when present, otherwise image content ID), `image`, `runner_version`, `manifest` (`/opt/mjobs/manifest.txt`), `manifest_details` (apt/pip/versions-lock paths and Node/Python versions), plus image/tag/Dockerfile/lock hashes so status can report "runner image age: N days / not built yet" and the daily alarm automation reads `H:\MJobs-Local\runner\image-build.json`. `check_image_staleness.py` verifies the metadata image name and digest against the local image ID/RepoDigest before reporting age: missing image reports `runner image age: not built yet (metadata present but local image missing)` and digest/name mismatch reports metadata mismatch instead of trusting stale metadata. **25-day staleness alarm plan:** run read-only
```powershell
python infra\local-runner\scripts\check_image_staleness.py --image mjobs-ci-runner:local
```
weekly or before use; it prints `runner image age: N days` or `runner image age: not built yet` and exits non-zero at >=25 days (hard limit 30 days). The coordinator owns the daily 25-day rebuild alarm Orca automation posting to coordination chat; creating a Windows scheduled task/autostart is explicitly not done here and requires separate Dylan approval.

## Start/stop the supervisor (manual foreground only)

Store the dedicated fine-grained PAT (Administration: read/write on `M-TechLabs/MJobs` only, no other repo permissions, short expiry) into Windows Credential Manager target `mjobs-local-runner-pat` using the secure prompt:

```powershell
.\infra\local-runner\scripts\Set-LocalRunnerPat.ps1
```

Never use the broad `gh` keyring token (`repo`/`workflow`/`gist`) for the supervisor. Rotation: store a new PAT with the same script before expiry; the supervisor reads it at next start. If a PAT is exposed, remove/replace the credential, stop the supervisor/containers, inspect runners/actions audit log, delete only unexpected `mjobs-local-*` runner IDs, and investigate before restarting.

### Rollout: default 1 runner first, scale only after ~24h measurement

Stage 1A default (compose base, config `stage1_single`, supervisor default): **one runner at `--cpus=2`**. Run it for at least **~24h** of normal desktop work while measuring desktop usability (interactive responsiveness, IDE/browser latency, WSL VM CPU/RAM pressure, `docker stats` peaks for the one runner) before considering scale-up. Only after ~24h evidence and explicit approval, use Stage 1B: two runners at `--cpus=3` each (`stage1_dual` / `compose.scale2.yaml`). Do not scale while desktop usability is degraded and do not change `.wslconfig` or Docker Desktop settings.

Start Stage 1A (foreground; default 1 runner, `--cpus=2`):

```powershell
.\infra\local-runner\scripts\Start-LocalRunner.ps1 -LogFile H:\MJobs-Local\runner\logs\launcher.log
```

Stage 1B scale to two runners (`--cpus=3` each; only after the ~24h usability measurement and approval; still no `.wslconfig` change):

```powershell
$env:MJOBS_RUNNER_SLOTS = '2'
.\infra\local-runner\scripts\Start-LocalRunner.ps1 -LogFile H:\MJobs-Local\runner\logs\launcher.log
# or: .\infra\local-runner\scripts\Start-LocalRunner.ps1 -Slots 2 -Profile stage1_dual
```

The supervisor refuses to start if the image is absent, `mjobs-runners-internal` is missing/not internal, or `mjobs-egress-proxy` is not running. It refuses new launches below VM/host free-space floors. Ctrl-C requests stop: no new launches, active containers stopped with 30s timeout, per-launch volumes removed, own JIT runner IDs deleted, offline `mjobs-local-*` entries reconciled by prefix. Verify read-only:

```powershell
gh api repos/M-TechLabs/MJobs/actions/runners --jq '{total_count, runners: [.runners[] | {id,name,status,busy,labels:[.labels[].name]}]}'
docker ps --filter label=mjobs.runner=1
docker volume ls -q --filter label=mjobs.runner=1
```

The launcher status log is `H:\MJobs-Local\runner\logs\launcher.log` (rotating max 10 MB × 3; status only; never PAT/JIT/job output). Container logs use Docker `local` driver 10 MB × 3; GitHub job logs/artifacts stay on GitHub (artifact retention 7 days; advisory workflow uploads no artifacts).

## Stop / update / remove / rollback

1. **Stop:** Ctrl-C in the supervisor; wait for cleanup. If wedged, inspect exact names first (`docker ps --filter label=mjobs.runner=1`) and `docker stop -t 30 <mjobs-local-...>`; then supervisor cleanup or `docker rm -f <mjobs-local-...>` only for verified local names. Remove only labeled `mjobs-ws-*` volumes after containers are gone. Reconcile offline runners via read-only listing + DELETE only IDs whose names start `mjobs-local-`.
2. **Update image:** build a new tagged image `mjobs-ci-runner:YYYYMMDD-<shortsha>`, scan, record manifest, stop supervisor, start supervisor with the new `-Image` tag; keep the previous tag for rollback; remove only the superseded `mjobs-ci-runner:<old>` tag.
3. **Remove fully:** stop supervisor/containers, remove labeled volumes, unregister any `mjobs-local-*` runner leftovers by exact ID, `docker image rm mjobs-ci-runner:<tag>`, `docker compose down` (only this project; proxy removal), `docker network rm mjobs-runners-internal mjobs-runners-egress` only when unused by this project. Never prune unrelated Docker resources.
4. **Rollback to hosted:** stop supervisor and containers; unregister leftover `mjobs-local-*` runners; cancel/re-run any queued advisory runs if desired. Required PR checks were never routed locally; confirm a PR shows hosted `CI / required` from hosted `python`/`web`/`repository`. No workflow revert is required for rollback of advisory runs; to remove or re-defer the advisory workflow, delete `.github/workflows/ci-local-advisory.yml` (the template stays at `infra/local-runner/workflows/ci-local-advisory.yml.template`) and commit normally.

## Disk watchdog, log redaction, and incident response

- Watchdog: every 15s the supervisor measures workspace usage (`docker exec <name> du -sk /var/lib/mjobs-runner`) and Docker VM free space (`docker exec <name> df -Pk /var/lib/mjobs-runner`); prelaunch VM free uses a read-only throwaway `df -P /` container. Workspace >8 GiB (configurable 8–10 GiB) → `docker kill` + remove + delete runner + `ALERT:` log. Free space below VM floor 10 GiB or H: floor 100 GiB → refuse launches and alert; low free during a run logs an `ALERT:` line. Fixed-size backing store (loop-mounted ext4 or xfs quota) is a future improvement requiring host-side change/review.
- Idle vs busy: status is polled from the Actions runners API; online idle runners recycle after 15 min (`--ephemeral` still waits for a job), busy runners max 25 min, and never-connected runners expire after 3 min startup timeout.
- Log redaction: entrypoint never uses `set -x`; JIT config arrives only on stdin and is normalized in memory; supervisor passes JIT only to container stdin; PAT arrives only from credential storage/env/stdin; error paths are generic/redacted and never include headers/bodies. No host job-output log is written; container logs are bounded as above.
- **Incident cleanup/unregister:** stop supervisor immediately; `docker ps --filter label=mjobs.runner=1` then remove only verified `mjobs-local-*` containers/labeled volumes; list `gh api repos/M-TechLabs/MJobs/actions/runners` and DELETE only unexpected `mjobs-local-*` IDs; review recent Actions runs/audit log; rotate the dedicated PAT if exposure is possible (never host gh auth in containers); rebuild image/proxy and purge any host artifacts after review; do not restart until Dylan/coordinator approves and root cause is fixed. Preserve sanitized evidence outside the repo.

## Egress proxy allow-list maintenance

- `proxy/squid.conf` is the runtime control; `proxy/allowlist.py` mirrors the intended policy for static tests. Current CONNECT allow-list (port 443 only; Squid leading-dot entries cover apex and subdomains): `.github.com` (github.com, api.github.com, codeload.github.com), `.githubusercontent.com` (actions/pipelines/results-receiver/objects/raw), `.blob.core.windows.net`, `registry.npmjs.org`, `pypi.org`, `files.pythonhosted.org`.
- Private/link-local/loopback/CGNAT/benchmark/multicast/reserved IPv4/IPv6 destinations are denied by `dst` ACLs (including Docker Desktop host gateway ranges); raw IPs and non-listed names hit `http_access deny all`. The proxy has no published host port; source is restricted to the internal subnet `172.30.240.0/24`.
- To change the allow-list: edit `squid.conf` and `allowlist.py`, add/update unit tests in `tests/unit/test_local_runner.py`, rebuild/restart only `egress-proxy` with Dylan's approval, then smoke-test allowed and denied domains from a temporary runner/network check. Never add private IPs, wildcards broader than a reviewed suffix, or host gateway names.

## Negative egress test (LAN/host denial)

**Current status: NOT_RUN** (no probe container was started before Dylan's explicit yes; the script and static tests are included). Once Dylan approves and the proxy/network are running, run from the repository root with an actual reachable LAN address from your host (read it with `Get-NetIPConfiguration`; e.g. the host LAN IPv4 and a port such as 445/80):

```powershell
# Prerequisites (operator, after explicit approval):
#   docker build -f infra/local-runner/image/Dockerfile -t mjobs-ci-runner:local .
#   cd infra\local-runner; docker compose build egress-proxy; docker compose up -d egress-proxy; cd ..\..
python infra\local-runner\scripts\test_egress_negative.py `
  --image mjobs-ci-runner:local `
  --lan-target 192.168.1.50:445 `
  --neighbour-target host.docker.internal:9000 `
  --evidence H:\MJobs-Local\runner\reports\egress-negative.json
```

The script starts one read-only, cap-dropped, non-root, non-registered probe container (`mjobs-egress-probe-*`, `--rm`) on `mjobs-runners-internal` with the same proxy env as the runner and asserts: direct TCP to `host.docker.internal`, `gateway.docker.internal`, Docker host gateway IP (ports 2375/9000/9443/445), `127.0.0.1`, link-local metadata, `--lan-target` and optional `--neighbour-target` (for example a host-published Portainer/neighbour service) fails; proxy CONNECT to host/gateway/raw-gateway/private/LAN/Portainer-neighbour/example/localhost targets is denied; proxy CONNECT to `api.github.com`, `pypi.org`, and `registry.npmjs.org` returns 200; and allow-listed HTTPS GETs (`https://api.github.com/zen`, `https://registry.npmjs.org/-/ping`) succeed through the proxy. It prints PASS/FAIL per check and optionally writes JSON evidence; it exits non-zero on any denial bypass or failed positive control and does **not** register or start a GitHub runner. The `--add-host host.docker.internal:127.0.0.1` / `gateway.docker.internal:127.0.0.1` entries are cosmetic defence-in-depth only; the real control is the `--internal` network (no external route) plus raw detected Docker host gateway IP, LAN/neighbour targets and proxy negatives. Expected result before go-live: **PASS**; record evidence path and result in the final pre-registration report. If it returns FAIL, do not register runners until the proxy/network is fixed.

## Port audit and `tcp://localhost:2375` verification (read-only commands; no host changes)

Run before go-live and record results (do not modify Docker/WSL/Windows settings without Dylan's approval):

```powershell
# Docker Desktop: Settings > General > "Expose daemon on tcp://localhost:2375 without TLS" must be OFF.
# Read-only absence checks:
Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object LocalPort -eq 2375
docker -H tcp://localhost:2375 version   # must fail; if it succeeds, stop and review with Dylan
Get-Content "$env:APPDATA\Docker\settings-store.json" | Select-String -Pattern '2375|ExposeDaemon|TLS' -SimpleMatch

# Published port inventory and listener review (no firewall/config changes):
docker ps --format '{{.Names}}\t{{.Ports}}'
Get-NetTCPConnection -State Listen | Sort-Object LocalPort | Select-Object LocalAddress,LocalPort,OwningProcess
docker network inspect mjobs-runners-internal --format '{{json .}}'
```

Review every published service reachable on LAN/loopback; the proxy is the runner's only intended egress path. Do not assume `host.docker.internal` alone is a boundary (the proxy/RFC1918 deny is the control).

## Policy checker and non-blocking guarantees

- `tools/ci/check_repository.py` is deny-by-default: every job's `runs-on` must be an exact fixed hosted label or an exact `(workflow file, job id)` allow-list entry. Independently of the allow-list, **any workflow or `infra/local-runner/workflows/*.template` that mentions `self-hosted`/`mjobs-local` anywhere in its jobs (runs-on, matrix, expressions) fails unless every trigger is `push` (exactly `branches: [main]`), `merge_group` or `workflow_dispatch`**; `pull_request`, `pull_request_target`, `pull_request_review*`, `workflow_call`, `workflow_run`, `issue_comment`, `issues`, `schedule` and every other event are rejected for self-hosted workflows. Allow-listed local jobs additionally require exact parsed `[self-hosted, mjobs-local]`, the exact main/merge-queue job guard, no external reusable `uses:` job calls (only `./`), no secrets/environment/write job permissions, no `container`/`services`, no cache actions/cache inputs, and a workflow name that is neither `CI - fast` nor in any `workflow_run.workflows` list. Hosted (GitHub-hosted label) workflows, including pull_request ones, are unaffected. This is a **lint/reviewer aid, not a runtime security control**.
- `.github/CODEOWNERS` lists `@MulattoTech` for `.github/workflows/**`, `tools/ci/**`, and `infra/local-runner/**`. This is advisory only while the ruleset has `require_code_owner_review=false`; it is not an enforced approval.
- The advisory workflow is deferred as `infra/local-runner/workflows/ci-local-advisory.yml.template` (not located in `.github/workflows/`, so it is not an active workflow). `tools/ci/check_repository.py` keeps the three reviewed `ci-local-advisory.yml` allow-list entries dormant/ready for activation, and `check_local_runner_template` requires the `.template` to exist and any restored active copy to match it byte-for-byte. Active workflows remain deny-by-default: no `.github/workflows/` file may target `self-hosted`/`mjobs-local` unless it is the exact allow-listed, fully validated local jobs, and none exist while deferred.
- Required checks are untouched: `ci.yml`'s `required` job needs only `python`, `web`, `repository`; all run on hosted `ubuntu-24.04`; `CI / required` remains the single ruleset-required status. `verified_review.cjs` checks only its listed five exact check names (`CI / required`, integration, Compose, dependency review, secret scan) and does not list the local advisory workflow/jobs. An unlisted pending local advisory check therefore cannot block the required check or the listed verification path; it can be left pending/cancelled and is never acceptance evidence.

## Residual risks and NOT_RUN / unverified items

Residual risks accepted only for the advisory stage after review:
1. Same-repo write access (Dylan/agents/bots with push) is code execution on the Docker Desktop VM once a workflow reaches the merge queue or `main`. A pull_request branch (same-repo or fork) cannot schedule a job on the runner, but because the ruleset requires **no approving review and no code-owner review**, a PR that passes hosted `CI / required` and is enqueued can execute its own merged workflow/test content on the runner via `merge_group`; process-level independent review is the only control before enqueue. Accepted only by Dylan's 2026-12-20 decision for Stage 1 and to be revisited (e.g. required review for `.github/workflows/**`, `tools/ci/**`, `infra/local-runner/**`) before the runner is registered.
2. Kernel/container escape is mitigated (non-root, cap-drop ALL, no socket, no-new-privileges, default seccomp) but not impossible; the WSL2 distro shares a VM with other Desktop containers and auto-mounted Windows drives. Dedicated VM/Enhanced Container Isolation is a later phase.
3. Egress/LAN risk remains non-zero until the proxy's CONNECT/DNS-private-denial behavior is smoke-tested; the internal network removes routing but the proxy is the enforcement point.
4. Resource/disk contention remains bounded-but-nonzero; workspace hard limit kills after exceedance, VM disk fill is not a fixed-size backing store.
5. GitHub platform limits: no self-hosted→hosted fallback; advisory checks can stay pending up to 24h; required path stays hosted.
6. actions-runner tarball is checksum-verified only (no release signature); apt packages are version-locked in the build manifest but not bit-reproducible. Node is checksum + GPG signature verified.
7. Advisory results are PR-controlled and never acceptance evidence.

**Validated / NOT_RUN in this implementation:**
- **PASS (build-only):** local `docker build` of the pinned runner image (Ubuntu 24.04 digest, hash-locked Python install + `pip check`, signed Node SHASUMS256 detached-signature GPG verification, Node 24.24.0, actions-runner v2.339.1 SHA-256 + `ldd` no-missing-library check, apt/pip manifest file creation), build metadata written to `H:\MJobs-Local\runner\image-build.json` (`built_at=2026-12-19T06:09:03.656907Z`, `digest=sha256:df6d78b6dccd153c131219803ab8e9ef8db4fee46711d3ddc3f7a46e3ce85481`, refreshed after the versions.lock/hash changes) by `build_runner_image.py`, status reported `runner image age: 0.0 days` after verifying the metadata digest against the local image, and local `docker build` of the proxy image with `squid -k parse` validating `squid.conf`. No runner/proxy container was started and no runner was registered.
- **NOT_RUN / unverified:** container start, Docker Compose proxy/network start, live `--init`/PID1, read-only rootfs volume copy-up ownership, HOME-on-volume, `/tmp` `noexec` compatibility with temp-script tests, npm cold-cache timing, memory/CPU peaks, disk watchdog inside Docker VM, negative egress runtime test (`test_egress_negative.py`; exact how-to-run above), proxy CONNECT/DNS denial runtime smoke, host port audit, `tcp://localhost:2375` absence, ~24h desktop usability measurement, and runner registration/JIT launch (no Dylan yes for containers/registration).
- **Trivy/Grype image scan is NOT_RUN** because neither scanner is installed and no host package install was authorized; `Invoke-ImageScan.ps1` fails HIGH/CRITICAL when the owner runs it. Production image scan/age/provenance checks remain required after Dylan's explicit yes and before go-live.
- **Advisory workflow deferred:** PR #1783 advisory run `50451668691` queued on the unregistered `[self-hosted, mjobs-local]` runner; MWorker cancelled only that advisory run (Actions queued=0/in_progress=0) and the workflow was moved to `infra/local-runner/workflows/ci-local-advisory.yml.template`. `check_repository` PASSES with no active `self-hosted`/`mjobs-local` workflow; after registration, restore the workflow in a separate small PR, and activation remains pending Dylan's explicit registration yes and runners online.
- The public Node.js release-signing fingerprint in `versions.lock` triggered a Gitleaks `generic-api-key` false positive on PR #1783; the field is renamed to `node_release_signer_public_id` at current HEAD to avoid the heuristic, while one exact commit/path/rule/line `.gitleaksignore` entry remains for the immutable historical commit `4c8378329` line 37 (public verification fingerprint from the pinned public keyring, not a credential; no broad suppression). Secret-scan rerun is pending after the fix commit is published.
- DeepSeek independent GO is **pending**; Claude's final pre-registration security check is deferred until the final pre-registration gate (Claude is kept out of implementation/tests per Dylan's instruction), and Dylan's explicit registration yes is **pending**.
