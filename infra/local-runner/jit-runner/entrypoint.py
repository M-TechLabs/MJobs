#!/usr/bin/python3.12
"""stdin-only entrypoint for the ephemeral GitHub Actions JIT runner image.

Contract:
- JIT config is read once from stdin (fd 0, non-TTY).  Empty, oversized,
  malformed or unexpected input fails closed before the runner starts.
- JIT config is never accepted via argv, image env, container env, files or
  logs.  The only handoff to actions/runner is the single-use
  ``ACTIONS_RUNNER_INPUT_JITCONFIG`` variable in the exec'd child's initial
  environment; actions/runner's CommandSettings masks it and removes it from
  its environment before executing any command.
- The standard ``Runner.Listener run`` command is invoked once (no service
  retry loop), with ``Ephemeral=true`` and ``DisableUpdate=true`` forced by
  normalization.  The runner exits after one job; this wrapper then removes
  all runtime files from the caller-provided tmpfs and exits.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

sys.path.insert(0, '/opt/mjobs/jit')
from jit_config import (  # noqa: E402
    JitConfigError,
    MAX_JIT_CONFIG_BYTES,
    normalize_jit_config,
)

RUNTIME_ROOT = Path('/var/lib/mjobs-jit')
RUNTIME_RUNNER = RUNTIME_ROOT / 'runner'
RUNNER_TEMPLATE = Path('/var/lib/mjobs-runner/runner')
RUNNER_BIN_TEMPLATE = RUNNER_TEMPLATE / 'bin'
RUNNER_EXTERNALS_TEMPLATE = RUNNER_TEMPLATE / 'externals'
RUNNER_SCRIPTS = (
    'config.sh',
    'env.sh',
    'run.sh',
    'run-helper.sh.template',
    'run-helper.cmd.template',
    'safe_sleep.sh',
)

EXIT_USAGE = 64
EXIT_BAD_JIT = 65
EXIT_FORBIDDEN_ROOT = 68
EXIT_ENV_JIT = 69
EXIT_RUNTIME = 67
EXIT_TIMEOUT = 124
DEFAULT_TIMEOUT_SECONDS = 3600
MIN_TIMEOUT_SECONDS = 5
MAX_TIMEOUT_SECONDS = 3600

GENERIC_BAD_JIT = 'jit-runner: JIT config normalization failed'
GENERIC_RUNTIME = 'jit-runner: runtime tmpfs contract not satisfied'
GENERIC_ROOT = 'jit-runner: refusing to run as root'
GENERIC_ENV = 'jit-runner: ACTIONS_RUNNER_INPUT_* environment input is not accepted'
GENERIC_USAGE = 'jit-runner: JIT config must be supplied only on stdin'
GENERIC_TIMEOUT = 'jit-runner: invalid MJOBS_JIT_RUNNER_TIMEOUT_SECONDS'


def _fail(code: int, message: str) -> int:
    # Messages are fixed constants: never include input bytes or exception text.
    print(message, file=sys.stderr)
    return code


def _is_tmpfs_mount(path: Path) -> bool:
    target = str(path)
    try:
        with open('/proc/mounts', encoding='utf-8', errors='replace') as handle:
            for line in handle:
                fields = line.split()
                if len(fields) < 4:
                    continue
                mount_point = fields[1].replace('\\040', ' ')
                if mount_point == target and fields[2] == 'tmpfs':
                    return True
    except OSError:
        return False
    return False


def _clear_runtime() -> None:
    if not RUNTIME_ROOT.is_dir():
        return
    for entry in RUNTIME_ROOT.iterdir():
        try:
            if entry.is_symlink() or entry.is_file():
                entry.unlink()
            elif entry.is_dir():
                shutil.rmtree(entry)
        except OSError:
            pass


def _copy_runner(runner_dir: Path) -> None:
    runner_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Copy only the small managed bin directory (about 82 MiB) onto tmpfs so
    # the runner root is writable while the 337 MiB externals stay read-only.
    shutil.copytree(
        RUNNER_BIN_TEMPLATE,
        runner_dir / 'bin',
        symlinks=True,
        copy_function=shutil.copy2,
    )
    os.symlink(str(RUNNER_EXTERNALS_TEMPLATE), str(runner_dir / 'externals'))
    for name in RUNNER_SCRIPTS:
        source = RUNNER_TEMPLATE / name
        if source.is_file():
            shutil.copy2(source, runner_dir / name)


def _prepare_runtime() -> None:
    _clear_runtime()
    if RUNTIME_ROOT.is_symlink() or not RUNTIME_ROOT.is_dir():
        raise OSError('runtime root is not a directory')
    for name in ('home', 'home/.cache', 'home/.config', 'tmp', 'toolcache',
                 'work'):
        (RUNTIME_ROOT / name).mkdir(mode=0o700, parents=True, exist_ok=True)
    # Pre-seed Node 24.24.0 into the writable tool cache so the pinned
    # actions/setup-node action finds a complete local toolcache entry
    # (tc.find('node', '24', 'x64')) and does not need nodejs.org egress.
    node_cache = RUNTIME_ROOT / 'toolcache' / 'node' / '24.24.0' / 'x64'
    node_cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ('bin', 'include', 'lib', 'share'):
        target = Path('/usr/local') / name
        if target.exists():
            link = node_cache / name
            if not link.exists() and not link.is_symlink():
                os.symlink(str(target), str(link))
    (node_cache / '.complete').write_text('', encoding='ascii')
    _copy_runner(RUNTIME_RUNNER)
    if not os.access(RUNTIME_RUNNER / 'bin' / 'Runner.Listener', os.X_OK):
        raise OSError('runner binary is not executable')


def _child_environment(normalized: str) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith('ACTIONS_RUNNER_INPUT_')
    }
    env['HOME'] = str(RUNTIME_ROOT / 'home')
    env['TMPDIR'] = str(RUNTIME_ROOT / 'tmp')
    env['XDG_CACHE_HOME'] = str(RUNTIME_ROOT / 'home/.cache')
    env['XDG_CONFIG_HOME'] = str(RUNTIME_ROOT / 'home/.config')
    env['RUNNER_TOOL_CACHE'] = str(RUNTIME_ROOT / 'toolcache')
    env['RUNNER_TEMP'] = str(RUNTIME_RUNNER / '_work' / '_temp')
    env['DOTNET_EnableDiagnostics'] = '0'
    env['DOTNET_CLI_TELEMETRY_OPTOUT'] = '1'
    env['DOTNET_NOLOGO'] = '1'
    # The standard runner environment-variable JIT input is set only here,
    # only for the child process, and removed from the environment of any job.
    env['ACTIONS_RUNNER_INPUT_JITCONFIG'] = normalized
    return env


def _timeout_seconds() -> int:
    value = os.environ.get('MJOBS_JIT_RUNNER_TIMEOUT_SECONDS')
    if value is None:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        parsed = int(value, 10)
    except (TypeError, ValueError):
        raise ValueError('invalid timeout') from None
    if not MIN_TIMEOUT_SECONDS <= parsed <= MAX_TIMEOUT_SECONDS:
        raise ValueError('invalid timeout')
    return parsed


def main() -> int:
    os.umask(0o077)
    if os.geteuid() == 0 or os.getegid() == 0:
        return _fail(EXIT_FORBIDDEN_ROOT, GENERIC_ROOT)
    if len(sys.argv) != 1:
        return _fail(EXIT_USAGE, GENERIC_USAGE)
    if any(key.upper().startswith('ACTIONS_RUNNER_INPUT_')
           for key in os.environ):
        return _fail(EXIT_ENV_JIT, GENERIC_ENV)
    try:
        timeout_seconds = _timeout_seconds()
    except ValueError:
        return _fail(EXIT_USAGE, GENERIC_TIMEOUT)
    try:
        if os.isatty(0):
            return _fail(EXIT_USAGE, GENERIC_USAGE)
        raw = sys.stdin.buffer.read(MAX_JIT_CONFIG_BYTES + 1)
    except OSError:
        return _fail(EXIT_BAD_JIT, GENERIC_BAD_JIT)
    if not raw or len(raw) > MAX_JIT_CONFIG_BYTES:
        return _fail(EXIT_BAD_JIT, GENERIC_BAD_JIT)
    try:
        normalized = normalize_jit_config(raw)
    except JitConfigError:
        return _fail(EXIT_BAD_JIT, GENERIC_BAD_JIT)
    except Exception:
        return _fail(EXIT_BAD_JIT, GENERIC_BAD_JIT)
    del raw

    if not _is_tmpfs_mount(RUNTIME_ROOT) or not os.access(
            RUNTIME_ROOT, os.W_OK | os.X_OK):
        return _fail(EXIT_RUNTIME, GENERIC_RUNTIME)
    try:
        _prepare_runtime()
    except OSError:
        return _fail(EXIT_RUNTIME, GENERIC_RUNTIME)

    env = _child_environment(normalized)
    del normalized
    listener = str(RUNTIME_RUNNER / 'bin' / 'Runner.Listener')
    try:
        child = subprocess.Popen(
            [listener, 'run'],
            cwd=str(RUNTIME_RUNNER),
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except OSError:
        _clear_runtime()
        return _fail(EXIT_RUNTIME, 'jit-runner: runner start failed')
    finally:
        # Drop the only copy held by this process before waiting on the child.
        env.pop('ACTIONS_RUNNER_INPUT_JITCONFIG', None)
        del env

    def forward(signum: int, _frame: object) -> None:
        try:
            child.send_signal(signum)
        except OSError:
            pass

    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGINT, forward)
    deadline = time.monotonic() + timeout_seconds
    returncode: int | None = None
    timed_out = False
    while returncode is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        try:
            returncode = child.wait(timeout=min(1.0, remaining))
        except subprocess.TimeoutExpired:
            continue
        except KeyboardInterrupt:
            continue
    if timed_out:
        try:
            child.send_signal(signal.SIGTERM)
        except OSError:
            pass
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                child.kill()
            except OSError:
                pass
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    _clear_runtime()
    if timed_out:
        return EXIT_TIMEOUT
    assert returncode is not None
    if returncode < 0:
        return 128 + (-returncode)
    return returncode


if __name__ == '__main__':
    raise SystemExit(main())
