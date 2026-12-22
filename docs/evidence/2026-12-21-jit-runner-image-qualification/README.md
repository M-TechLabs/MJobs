# Separate ephemeral GitHub Actions JIT runner image qualification (Orca item 68)

Date: 2026-12-21 (UTC). Authority: Finish Line 1.0 worker (Dylan Dec 21
12:36 CT authority; item 68). Worker: Orca session
`orca_session_id:95592069-0d68-4205-9a05-a04c96373ea3`, task
`task_f7d0ac4dc33e`, dispatch `ctx_8a804a4c5b28`, model
`deepseek-account/deepseek-flash` effort `high`. Coordinator session:
`orca_session_id:36b5eca7-651b-4e65-b8dd-e1a90a34be15`. Worktree:
`H:\DEV\MJobs-worktrees\jit-runner-image-qual`, branch
`MulattoTech/jit-runner-image-qual`, base `e39331a111b43dd5dcf5d53ba44c9c5d1a62364e`.
All work was local Docker build/qualification only.

**Verdict: PASS_LOCAL_CONTRACTS (67 PASS / 0 FAIL / 1 NOT_MEASURED; 68 checks).
Live GitHub JIT registration, live job servicing, single-job completion
and full-job resource peak are NOT_MEASURED and remain fenced by the
operator step below.**

## Image artifact

| Field | Exact value |
| --- | --- |
| Tag | `mjobs-jit-runner:20261221-e39331a` |
| Image ID / RepoDigest (pin for B1) | `sha256:b6b4cf9a3a2f09d5e1a200e462571d1fe62ebb7c819ecfec5d99977bef71bccd` |
| RepoDigest reference | `mjobs-jit-runner@sha256:b6b4cf9a3a2f09d5e1a200e462571d1fe62ebb7c819ecfec5d99977bef71bccd` |
| Entrypoint | `["/usr/bin/python3.12", "-I", "-B", "/opt/mjobs/jit/entrypoint.py"]` |
| User / group | `1001:1001` (`runner`) |
| Size / layers / platform | 1,802,723,277 bytes / 18 / linux/amd64 |
| Created (UTC) | `2026-12-21T19:12:35.73384084Z` |
| Config volumes / exposed ports | none / none |
| Pinned base | `mjobs-ci-runner@sha256:df6d78b6dccd153c131219803ab8e9ef8db4fee46711d3ddc3f7a46e3ce85481` (Ubuntu 24.04 base, Python 3.12.3 hash-locked venv, Node v24.24.0/npm 11.21.3, actions/runner 2.339.1) |
| `Runner.Listener` SHA-256 | `73b6a2795e74e051cd8e4956c742fd820012eff7d3253d4fa1a459f4d2653335` |
| `entrypoint.py` SHA-256 | `7a0c2cb32a1c60c3c597f12db3e2c696f1bec3bf611cc353d3f767c4c711b66b` |
| `jit_config.py` SHA-256 | `301133790b8f1c1945eafeba7ff013d944f181c643f0baf75688260c0f59a023` |

Recipe/entrypoint/contract for B1:
`infra/local-runner/jit-runner/` (`Dockerfile`, `entrypoint.py`,
`jit_config.py`, `qualify.py`, `README.md`). This image is separate from the
exact-main workload container and includes/executes standard
`actions/runner`.

## What was executed (all local, disposable, no push/pull/registration)

```powershell
python infra\local-runner\jit-runner\qualify.py --build `
  --proxy-image 'mjobs-main-integration-proxy@sha256:6bb2d7bd4c23c94b766555bdbec81a197fa1c0e936368ae288385c986d5908b3' `
  --proxy-subnet 10.254.90.0/28
python -m pytest -q tests/unit/test_jit_runner_image.py
```

`qualification.json` is the machine-readable record of all 68 checks;
`logs/` contains sanitized build, image-content, permissions, running
inspection, qualification and cleanup logs. Synthetic JIT fixtures are
generated fresh in memory with a test-only RSA key and are redacted from all
saved logs; no real token or credential was used or written.

Build evidence: the dedicated image was actually built locally in this head (`docker_build_local` PASS in `qualification.json`; `logs/docker-build.log` is the real build log; current local Image ID/RepoDigest `sha256:b6b4cf9a3a2f09d5e1a200e462571d1fe62ebb7c819ecfec5d99977bef71bccd`; no image push or registry publication).

### Check results by category (qualification.json)

