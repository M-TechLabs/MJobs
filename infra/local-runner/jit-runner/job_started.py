"""Root-owned job-started guard for the B1 JIT runner image.

actions/runner calls this before every job step set. It fails closed: any event
not on the allowlist, a pull request whose head repository is not the base
repository, a pull_request_target, a merge_group, or an unreadable event payload
makes the hook exit non-zero, which fails the job before any step runs.

It reads only the runner-provided GITHUB_EVENT_NAME and GITHUB_EVENT_PATH values
and prints a fixed generic line. It never echoes the event payload, environment
values or the JIT configuration. Unit-tested with fake inputs only.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys

HOOK_DIR = Path('/opt/mjobs/jit')
HOOK_FILES = ('job_started.py', 'job-started.sh')
ALLOWED_EVENTS = frozenset({'workflow_dispatch', 'push', 'schedule', 'pull_request'})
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
    if head is None or base is None or head != base:
        raise Refused('fork pull request not admitted')  # Deleted forks have no head repo.
    expected = env.get('GITHUB_REPOSITORY')
    if expected is not None and expected != base:
        raise Refused('repository mismatch')


def main(env=None, verify=verify_hook_files, event_reader=read_event) -> int:
    env = os.environ if env is None else env
    try:
        verify()
        admit(env, event_reader)
    except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError):
        print(REFUSED_MESSAGE, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
