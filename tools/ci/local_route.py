"""Say whether the local runners can take jobs right now.

Which events and repositories may use a local runner stays written in each
job's ``runs-on``. This adds availability and, for a merge group, that the
merge queue's members are known and come from this repository. Every uncertain
case is hosted.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request

LOCAL = 'mtl-local'
# The watchdog writes now + 15 minutes; anything far ahead is a mistake, not a heartbeat.
MAX_AHEAD_SECONDS = 3600
MERGE_GROUP_REF = re.compile(r'^refs/heads/gh-readonly-queue/.+/pr-([1-9][0-9]*)-[0-9a-f]{40}$')
QUEUE_QUERY = (
    'query($owner:String!,$name:String!){repository(owner:$owner,name:$name)'
    '{mergeQueue(branch:"main"){entries(first:100){pageInfo{hasNextPage} nodes{'
    'pullRequest{number isCrossRepository headRepository{isFork}}}}}}}'
)


def local_available(switch: str, until: str, now: float) -> bool:
    if switch != LOCAL or not (until.isascii() and until.isdigit()):
        return False
    return now < int(until) <= now + MAX_AHEAD_SECONDS


def group_pr_number(ref: str) -> int | None:
    """Return the pull request number named by a merge group ref, or None."""
    match = MERGE_GROUP_REF.fullmatch(ref or '')
    return int(match.group(1)) if match else None


def queue_is_fork_free(reply: object, group_pr: int | None) -> bool:
    """True only when every queue entry is a same-repository PR and the group PR is listed."""
    try:
        if not isinstance(reply, dict) or reply.get('errors'):
            return False
        queue = reply['data']['repository']['mergeQueue']
        if queue is None:
            return False
        entries = queue['entries']
        if entries['pageInfo']['hasNextPage'] is not False:
            return False
        nodes = entries['nodes']
        if not isinstance(nodes, list) or not nodes or group_pr is None:
            return False
        numbers = []
        for node in nodes:
            pull = node['pullRequest']
            if pull['isCrossRepository'] is not False:
                return False
            head_repo = pull['headRepository']
            if head_repo is None or head_repo['isFork'] is not False:
                return False
            number = pull['number']
            if not isinstance(number, int) or isinstance(number, bool):
                return False
            numbers.append(number)
        return group_pr in numbers
    except (KeyError, TypeError, AttributeError):
        return False


def fetch_queue() -> object:
    """Read the active merge queue with the workflow token; any failure returns None."""
    token = os.environ.get('GH_TOKEN', '')
    owner, _, name = os.environ.get('GITHUB_REPOSITORY', '').partition('/')
    if not token or not owner or not name:
        return None
    request = urllib.request.Request(
        os.environ.get('GITHUB_GRAPHQL_URL', 'https://api.github.com/graphql'),
        data=json.dumps({'query': QUEUE_QUERY, 'variables': {'owner': owner, 'name': name}}).encode('utf-8'),
        headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def merge_group_is_fork_free() -> bool:
    group_pr = group_pr_number(os.environ.get('GITHUB_REF', ''))
    if group_pr is None:
        return False
    return queue_is_fork_free(fetch_queue(), group_pr)


def main() -> int:
    local = local_available(os.environ.get('MJOBS_LOCAL_SWITCH', ''),
                            os.environ.get('MJOBS_LOCAL_UNTIL', ''), time.time())
    if local and os.environ.get('GITHUB_EVENT_NAME') == 'merge_group':
        local = merge_group_is_fork_free()
    line = f'local={str(local).lower()}'
    print(line)
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