| Category | Checks | Result |
| --- | --- | --- |
| `build` | local `docker build --pull=false` from pinned local base in this head (real `docker-build.log`; `docker_build_local` check PASS; no push/registry) | PASS |
| `image_metadata` / `recipe_static` / `image_contents` | user/entrypoint/no volumes/no ports/no JIT env/pinned base/no legacy entrypoint/no baked runner config/no sudo/no credential patterns/pinned toolchain | PASS (all) |
| `isolation` / `permissions` | read-only rootfs, only 3 tmpfs mounts, cap-drop ALL, no-new-privileges, 1 CPU/2 GiB/512 PIDs, non-root 1001:1001, root writes denied, tmpfs writable, file modes 0555/0444/0700, tmpfs detection/cleanup, TTY reject 64 | PASS (all) |
| `stdin_contract` | force Ephemeral/DisableUpdate/WorkFolder `_work`; empty, whitespace, malformed base64, non-JSON, array, missing runner/credentials, traversal/absolute key, bad inner, missing ServerUrl, oversized (>65536), argv `--jitconfig`, env `ACTIONS_RUNNER_INPUT_*`, invalid timeout, root user, missing tmpfs; no secret leak | PASS (all 18) |
| `lifecycle` | bounded single listener timeout 124 (~6 s), runner exit code 2 propagated once, exactly one entrypoint + one `Runner.Listener run` (no `run.sh` retry daemon), wrapper env/cmdline clean, log records `Removing env var: 'ACTIONS_RUNNER_INPUT_JITCONFIG'` and `Env arg 'jitconfig': '***'`, no raw JIT token/credential marker in log/output, `.runner` settings in tmpfs, config files 0600, Node toolcache pre-seeded, container hardening, clean stop (0.3 s) | PASS (all) |
| `resource_sizing` | fits required 8 CPU / 15.62 GiB baseline; rejects four 3 CPU/4 GiB (12 CPU/16 GiB); live job peak NOT_MEASURED | 2 PASS, 1 NOT_MEASURED |
| `cleanup` | `cleanup_zero_leftovers` PASS: zero labeled containers/networks remain | PASS |
| `egress_proxy` | internal-only network direct public egress `Network is unreachable`, gateway port 80 refused, `host.docker.internal` unresolved, no default route; qualified proxy `6bb2d7bd…` allowed `https://api.github.com/zen` 200 and denied `https://example.com/` 403; launcher proxy env reaches standard `Runner.Listener` | PASS (all) |

Cleanup log: zero leftover containers and zero leftover networks with label
`io.mjobs.jit-qualification=20261221`; only disposable labeled resources were
created and removed. The `cleanup_zero_leftovers` check (`PASS`) now asserts
that no labeled containers or networks remain and fails the qualification if
any leftover exists.

## stdin-only / credential-handling evidence

- Wrapper reads JIT config only from stdin (fd 0); rejects TTY, argv,
  `ACTIONS_RUNNER_INPUT_*` env at container start, extra/unsafe config keys,
  empty/oversized/malformed input with fixed generic errors (exit 64/65/68/69).
- Normalized config is handed to the exec'd standard runner only via the
  supported `ACTIONS_RUNNER_INPUT_JITCONFIG` child environment value; wrapper
  deletes its copy before waiting. Runner diagnostic log (captured from the
  running container) shows `Env arg 'jitconfig': '***'` and
  `Removing env var: 'ACTIONS_RUNNER_INPUT_JITCONFIG'`; raw token and synthetic
  credential marker did not appear in stdout/stderr or diagnostic log.
- `.runner`, `.credentials`, `.credentials_rsaparams` existed only under the
  tmpfs runner root with mode `0600` (measured while running), `.runner` had
  `Ephemeral: true`, `DisableUpdate: true`, `WorkFolder: "_work"`; rootfs
  writes were denied; wrapper `_clear_runtime` removes runtime files and the
  container removal/stop left no credentials on the read-only layer. Linux
  `/proc/<pid>/environ` retains initial exec environment pages for the
  process lifetime; the runner clears the variable from its environment block
  before job execution (pinned actions/runner `CommandSettings` contract), and
  the wrapper's own PID 1 env/cmdline contained no JIT value.
- No Docker socket, host bind/volume, implicit image volume, exposed port,
  embedded secret, proxy setting or sudo binary in the image.

## Egress isolation proxy coordination (owner ctx_d30d2353ae0e)

- Proxy owner worktree/evidence:
  `H:/DEV/MJobs-worktrees/dsh-proxy-image-qual/docs/evidence/2026-12-21-mjobs-main-integration-proxy-image/`
  (read-only reference; not edited by this worker).
- Qualified proxy pin used:
  `mjobs-main-integration-proxy@sha256:6bb2d7bd4c23c94b766555bdbec81a197fa1c0e936368ae288385c986d5908b3`
  (owner's qualified CIDR-replacement artifact; historical `8b363d14…`,
  `577a2d98…` and pilot `be569d48…` were not used).
