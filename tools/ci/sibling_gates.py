"""Aggregate the sibling hosted gates into the single ``CI / required`` check.

Read-only: lists check runs of the exact head SHA with the job's own read token.
Success or a legitimate skip passes; failed, cancelled or missing gates fail.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from urllib.error import HTTPError, URLError

from tools.deploy.wait_for_checks import LookupDeadlineExceeded, assess_checks, retrieve_checks

SIBLING_GATES = (
    'Integration / PostgreSQL and Redis',
    'Disposable Compose / mock end-to-end',
    'Dependencies / introduced vulnerabilities',
    'Security / secret scan',
)
PASSING = {'SUCCESS', 'SKIPPED'}
SETTLED_BAD = {'FAILURE', 'CANCELLED', 'TIMED_OUT', 'ACTION_REQUIRED', 'STALE', 'STARTUP_FAILURE', 'NEUTRAL', 'UNKNOWN'}


def evaluate(status: dict[str, str]) -> str:
    """Return 'pass', 'fail' or 'wait' for assessed sibling states."""
    if any(value in SETTLED_BAD for value in status.values()):
        return 'fail'
    if all(value in PASSING for value in status.values()):
        return 'pass'
    return 'wait'


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sha', required=True)
    parser.add_argument('--timeout-seconds', type=int, default=3000)
    parser.add_argument('--poll-seconds', type=int, default=20)
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[0-9a-f]{40}', args.sha):
        parser.error('Expected a complete lowercase commit SHA')
    if not 0 <= args.timeout_seconds <= 7200 or not 5 <= args.poll_seconds <= 120:
        parser.error('Invalid bounded poll interval or deadline')
    deadline = time.monotonic() + args.timeout_seconds
    last = None
    while time.monotonic() < deadline:
        try:
            status = assess_checks(retrieve_checks(args.sha, token=os.getenv('GH_TOKEN', ''), deadline=deadline),
                                   required=SIBLING_GATES)
        except LookupDeadlineExceeded:
            break
        except (HTTPError, URLError, OSError, ValueError) as error:
            print(f'Gate lookup unavailable: {type(error).__name__}', file=sys.stderr, flush=True)
            time.sleep(min(args.poll_seconds, max(0, deadline - time.monotonic())))
            continue
        if status != last:
            print(json.dumps({'commit': args.sha, 'checks': status}, sort_keys=True), flush=True)
            last = status
        verdict = evaluate(status)
        if verdict == 'pass':
            print('Every sibling hosted gate succeeded or was legitimately skipped.')
            return 0
        if verdict == 'fail':
            print('A sibling hosted gate failed, was cancelled or ended without success.', file=sys.stderr)
            return 1
        time.sleep(min(args.poll_seconds, max(0, deadline - time.monotonic())))
    print('Sibling gate verification deadline exhausted.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
