# MJ-REQ-008 guest durability experiment

Refs #9, stays open. This is a synthetic experiment. Do not run the guest scripts in a working checkout or against shared services.

## Inputs and isolation

- Tested source revision `33d979f5ee0fe6f060b237edb5a994202ebeb970`. The guest receives a scoped Git archive, excluding history, applicant data, existing evidence, production journals, and host configuration. The application module is unchanged. The harness refuses a different module hash.
- Hyper-V generation 2, MJobs-Durability-008, four vCPUs, 8 GiB static memory, 80 GiB dynamic VHDX under `D:\Hyper-V\MJobs-Durability-008`, existing Default Switch, Secure Boot off, automatic checkpoints and startup disabled. No host shares. All restart and power commands targeted the new VM by name and checked its creation ID. No host reboot or other VM targeted.
- UTC 2026-12-26. At 01:25:45 D: had 1,923,094,822,912 bytes free. At 01:27:59 creation preflight returned 24,063,916 KiB free RAM and 52% commit. At 01:30:14 start preflight returned 23,643,812 KiB free RAM and 54% commit. Every start requires at least 12 GiB available and at most 90% committed.
- At 01:26:50 fetched `SHA256SUMS` and `ubuntu-24.04.5-live-server-amd64.iso` with `curl.exe -fsS` from https://releases.ubuntu.com/24.04/ only. HTTP 200, 4,080,486,400 bytes. At 01:29:00 `Get-FileHash` matched the published SHA-256 `97f3d7ffb032c3eb3b23d2c8be9cc76e60c2c1f2c0146ba5ba9fe01cafae0fd8`.
- The original ISO is retained. On a separate copy the GRUB menu was replaced with an unattended entry (`autoinstall console=tty0 console=ttyS0,115200n8 ---`) and its internal MD5 manifest refreshed. Installer SHA-256 `5edaf353fdc85356c593391a1836832d201b9f3d95f3996754ed283be44ed6b0`. NoCloud CIDATA SHA-256 `d53926d9d135bc80803f9e8b1668d6b1392ff25b3bdad4330d12b899355a378f`. Minimal server, direct layout on the only virtual disk, SSH key specific to this fixture, password authentication disabled, power off after installation. Keys and machine-specific data excluded.
- `New-VM` with `-Generation 2 -MemoryStartupBytes 8GB -NewVHDSizeBytes 80GB -SwitchName 'Default Switch'`, `Set-VM -ProcessorCount 4 -StaticMemory -AutomaticCheckpointsEnabled $false -AutomaticStartAction Nothing -AutomaticStopAction ShutDown -CheckpointType Standard`, `Set-VMFirmware -EnableSecureBoot Off`, two `Add-VMDvdDrive` calls and `Start-VM`. Readback via `Get-VM` and `Get-VHD` returned 4, False, 8589934592 and Dynamic, 85899345920. Headless serial installation started 01:30:31.
- `git archive --format=tar --output=source.tar 33d979f5ee0fe6f060b237edb5a994202ebeb970 tools/verification/progress.py requirements.lock requirements.txt` produced SHA-256 `552719fbe9e568abda5635ff7032183e0afa305ff4fefe708f2f38beb2e2d19e`. Extract in a new empty guest directory and copy the Python scripts alongside `tools/`. Milestone timestamps are deterministic fixture inputs, independent of actual observation times.

## Observations on 2026-12-26 UTC

The installer reported completion and powered down. It logged busy loop devices during final installer shutdown. At 01:46:11 I detached both media with `Set-VMDvdDrive -Path $null`, selected the virtual disk, and took `Checkpoint-VM -SnapshotName clean-install` at 01:46:14 while Off. The first installed start completed at 01:46:23 with 16,684,408 KiB free and 65% committed before start. SSH readback confirmed Ubuntu 24.04.5 LTS and Python 3.12.3. Windows OpenSSH initially refused the newly generated fixture private key because of inherited permissions. Only that new file was restricted to its owner. The Default Switch changed DHCP addresses across starts. The first stale address timed out. Subsequent reconnections used adapter-matched neighbors, the pinned SSH host key and the guest hostname. Each VM start returned a distinct Linux boot ID.

All times below are UTC. Clean shutdown used `Stop-VM` without force. A cut used `Stop-VM -TurnOff -Confirm:$false` only on the object returned by an exact name lookup after matching its saved VM ID. The host waited for the indicated flushed stdout marker before each instrumented cut. Each restart checked Off, disk, physical memory and commit again before `Start-VM`. No automated host power script is included.

