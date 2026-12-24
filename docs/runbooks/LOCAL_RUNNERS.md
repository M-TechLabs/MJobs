# Local CI runners (mtl-local)

Owner decisions 2026-12-23 and 2026-12-24: the CI Python, web and repository-policy jobs may run on
M-TechLabs organization runners on MulattoTechBox for pull request runs, the `CI / required`
aggregate may run on the light local runners for same-repository pull requests and fork-free merge
groups so a GitHub-hosted runner is not held while it waits for sibling checks, and the integration
shards may run on the local Docker runners for pull request, manual and merge-group runs.
Privileged Docker-capable ephemeral runners are approved. Fork pull requests never use them. A
merge group uses a local runner only when the merge queue is readable, the queue entry for the
group's own pull request has this run's merge commit as its `headCommit`, every pull request in
that commit range is same-repository, the base commit is on `main`, and the queue contains no fork
pull request. The Docker pool additionally requires that no older active merge-group integration
run both still holds a live merge queue entry and actually routed shards to a local runner;
otherwise it runs hosted. The other CI fast merge-group jobs stay hosted. Fork workflows from
outside contributors need approval before they run; do not approve one that asks for a local
runner.

## Routing

A job takes local labels only when all of these hold; anything else is GitHub-hosted:

- the event and repository guard written in its `runs-on`;
- its switch is exactly `mtl-local`;
- its heartbeat, an epoch time, is in the future and at most an hour ahead;
- for a merge group, the `changes` job read the active merge queue with the workflow token
  (`contents: read`, `pull-requests: read`, and `actions: read` for the integration run listing),
  found the pull request number from `GITHUB_REF` among the entries with `headCommit` equal to
  `GITHUB_SHA`, walked the `baseCommit` range to verify every included pull request is
  same-repository and the remaining base commit is on `main` via the compare API, and saw no fork
  pull request in the queue. The `CI / required` light route stops at that fork-free proof because
  the light pool's heartbeat already advertises capacity. For the integration Docker pool the
  `changes` job additionally listed merge-group integration runs created since the oldest live
  queue entry in one unfiltered, bounded paginated listing (rejecting incomplete, duplicate or
  malformed snapshots, and treating every non-completed status including `action_required` as
  active), confirmed no older active merge-group integration run both holds a live merge queue
  entry and routed shards to a local runner, and the shard is one of the first two
  (`matrix.shard` 0 or 1). Older completed, dead or GitHub-hosted runs do not block; an undecided
  or unreadable older run keeps every shard hosted. Any lookup, permission, pagination or shape
  failure keeps the local-eligible job hosted.

| Job | Label | Switch | Heartbeat |
|---|---|---|---|
| CI Python, web, repository policy | `mtl-local` | `MJOBS_PYTHON_RUNS_ON` | `MJOBS_LOCAL_UNTIL` |
| CI `required` aggregate (same-repo PR and fork-free merge group) | `mtl-local` | `MJOBS_PYTHON_RUNS_ON` | `MJOBS_LOCAL_UNTIL` |
| Integration shards | `mtl-local-large` | `MJOBS_INTEGRATION_RUNS_ON` | `MJOBS_LOCAL_DOCKER_UNTIL` |

The `changes` job checks switch and heartbeat (`tools/ci/local_route.py`).
`ops/local-runners/watchdog.ps1` writes each heartbeat 15 minutes ahead while its pool can take
jobs: the light pool needs one free runner, the Docker pool needs all of them free, so extra runs go
to GitHub instead of piling up. No secret is involved.

A queued job is treated as stuck only when its pool has no runner online.

A manual integration run is local only when dispatched from `main`; other branches and tags are hosted.

Only the two local integration shards per merge group take `mtl-local-large`; the other shards are
GitHub-hosted in the same run. The integration setup step and aggregate still run hosted; the
`CI / required` aggregate takes the light pool for same-repository PRs and fork-free merge groups,
and stays hosted for fork PRs and unverified merge groups. The single `CI / required` gate keeps
the same names, dependencies and pass conditions.

Only a merge group with no older active merge-group integration run that still holds a live merge
queue entry after routing local shards may route local shards; later merge groups route fully hosted
while such a run remains in the queue. A live queue entry whose older run is dead or ran hosted
does not block later groups. Together with the two-shard cap, at most one two-shard local wave can
run at a time (worst case about 35 minutes against the 120-minute merge-queue timeout), instead of
three concurrent groups piling up three waves (105 minutes).

## Runners

| Zoomies pool | Use | Docker |
|---|---|---|
| `zoomies-mtl-local` | light jobs | none |
| `zoomies-mtl-local-large` | jobs that need service containers | own privileged daemon per runner |

Runners are ephemeral, one job each, pool cache off. The host Docker socket is never mounted into a
runner. Sizes are host settings and are tuned there.

## Limits

- Jobs already queued keep the labels they were created with. The watchdog force-cancels and
  re-runs stuck runs, which then read the expired heartbeat. It retries five times and then logs the
  run ID to re-run by hand.
- With the watchdog or host down, nothing re-runs anything. Jobs queued before the heartbeat expired
  stay queued until someone re-runs the whole run (GitHub gives up after 24 hours).
- "Re-run failed jobs" reuses the earlier routing answer. Re-run all jobs to decide again.
- Jobs already queued with local labels cannot move to hosted without cancelling and re-running the
  whole run. Re-running a merge group may eject the pull request from the queue, so the watchdog's
  event scan excludes `merge_group` for both pools; a merge group whose local runners disappear
  keeps waiting until GitHub's queue timeout. Old merge refs run the workflow from their own merge
  commit, so routing changes apply only to groups built after the change reaches `main`.

## Start after a reboot

Docker Desktop must be running. Run `pwsh -File ops/local-runners/watchdog.ps1 -Install` once from
a checkout that stays in place. It sets both switches to `mtl-local`, and the scheduled
task then starts at each logon.

## Turn local runners off

`gh variable set MJOBS_PYTHON_RUNS_ON --repo M-TechLabs/MJobs --body hosted` (and the same for
`MJOBS_INTEGRATION_RUNS_ON`), then re-run any queued runs. The watchdog never changes them.
