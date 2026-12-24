"""Decide whether a change needs the heavy hosted jobs (integration shards, Compose).

Documentation-only pull-request changes may skip the heavy jobs
through a job-level ``if``. Every uncertain case fails safe to ``heavy=true``.
"""
from __future__ import annotations

import os
import subprocess
import sys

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
    """Only draft or docs-only PR heads may skip fast jobs; queue callers force heavy=True."""
    return job in {'python', 'web'} and (draft or not heavy)


def heavy_job_should_run(event: str, *, draft: bool, heavy: bool, audit_go: bool = False) -> bool:
    """PR and dispatch heavy work needs exact-head GO; merge groups and pushes always run."""
    if event == 'pull_request':
        return audit_go and heavy and not draft
    if event == 'workflow_dispatch':
        return audit_go and heavy
    return True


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
    line = f'heavy={"true" if heavy else "false"}'
    print(line)
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
