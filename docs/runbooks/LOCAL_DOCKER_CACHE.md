# Local Docker cache (Stage 4)

Two local cache services keep Docker images and layers on this PC so the
`mtl-local` runner jobs do not fetch the same content from the internet on every
run. Owner approval: Dylan, 2026-12-23 14:16 CT (two always-running cache
containers, about 60 GB on D or E, size configurable for the later Unraid
homelab). The routing worker owns workflows, runner pools and the
Docker-in-Docker image; this runbook only supplies the cache services and their
addresses.

## Addresses for jobs on the runners' network

The two job-facing names resolve only on the existing Docker network
`mjobs-main-integration-runners` (change with `MJOBS_RUNNERS_NETWORK`); the
write door resolves only on the private `mjobs-local-cache-internal` network:

| Service | Address | Who uses it |
|---|---|---|
| Docker Hub mirror | `http://mjobs-docker-mirror:5000` (alias `docker-mirror`) | local Docker daemons as a registry mirror |
| Layer cache, read-only door | `http://mjobs-layer-cache:5000` (alias `layer-cache`) | all jobs: pulls and `--cache-from` only |
| Layer cache, write door | `http://mjobs-layer-cache-backend:5000` on private network `mjobs-local-cache-internal` | only the trusted one-shot `publish-main`/`preload` builder on this PC |

Nothing is published to a host port, LAN or the internet. The write door is not
attached to the runners' network, so a job cannot resolve or reach it even if it
changes its own Docker daemon settings.

### Docker-in-Docker daemon settings

The routing worker's Docker-in-Docker image already has `/etc/docker/daemon.json`
(currently the DNS entry for Docker Desktop). Add the cache entries there; do
not edit Docker Desktop's own daemon settings (no restart is needed):

```json
{
  "dns": ["192.168.65.7"],
  "registry-mirrors": ["http://mjobs-docker-mirror:5000"],
  "insecure-registries": [
    "mjobs-docker-mirror:5000",
    "mjobs-layer-cache:5000"
  ]
}
```

Keep any existing entries in that file. The two cache hosts are plain HTTP
inside the isolated runners' Docker network, hence `insecure-registries`;
`registry-mirrors` makes Docker Hub pulls (`postgres`, `redis`, `node`, `python`,
...) go through the mirror. For a registry build cache, jobs only read:

```text
--cache-from type=registry,ref=mjobs-layer-cache:5000/mjobs/app-buildcache:main
```

## Storage and size

Default root: `E:/MJobs/local-cache`, split into `mirror/` and `layers/`.
Default total budget: `MJOBS_CACHE_SIZE_GB=60` GiB (30 GiB mirror, 30 GiB
layers; override the split with `MJOBS_CACHE_MIRROR_SIZE_GB` and
`MJOBS_CACHE_LAYERS_SIZE_GB`). The budget is a capacity configuration: the
deployment helper refuses to create storage when the volume has less free space
than the budget, and `status` reports actual use against it. For an Unraid
homelab set `MJOBS_CACHE_ROOT=/mnt/user/mjobs-cache` and
`MJOBS_CACHE_SIZE_GB` to the share quota (the share quota or a volume size is
the hard cap); adjusting the variable later lets the cache grow without code
changes. Copy the settings in [cache.env.example](../../ops/local-cache/cache.env.example)
into the shell environment or a local env file.

Other configurable values (all optional): `MJOBS_RUNNERS_NETWORK`,
`MJOBS_CACHE_SUBNET` (default `172.16.250.0/24`),
`MJOBS_DOCKER_MIRROR_HOST`, `MJOBS_LAYER_CACHE_HOST`.

## What runs

`ops/local-cache/compose.yml` starts the two cache services (three containers
total: the mirror, the layer cache read-only door and its backend):

1. **Docker Hub mirror** (`mjobs-docker-mirror`): `registry:3` in pull-through
   proxy mode for `https://registry-1.docker.io`, storage in
   `<root>/mirror`, delete API and pushes disabled. It is attached only to the
   runners' network and publishes no host port.
2. **Layer cache** (`mjobs-layer-cache` plus its small backend
   `mjobs-layer-cache-backend`): a writable `registry:3` backend attached only
   to the private `mjobs-local-cache-internal` network with no published ports,
   fronted by an `nginx:alpine` read-only door attached to the runners' network.
   The door forwards only `GET`/`HEAD` and returns `403` for every write method.
   Delete is disabled.

Both registry images are pinned by digest. Container logs are rotated. Nothing
else is published: no LAN, internet or host-wide port binding is created.

## Operator commands (run on this PC, outside any runner)

```powershell
python -m tools.dev.local_cache deploy        # create root folders and start containers
python -m tools.dev.local_cache status --json # addresses, budgets and measured disk use
python -m tools.dev.local_cache preload       # pull MCR devcontainer base image into layer cache
python -m tools.dev.local_cache publish-main  # build clean main and write layers
```

`deploy` checks free space against the configured budget, creates the storage
folders, copies the cache config files to `<root>/config/` (so the running
containers do not depend on a git worktree) and runs
`docker compose -f ops/local-cache/compose.yml up -d`. It does not restart
Docker Desktop, touch other containers or change any host network setting. It
requires the runners' network to exist already (the runner pool owns it).

`preload` starts a temporary privileged `docker:27-dind` builder on the private
cache network (removed on exit), reads the base image from `.devcontainer/Dockerfile`
(`mcr.microsoft.com/devcontainers/python:1-3.12-bookworm`, which is not on
Docker Hub), pulls it, and pushes it to the layer cache as:

```text
mjobs-layer-cache:5000/mcr.microsoft.com/devcontainers/python:1-3.12-bookworm
```

A devcontainer job can pull the read-only reference (with
`insecure-registries` containing `mjobs-layer-cache:5000`) and tag it back to
`mcr.microsoft.com/devcontainers/python:1-3.12-bookworm` before building so the
base layer comes from local cache.

`publish-main` refuses to run when GitHub runner environment markers are set,
when the worktree is not on `main`, when it is dirty, or when `HEAD` differs
from `origin/main`. It mounts the clean `main` tree read-only into a temporary
privileged BuildKit container on the private cache network (removed on exit) and
writes the `mjobs/app:main` image and `mjobs/app-buildcache:main` BuildKit cache
to the write door. Jobs read them as `mjobs-layer-cache:5000/mjobs/app:main` and
`mjobs-layer-cache:5000/mjobs/app-buildcache:main`.

## Verification and rollback

- Mirror proof: start a fresh Docker-in-Docker container on the runners' network
  with the daemon settings above, pull an image once, disconnect the mirror from
  internet egress, then pull the same image in a fresh daemon. The second pull
  succeeds while a direct internet pull from the same daemon fails, and the
  mirror log shows no new upstream fetch.
- Read-only proof: `POST`, `PUT`, `PATCH` and `DELETE` to the layer cache
  read-only door return `403`; `docker push` through it fails while `docker pull`
  through it succeeds. From a runner container the backend hostname does not
  resolve and `host.docker.internal:5001` refuses the connection; no cache
  container publishes a host port.
- Rollback: remove the mirror and layer cache entries from the DinD
  `daemon.json`, and run
  `docker compose -f ops/local-cache/compose.yml down` (without `-v`; cached
  bytes on E: stay for rollback or a later restart). Jobs then pull from the
  internet as before. Restart the stack with `python -m tools.dev.local_cache deploy`.
