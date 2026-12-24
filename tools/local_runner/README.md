# Local PR checks and hosted fallback

B3 composed with item6 keeps trusted-policy enforcement, exact-head audit gating,
dispatch admission and the bounded fallback controller in `ci.yml`,
`integration.yml` and `connected-acceptance.yml`; job IDs and check names,
including `CI / required`, are unchanged. No settings, approvals, secrets, pool
provisioning, merge actions or external submissions are changed.
After merging current main, job runner selection follows main's owner-decided
heartbeat routing: CI `python`/`web`/`repository` may use `mtl-local` and
integration `shard` may use `mtl-local-large` only for same-repository pull
requests while `needs.changes.outputs.local` is true; forks and merge groups
stay hosted. Enforcement uses item6 trusted-policy pinned to the PR or
merge-group base, with isolated candidate data; the availability heartbeat
runs the pinned `tools/ci/local_route.py` from `trusted-policy`, and
protected-main dispatch preflight validates the authoritative PR/base/head/GO
before selecting policy.

B1 owns `infra/local-runner/pool/` and ephemeral runner qualification.

## Guard matrix

| Case | Runner / behavior |
| --- | --- |
| Default, local heartbeat absent/false | Hosted `ubuntu-24.04` |
| Same-repository non-fork PR: CI light jobs (`python`/`web`/`repository`) / integration `shard` while the corresponding local heartbeat is true | `self-hosted,linux,x64,mtl-local` / `self-hosted,linux,x64,mtl-local-large` |
| Scope, policy, required aggregates and sibling gates | Always hosted with trusted base enforcement |
| `merge_group`, regardless of enable variables or PR origin | Hosted; controller refuses replacement |
| Fork PR, main push, schedule, normal manual dispatch | Hosted |
| `force_hosted=true` | Hosted; exact branch and source SHA inputs mandatory |
| CI `ready_for_review` | Does not cancel an in-progress CI validation; integration retains its existing PR cancellation semantics |
| Local job already started, assigned, or completed | No automatic replacement |
| Changed PR head/base/merge source, missing original source metadata | Refuse before cancellation |
| Cancellation pending, raced runner pickup, ambiguous dispatch | Stop; operator recovery required |

The fallback controller retains its historical `self-hosted,linux,x64,mjobs-local-pr`
target labels and is not wired to main's `mtl-local`/`mtl-local-large` labels;
it remains opt-in, disabled and fail-closed. Its controller switches are
`MJOBS_LOCAL_PR_FALLBACK_ENABLED` (writes also require `--apply`) and the
`local-pr-fallback-watch.yml` gate variable `MJOBS_LOCAL_PR_ENABLED`; this
change does **not** set either. Setting the fallback variable false disables
controller writes. The Python CLI without `--apply` is observe-only. Main's
heartbeat routing uses `MJOBS_PYTHON_RUNS_ON`, `MJOBS_INTEGRATION_RUNS_ON`,
`MJOBS_LOCAL_UNTIL` and `MJOBS_LOCAL_DOCKER_UNTIL`, maintained by the runner
host watchdog. A runner label is not
proof of ephemerality; workflow YAML cannot provision or prove ephemeral runners.
Outside-contributor approval must stay ON. There is no `pull_request_target`.
Merge groups can include maintainer-enqueued fork PRs, and their event payload
does not establish the origin of every constituent PR. A same-repository queue
branch is not a trust boundary: **all merge-group jobs stay hosted**, including
same-repository-only groups. Their existing triggers and required checks remain.

## Mixed-run refusal: fallback remains disabled

The composed hosted scope/policy/required jobs make the existing whole-run `unstarted()` predicate false, including when heavy jobs queue after scope completes. Automatic fallback is therefore NOT OPERATIONAL in this composition. Keep the fallback disabled and its qualification unset; main's heartbeat routing remains governed by its own watchdog and rollback controls. Do not ignore hosted jobs or replay a partially executed run. A future heavy-only protocol requires separate review; this composition preserves safe refusal.

## API contract and source identity

The trusted-main hosted watchdog is serialized (`cancel-in-progress: false`),
with `contents: read`, `actions: write` (includes read), `pull-requests: read`.
It uses only the existing job token. No PR source or PR artifact executes with
the controller token. Normal check jobs retain their existing read permissions.

1. `GET /repos/{owner}/{repo}/actions/runs?status=queued` and
   `/actions/runs/{id}/jobs`; collections are paginated, capped at 1,000 rows,
   and rejected rather than truncated at that cap. Only a `pull_request` first
   attempt of the two allowlisted workflows, with wholly unstarted local jobs,
   qualifies. Merge groups refuse before job lookup, cancellation or dispatch.
