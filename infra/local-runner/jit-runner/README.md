# Ephemeral GitHub Actions JIT runner image contract (Orca item 68)

Status: **LOCAL CONTRACTS BUILT AND QUALIFIED — LIVE JIT REGISTRATION AND
JOB EXECUTION NOT_MEASURED**. This is a separate image from the exact-main
workload container; it contains and runs the standard `actions/runner`
listener for one ephemeral GitHub Actions job.

Authoritative B1 decision (coordinator message `msg_1765b978ca98`,
2026-12-21): the existing `mjobs-main-integration:e39331a` image is
workload-only/writable and rejected for the B1 read-only runtime; **this
dedicated read-only-rootfs/tmpfs JIT runner image is B1's dependency once
audited and merged**. Existing-image read-only verification and gaps are in
`docs/evidence/2026-12-21-existing-e39331a-jit-entrypoint-verification/`.

## Exact artifact

| Field | Value |
| --- | --- |
| Local tag | `mjobs-jit-runner:offline-b1-pilot-proxy-20261223` (pass with `--image`; `DEFAULT_TAG` in `qualify.py` matches this tag) |
| Image ID / RepoDigest to pin | `sha256:65dcf04e74c75572720bd4bba150510adac14bb47571e608b3faf02e370a847d` (offline receipt `docs/evidence/2026-12-23-b1-jit-image-caa4be098/RECEIPT.json`; full receipt `H:\DEV\MJobs-campaign\receipts\b1-runner-image-caa4be098-20261223T1343Z\`, 68 PASS / 0 FAIL / 1 NOT_MEASURED; live registration and job execution NOT_MEASURED). Supersedes `sha256:c4afc945…` (d34161e35 image, whose qualifier probed the old proxy alias), `sha256:c45de3f8…` (ef1b9e234 image, whose `job_started.py` bytes differ) and `sha256:b6b4cf9a…`. |
| RepoDigest reference | `mjobs-jit-runner@sha256:65dcf04e74c75572720bd4bba150510adac14bb47571e608b3faf02e370a847d` |
| Entrypoint | `["/usr/bin/python3.12", "-I", "-B", "/opt/mjobs/jit/entrypoint.py"]` |
| User / group | `1001:1001` (`runner`) |
| Size / layers / platform | 1,802,786,476 bytes / 20 / linux/amd64 |
| Created (UTC) | `2026-12-23T13:31:12.240095801Z` |
| Pinned base | `mjobs-ci-runner@sha256:df6d78b6dccd153c131219803ab8e9ef8db4fee46711d3ddc3f7a46e3ce85481` (Ubuntu 24.04 base digest, Python 3.12.3 + hash-locked `/opt/mjobs/venv`, Node v24.24.0 + npm 11.21.3, actions/runner 2.339.1) |
| `Runner.Listener` SHA-256 | `73b6a2795e74e051cd8e4956c742fd820012eff7d3253d4fa1a459f4d2653335` |
| `entrypoint.py` / `jit_config.py` SHA-256 | `7a0c2cb32a1c60c3c597f12db3e2c696f1bec3bf611cc353d3f767c4c711b66b` / `301133790b8f1c1945eafeba7ff013d944f181c643f0baf75688260c0f59a023` |

No registry push or successful image pull, live registration, workflow
dispatch, host mount, Docker socket or host setting change was performed.
`docker build --pull=false` with BuildKit may still resolve `FROM` metadata
against the local Docker Hub reference path (the build log contains registry
metadata/auth lines), so the pinned base `mjobs-ci-runner@sha256:df6d78b6…`
must already exist locally; no image was pushed. B1 must not build images; it
consumes the digest above (or a newly re-qualified digest).

## Required runtime invocation contract

```text
docker run --rm -i --pull=never \
  --read-only --network <per-job-internal-network> \
  --cap-drop ALL --security-opt no-new-privileges:true \
  --user 1001:1001 --pids-limit 512 \
  --cpus 1 --memory 2g --memory-swap 2g \
  --tmpfs /var/lib/mjobs-jit:rw,nosuid,nodev,exec,uid=1001,gid=1001,mode=0700,size=1024m \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,uid=1001,gid=1001,mode=0700,size=64m \
  --tmpfs /run:rw,nosuid,nodev,noexec,uid=1001,gid=1001,mode=0700,size=16m \
  [-e HTTPS_PROXY=http://b1-pilot-proxy:3128 \
   -e HTTP_PROXY=http://b1-pilot-proxy:3128 \
   -e https_proxy=http://b1-pilot-proxy:3128 \
   -e http_proxy=http://b1-pilot-proxy:3128 \
   -e NO_PROXY=localhost,127.0.0.1,::1 -e no_proxy=localhost,127.0.0.1,::1] \
  mjobs-jit-runner@sha256:65dcf04e74c75572720bd4bba150510adac14bb47571e608b3faf02e370a847d \
  < encoded_jit_config
```

- No bind mounts, named/anonymous volumes, `--volumes-from`, Docker socket,
  privileged mode, extra capabilities, published ports, host network or
  `--init` requirement. The three tmpfs mounts are mandatory: the entrypoint
  verifies `/var/lib/mjobs-jit` is a writable tmpfs and fails closed otherwise.
- `/var/lib/mjobs-jit` is the only writable runtime tree (runner copy `bin` is
  about 82 MiB plus work/toolcache). `/tmp` and `/run` are bounded tmpfs with
  `noexec`. Rootfs must be read-only. The entrypoint runs as uid/gid 1001 and
  refuses to run as root.
- Optional non-secret `MJOBS_JIT_RUNNER_TIMEOUT_SECONDS` (default 3600,
  accepted 5..3600) bounds the single listener invocation; on expiry the
  wrapper forwards SIGTERM, then kills after 10 s, cleans runtime files and
  exits 124. Launchers should set this to their job TTL, must close stdin to
  EOF (the wrapper reads stdin before starting the listener timeout clock),
  and should enforce an external container TTL/kill as defense in depth.
- Launcher-supplied proxy environment is inherited by the runner and job
  steps. Credentials in proxy URLs are not supported by the image contract.

## stdin-only JIT input

- The encoded `generate-jitconfig` value is read once from stdin (fd 0) only;
  TTY stdin, extra argv (including `--jitconfig`), `ACTIONS_RUNNER_INPUT_*`
  container environment variables, image files, logs and disk are forbidden
  or rejected. Never put the JIT config in docker `--env`, `--env-file`,
  command arguments, a mounted file or host logs.
- Input is strictly base64 JSON mapping only `.runner`, `.credentials` and
  optional `.credentials_rsaparams` to base64 JSON objects; `.runner` and
  `.credentials` are required, `.runner` must contain a non-empty `ServerUrl`,
  and any extra key (including path traversal or absolute paths) is rejected.
  Maximum input is 65,536 bytes; no whitespace or non-ASCII is accepted except
  surrounding whitespace on the outer token.
- Normalization forces `Ephemeral: true`, `DisableUpdate: true` and
  `WorkFolder: "_work"` in `.runner` so the job work tree stays under the
  tmpfs runner root. Other fields and credential content are preserved.
- The wrapper holds the normalized config in memory, passes it only as the
  exec'd child's initial `ACTIONS_RUNNER_INPUT_JITCONFIG` environment value
  (the standard actions/runner `jitconfig` env input), and drops its own copy
  before waiting. actions/runner `CommandSettings` masks the value as `***`
  and removes the variable from its process environment before executing a
  command; its diagnostic log records `Env arg 'jitconfig': '***'` and
  `Removing env var: 'ACTIONS_RUNNER_INPUT_JITCONFIG'`. Because Linux
  `/proc/<pid>/environ` exposes initial exec environment pages for the
  process lifetime, do not treat it as proof of removal; the runner removes
  the variable from the environment block inherited by job processes.
- The runner writes `.runner`, `.credentials` and `.credentials_rsaparams`
  only into the tmpfs runner root with mode 0600 and deletes them on normal
  exit; the wrapper cleans the whole runtime tree on any exit and the tmpfs
  disappears with the container. No credential is baked in the image.

Exit codes: `64` usage/TTY/argv/invalid timeout, `65` empty/oversized/invalid
JIT input, `67` runtime tmpfs contract or runner start failure, `68` root
refused, `69` `ACTIONS_RUNNER_INPUT_*` env injection refused, `124` wrapper
timeout; otherwise the single standard `Runner.Listener run` exit code is
propagated (for example `2` for a terminated runner error). Error messages are
fixed generic strings and never include input bytes or exception text.

## Runner lifecycle and toolchain

- `entrypoint.py` copies `/var/lib/mjobs-runner/runner/bin` (82 MiB) onto the
  tmpfs runner root, symlinks the read-only `externals` (Node 24.24.0), and
  invokes `/var/lib/mjobs-jit/runner/bin/Runner.Listener run` exactly once
  with cwd `/var/lib/mjobs-jit/runner`. The `run.sh` service retry loop is
  intentionally not used, so a failed connection does not become a
  long-lived daemon; the timeout bound enforces this.
- `.runner` JIT normalization forces `Ephemeral: true`; the standard runner
  downloads and runs one job, then exits and unregisters. Live single-job
  completion and cleanup against GitHub are NOT_MEASURED (no live
  registration/dispatch authorized); see operator fence below.
- Toolchain inside the image (from the pinned base): Ubuntu 24.04, Python
  3.12.3 + hash-locked `/opt/mjobs/venv` (pytest, ruff, mypy, sqlalchemy,
  fastapi, playwright Python package, etc.), Node v24.24.0 and npm 11.21.3,
  git, curl, ca-certificates, actions/runner 2.339.1. Node 24.24.0 is
  pre-seeded at runtime into the writable `RUNNER_TOOL_CACHE` at
  `toolcache/node/24.24.0/x64` with `.complete` and symlinked bin/lib/include/
  share to `/usr/local`, so pinned `actions/setup-node` finds a cache hit
  (`tc.find('node', '24', 'x64')`) without `nodejs.org` egress. Node cache hit
  in a live workflow is NOT_MEASURED.
- Browser dependencies: **none**. Playwright Chromium/Chrome, PostgreSQL
  server/client, and Redis are not installed. Browser/E2E, integration
  service-container and Docker-dependent workloads must remain hosted or wait
  for a separately qualified image; `integration.yml` `services:` containers
  cannot run without Docker socket, which is forbidden here. CI-fast shell
  workloads (`changes`, Python unit, web Vitest/build, repository policy) are
  the intended scope.
- Writable storage limits: `/var/lib/mjobs-jit` tmpfs 1024 MiB (1024m in the
  contract above; 1536m only with a 3 GiB memory slot), `/tmp` 64 MiB, `/run`
  16 MiB. Full `npm ci` + toolcache + checkout fits in the 1024 MiB budget for
  a single CI-fast job only if measured; job-disk peak is NOT_MEASURED.

## Resource sizing (MulattoTechBox 8 CPU / 15.62 GiB baseline)

Recommend conservative per-job **1 CPU / 2 GiB memory (swap same), 512 PIDs,
tmpfs 1024 MiB**; start with **2 slots = 2 CPU / 4 GiB**, maximum **4 slots =
4 CPU / 8 GiB** only after measured headroom. B1 capacity admission additionally
reserves 2 CPU / 4 GiB plus every running container's configured limits, so the
2-slot start envelope + reserve is 4 CPU / 8 GiB and the 4-slot max + reserve
is 6 CPU / 12 GiB, both inside the 8 CPU / 15.62 GiB baseline. If a measured
CI-fast web job needs 2 CPU / 3 GiB, restrict to at most 2 slots (4 CPU / 6
GiB) and re-run B1 preflight; **do not run four instances at 3 CPU / 4 GiB =
12 CPU / 16 GiB**, which exceeds the baseline VM allocation and headroom.
Measured startup baseline on 2026-12-21 was 118.5 MiB / 2 GiB cgroup memory and
11 PIDs (tmpfs persisted ~82 MiB binary copy); full job CPU/RSS peak is
NOT_MEASURED because no live job ran. Note the Docker Desktop daemon reported
12 CPU / 39.17 GiB after a transient restart during qualification, while the
required MulattoTechBox baseline and earlier runs were 8 CPU / 15.62 GiB;
sizing stays conservative for 8 CPU / 15.62 GiB and B1 preflight must always
measure live Docker allocation plus incumbent containers.

## Egress / isolation proxy contract (coordinate with ctx_d30d2353ae0e)

- The runner container must be attached only to a fresh per-job (or isolated
  workload) `--internal` Docker bridge with subnet `10.254.90.0/28`, with no
  host network, no published ports and no other containers except the
  qualified isolation proxy. The proxy image is owned/qualified by
  `ctx_d30d2353ae0e` (worktree
  `H:/DEV/MJobs-worktrees/dsh-proxy-image-qual`, evidence
  `docs/evidence/2026-12-21-mjobs-main-integration-proxy-image/`), local
  digest **`sha256:6bb2d7bd4c23c94b766555bdbec81a197fa1c0e936368ae288385c986d5908b3`**
  (`mjobs-main-integration-proxy@sha256:6bb2d7bd4c23c94b766555bdbec81a197fa1c0e936368ae288385c986d5908b3`).
  **Label: this is the separate main-integration workload-pair proxy, not the B1
  pilot proxy.** It refused artifact-storage hosts with `dns_too_many_answers`.
  B1 uses `sha256:b71e2460b4e3ac385822fe75345006898e74d8951d643b9a9783ebd1ba3b9d25`
  (`pilot_gates.PROXY_IMAGE`, runner alias `b1-pilot-proxy`), which fixed the DNS
  answer cap. The main-integration proxy is a shared workload-pair proxy (not per-job)
  in its qualified contract; B1 must keep per-job isolation/network lifecycle and
  attribution adapters until the coordinator approves any per-job variant. Do not
  reuse the historical pilot proxy `be569d48...` or old-CIDR proxy candidates.
- Proxy runtime: for B1, attach it to the internal runner network with alias
  `b1-pilot-proxy` (the runner's `runtime.PROXY` value), then connect it to a non-internal
  egress bridge `10.254.90.16/28`; no published port. Use its qualified
  runtime flags (`--read-only --cap-drop ALL --security-opt
  no-new-privileges:true --user 1002:1002 --cpus 0.5 --memory 256m
  --memory-swap 256m --pids-limit 256`). Verify its digest against the pin
  above in B1.
- Qualification already passed on 2026-12-21 with that exact proxy digest:
  runner container on internal-only `10.254.90.0/28` has no default route and
  cannot reach public IPs (`Network is unreachable`), gateway port 80 refuses,
  `host.docker.internal` does not resolve; through the proxy with only the
  four proxy env keys, `https://api.github.com/zen` returned 200 (the `/zen`
  endpoint returns a random quote; the committed `qualification.json` records
  the observed body) and `https://example.com/` was denied 403; launcher proxy
  env reaches the standard `Runner.Listener`. Proxy allowlist qualification
  itself is the owner's evidence, not duplicated here.