- Contract: per-job/internal runner network `10.254.90.0/28` (internal
  bridge), egress bridge `10.254.90.16/28` attached only to proxy, alias
  `mjobs-main-integration-egress-proxy`, proxy runtime user 1002:1002,
  read-only/cap-drop/no-new-privileges, CPU 0.5 / 256 MiB / 256 PIDs, no
  published ports; runner container receives only `HTTP_PROXY`, `HTTPS_PROXY`,
  `http_proxy`, `https_proxy` pointing at the alias (plus loopback
  `NO_PROXY`). Proxy is shared workload-pair proxy in owner contract, not
  per-job; B1 retains per-job isolation/attribution adapters.
- Verified from this runner image on the isolated internal network: direct
  public/gateway/host egress denied; via the qualified proxy, allowlisted
  `https://api.github.com/zen` = 200 and non-allowlisted
  `https://example.com/` = 403; proxy env reached `Runner.Listener`.
- Note `babytracker_default` occupies `172.31.0.0/16`, blocking the old
  `172.31.240.0/24` pool; owner replaced CIDRs with `10.254.90.0/28` and
  `10.254.90.16/28`. Full host/LAN/metadata/DNS negative suite remains B1
  network qualification (not claimed here). `nodejs.org` is not in proxy
  allowlist; the image pre-seeds Node 24.24.0 toolcache so pinned
  `actions/setup-node` can use a cache hit without that domain (live action
  hit NOT_MEASURED). Browser/PostgreSQL/Redis/Docker-service workloads remain
  hosted; this image has no browser, PG or Redis and no Docker socket.

## Resource sizing and measurements

Required MulattoTechBox baseline: Docker VM **8 CPU / 15.62 GiB**
(`16,772,657,152` bytes). Recommended per-job: **1 CPU / 2 GiB** memory
(swap same), 512 PIDs, tmpfs `/var/lib/mjobs-jit` 1024 MiB (1536 MiB only for
a 3 GiB slot), `/tmp` 64 MiB, `/run` 16 MiB. Start **2 slots = 2 CPU / 4 GiB**,
max **4 slots = 4 CPU / 8 GiB** after measured headroom; with B1's 2 CPU /
4 GiB reserve, 2-slot = 4 CPU/8 GiB and 4-slot max = 6 CPU/12 GiB, inside
baseline. Upper bound if a measured job needs 2 CPU / 3 GiB: at most 2 slots
(4 CPU / 6 GiB), never four instances at 3 CPU / 4 GiB = 12 CPU / 16 GiB
(which exceeds 8 CPU / 15.62 GiB and the reserve). Startup baseline measured:
`118.5 MiB / 2 GiB` cgroup memory, 11 PIDs, ~83,368 KiB tmpfs (runner `bin`
copy + state); full job CPU/RSS/tmpfs peak is **NOT_MEASURED** (no live job).
Docker Desktop's daemon restarted transiently during qualification and later
reported 12 CPU / 39.17 GiB; earlier and required baseline was 8 CPU /
15.62 GiB. Sizing stays conservative for the 8 CPU/15.62 GiB requirement and
B1 preflight must measure live Docker allocation and incumbent container
limits each time.

## NOT_MEASURED and operator fence

- Live GitHub JIT registration (`generate-jitconfig` requires a secret PAT),
  live workflow dispatch/job servicing, live `actions/checkout` /
  `setup-python` / `setup-node` / `npm ci` through the proxy, single-job
  completion/unregistration exit, and full-job resource peaks were not
  performed (no live registration/dispatch authorized; no agent tokens).
- Synthetic fixture qualification proves the local stdin contract, standard
  runner startup/exit propagation, credential masking/cleanup, read-only/
  tmpfs/non-root/permissions, and egress isolation paths; it does not claim a
  live GitHub job ran.
- Exact operator step/fence for later authorized live validation is in
  `infra/local-runner/jit-runner/README.md` under "Live operator step and
  fence": fresh `10.254.90.0/28` internal network + egress bridge
  `10.254.90.16/28` + qualified proxy alias; PAT generated JIT config piped
  directly to `docker run -i` stdin with exact image digest, `--rm`, and
  timeout; verify one job, exit, removal, no leftover credentials, inventory
  restore and measured job/peak stats; stop on any credential leak.

## Evidence index and hashes

- `qualification.json` — 68 checks, metadata, sizing, proxy coordination,
  cleanup leftovers.
- `logs/docker-build.log`, `logs/qualification.log`, `logs/image-contents.json`,
  `logs/permissions.json`, `logs/running-inspection.json`, `logs/cleanup.log`
  — sanitized executed evidence.
- `hashes.txt` — SHA-256 of recipe and evidence files.
- Independent non-author DeepSeek audit: pending fresh exact-head review
  (auto-merge off; normal PR).
