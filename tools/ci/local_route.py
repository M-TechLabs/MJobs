"""Say whether the local runners can take jobs right now.

Which events and repositories may use a local runner stays written in each
job's ``runs-on``. This adds availability and, for a merge group, proof that
the merge queue entry matches this run's merge commit, that every pull request
in that commit range comes from this repository, that the queue holds no fork
pull request, and that this is the oldest active merge-group integration run.
Every uncertain case is hosted.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from http.client import HTTPException

LOCAL = 'mtl-local'
# The watchdog writes now + 15 minutes; anything far ahead is a mistake, not a heartbeat.
MAX_AHEAD_SECONDS = 3600
SHA = re.compile(r'^[0-9a-f]{40}$')
MERGE_GROUP_REF = re.compile(r'^refs/heads/gh-readonly-queue/.+/pr-([1-9][0-9]*)-[0-9a-f]{40}$')
QUEUE_QUERY = (
    'query($owner:String!,$name:String!){repository(owner:$owner,name:$name)'
    '{mergeQueue(branch:"main"){entries(first:100){pageInfo{hasNextPage} nodes{'
    'headCommit{oid} baseCommit{oid} '
    'pullRequest{number isCrossRepository headRepository{isFork}}}}}}}'
)
ACTIVE_STATUSES = frozenset({'queued', 'in_progress', 'waiting', 'requested', 'pending'})


def local_available(switch: str, until: str, now: float) -> bool:
    if switch != LOCAL or not (until.isascii() and until.isdigit()):
        return False
    return now < int(until) <= now + MAX_AHEAD_SECONDS


def group_pr_number(ref: str) -> int | None:
    """Return the pull request number named by a merge group ref, or None."""
    match = MERGE_GROUP_REF.fullmatch(ref or '')
    return int(match.group(1)) if match else None


def _valid_sha(value: object) -> bool:
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def _same_repo_pr(pull: object) -> bool:
    if not isinstance(pull, dict):
        return False
    number = pull.get('number')
    if not isinstance(number, int) or isinstance(number, bool):
        return False
    if pull.get('isCrossRepository') is not False:
        return False
    head_repo = pull.get('headRepository')
    return isinstance(head_repo, dict) and head_repo.get('isFork') is False


def _commit_oid(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    oid = value.get('oid')
    return oid if _valid_sha(oid) else None


def queue_run_is_fork_free(reply: object, group_pr: int | None, run_sha: str,
                           base_on_main) -> bool:
    """True only when this run's merge commit binds to a fork-free queue entry.

    The entry naming the merge-group PR must carry this run's merge commit as
    its headCommit. Walking baseCommit through other entries covers every
    queued pull request included in that commit range; the remaining base
    commit must be verified on main by ``base_on_main``.
    """
    try:
        if not isinstance(reply, dict) or reply.get('errors'):
            return False
        if not _valid_sha(run_sha):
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
        by_head = {}
        matched = []
        for node in nodes:
            if not isinstance(node, dict):
                return False
            pull = node['pullRequest']
            if not _same_repo_pr(pull):
                return False
            head = node.get('headCommit')
            base = node.get('baseCommit')
            if head is None:
                # Entries behind the active group may already have a target base
                # commit (for example UNMERGEABLE entries); without a headCommit
                # they are not part of this run's commit range.
                if base is not None and _commit_oid(base) is None:
                    return False
            else:
                head_oid = _commit_oid(head)
                base_oid = _commit_oid(base)
                if head_oid is None or base_oid is None or head_oid == base_oid:
                    return False
                if head_oid in by_head:
                    return False
                by_head[head_oid] = node
            if pull['number'] == group_pr:
                matched.append(node)
        if len(matched) != 1:
            return False
        entry = matched[0]
        if _commit_oid(entry.get('headCommit')) != run_sha:
            return False
        seen = {run_sha}
        current = entry
        while True:
            base_oid = _commit_oid(current.get('baseCommit'))
            if base_oid is None or base_oid in seen:
                return False
            included = by_head.get(base_oid)
            if included is None:
                return bool(base_on_main(base_oid))
            if not _same_repo_pr(included['pullRequest']):
                return False
            seen.add(base_oid)
            current = included
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def _api_request(path: str) -> dict | None:
    token = os.environ.get('GH_TOKEN', '')
    owner, _, name = os.environ.get('GITHUB_REPOSITORY', '').partition('/')
    if not token or not owner or not name:
        return None
    api = os.environ.get('GITHUB_API_URL', 'https://api.github.com').rstrip('/')
    request = urllib.request.Request(
        api + path.format(owner=owner, name=name),
        headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json'},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)
    except (OSError, ValueError, HTTPException):
        return None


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
            reply = json.load(response)
    except (OSError, ValueError, HTTPException):
        return None
    return reply if isinstance(reply, dict) else None


def commit_on_main(base_oid: str) -> bool:
    """True only when GitHub confirms ``base_oid`` is main itself or an ancestor of main."""
    if not _valid_sha(base_oid):
        return False
    reply = _api_request('/repos/{owner}/{name}/compare/' + base_oid + '...main')
    return (isinstance(reply, dict) and reply.get('status') in {'identical', 'ahead'}
            and reply.get('behind_by') == 0)


def fetch_active_merge_group_runs() -> object:
    """List integration merge-group runs so only the oldest active one may claim local shards."""
    return _api_request('/repos/{owner}/{name}/actions/workflows/integration.yml/runs'
                        '?event=merge_group&per_page=50')


def is_oldest_active_merge_group(reply: object, current_run: int | None) -> bool:
    try:
        if not isinstance(reply, dict) or reply.get('errors'):
            return False
        if not isinstance(current_run, int) or isinstance(current_run, bool) or current_run <= 0:
            return False
        runs = reply['workflow_runs']
        if not isinstance(runs, list):
            return False
        active = []
        for run in runs:
            if not isinstance(run, dict) or run.get('event') != 'merge_group':
                return False
            status = run.get('status')
            if not isinstance(status, str):
                return False
            if status == 'completed':
                continue
            if status not in ACTIVE_STATUSES:
                return False
            run_id = run.get('id')
            if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
                return False
            active.append(run_id)
        return bool(active) and current_run in active and min(active) == current_run
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def merge_group_is_fork_free() -> bool:
    group_pr = group_pr_number(os.environ.get('GITHUB_REF', ''))
    run_sha = os.environ.get('GITHUB_SHA', '')
    if group_pr is None or not _valid_sha(run_sha):
        return False
    if not queue_run_is_fork_free(fetch_queue(), group_pr, run_sha, commit_on_main):
        return False
    try:
        current_run = int(os.environ.get('GITHUB_RUN_ID', ''))
    except ValueError:
        return False
    return is_oldest_active_merge_group(fetch_active_merge_group_runs(), current_run)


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