- Residual network items for B1/operator: the existing local Docker network
  `babytracker_default` occupies `172.31.0.0/16`, so the old proxy CIDR
  `172.31.240.0/24` could not be created; the qualified replacement uses
  `10.254.90.0/28` / `10.254.90.16/28`. Full host/LAN/metadata negative suite
  and DNS/IP enforcement remain B1 network qualification (not claimed here).
  Proxy policy allows `github.com`, `githubusercontent.com`,
  `blob.core.windows.net`, `registry.npmjs.org`, `pypi.org`,
  `files.pythonhosted.org` on 443; `nodejs.org` is not allowlisted, hence the
  image pre-seeds Node 24.24.0 toolcache. `actions/setup-python` downloads
  Python 3.12 from `github.com` (allowed) or can use the image venv.

## Live operator step and fence (NOT_MEASURED)

Live registration, workflow dispatch, runner start against GitHub, live
single-job execution, teardown and peak resource measurement were **not**
performed (no secrets/live registration allowed). Operator step after explicit
authorization and fresh exact-head review:

1. Create a fresh per-job internal network `10.254.90.0/28` and attach only
   the qualified proxy (alias `b1-pilot-proxy`) plus
   egress bridge `10.254.90.16/28`; confirm no other containers/ports.
2. Generate a single-use JIT config with a dedicated fine-grained PAT (do not
   use agent tokens in repo/PR/argv/logs) and pipe `encoded_jit_config`
   directly to `docker run -i` stdin using the invocation contract above with
   the exact image digest, `--rm`, and the intended per-job timeout.
