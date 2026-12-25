"""Evaluate the fast and sibling reusable-workflow results for ``CI / required``.

``CI / required`` waits for its needed jobs through the Actions dependency graph and
evaluates their final results explicitly. It never polls check runs or occupies a
runner while the sibling gates execute; the only check-run read is one bounded,
non-polling exact-head verification for a deliberately skipped light gate on a
labeled/unlabeled PR event. Every required gate must be ``success`` unless an
exact PR scope exception allows a skipped result:

* draft PRs may skip the heavy calls and the non-rerun label event's light calls;
* a pre-GO ready PR (no exact-head audit label) or a documentation-only PR may skip
  the heavy calls; dependency review and secret scan still must succeed;
* labeled/unlabeled events deliberately do not rerun dependency review or secret
  scan (their head's non-label run owns those scans); those light skips are
  accepted only for a ``labeled`` or ``unlabeled`` pull_request action and only
  after a single read-only exact-head check-run verification proves each skipped
  light gate already succeeded on that same head;
* merge_group runs never accept a skipped gate;
* non-PR caller runs (push/dispatch) do not schedule the sibling calls.

Failure, cancellation, timeout, missing keys, malformed results, unexpected values
and every skip outside those rules fail closed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from http.client import HTTPException
from urllib.error import HTTPError, URLError

from tools.ci.changed_scope import fast_gate_skip_allowed
from tools.deploy.wait_for_checks import (
    LookupDeadlineExceeded,
    assess_checks,
    retrieve_checks,
)

FAST_GATE_NAMES = ('changes', 'python', 'web', 'repository')
HEAVY_GATE_NAMES = ('integration', 'connected_acceptance')
LIGHT_GATE_NAMES = ('dependency_review', 'secret_scan')
SIBLING_GATE_NAMES = HEAVY_GATE_NAMES + LIGHT_GATE_NAMES
REQUIRED_NEED_NAMES = FAST_GATE_NAMES + SIBLING_GATE_NAMES
SIBLING_GATES = SIBLING_GATE_NAMES
HEAVY_GATES = frozenset(HEAVY_GATE_NAMES)
LIGHT_GATES = frozenset(LIGHT_GATE_NAMES)
REQUIRED_NEEDS = frozenset(REQUIRED_NEED_NAMES)
KNOWN_EVENTS = frozenset({'pull_request', 'merge_group', 'push', 'workflow_dispatch'})
LABEL_ACTIONS = frozenset({'labeled', 'unlabeled'})
SUCCESS = 'success'
SKIPPED = 'skipped'
SHA_PATTERN = re.compile(r'[0-9a-f]{40}')
LIGHT_GATE_CHECK_NAMES = {
    'dependency_review': 'Dependency review worker / Dependencies / introduced vulnerabilities',
    'secret_scan': 'Secret scan worker / Security / secret scan',
}


def verified_prior_light_successes(sha: str, token: str) -> frozenset[str]:
    """Return light gates whose latest exact-head check run is SUCCESS, once.

    This is a single read-only lookup, not a polling wait: a missing, pending,
    failed, cancelled or unreadable prior scan stays unverified and therefore
    cannot allow a label-event skip to pass.
    """
    if not isinstance(sha, str) or not SHA_PATTERN.fullmatch(sha):
        return frozenset()
    try:
        status = assess_checks(
            retrieve_checks(sha, token=token),
            required=tuple(LIGHT_GATE_CHECK_NAMES.values()),
        )
    except (LookupDeadlineExceeded, HTTPError, URLError, OSError, ValueError, HTTPException):
        return frozenset()
    return frozenset(
        gate for gate, check_name in LIGHT_GATE_CHECK_NAMES.items()
        if status.get(check_name) == 'SUCCESS'
    )


def _result_value(entry: object) -> str | None:
    value = entry if isinstance(entry, str) else entry.get('result') if isinstance(entry, dict) else None
    if not isinstance(value, str) or not value:
        return None
    return value.lower()


def sibling_skip_allowed(name: str, *, event: str, draft: bool, heavy: bool,
                         deferred: bool, action: str,
                         verified_light: frozenset[str] = frozenset()) -> bool:
    """Return True only for a documented PR scope exception on this gate."""
    if name not in SIBLING_GATE_NAMES:
        return False
    if event == 'merge_group':
        return False
    if event in {'push', 'workflow_dispatch'}:
        # The call jobs are deliberately not scheduled by ci.yml on these events.
        return True
    if event != 'pull_request':
        return False
    if draft:
        return True
    if name in LIGHT_GATE_NAMES and action in LABEL_ACTIONS:
        # Labeled/unlabeled events must not rerun dependency or secret scans, but
        # the skip is acceptable only with a verified prior exact-head success.
        return name in verified_light
    if name in HEAVY_GATE_NAMES:
        return deferred or not heavy
    return False


def errors(results: object, *, event: str, draft: bool = False, heavy: bool = True,
           deferred: bool = False, action: str = '',
           verified_light: frozenset[str] = frozenset()) -> list[str]:
    """Return every reason the required gate must fail closed."""
    found: list[str] = []
    if not isinstance(results, dict):
        return ['Required gate needs payload must be a JSON object']
    keys = set(results)
    expected = set(REQUIRED_NEED_NAMES)
    if keys != expected:
        found.append(
            'Required gate inventory mismatch: missing=%s unexpected=%s'
            % (sorted(expected - keys), sorted(keys - expected)))
    if event not in KNOWN_EVENTS:
        found.append(f'Unexpected workflow event for required gate: {event!r}')
    if deferred and event != 'pull_request':
        found.append('Heavy deferral is allowed only for pull_request')
    if draft and event != 'pull_request':
        found.append('Draft skip is allowed only for pull_request')

    values: dict[str, str] = {}
    for name in REQUIRED_NEED_NAMES:
        if name not in results:
            continue
        value = _result_value(results[name])
        if value is None:
            found.append(f'{name}: missing or malformed result')
            continue
        values[name] = value

    for name in FAST_GATE_NAMES:
        if name not in values:
            continue
        value = values[name]
        if value == SUCCESS:
            continue
        if value == SKIPPED and name in {'python', 'web'} and event == 'pull_request' \
                and fast_gate_skip_allowed(name, draft=draft, heavy=heavy):
            continue
        if value == SKIPPED:
            found.append(f'{name}: skip is not allowed for this scope')
        else:
            found.append(f'{name}: gate did not succeed ({value})')

    for name in SIBLING_GATE_NAMES:
        if name not in values:
            continue
        value = values[name]
        if value == SUCCESS:
            continue
        if value == SKIPPED and sibling_skip_allowed(
                name, event=event, draft=draft, heavy=heavy, deferred=deferred,
                action=action, verified_light=verified_light):
            continue
        if value == SKIPPED:
            found.append(f'{name}: skip is not allowed for this scope')
        else:
            found.append(f'{name}: gate did not succeed ({value})')
    return found


def evaluate(results: object, *, event: str, draft: bool = False, heavy: bool = True,
             deferred: bool = False, action: str = '',
             verified_light: frozenset[str] = frozenset()) -> str:
    """Return ``'pass'`` only when the explicit result evaluation has no errors."""
    return 'fail' if errors(results, event=event, draft=draft, heavy=heavy,
                            deferred=deferred, action=action,
                            verified_light=verified_light) else 'pass'


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', default=os.environ.get('RESULTS'))
    parser.add_argument('--event', default=os.environ.get('EVENT_NAME', ''))
    parser.add_argument('--action', default=os.environ.get('ACTION', ''))
    parser.add_argument('--draft', choices=('true', 'false', ''),
                        default=os.environ.get('IS_DRAFT', ''))
    parser.add_argument('--heavy', choices=('true', 'false', ''),
                        default=os.environ.get('HEAVY', ''))
    parser.add_argument('--defer-heavy', choices=('true', 'false', ''),
                        default=os.environ.get('DEFER_HEAVY', ''))
    args = parser.parse_args(argv)
    if not args.results:
        print('Required gate results payload is missing.', file=sys.stderr, flush=True)
        return 1
    try:
        results = json.loads(args.results)
    except (TypeError, ValueError):
        print('Required gate results payload is not valid JSON.', file=sys.stderr, flush=True)
        return 1
    try:
        if args.heavy not in {'true', 'false'}:
            raise ValueError('HEAVY must be exactly true or false')
        if args.defer_heavy not in {'true', 'false'}:
            raise ValueError('DEFER_HEAVY must be exactly true or false')
        if args.draft not in {'', 'true', 'false'}:
            raise ValueError('IS_DRAFT must be empty, true or false')
        event = args.event
        draft = args.draft == 'true'
        heavy = args.heavy == 'true'
        deferred = args.defer_heavy == 'true'
        action = args.action if event == 'pull_request' else ''
    except ValueError as error:
        print(f'Invalid required gate input: {error}', file=sys.stderr, flush=True)
        return 1
    verified_light: frozenset[str] = frozenset()
    if event == 'pull_request' and action in LABEL_ACTIONS and not draft:
        if isinstance(results, dict) and any(
                _result_value(results.get(name)) == SKIPPED for name in LIGHT_GATE_NAMES):
            verified_light = verified_prior_light_successes(
                os.environ.get('GATE_SHA', ''), os.environ.get('GH_TOKEN', ''))
    found = errors(results, event=event, draft=draft, heavy=heavy,
                   deferred=deferred, action=action, verified_light=verified_light)
    if found:
        for problem in found:
            print(problem, file=sys.stderr, flush=True)
        return 1
    if deferred:
        print('Required fast and light sibling gates passed; heavy validation remains DEFERRED.')
    else:
        print('Every required fast and sibling gate passed or had an allowed exact-head skip.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
