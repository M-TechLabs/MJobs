"""Root-owned hook integrity checks and the pre-job admission gate."""
import os
from pathlib import Path
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pilot_job  # noqa: E402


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
    for name in ('job-started.sh', 'guard.py', 'runtime.py', 'contract.py', 'pilot_job.py',
                 'jit_config.py'):
        verify_owned(Path('/opt/mjobs/b1') / name)
    verify_owned('/opt/mjobs/b1/input-binding.json', mode=0o644)
    if os.getuid() != 1001:
        raise ValueError('non-root runner identity required')


def main():
    try:
        verify_hooks()
        pilot_job.wait_for_admission(
            os.environ, lambda: pilot_job.load_admission(verify_owned), pilot_job.ADMISSION_WAIT)
    except (OSError, ValueError, KeyError):
        pilot_job.write_receipt(pilot_job.receipt('REFUSED', 'admission'))
        print('b1: no verified admission for this job; activation HOLD', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