3. Confirm one ephemeral job completes, the standard `Runner.Listener run`
   process exits and the container is removed; confirm GitHub runner
   registration is gone, no `.runner`/`.credentials*` remain, Docker
   inventory returns to pre-run, and record job wall/queue time and peak
   RSS/CPU/tmpfs use. Stop admissions if any credential appears in argv,
   environment or logs.

## Build and qualify locally

```powershell
# Run from the source checkout at caa4be09822583b5a6f6858a31d65e4afd80b50c.
# The image tag and proxy are passed explicitly; DEFAULT_TAG is not used.
# --evidence-dir keeps receipts outside the repository.
python infra\local-runner\jit-runner\qualify.py --build `
  --image mjobs-jit-runner:offline-b1-pilot-proxy-20261223 `
  --proxy-image sha256:b71e2460b4e3ac385822fe75345006898e74d8951d643b9a9783ebd1ba3b9d25 `
  --proxy-subnet 10.254.90.0/28 `
  --evidence-dir 'H:\DEV\MJobs-campaign\receipts\b1-runner-image-caa4be098-<UTC-stamp>'
python -m pytest -q tests/unit/test_jit_runner_image.py
```

Evidence is under
`docs/evidence/2026-12-21-jit-runner-image-qualification/` (README,
`qualification.json`, sanitized logs, hashes). The qualification script
creates only disposable labeled containers/networks, generates a fresh
test-only synthetic JIT fixture in memory, redacts it from all saved logs,
and verifies zero leftover containers/networks.
