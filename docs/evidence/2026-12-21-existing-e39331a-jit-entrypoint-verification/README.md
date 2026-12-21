# Existing `mjobs-main-integration:e39331a` stdin-only JIT entrypoint verification (Orca item 68)

Date: 2026-12-21 (UTC). Worker: Orca session
`orca_session_id:95592069-0d68-4205-9a05-a04c96373ea3`, task
`task_767083e84886` / `task_49adb0df7340`, dispatch
`ctx_2d055c145307` / `ctx_54f9104ef1fd`, coordinator
`orca_session_id:36b5eca7-651b-4e65-b8dd-e1a90a34be15`. Worktree:
`H:\DEV\MJobs-worktrees\jit-runner-image-qual`, branch
`MulattoTech/jit-runner-image-qual`.

**Authoritative B1 decision (coordinator message `msg_1765b978ca98`):** the
existing `mjobs-main-integration:e39331a` image is **workload-only/writable
and rejected for the B1 read-only runtime**, because its JIT entrypoint needs
a writable `/var/lib/mjobs-runner/runner` (read-only rootfs fails; tmpfs hides
the baked runner). The **dedicated separate JIT runner image in PR #1899**
(read-only rootfs + tmpfs `/var/lib/mjobs-jit` 1024m, `/tmp` 64m, `/run` 16m,
stdin-only JIT, single bounded `Runner.Listener`, qualified proxy egress) **is
B1's dependency once audited/merged**. This document preserves the read-only
verification evidence for the existing workload image and its gaps.

Original redirect context (messages `msg_624fd885c542`, `msg_3d8c63b7d322`)
asked for read-only verification of the existing image after the owner
confirmed it contains the stdin-only JIT entrypoint. No image was built,
pulled, pushed, registered or modified by this verification; no secrets,
host/settings changes, or edits to the `dsh-runner-image-qual` reference
worktree were made. The dedicated JIT runner image was built locally earlier
under `docs/evidence/2026-12-21-jit-runner-image-qualification/` and
`infra/local-runner/jit-runner/`.

**Verdict: VERIFIED_WITH_GAPS — 45/45 checks passed (all confirmed checks
including cleanup_zero_leftovers and recorded gaps); live single-job
exit/job execution NOT_MEASURED. Existing image is workload-only/rejected for
B1 read-only runtime; dedicated PR #1899 JIT runner image is the B1
read-only/tmpfs dependency.**

## Existing artifact and contents

