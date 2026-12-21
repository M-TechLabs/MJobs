"""Decide whether a change needs the heavy hosted jobs (integration shards, Compose).

Documentation-only pull-request changes may skip the heavy jobs
through a job-level ``if``. Every uncertain case fails safe to ``heavy=true``.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

HEAVY_PREFIXES = ('.github/', 'tools/ci/')
EVENTS_WITH_DIFF = {'pull_request', 'merge_group'}


def is_docs_only(paths: list[str]) -> bool:
    if not paths:
        return False
    return all(not path.startswith(HEAVY_PREFIXES)
               and (path.startswith('docs/') or ('/' not in path and path.endswith('.md')))
               for path in paths)


def heavy_required(event: str, paths: list[str] | None) -> bool:
    if event != 'pull_request' or paths is None:
        return True
    return not is_docs_only(paths)


def fast_gate_skip_allowed(job: str, *, draft: bool, heavy: bool) -> bool:
    """After GO, only docs-only PR heads may skip expensive fast jobs."""
    return job in {'python', 'web'} and not heavy


def audit_go_present(event: str, payload: dict) -> bool:
    """Coordinator attestation, never comment parsing or runner authorization.

    GitHub restricts label application to repository collaborators. The coordinator
    alone reserves this namespace after independently reviewing the exact head.
    """
    if event != 'pull_request':
        return True
    pr = payload.get('pull_request', {})
    sha = pr.get('head', {}).get('sha', '')
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        return False
    return any(label.get('name') == f'audit-go:{sha}' for label in pr.get('labels', [])
               if isinstance(label, dict))


def heavy_job_should_run(event: str, *, draft: bool, heavy: bool, audit_go: bool = False) -> bool:
    """All non-PR runs are full; PR heavy work needs an exact-head attestation."""
    return event != 'pull_request' or (audit_go and heavy)


def changed_paths() -> list[str] | None:
    # --no-renames reports both sides of a rename, so a move into docs/ still lists the old path.
    result = subprocess.run(['git', 'diff', '--name-only', '--no-renames', 'HEAD^1', 'HEAD'],
                            capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return None
    return [line for line in result.stdout.splitlines() if line]


def main() -> int:
    event = os.environ.get('GITHUB_EVENT_NAME', '')
    paths = changed_paths() if event in EVENTS_WITH_DIFF else None
    heavy = heavy_required(event, paths)
    payload = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text()) if event == 'pull_request' else {}
    audit_go = audit_go_present(event, payload)
    line = f'audit_go={str(audit_go).lower()}\nheavy={"true" if heavy else "false"}'
    print(line)
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
