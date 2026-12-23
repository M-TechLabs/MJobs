"""Root-owned hook integrity checks. Live admission is deliberately unavailable."""
import os
from pathlib import Path
import stat
import sys


def verify_owned(path, mode=0o755):
    """Reject writable ancestors and symlinks, including the shell entry point."""
    path = Path(path).absolute()
    for entry in (path, *path.parents):
        info = entry.lstat()
        if (stat.S_ISLNK(info.st_mode) or info.st_uid != 0
                or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            raise ValueError('untrusted hook path')
    if not stat.S_ISREG(path.stat().st_mode) or stat.S_IMODE(path.stat().st_mode) != mode:
        raise ValueError('hook mode')


def verify_hooks():
    for name in ('job-started.sh', 'guard.py', 'runtime.py', 'contract.py'):
        verify_owned(Path('/opt/mjobs/b1') / name)
    verify_owned('/opt/mjobs/b1/input-binding.json', mode=0o644)
    if os.getuid() != 1001:
        raise ValueError('non-root runner identity required')


def main():
    try:
        verify_hooks()
    except (OSError, ValueError):
        print('b1: untrusted hook installation', file=sys.stderr)
        return 1
    # A job-provided event or environment is not an authenticated release.
    # Until the supervisor integrates independent admission and one-use release
    # receipts, even a same-repository payload must not open the live path.
    print('b1: live admission unavailable; activation HOLD', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