| Case | Shutdown or cut | Pre-start free KiB / commit | Start / fresh reader | Observed recovery |
| --- | --- | --- | --- | --- |
| Clean shutdown and boot | 01:47:47 | 20884236 / 59% | 01:47:53 / 01:49:30 | 1 intact, appended 2 |
| Idle cut | 01:51:30 | 23984584 / 54% | 01:51:32 / 01:51:51 | 2 intact, appended 3 |
| Canonical durable before derived | 01:52:02 | 22818672 / 56% | 01:52:09 / 01:52:27 | 4 intact, copy stale at 3, repaired and appended 5 |
| Before content fsync | 01:52:44 | 24016824 / 54% | 01:52:51 / 01:53:09 | 5 intact, retried 6 once |
| Before directory fsync after rename | 01:53:17 | 24004584 / 56% | 01:53:24 / 01:53:41 | 6 intact, retried 7 once |
| Open SQL transactions | 01:55:55 | 19670028 / 59% | 01:56:03 / 01:56:25 | 7 intact, appended 8 after database checks |
| RQ worker and Redis | 01:59:07 | 25339496 / 55% | 01:59:14 / 01:59:32 | 8 intact, appended 9 after maintenance |
| Guest browser SIGKILL | 02:03:40 | already running | 02:03:42 | 9 intact, appended 10 |
| PTY hangup | 02:03:58 | already running | 02:03:59 | 10 intact, appended 11 |

At 02:04:17 a final fresh reader verified 11. At 02:04:21 `Get-VM` returned Off, four processors, 8589934592 bytes and dynamic memory False. `Get-VMSnapshot` returned clean-install. The VM, disks, media, downloads, fixture files and checkpoint were retained.

## Journal commands and results

Run each command separately. For a new run use journal_retry.py throughout in place of journal_vm.py. Lines marked HOLD require the operator to observe the marker, cut only the authorized guest, restart it and reconnect before the next command. The harness never controls Hyper-V. The first version was named `journal_vm.py` (SHA-256 `c7611812e7021ba083c7e16815aa0b25ce353ff516fabba8e649ceb1fb0e2881`). It used unconditional exclusive creation of the entry file in `record`. Starting with the content cut I used the included `journal_retry.py`, which also permits an already staged, identical synthetic input. The production module remained identical throughout. No duplicate append is permitted.

```text
python3 journal_vm.py init 1
# clean shutdown and start
python3 journal_vm.py recover 1
# idle cut and start
python3 journal_vm.py recover 2
python3 journal_vm.py publication 4     # HOLD canonical-durable-before-derived
python3 journal_vm.py recover 4
python3 journal_retry.py check 5
python3 journal_retry.py content 6      # HOLD before-content-fsync
python3 journal_retry.py uncertain 5
python3 journal_retry.py directory 7    # HOLD before-directory-fsync
python3 journal_retry.py uncertain 6
python3 journal_vm.py check 7           # after SQL cut
python3 journal_retry.py recover 7      # after SQL read
python3 journal_vm.py check 8           # after RQ cut
python3 journal_retry.py recover 8      # after RQ recovery
python3 journal_retry.py recover 9      # after browser loss
python3 journal_retry.py recover 10     # after PTY loss
python3 journal_vm.py check 11
```

Each check compares every entry to its deterministic expected content and inspects the copy before explicit sync. Fresh CLI subprocesses run `python -m tools.verification.progress` with `record --entry N.json`, `sync`, `validate` and `resume` as applicable. Record, sync, post-sync validation and resume returned 0 throughout. At 4 the pre-sync validation returned 1 and resume returned 2 with “Canonical implementation journal is valid, but its derived output is stale or corrupt”. Sync preserved canonical SHA-256. Every post-sync snapshot matched all 11 fields, latest entry and milestone ID. Hashes below are the guest outputs in order, canonical then derived.

