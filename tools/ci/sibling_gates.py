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
from http.client import HTTPException
from urllib.error import HTTPError, URLError

from tools.deploy.wait_for_checks import (
    MAX_TRANSIENT_RETRIES, LookupDeadlineExceeded, assess_checks, retrieve_checks, transient_lookup_failure)

SIBLING_GATES = (
    'Integration / PostgreSQL and Redis',
    'Disposable Compose / mock end-to-end',
    'Dependencies / introduced vulnerabilities',
    'Security / secret scan',
)
# Only these may be skipped, and only for a documentation-only exact head (tools.ci.changed_scope).
HEAVY_GATES = frozenset({'Integration / PostgreSQL and Redis', 'Disposable Compose / mock end-to-end'})
SETTLED_BAD = {'FAILURE', 'CANCELLED', 'TIMED_OUT', 'ACTION_REQUIRED', 'STALE', 'STARTUP_FAILURE', 'NEUTRAL', 'UNKNOWN'}
WAITING = frozenset({'MISSING', 'PENDING'})


def _passes(name: str, value: str, docs_only: bool) -> bool:
    return value == 'SUCCESS' or (value == 'SKIPPED' and docs_only and name in HEAVY_GATES)


def evaluate(status: dict[str, str], docs_only: bool = False) -> str:
    """Return 'pass', 'fail' or 'wait'. Any other skip fails; SKIPPED is legitimate only for
    heavy gates when the exact head is documentation-only."""
    if not isinstance(status, dict) or set(status) != set(SIBLING_GATES):
        return 'fail'
    if any(value in SETTLED_BAD or (value == 'SKIPPED' and not _passes(name, value, docs_only))
           for name, value in status.items()):
        return 'fail'
    if any(value not in WAITING and not _passes(name, value, docs_only)
           for name, value in status.items()):
        return 'fail'
    if all(_passes(name, value, docs_only) for name, value in status.items()):
        return 'pass'
    return 'wait'


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sha', required=True)
    parser.add_argument('--timeout-seconds', type=int, default=3000)
    parser.add_argument('--poll-seconds', type=int, default=20)
    parser.add_argument('--heavy', choices=('true', 'false'), required=True,
                        help='changed-scope result for this exact head; false means documentation-only')
    parser.add_argument('--defer-heavy', choices=('true', 'false'), default='false',
                        help='PR without audit GO only; never enable for merge_group')
    args = parser.parse_args(argv)
    deferred = args.defer_heavy == 'true'
    event = os.getenv('GITHUB_EVENT_NAME')
    if deferred and event != 'pull_request':
        parser.error('Heavy deferral is allowed only for pull_request')
    if deferred:
        print('Heavy validation DEFERRED: no exact-head audit GO; this is light PR readiness only.')
    docs_only = (args.heavy == 'false' and event == 'pull_request') or deferred
    if not re.fullmatch(r'[0-9a-f]{40}', args.sha):
        parser.error('Expected a complete lowercase commit SHA')
    if not 0 <= args.timeout_seconds <= 7200 or not 5 <= args.poll_seconds <= 120:
        parser.error('Invalid bounded poll interval or deadline')
    deadline = time.monotonic() + args.timeout_seconds
    last = None
    retries = 0
    while time.monotonic() < deadline:
        try:
            status = assess_checks(retrieve_checks(args.sha, token=os.getenv('GH_TOKEN', ''), deadline=deadline),
                                   required=SIBLING_GATES)
        except LookupDeadlineExceeded:
            break
        except ValueError:
            print('Gate lookup returned an invalid response.', file=sys.stderr, flush=True)
            return 1
        except (HTTPError, URLError, OSError, HTTPException) as error:
            print(f'Gate lookup unavailable: {type(error).__name__}', file=sys.stderr, flush=True)
            transient = isinstance(error, HTTPException) or transient_lookup_failure(error)
            retries += 1
            if not transient or retries > MAX_TRANSIENT_RETRIES:
                return 1
            time.sleep(min(args.poll_seconds, max(0, deadline - time.monotonic())))
            continue
        retries = 0
        if status != last:
            print(json.dumps({'commit': args.sha, 'checks': status}, sort_keys=True), flush=True)
            last = status
        verdict = evaluate(status, docs_only=docs_only)
        if verdict == 'pass':
            print('Light sibling gates passed; heavy validation remains DEFERRED.' if deferred
                  else 'Every sibling hosted gate succeeded or was legitimately skipped.')
            return 0
        if verdict == 'fail':
            print('A sibling hosted gate failed, was cancelled or ended without success.', file=sys.stderr)
            return 1
        time.sleep(min(args.poll_seconds, max(0, deadline - time.monotonic())))
    print('Sibling gate verification deadline exhausted.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