| Field | Verified value |
| --- | --- |
| Image tag (local only) | `mjobs-main-integration:e39331a` |
| Local Image ID | `sha256:20700fe77dabb072a0cb49c723e54b9a26c2057c20416843063a72995445aaf2` |
| Docker-reported RepoDigest(s) | `mjobs-main-integration@sha256:20700fe77dabb072a0cb49c723e54b9a26c2057c20416843063a72995445aaf2` (local Docker store only; never pushed/registered; verification keys on the local tag + Image ID and records Docker inspect's actual list) |
| Created / size / layers | `2026-12-21T18:27:13.784094803Z` / 5,604,080,347 bytes / 31 |
| User / workdir | `1001:1001` / `/opt/mjobs-main-integration/source` |
| Default entrypoint | `/usr/local/bin/fixtures-entrypoint.sh` |
| JIT entrypoint | `/usr/local/bin/mjobs-entrypoint.sh` (`c8a48136…`) |
| Normalizer | `/opt/mjobs/normalize_jit.py` (`fa069fee…`) |
| Runner `run.sh` / Listener | `b39d7e0c…` / actions/runner `2.339.1` Listener `73b6a279…` |
| Source checkout | `/opt/mjobs-main-integration/source` at `e39331a111b43dd5dcf5d53ba44c9c5d1a62364e`, no git remotes |
| Runner profile | `private-pilot-shell-only`: Node v24.24.0 present, **npm/corepack omitted**; browser/Chromium, PG17 and Redis present (workload image) |
| Volumes / exposed ports / JIT env | none / none / none baked |
| Docker socket / sudo | no Docker socket, no `sudo`; `/usr/local/bin/docker` CLI binary is present (no daemon/socket) |

Default `fixtures-entrypoint.sh` initializes disposable PostgreSQL 17 (7
`mjobs_*` databases) and Redis on loopback, then executes
`/usr/local/bin/mjobs-entrypoint.sh`. A pure JIT run must either accept that
fixture startup or override `--entrypoint /usr/local/bin/mjobs-entrypoint.sh`.
`--fixture-only` workload execution works on `--read-only` rootfs with tmpfs
`/tmp` (verified: PG 17 `127.0.0.1:5432 - accepting connections`, Redis
`PONG`).

## Verified stdin-only JIT contract

All tests used disposable no-network containers and fresh synthetic JIT
fixtures (test-only RSA key; marker only in `.credentials`, redacted from
saved logs). No real token was used.

- **stdin only / fail closed:** direct JIT entrypoint rejects empty,
  whitespace-only, malformed base64, non-JSON, JSON array, missing `.runner`,
  bad inner base64, and 1 MiB input with exit **1** and generic stderr
  `JIT config normalization failed`; no marker/token printed. TTY stdin is
  refused fail-closed with exit **64** and generic
  `JIT config must be supplied on stdin`. `--jitconfig` argv and a pre-set
  `ACTIONS_RUNNER_INPUT_JITCONFIG` env value are not accepted as stdin input
  (exit 1 on empty stdin, no leak).
- **normalize_jit.py behavior:** forces `Ephemeral: true` and
  `DisableUpdate: true` for existing keys (case-insensitive) and adds
  lowercase `ephemeral`/`disableUpdate` when absent; preserves `.credentials`.
  In a writable-rootfs synthetic run the standard `Runner.Listener run`
  started with `.runner` `Ephemeral: true`, `DisableUpdate: true`,
  `WorkFolder: "_work"`; `.runner`, `.credentials`,
  `.credentials_rsaparams` were mode `0600`; runner diagnostic log recorded
  `Removing env var: 'ACTIONS_RUNNER_INPUT_JITCONFIG'` and
  `Env arg 'jitconfig': '***'`; raw JIT token and synthetic credential marker
  did not appear in stdout/stderr or diagnostic log. The marker existed only
  transiently in `/var/lib/mjobs-runner/runner/.credentials` inside the
  container layer; no process environment contained the marker.
- **single-job expectation:** ephemeral/disableUpdate are forced, and the
  standard runner exits after one job on normal ephemeral completion (live
  single-job completion **NOT_MEASURED**). Negative synthetic run against an
  unreachable server stayed alive retrying beyond 8 s; existing
  entrypoint/`run.sh` has **no timeout**; `docker stop` took 10.23 s and
  required SIGKILL (client exit 137). Outer pool TTL/kill/remove is mandatory.

## Contract gaps and findings (exact)

1. **Read-only rootfs + tmpfs writable-dir contract is NOT feasible with the
   existing JIT entrypoint (blocking gap; existing image rejected for B1
   read-only runtime).** `/var/lib/mjobs-runner/runner` is on the image
   rootfs and must be writable: `run.sh` copies `run-helper.sh.template` to
   `run-helper.sh`, and the runner writes `.runner`, `.credentials`,
   `.credentials_rsaparams`, `_diag` and `_work` in that directory. Under
   `--read-only`:
   - direct JIT entrypoint prints
     `cp: cannot create regular file '/var/lib/mjobs-runner/runner/run-helper.sh': Read-only file system`
     then `/var/lib/mjobs-runner/runner/run.sh: line 18: ... No such file or directory`,
     `Exiting runner...`, and **exits 0 without starting Runner.Listener**
     (misleading success).
   - mounting tmpfs at `/var/lib/mjobs-runner/runner` hides the baked
     `run.sh`/`bin`/`externals` and fails with exit 127 (same for a tmpfs at
     `/var/lib/mjobs-runner`).
   - a valid JIT run therefore needs a writable rootfs (or a writable named
     volume at `/var/lib/mjobs-runner`, not tested/qualified; not tmpfs), and
     `.runner`/`.credentials*` persist in the container layer until the
     container is removed. The dedicated PR #1899 JIT runner image exists to
     satisfy this read-only + tmpfs contract; this workload image remains
     workload-only.
2. **Default entrypoint side effect:** `fixtures-entrypoint.sh` starts PG17,
   Redis and 7 databases before reading stdin/exec'ing the JIT entrypoint.
   Under `--read-only` it requires tmpfs `/tmp` (verified working with
   `--fixture-only` and default path); for pure JIT use override entrypoint
   `mjobs-entrypoint.sh`.
3. **No timeout / signal handling:** Runner.Listener retries connection
   indefinitely; `run.sh`/PID1 does not exit promptly on SIGTERM (`docker stop`
   needed 10.23 s and SIGKILL). Outer pool must enforce job TTL and
   force-remove containers; no in-image single-attempt timeout.
4. **Normalizer hardening gaps (trusted GitHub JIT source assumed):**
   - no outer filename allowlist: arbitrary keys are preserved (for example
     `../escape`), while actions/runner combines each outer key with its root
     path when writing files;
   - only `.runner` is required: missing `.credentials` and missing
     `ServerUrl` pass normalization and fail later in the runner;
   - no stdin size bound: a 90 KB+ valid config is accepted (`sys.stdin.read()`
     unbounded; 1 MiB invalid fails only at decode/JSON); no `WorkFolder`
     forcing (uses config value).
5. **Exit codes:** empty/malformed input exits **1** (the `exit 65` branch in
   `mjobs-entrypoint.sh` is unreachable because `set -e` exits at the failing
   command substitution); read-only launch failure exits **0**. Only TTY
   refusal returns the documented **64**.
6. **Toolchain scope:** npm/corepack omitted (shell-only pilot profile), so
   web/npm CI jobs cannot run in this image; functional browser/Chromium,
   PG17 and Redis are present for the exact-main integration workload. No
   Docker socket/daemon or rootless Docker: integration `services:` containers
   and Docker-dependent workflows cannot run here. This is the fixed
   exact-main workload image, not a generic CI-fast agent image.
7. **Egress/proxy coordination (owner `ctx_d30d2353ae0e`):** tested with the
   owner's qualified proxy
   `mjobs-main-integration-proxy@sha256:6bb2d7bd4c23c94b766555bdbec81a197fa1c0e936368ae288385c986d5908b3`
   on isolated internal `10.254.90.0/28` + egress bridge `10.254.90.16/28`.
   Existing image container direct public IP `1.1.1.1:443` =
   `Network is unreachable`, gateway `10.254.90.1:80` refused, proxy `:3128`
   connected; via proxy env `https://api.github.com/zen` returned 200 (body in
   committed `verification.json`, a random quote) and `https://example.com/`
   was denied 403 (Tunnel connection failed); launcher proxy env reached the
   standard `Runner.Listener`. Proxy image qualification belongs to
   `ctx_d30d2353ae0e` (worktree `dsh-proxy-image-qual`, report path in
   `verification.json`); full B1 host/LAN/metadata/DNS negative suite remains
   B1 network qualification. No proxy image was built or changed here.
8. **No secrets persisted/leaked:** no JIT env baked in image config, no
   `.runner`/`.credentials*` baked, synthetic marker/token absent from saved
   evidence/logs; credential marker transiently present only in the container
   layer `.credentials` during the writable synthetic run; container removed
   after test. `verification.json` includes `cleanup_zero_leftovers` PASS and
   `cleanup` zero leftovers; serializer redacts credential-like env values
   (`GPG_KEY`/`PYTHON_SHA256` public build metadata shown as `[REDACTED]`).

## Docker VM resize note (coordinator message `msg_3d8c63b7d322`)

Docker Desktop's approved resize (8 CPU/15.62 GiB -> 12 CPU/40 GiB for B1
pool headroom) explains the transient restart/resource change observed during
the dedicated-image qualification; no Docker/host settings were changed by
this worker. B1 must rerun live preflight against the new allocation.