```text
01 fa17e1c82d5e6f4897b059dd93369d365eb7f857fc8cc879eb8666d39b1257a4 4522ee89dd4fe24309fcaae834d694b7d535dc7df9fe553cf3236b953bf50421
02 b3dc8aae4e042d3e02c8d3bea3a2b4ac9b2503d8f68b2083ab87c985224fe63e 7bf91e06cc636b3961d411b6b9bbd7eb1e075bf316c3586945f45eb3192beede
03 2a10d7750b147fa3f29b28c678493a322d40db09783809bd9d88e45e9a7455fd 6c857d69ad73ab12153f98d00017b6da2cce43434917342f935f6a7877eeb5cb
04 5cdfa3b4a25fe5550ba9e62473be92879e4898e020dc16ce60c4f95b8f7b9c59 ca62a7821e0ccdd9c3eab6f3193c68cfd4a9399b33fff5f96882544452ffb41b
05 2efc90a984e5c4ca28147b369f7e59d70fbd86fd7e977b297107c59c300237e7 37e2d193a2a749822dcb8fa02df1e639e427fe02c9939f9485a2b8515f06d870
06 6ef05bd2ec24a469fc77a9f6cee6fc1ad9bdbba4e92b46bedcaec4a90a9eaaa9 bd065ec8bea95ec3686a989a5837c844840bcd0bdeeeb45b4589b0a1b8ebb292
07 833a75fd0cefcc358bcdb1ed3861535609369d8eff23f5f9ed9bcec412a7b664 ef7dfadb4be0ef654f0ee03165c2ac11ba0ecdfe0478b11b5bee2cda30e01171
08 fc6748c381702db56e255ced9c4ffad3bdee413a67759a8bcd5ca695f2c17a00 4ddce84dd0c087026d599f4a5f6aafb5806d4810d84d7775a27352dc4731cf4b
09 dbea6f2415a66c1c1ca0e17361784e5573114d4568c984fa4a6e13b7bcdf5fa2 b8d87750f0b91ae0a23b692c9441547f8b049ffa01ca77adcbcca72201dfb52f
10 96ab8d92ab76ae362c2ba91ecf07e517e0a3c410db0e2b6c5bd164c8a6c07f33 21f7a3952bc6047d16cb90a80aa08f76ce4f8654c58fc15cca7b5edd9ee8338e
11 1a4aba0809ea6e5107215376793cb02888735a83102e3523aef59d9bc207370f 60c51084d2a2bb8f11d0c5ec53f29df939b6728a18a34dbe83aa34e3df0d611d
```

## Guest setup and additional probes

All setup was under the synthetic account. The following is the normalized command sequence from the new guest lab directory. Use a fresh dedicated VM only. The initial archive omitted the two contracts and migrations. Import failed until the support archive was extracted. Both additional archives used the same revision and `git archive --format=tar` as above.

- `worker.tar` SHA-256 `d5b205e1bcec4f21d9a456b8f7531d23d7d70421c86c726ae0a465c57d8e90db` with paths `apps/api packages services workers fixtures alembic.ini tests/__init__.py tests/answer_review_fixtures.py tests/integration/__init__.py tests/integration/test_rq_workhorse_recovery.py tests/integration/rq_workhorse_fixture.py tests/integration/test_spine.py tests/integration/verified_company_fixture.py`.
- `support.tar` SHA-256 `e7fae9f66c5116f357ffc63f3692eed5bbd19374a3798e8fe0fd5dbb7ca5789f` with paths `contracts migrations`.

