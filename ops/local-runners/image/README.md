# Local runner image

`Dockerfile` extends the pinned `ghcr.io/eyupio/zoomies-runner-full` image with the tools
MJobs Linux CI uses.

## Baked tools

- Python 3.12.16 and Node 24.24.0 in `/opt/hostedtoolcache` (already shipped by the pinned
  `zoomies-runner-full` digest; `Dockerfile` asserts both entries and their `.complete`
  markers so a base change cannot silently drop them).
- PowerShell (`pwsh`) and Google Chrome stable, matching hosted `ubuntu-24.04` jobs.
- Playwright 1.63.0 (locked in `requirements.txt`) and its Chromium/headless-shell/ffmpeg
  browsers under `/ms-playwright`, owned by `runner` so a version bump downloads into that
  runner's own writable layer if it differs.
- The npm global-install permission fix for the job user under `/usr/local`.

## Cache environment

The `zoomies-mtl-local` pool has its built-in pool cache enabled (`cache.enabled=true`,
`scope=pool`). Zoomies mounts that persistent cache at `/opt/zoomies-cache` in every
ephemeral runner; the image sets:

- `PIP_CACHE_DIR=/opt/zoomies-cache/pip`
- `npm_config_cache=/opt/zoomies-cache/npm`
- `PLAYWRIGHT_BROWSERS_PATH=/ms-playwright`

Playwright browsers are deliberately baked into the image instead of pointing at the shared
cache: concurrent installs into one shared browser folder can corrupt it, while the baked
copy is immutable per runner image and is reused without a download.

## Zoomies host-path mount options

Zoomies supports a per-pool `cache.source`:

- Empty `source` (current setting): a daemon-managed named volume, mounted at
  `/opt/zoomies-cache`. It persists across ephemeral runners and needs no host bind mount.
- An absolute host path: requires the path to be visible to the host Docker daemon through
  Zoomies' shared folder. In this controller deployment (`mjobs-runner-ops` Compose mounts
  only the `mjobs-runner-ops-zoomies` named volume at `/var/lib/zoomies` and no host
  `/var/lib/zoomies/shared` bind), using a host path needs a Compose bind mount at the same
  path inside the controller plus a Zoomies controller recreate. That controller recreate is
  not part of this image change; the daemon-managed pool volume satisfies the shared cache
  without it.

Both options expose the same `/opt/zoomies-cache` path to runners, so the image environment
above works unchanged if the pool is later switched to an explicit host path such as
`/var/lib/zoomies/shared/cache/pools`.

## Build and rollout

Build under a new local tag from the repository root after checking host load and free space:

```sh
docker build -t mtl-local-runner:ubuntu-2404-4 ops/local-runners/image
```

After review and merge, update the pool image setting and let new runners pick up the new
tag; existing runners drain normally and are not stopped or recreated.

## Baseline before rollout (2026-12-23 UTC)

Scoring / browser acceptance step times from completed CI runs before this image:

| Step | Local (run 51389898940, self-hosted `mtl-local`) | Hosted (run 51395240743, `ubuntu-24.04`) |
| --- | ---: | ---: |
| `actions/setup-python` | 10s | 5s |
| `actions/setup-node` | 7s | 4s |
| Install locked Python dependencies | 21s | 12s |
| Install Chromium (`playwright install --with-deps chromium`) | 86s | 31s |
| Install locked frontend dependencies | 7s | 2s |
| Build frontend | 9s | 2s |
| Execute scoring browser acceptance | 41s | 19s |
| Whole job | 200s | 89s |

In the local baseline, setup-python resolved Python 3.12.16 and setup-node resolved Node
24.24.0 from the tool cache; their remaining time was GitHub Actions cache restore.
In a throwaway container from `mtl-local-runner:ubuntu-2404-4`, `playwright install --with-deps
chromium` found all system dependencies and the three baked browsers and completed in 8-12s
without downloading browsers. A headless Chromium page load as uid 1001 (`runner`), global
npm write access, `pwsh`, and Chrome all succeeded. The Scoring job after rollout is not yet
measured; it is measured once the new tag is rolled out after merge.
