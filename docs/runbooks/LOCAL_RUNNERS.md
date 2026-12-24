# Local CI runners (mtl-local)

Owner decisions 2026-12-23: the CI Python, web and repository-policy jobs may run on M-TechLabs
organization runners on MulattoTechBox for pull request runs, and the integration shards for pull
request, manual and merge-group runs. Privileged Docker-capable ephemeral runners are approved. Fork
pull requests never use them. A merge group uses the local Docker runners only when the merge queue
is readable, the queue entry for the group's own pull request has this run's merge commit as its
`headCommit`, every pull request in that commit range is same-repository, the base commit is on
`main`, the queue contains no fork pull request, and no older active merge-group integration run
both still holds a live merge queue entry and actually routed shards to a local runner; otherwise
it runs hosted. CI fast merge groups stay hosted. Fork workflows from outside contributors need
approval before they run; do not approve one that asks for a local runner.

## Routing

A job takes local labels only when all of these hold; anything else is GitHub-hosted:

- the event and repository guard written in its `runs-on`;
- its switch is exactly `mtl-local`;
- its heartbeat, an epoch time, is in the future and at most an hour ahead;
- for an integration merge group, the `changes` job read the active merge queue with the workflow
  token (`contents: read`, `pull-requests: read`, `actions: read`), found the pull request number
  from `GITHUB_REF` among the entries with `headCommit` equal to `GITHUB_SHA`, walked the
  `baseCommit` range to verify every included pull request is same-repository and the remaining
  base commit is on `main` via the compare API, saw no fork pull request in the queue, listed
  `ci.yml` merge-group runs created since the oldest live queue entry in one unfiltered, bounded
  paginated listing (rejecting incomplete, duplicate or malformed snapshots, and treating every
  non-completed status including `action_required` as active), confirmed no older active
  merge-group integration run both holds a live merge queue entry and routed shards to a local
  runner, and the shard is one of the first two (`matrix.shard` 0 or 1). Older completed, dead or
  GitHub-hosted runs do not block; an undecided or unreadable older run keeps every shard hosted.
  Integration shards are called by `ci.yml`, so their check names are caller-prefixed
  (`Integration worker / Integration / shard N`); the routing check matches that prefix.
  Any lookup, permission, pagination or shape failure keeps every shard hosted.

| Job | Label | Switch | Heartbeat |
|---|---|---|---|
| CI Python, web, repository policy | `mtl-local` | `MJOBS_PYTHON_RUNS_ON` | `MJOBS_LOCAL_UNTIL` |
| Integration shards | `mtl-local-large` | `MJOBS_INTEGRATION_RUNS_ON` | `MJOBS_LOCAL_DOCKER_UNTIL` |

The `changes` job checks switch and heartbeat (`tools/ci/local_route.py`).
`ops/local-runners/watchdog.ps1` writes each heartbeat 15 minutes ahead while its pool can take
jobs: the light pool needs one free runner, the Docker pool needs all three runners online and none
busy, so extra runs go to GitHub instead of piling up. No secret is involved.

The Docker pool is checked about every 20 seconds and returns after one free check once it was full,
so it is offered again soon after its runners go idle. Every other timing keeps its original clock:
the light pool is still checked every 60 seconds and needs three free checks after being full, both
pools still need two empty checks (60 seconds apart) before falling back when no runner is online,
the backlog check still runs every 3 minutes and the hold still lasts 30 minutes. In steady state
the watchdog uses about 440 GitHub API calls per hour (180 runner lookups, 240 variable reads and
about 20 heartbeat writes), well inside the 5,000/hour signed-in user limit; the extra calls over
the 60-second loop are the runner lookup and the Docker-pool heartbeat read. The light-pool
heartbeat is still read only every 60 seconds.

A queued job is treated as stuck only when its pool has no runner online.

A manual integration run is local only when dispatched from `main`; other branches and tags are hosted.

Only the two local integration shards per merge group take `mtl-local-large`; the other shards are
GitHub-hosted in the same run. The setup step and the aggregate still run hosted, so the single
`CI / required` gate keeps its exact name, now reading the called workers' needed results
explicitly instead of polling check runs from a runner. Sibling checks appear as
`<caller> / <called>` names.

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

The runner image may preinstall the locked Python and npm packages from `origin/main` (see
`ops/local-runners/image/README.md`). Routed jobs skip their install step when the checkout's lock
files and workflow action pins match that image manifest and its fingerprint, and otherwise run
the original install command. Builds take the driver, recipe, inputs and action pins from
`origin/main` only and refuse an existing tag; rebuilds use the next numeric image tag and keep
previous tags. An image built before merge from a pull request recipe is not current and must be
rebuilt from main after merge. Switching the pools to a new tag is a separate approved host
change, and the Zoomies pool cache stays off.

## Limits

- Jobs already queued keep the labels they were created with. The watchdog force-cancels and
  re-runs stuck runs, which then read the expired heartbeat. It retries five times and then logs the
  run ID to re-run by hand.
- With the watchdog or host down, nothing re-runs anything. Jobs queued before the heartbeat expired
  stay queued until someone re-runs the whole run (GitHub gives up after 24 hours).
- "Re-run failed jobs" reuses the earlier routing answer. Re-run all jobs to decide again.
- Jobs already queued with local labels cannot move to hosted without cancelling and re-running the
  whole run. For a merge group that may eject the pull request from the queue, so the watchdog's
  integration event scan excludes `merge_group`; a merge group whose local runners disappear keeps
  waiting until GitHub's queue timeout. Old merge refs run the workflow from their own merge commit,
  so routing changes apply only to groups built after the change reaches `main`.

## Start after a reboot

Docker Desktop must be running. Run `pwsh -File ops/local-runners/watchdog.ps1 -Install` once from
a checkout that stays in place. It sets both switches to `mtl-local`, and the scheduled
task then starts at each logon.

## Turn local runners off

`gh variable set MJOBS_PYTHON_RUNS_ON --repo M-TechLabs/MJobs --body hosted` (and the same for
`MJOBS_INTEGRATION_RUNS_ON`), then re-run any queued runs. The watchdog never changes them.
