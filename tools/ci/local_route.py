"""Say whether the local runners can take jobs right now.

Which events and repositories may use a local runner stays written in each
job's ``runs-on``. This adds availability and, for a merge group, whether any
queued pull request comes from a fork. Every uncertain case is hosted.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request

LOCAL = 'mtl-local'
# The watchdog writes now + 15 minutes; anything far ahead is a mistake, not a heartbeat.
MAX_AHEAD_SECONDS = 3600


def local_available(switch: str, until: str, now: float) -> bool:
    if switch != LOCAL or not (until.isascii() and until.isdigit()):
        return False
    return now < int(until) <= now + MAX_AHEAD_SECONDS


QUEUE_QUERY = ('query($owner:String!,$name:String!){repository(owner:$owner,name:$name){mergeQueue(branch:"main")'
               '{entries(first:100){pageInfo{hasNextPage} nodes{pullRequest{isCrossRepository}}}}}}')


def queue_is_fork_free(reply: object) -> bool:
    try:
        entries = reply['data']['repository']['mergeQueue']['entries']
        if reply.get('errors') or entries['pageInfo']['hasNextPage'] is not False or not entries['nodes']:
            return False
        return all(node['pullRequest']['isCrossRepository'] is False for node in entries['nodes'])
    except (KeyError, TypeError, AttributeError):
        return False


def fetch_queue() -> object:
    owner, _, name = os.environ.get('GITHUB_REPOSITORY', '').partition('/')
    request = urllib.request.Request(
        os.environ.get('GITHUB_GRAPHQL_URL', 'https://api.github.com/graphql'),
        data=json.dumps({'query': QUEUE_QUERY, 'variables': {'owner': owner, 'name': name}}).encode(),
        headers={'Authorization': 'Bearer ' + os.environ.get('GH_TOKEN', '')})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def main() -> int:
    local = local_available(os.environ.get('MJOBS_LOCAL_SWITCH', ''),
                            os.environ.get('MJOBS_LOCAL_UNTIL', ''), time.time())
    if local and os.environ.get('GITHUB_EVENT_NAME') == 'merge_group':
        local = queue_is_fork_free(fetch_queue())
    line = f'local={str(local).lower()}'
    print(line)
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
