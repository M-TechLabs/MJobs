"""Read-only dispatch admission, loaded only from protected main bootstrap bytes."""
from __future__ import annotations

import json
import os
import re
from urllib.request import Request, urlopen


def validate(pr: dict, *, repository: str, number: str, head: str, base: str, run_sha: str, source_sha: str = '') -> dict[str, str]:
    if (not re.fullmatch(r'[1-9][0-9]*', number)
            or not all(re.fullmatch(r'[0-9a-f]{40}', value) for value in (head, base, run_sha))):
        raise ValueError('Missing or malformed dispatch identity')
    if (pr.get('number') != int(number) or pr.get('state') != 'open'
            or pr.get('head', {}).get('sha') != head or run_sha != head
            or pr.get('base', {}).get('sha') != base or pr.get('base', {}).get('ref') != 'main'):
        raise ValueError('Dispatch no longer matches the authoritative PR head and base')
    for side in ('head', 'base'):
        repo = pr.get(side, {}).get('repo', {})
        if repo.get('full_name') != repository or repo.get('fork') is not False:
            raise ValueError('Dispatch requires a same-repository non-fork PR')
    if not any(isinstance(label, dict) and label.get('name') == f'audit-go:{head}'
               for label in pr.get('labels', [])):
        raise ValueError('Independent exact-head audit GO required for dispatch')
    if source_sha and (not re.fullmatch(r'[0-9a-f]{40}', source_sha)
                       or source_sha != pr.get('merge_commit_sha')):
        raise ValueError('Dispatch source must match the authoritative PR merge tree')
    return {'trusted_base_sha': base, 'audit_go': 'true'}


def main() -> None:
    repository = os.environ['GITHUB_REPOSITORY']
    number = os.environ.get('DISPATCH_PR_NUMBER', '')
    if not re.fullmatch(r'[\w.-]+/[\w.-]+', repository) or not re.fullmatch(r'[1-9][0-9]*', number):
        raise ValueError('Missing or malformed dispatch repository/PR identity')
    request = Request(f'https://api.github.com/repos/{repository}/pulls/{number}', headers={
        'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
        'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
    })
    with urlopen(request, timeout=20) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError('Oversized PR response')
    outputs = validate(json.loads(raw), repository=repository, number=number,
                       head=os.environ.get('DISPATCH_GO_HEAD', ''),
                       base=os.environ.get('DISPATCH_BASE_SHA', ''), run_sha=os.environ['GITHUB_SHA'],
                       source_sha=os.environ.get('DISPATCH_SOURCE_SHA', ''))
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as handle:
        handle.writelines(f'{key}={value}\n' for key, value in outputs.items())


if __name__ == '__main__':
    main()
