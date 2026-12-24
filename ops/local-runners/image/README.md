# Local runner image

`Dockerfile` extends the pinned `ghcr.io/eyupio/zoomies-runner-full` image with the tools
MJobs Linux CI uses. Every downloaded artifact is pinned to an exact version and verified
before use.

## Baked tools and verification

- Python 3.12.16 and Node 24.24.0 in `/opt/hostedtoolcache` (already shipped by the pinned
  `zoomies-runner-full` digest; `Dockerfile` asserts both entries and their `.complete`
  markers so a base change cannot silently drop them).
- PowerShell 7.7.1-1.deb (`SHA256 1ffa95b0...3b745da`) and Google Chrome stable
  159.0.8154.112-1 (`SHA256 41145cd1...e8cede84`), downloaded from their exact versioned
  package URLs and verified by SHA256 before `apt-get install`. Their Ubuntu and Microsoft
  dependencies come from signed repositories with apt authentication required via
  `/etc/apt/apt.conf.d/99require-signatures`; installed versions are asserted with
  `dpkg-query`.
- Playwright 1.63.0 (locked in `requirements.txt`) installed from PyPI with
  `--only-binary=:all: --require-hashes` from `requirements-playwright.txt`, pinning SHA256s
  for `playwright==1.63.0`, `greenlet==3.5.6`, `pyee==13.0.1` and
  `typing_extensions==4.16.0`.
- Playwright browsers pinned to the revisions that match Playwright 1.63.0: Chromium
  153.0.8010.12 / revision 1243 (`SHA256 8aac3501...c3fcfd5a`), headless shell revision
  1243 (`SHA256 a9da0288...4f7af9d1d`) and ffmpeg revision 1011
  (`SHA256 ebc74fc5...72ee61ccc`). The archives are downloaded, SHA256-verified and unpacked
  into `/ms-playwright`; a final `playwright install --with-deps chromium` runs with an
  unreachable download host so any unexpected browser download fails the build.
- The npm global-install permission fix for the job user under `/usr/local`.

## Playwright version bumps

The browsers are baked in, and local jobs skip `--with-deps`. After a Playwright version change,
update the pins in `Dockerfile` and `requirements-playwright.txt` and rebuild both image layers
before the pools run it. `~/.cache/ms-playwright` links to the baked browsers, because test workers
do not inherit `PLAYWRIGHT_BROWSERS_PATH`.

## Download caches

`Dockerfile.cache` adds a layer with the pip, npm and pinned GitHub action downloads, so local jobs
do not fetch them on every run. Build it from the repository root; inputs come from `origin/main`:

```sh
pwsh -File ops/local-runners/build-cache-image.ps1 -Base mtl-local-runner:ubuntu-2404-6 -Tag mtl-local-runner:ubuntu-2404-7
```

Rebuild after lock files or action pins change. A stale cache only means that file is downloaded.
Each runner is thrown away after one job, so a job cannot change what the next one reads.

## Shared cache and trust isolation

The image sets only `PLAYWRIGHT_BROWSERS_PATH=/ms-playwright` (immutable baked browsers).
It deliberately does **not** set `PIP_CACHE_DIR` or `npm_config_cache` to the Zoomies pool
volume: a pool cache mounted at `/opt/zoomies-cache` is writable by every job that runs in
that pool, so an untrusted `pull_request` job on this public repository could plant entries
that later `merge_group` or `main` jobs consume (pip cache has no hashes). Isolation has to
come from pool layout, not from an image environment variable.

The routing worker's PR #1971 adds two pools, `zoomies-mtl-local` (`mtl-local`, two small
runners) and `zoomies-mtl-local-large` (`mtl-local-large`, one 4 vCPU/8 GB runner with
Docker), and has the Zoomies pool cache **off** on both. Its response is that a separate
`pull_request` pool and trusted `merge_group`/`main` pool do not fit the current runner
capacity. Keeping the cache off is therefore the safe current setting; the image still
works unchanged (pip/npm use their normal per-job caches).

Options once capacity or routing allows:

1. **Separate trust pools (preferred):** add distinct PR labels/pools (for example
   `mtl-local-pr` and `mtl-local-pr-large`) routed for `github.event_name == 'pull_request'`,
   separate from the trusted `mtl-local`/`mtl-local-large` pools. Enable `cache` on each pool
   (Zoomies creates a distinct named cache volume per pool, e.g.
   `zoomies-cache-v2-pool-<pool-id>-...`) and set the shared cache variables in each pool's
   `env`: `PIP_CACHE_DIR=/opt/zoomies-cache/pip` and
   `npm_config_cache=/opt/zoomies-cache/npm`. Trusted and untrusted jobs then each get their
   own volume. The image already has writable `/opt/zoomies-cache/{pip,npm}` seeds and
   works unchanged.
2. **PR pool without cache:** route PR jobs to a separate pool with cache off and enable
   the pool cache only on the trusted `mtl-local`/`mtl-local-large` pools. PR jobs lose the
   host cache speed-up but cannot write trusted cache entries.
3. **Stay off:** keep cache off on the shared pools (current state) and rely on the existing
   GitHub Actions `setup-python`/`setup-node` caches, which already separate pull-request
   and default-branch cache scopes.

Zoomies' `cache.source` host-path option still needs a Compose bind mount of
`/var/lib/zoomies/shared` into the controller and a controller recreate, so it is not
required for per-pool volumes and was not applied.

## Build and rollout

Build under a new local tag from the repository root after checking host load and free space:

```sh
docker build -t mtl-local-runner:ubuntu-2404-5 ops/local-runners/image
```

After review and merge, update the pool image setting and let new runners pick up the new
tag; existing runners drain normally and are not stopped or recreated. Pool cache changes
wait for separate pool layout or trusted-only pools as above.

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
In a throwaway container from `mtl-local-runner:ubuntu-2404-5`,
`playwright install --with-deps chromium` found all system dependencies and the three baked
browsers and completed in 8-13s without downloading browsers (verified with an unreachable
download host). A headless Chromium page load as uid 1001 (`runner`), global npm write
access, `pwsh` 7.7.1 and Chrome 159.0.8154.112 all succeeded. The Scoring job after rollout
is not yet measured; it is measured once the new tag is rolled out after merge.
