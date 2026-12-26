"""Root-owned job-started guard for the B1 JIT runner image.

actions/runner calls this before every job step set. It fails closed: an event
not on the allowlist, a pull request whose head repository is not the base
repository, a pull_request_target, a merge_group, a missing GITHUB_REPOSITORY, or an
unreadable event payload is refused. Refusal exits non-zero and terminates the worker,
because a non-zero exit alone does not stop always() or failure() steps.

A refusal also terminates the Runner.Worker process that invoked this hook. Exiting
non-zero alone is not enough: runner 2.339.1 still runs steps guarded by always() or
failure(). Killing the worker stops every step, including those. If no worker is found
in the ancestry, the immediate parent is killed instead.

It reads only the runner-provided GITHUB_EVENT_NAME, GITHUB_REPOSITORY and
GITHUB_EVENT_PATH values and prints a fixed generic line. It never echoes the event
payload, environment values or the JIT configuration. Unit-tested with fake inputs only.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import stat
import sys

HOOK_DIR = Path('/opt/mjobs/jit')
HOOK_FILES = ('job_started.py', 'job-started.sh')
ALLOWED_EVENTS = frozenset({'workflow_dispatch', 'push', 'schedule', 'pull_request'})
REPOSITORY = 'M-TechLabs/MJobs'
WORKER_COMM = 'Runner.Worker'
KILL_SIGNAL = getattr(signal, 'SIGKILL', signal.SIGTERM)
MAX_EVENT_BYTES = 262144
REFUSED_MESSAGE = 'jit-runner job-started: job refused by admission guard'


class Refused(Exception):
    """Generic refusal. The message is fixed and carries no input."""


def verify_root_owned(path: Path, *, mode: int = 0o555) -> None:
    """Reject links, non-root owners, group/other write and writable ancestors."""
    path = Path(path).absolute()
    for entry in (path, *path.parents):
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != 0:
            raise Refused('untrusted hook path')
        if entry == path:
            continue
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise Refused('untrusted hook path')
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != mode:
        raise Refused('hook file mode')


def verify_hook_files(directory: Path = HOOK_DIR) -> None:
    for name in HOOK_FILES:
        verify_root_owned(directory / name)


def read_event(path: str | None) -> dict:
    if not path:
        raise Refused('event payload missing')
    with open(path, 'rb') as stream:
        raw = stream.read(MAX_EVENT_BYTES + 1)
    if not raw or len(raw) > MAX_EVENT_BYTES:
        raise Refused('event payload size')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise Refused('event payload shape')
    return value


def _full_name(repo: object) -> str | None:
    if not isinstance(repo, dict):
        return None
    name = repo.get('full_name')
    return name if isinstance(name, str) and name else None


def admit(env, event_reader=read_event) -> None:
    """Return normally only for an admitted event; raise Refused otherwise."""
    # Repository binding applies to every event; an absent value is a refusal.
    if env.get('GITHUB_REPOSITORY') != REPOSITORY:
        raise Refused('repository not admitted')
    name = env.get('GITHUB_EVENT_NAME')
    if not isinstance(name, str) or name not in ALLOWED_EVENTS:
        raise Refused('event not admitted')  # Covers merge_group and pull_request_target.
    if name != 'pull_request':
        return
    event = event_reader(env.get('GITHUB_EVENT_PATH'))
    pull = event.get('pull_request')
    if not isinstance(pull, dict):
        raise Refused('pull request payload missing')
    head = _full_name((pull.get('head') or {}).get('repo'))
    base = _full_name((pull.get('base') or {}).get('repo'))
    if head is None or base is None or head != base or base != REPOSITORY:
        raise Refused('fork pull request not admitted')  # Deleted forks have no head repo.


def _read_comm(pid: int) -> str | None:
    try:
        return Path(f'/proc/{pid}/comm').read_text(encoding='utf-8').strip()
    except OSError:
        return None


def _read_ppid(pid: int) -> int | None:
    try:
        stat_line = Path(f'/proc/{pid}/stat').read_text(encoding='ascii')
        return int(stat_line.rsplit(')', 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def find_worker(start: int, read_comm=_read_comm, read_ppid=_read_ppid) -> int | None:
    """Return the nearest ancestor named Runner.Worker, or None."""
    pid, seen = start, set()
    while pid and pid > 1 and pid not in seen:
        seen.add(pid)
        if read_comm(pid) == WORKER_COMM:
            return pid
        pid = read_ppid(pid)
    return None


def terminate_runner_worker(*, parent=None, kill=os.kill, find=find_worker) -> int | None:
    """Kill the worker that invoked this hook so no step runs; fall back to the parent."""
    start = os.getppid() if parent is None else parent
    target = find(start) or start
    if target <= 1:
        raise Refused('no process to terminate')
    kill(target, KILL_SIGNAL)
    return target


def main(env=None, verify=verify_hook_files, event_reader=read_event,
         terminate=terminate_runner_worker) -> int:
    env = os.environ if env is None else env
    try:
        verify()
        admit(env, event_reader)
    except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError):
        print(REFUSED_MESSAGE, file=sys.stderr)
        try:
            terminate()
        except (OSError, Refused):
            pass  # Still a refusal; the job then fails at the hook exit code.
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