```bash
mkdir pkgs local
(cd pkgs && apt-get download postgresql-16 postgresql-client-16 libpq5 redis-tools redis-server libjemalloc2 liblzf1 liblua5.1-0 libllvm17t64 python3-pip-whl python3.12-venv sqlite3 libatomic1)
for pkg in pkgs/*.deb; do dpkg-deb -x "$pkg" local; done
python3 -m venv --without-pip .venv
# Re-export these after reconnecting.
export LD_LIBRARY_PATH="$PWD/local/usr/lib/x86_64-linux-gnu"
export PATH="$PWD/local/usr/lib/postgresql/16/bin:$PWD/local/usr/bin:$PWD/.venv/bin:$PATH"
export PGHOST="$PWD" PGPORT=55438
export PYTHONPATH=$(echo "$PWD"/local/usr/share/python-wheels/pip*.whl)
python -m pip install --disable-pip-version-check -r requirements.lock
python -m pip check
initdb -D pgdata --auth-local=peer --auth-host=reject --no-locale -E UTF8 --data-checksums
pg_ctl -D pgdata -l postgres.log -o "-k $PWD -p 55438 -h ''" -w start
createdb mjobs_test_008
python3 sql_vm.py write  # HOLD both transactions open; 1 committed, 2 uncommitted
# After cut, restart and journal check 7, repeat the pg_ctl start above.
python sql_vm.py read
python journal_retry.py recover 7
tar xf worker.tar
tar xf support.tar
python -m pip install --disable-pip-version-check pytest==9.0.3
pg_ctl -D pgdata -m fast -w stop
mkdir redis008
redis-server --bind 127.0.0.1 --port 6379 --dir "$PWD/redis008" --appendonly yes --appendfsync always --daemonize yes --logfile "$PWD/redis008/redis.log" --pidfile "$PWD/redis008/server.pid"
sleep 1
redis-cli -n 8 ping
MJOBS_VM_008_REDIS_RESTART=durability008 .venv/bin/python rq_vm.py first
# HOLD started workhorse and durable Redis AOF
# After cut, restart and journal check 8, repeat redis-server and ping above.
MJOBS_VM_008_REDIS_RESTART=durability008 python rq_vm.py second
python journal_retry.py recover 8
export PLAYWRIGHT_BROWSERS_PATH="$PWD/guest-browser"
python -m playwright install chromium --only-shell
mkdir browserlibs browserpkgs
(cd browserpkgs && apt-get download libnspr4 libnss3 libatk1.0-0t64 libatk-bridge2.0-0t64 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libasound2t64 libatspi2.0-0t64 libwayland-server0 libdrm2 libxrender1 libxcb-dri3-0 mesa-libgallium libxi6)
for pkg in browserpkgs/*.deb; do dpkg-deb -x "$pkg" browserlibs; done
export LD_LIBRARY_PATH="$PWD/browserlibs/usr/lib/x86_64-linux-gnu:$LD_LIBRARY_PATH"
timeout 30 python browser_loss.py
python journal_retry.py recover 9
timeout 20 python terminal_vm.py
python journal_retry.py recover 10
```

- 01:55:41 `pip check` reported no broken requirements. SQLite 3.45.1, PostgreSQL 16.16 (checksums on, fsync and synchronous_commit on), Redis 7.0.15, Python rq 2.12.0 and redis 8.1.0.
- 01:56:37 PostgreSQL reported automatic recovery and redo from 0/17442D8 through 0/1B830E8. At 01:56:39 it accepted connections. By 01:56:43 SQLite integrity and WAL checkpoint plus pg_amcheck succeeded. Only committed row 1 remained in both. Row 2 rolled back.
- 01:59:33 Redis PONG and restored started job. 02:01:41 natural expiry, replacement RQ maintenance with AbandonedJobError, one operation, two attempts, two jobs, two JOB_DISCOVERED effects, stable replay, empty queue and started registry. No manual expiry or registry mutation. The opt-in variable belongs to this harness. This demonstrates recovery after killing the old worker, without testing a surviving stale writer.
- 02:02:31 initial browser probe failed on unsupported Browser.expect_event. A subsequent Browser.crash protocol attempt timed out. Neither counted. At 02:03:40 the included probe read vm-009, identified its own Chrome Headless Shell 153.0.8010.12 process via CDP, checked its executable, sent SIGKILL and observed disconnection. At 02:03:58 the dedicated PTY child exited by SIGHUP after vm-010.
- Guest script SHA-256 outputs below include one extra trailing CRLF blank line added by the transfer script. The checked-in scripts omit those last two bytes. To reproduce each guest hash use `hashlib.sha256(path.read_bytes() + b"\r\n").hexdigest()`. Python syntax trees were compared after normalization.

```text
30feb2f13a6d11db92bc68bcc6ad16a995eda7e62df3b055bc2bfcd1bd02ae46  journal_retry.py
aaf55a011020439acb83f60255681022aae4d55bfbc4a53fac99c5bf4191e767  sql_vm.py
16f7cd8740fed4d01d7fa9177fc03cdfa3179437fc7fa0dcc7ec2314a29ca37b  rq_vm.py
598e3a3ef591a5e848e7831dc5663aa940b94fd8cfaac274f3eef96daef8e21d  browser_loss.py
e742f548225ca47c0f6dd4d8b651353486683c50e4c9f9611f7380fa0e30e64a  terminal_vm.py
```

## Acceptance remains PARTIAL

The six-interruption record covers terminal, guest host, browser and worker. A real Codex session interruption and a container restart are NOT_RUN. The guest has no Codex session, container runtime or Docker socket. Host agents and services were left alone. Cuts at the two pre-fsync barriers do not establish interruption inside a kernel flush. The SQL cut proves recovery with open transactions, without pinpointing a commit or checkpoint syscall. VM power loss does not model physical disk cache power loss. A scoped archive was used instead of copying repository history. No canonical status change, hosted validation, independent review or release claim.
