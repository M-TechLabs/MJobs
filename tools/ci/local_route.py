"""Say whether the local runners can take jobs right now.

This answers availability only. Which events and repositories may use a local
runner stays written in each job's ``runs-on``. Every uncertain case is hosted.
"""
from __future__ import annotations

import os
import time

LOCAL = 'mtl-local'
# The watchdog writes now + 15 minutes; anything far ahead is a mistake, not a heartbeat.
MAX_AHEAD_SECONDS = 3600


def local_available(switch: str, until: str, now: float) -> bool:
    if switch != LOCAL or not (until.isascii() and until.isdigit()):
        return False
    return now < int(until) <= now + MAX_AHEAD_SECONDS


def main() -> int:
    local = local_available(os.environ.get('MJOBS_PYTHON_RUNS_ON', ''),
                            os.environ.get('MJOBS_LOCAL_UNTIL', ''), time.time())
    line = f'local={str(local).lower()}'
    print(line)
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