## Relation to dedicated PR #1899 JIT runner image

Per the authoritative decision above, the dedicated JIT runner image in PR
#1899 is B1's read-only/tmpfs dependency; its contract/evidence live in
`infra/local-runner/jit-runner/` and
`docs/evidence/2026-12-21-jit-runner-image-qualification/`. This existing
`e39331a` image remains the exact-main workload image and is rejected for B1
read-only runtime; its verification is complete and preserved here.

## Commands and evidence

```powershell
python docs\evidence\2026-12-21-existing-e39331a-jit-entrypoint-verification\verify_existing_jit.py
```

Result: `SUMMARY total=45 passed=45 failed=0 not_measured=0
verdict=VERIFIED_WITH_GAPS`; cleanup zero leftover containers/networks.
Evidence: `verification.json` (45 checks + local image ID/digest truthfulness,
proxy coordination, cleanup section), `verify_existing_jit.py`, sanitized
`logs/` (`verification.log`, `image-inspection.json`,
`normalize-behavior.json`, `writable-running-inspection.json`,
`writable-running-output.log`, `readonly-rootfs-direct.log`,
`tmpfs-over-runner.log`, `fixture-only-readonly.log`,
`readonly-rootfs-default-entrypoint.log`, `proxy-egress.json`,
`cleanup.log`), `hashes.txt`.