2. At least 180 seconds after run creation, resolve `/pulls/{number}` using the
   authoritative API, then `/git/ref/heads/{encoded-branch}`. A PR must
   be open, ready, same-repository, non-fork, and target main. Its merge commit
   `/git/commits/{merge-sha}` must have the original run's base/head parents.
   `run-name` captures the original `github.sha` as `local-pr-source:<sha>`;
   the current merge source must equal that original source exactly.
   `/contents/{workflow-path}?ref={sha}` must return matching workflow blob
   identities for the original merge source and dispatch branch head; otherwise
   the controller refuses to execute a different workflow definition.
3. Query `/actions/workflows/{workflow}/runs?event=workflow_dispatch&head_sha=...`.
   Any existing dispatch blocks another automatic attempt, including failed ones.
4. Re-read run, PR/ref and jobs. `POST /actions/runs/{id}/cancel` once. Poll
   read-only at most 30 seconds for `completed/cancelled`, then verify no job
   acquired a runner or started and all jobs are cancelled. Recheck source.
5. `POST /actions/workflows/{workflow}/dispatches` once, with the branch ref,
   `force_hosted=true`, `expected_sha` (branch head), and `expected_source_sha`
   (original PR merge tree), plus `trusted_base_sha`, `audit_go_head_sha`, and `pr_number`. The controller revalidates these against authoritative PR repository/base/head/GO data before cancellation and again after cancellation. Protected-main dispatch preflight also verifies the original merge source. A dispatch that races branch
   movement fails its first guard before checkout. Checkout binds the original
   source; PRs continue testing the merge tree. Fallback runs all heavy checks
   conservatively and the CI aggregate still requires sibling gates.

Existing CI and integration PR/ref concurrency groups and cancellation semantics
are preserved. Forced workflow dispatches use separate SHA-keyed fallback groups. The
single controller plus cancel-confirm/readback is the no-overlap protocol;
concurrency alone does not deduplicate sequential executions. A crash after
cancellation or an uncertain dispatch is **not** automatically retried. Cancelled
source runs are no longer candidates. Operators inspect the run and dispatch
history before recovery. Existing or partially executed jobs are never replayed
by this controller. This conservative boundary may require manual recovery when
only some jobs obtained local runners.

## Platform limits and qualification

[GitHub dispatch](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event)
accepts a branch or tag, not an atomic ref-plus-SHA compare-and-swap. Workflow
files must be available for dispatch (normally merged into the default branch).
The expected-head guard prevents shifted-head execution; it cannot make dispatch
atomic or guarantee a green result on the old SHA after branch deletion/movement.
Merge-queue runs are deliberately ineligible for local routing or automatic
fallback; no queue-branch dispatch or ref creation is attempted.

The scheduled interval is five minutes, with a three-minute age threshold;
GitHub scheduling delays mean this is **not a three-minute SLA**. Queued runs
whose initial scope job already started are deliberately excluded. Jobs lacking
trustworthy `started_at`, runner assignment, cancellation or merge-source data
must not be inferred safe from a dashboard.

Live measurements: **NOT_MEASURED**. After independent review and B1/B2
qualification, use one same-repository synthetic PR:
record source/ref/head, run/job IDs, queued timestamps, pickup timestamps, runner
IDs and single-job teardown; withhold local pickup for a second PR run, then record
cancel request/confirmation and hosted dispatch/start/completion. Confirm stable
required contexts and no overlapping execution. Negative controls: fork stays
hosted, all merge groups (including a maintainer-enqueued fork PR) stay hosted
with no controller cancellation/dispatch, moved/deleted branch refuses, missing
labels refuse, started-job race
never dispatches, both disable switches send future work hosted. Inspect hosted
versus self-hosted jobs separately for A1; local jobs do not consume its hosted
counts. Do not fabricate timing or enable this feature before those gates.

Local tests:

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -m pytest -q tests/unit/test_local_pr_fallback.py tests/unit/test_public_ci_tools.py tests/unit/test_final_ci_integrity.py
H:\DEV\MJobs\.venv\Scripts\python.exe -m tools.ci.check_repository
```

## Composed evidence boundary

See docs/maintainers/CI_COMPOSITION.md for workflow-definition trust prerequisites. Pinned scripts do not establish a protected workflow definition by themselves; activation remains held pending that platform qualification. Historical full B2 receipts for ff84393fe and 760c5bdb do not certify this composition or live main feb47545a. Full composed PG/Redis and hosted checks are NOT_RUN; fresh exact-head independent review is required. No variables, settings or secrets were changed.
