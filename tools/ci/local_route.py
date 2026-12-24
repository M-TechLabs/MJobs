"""Say whether the local runners can take jobs right now.

Which events and repositories may use a local runner stays written in each
job's ``runs-on``. This adds availability and, for a merge group, proof that
the merge queue entry matches this run's merge commit, that every pull request
in that commit range comes from this repository, that the queue holds no fork
pull request, and, for the Docker pool, that no older active merge-group
integration run still holds a live merge queue entry after routing shards to a
local runner. The light pool needs only the fork-free commit-range proof
because its heartbeat already reports capacity. A dead or GitHub-hosted older
run does not block later groups from using the local pool. Every uncertain
case is hosted.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.client import HTTPException

LOCAL = 'mtl-local'
# The watchdog writes now + 15 minutes; anything far ahead is a mistake, not a heartbeat.
MAX_AHEAD_SECONDS = 3600
SHA = re.compile(r'^[0-9a-f]{40}$')
MERGE_GROUP_REF = re.compile(r'^refs/heads/gh-readonly-queue/.+/pr-([1-9][0-9]*)-[0-9a-f]{40}$')
MERGE_GROUP_BRANCH = re.compile(r'^gh-readonly-queue/.+/pr-([1-9][0-9]*)-[0-9a-f]{40}$')
QUEUE_QUERY = (
    'query($owner:String!,$name:String!){repository(owner:$owner,name:$name)'
    '{mergeQueue(branch:"main"){entries(first:100){pageInfo{hasNextPage} nodes{'
    'headCommit{oid} baseCommit{oid} enqueuedAt '
    'pullRequest{number isCrossRepository headRepository{isFork}}}}}}}'
)
# action_required is non-completed (for example a run awaiting approval) and
# must be treated as active rather than filtered out of the snapshot.
ACTIVE_STATUSES = frozenset({'queued', 'in_progress', 'waiting', 'requested', 'pending',
                             'action_required'})
HOSTED_RUNNER_LABELS = frozenset({'ubuntu-24.04', 'windows-latest'})
LOCAL_RUNNER_LABELS = frozenset({'self-hosted', 'mtl-local', 'mtl-local-large'})
SHARD_JOB_PREFIX = 'Integration / shard '
RUNS_PAGE_SIZE = 100
MAX_RUN_PAGES = 20


def local_available(switch: str, until: str, now: float) -> bool:
    if switch != LOCAL or not (until.isascii() and until.isdigit()):
        return False
    return now < int(until) <= now + MAX_AHEAD_SECONDS


def group_pr_number(ref: str) -> int | None:
    """Return the pull request number named by a merge group ref, or None."""
    match = MERGE_GROUP_REF.fullmatch(ref or '')
    return int(match.group(1)) if match else None


def branch_pr_number(branch: object) -> int | None:
    """Return the pull request number named by a workflow run's head branch, or None."""
    if not isinstance(branch, str):
        return None
    match = MERGE_GROUP_BRANCH.fullmatch(branch)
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


def _utc_timestamp(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def oldest_live_enqueue_time(reply: object) -> str | None:
    """Earliest enqueue time among live merge queue entries, in UTC, or None."""
    try:
        if not isinstance(reply, dict) or reply.get('errors'):
            return None
        queue = reply['data']['repository']['mergeQueue']
        if not isinstance(queue, dict):
            return None
        entries = queue['entries']
        if entries['pageInfo']['hasNextPage'] is not False:
            return None
        nodes = entries['nodes']
        if not isinstance(nodes, list) or not nodes:
            return None
        times = []
        for node in nodes:
            if not isinstance(node, dict) or not _same_repo_pr(node['pullRequest']):
                return None
            enqueued = _utc_timestamp(node['enqueuedAt'])
            if enqueued is None:
                return None
            times.append(enqueued)
        return min(times)
    except (KeyError, TypeError, AttributeError, ValueError):
        return None


def fetch_active_merge_group_runs(created_after: str) -> object:
    """List merge-group runs created since the oldest live queue entry.

    The listing is unfiltered by run status so a status transition during
    pagination cannot make an active run disappear from the snapshot. Pages
    are bounded; any incomplete listing or API failure stays hosted, and the
    caller rejects duplicate active run IDs.
    """
    since = _utc_timestamp(created_after)
    if since is None:
        return None
    runs = []
    for page in range(1, MAX_RUN_PAGES + 1):
        query = urllib.parse.urlencode({
            'event': 'merge_group',
            'created': '>=' + since,
            'per_page': str(RUNS_PAGE_SIZE),
            'page': str(page),
        })
        reply = _api_request('/repos/{owner}/{name}/actions/workflows/integration.yml/runs?'
                             + query)
        if not isinstance(reply, dict) or reply.get('errors'):
            return None
        page_runs = reply.get('workflow_runs')
        total = reply.get('total_count')
        if (not isinstance(page_runs, list) or len(page_runs) > RUNS_PAGE_SIZE
                or not isinstance(total, int) or isinstance(total, bool)
                or total < len(page_runs)):
            return None
        runs.extend(page_runs)
        if len(page_runs) < RUNS_PAGE_SIZE:
            return {'workflow_runs': runs} if total == len(runs) else None
    return None


def fetch_run_jobs(run_id: int) -> object:
    """Read the latest-attempt jobs of one workflow run; any failure returns None."""
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
        return None
    return _api_request('/repos/{owner}/{name}/actions/runs/' + str(run_id)
                        + '/jobs?filter=latest&per_page=100')


def live_queue_pr_numbers(reply: object) -> frozenset[int] | None:
    """Return pull request numbers that still hold a merge queue entry, or None."""
    try:
        if not isinstance(reply, dict) or reply.get('errors'):
            return None
        queue = reply['data']['repository']['mergeQueue']
        if not isinstance(queue, dict):
            return None
        entries = queue['entries']
        if entries['pageInfo']['hasNextPage'] is not False:
            return None
        nodes = entries['nodes']
        if not isinstance(nodes, list) or not nodes:
            return None
        numbers = []
        for node in nodes:
            if not isinstance(node, dict):
                return None
            pull = node['pullRequest']
            if not _same_repo_pr(pull):
                return None
            numbers.append(pull['number'])
        if len(numbers) != len(set(numbers)):
            return None
        return frozenset(numbers)
    except (KeyError, TypeError, AttributeError, ValueError):
        return None


def run_routed_local(reply: object) -> bool | None:
    """True when a run has a local-labelled job, False when its shards are proven hosted.

    None means the jobs reply is malformed or the routing decision is not yet
    visible (for example, only the hosted changes job exists so far).
    """
    try:
        if not isinstance(reply, dict) or reply.get('errors'):
            return None
        total = reply['total_count']
        jobs = reply['jobs']
        if (not isinstance(total, int) or isinstance(total, bool)
                or not isinstance(jobs, list) or not jobs or total != len(jobs)):
            return None
        saw_shard = False
        saw_local = False
        for job in jobs:
            if not isinstance(job, dict):
                return None
            name = job['name']
            labels = job['labels']
            if (not isinstance(name, str) or not name
                    or not isinstance(labels, list) or not labels
                    or any(not isinstance(label, str) or not label for label in labels)):
                return None
            label_set = set(labels)
            if label_set & LOCAL_RUNNER_LABELS:
                saw_local = True
            elif not label_set <= HOSTED_RUNNER_LABELS:
                return None
            if name.startswith(SHARD_JOB_PREFIX):
                saw_shard = True
        if saw_local:
            return True
        return False if saw_shard else None
    except (KeyError, TypeError, AttributeError, ValueError):
        return None


def local_wave_available(queue_reply: object, runs_reply: object, current_run: int,
                         jobs_lookup) -> bool:
    """True only when no older live merge-group run already routed local shards."""
    try:
        if not isinstance(queue_reply, dict) or queue_reply.get('errors'):
            return False
        if not isinstance(runs_reply, dict) or runs_reply.get('errors'):
            return False
        if not isinstance(current_run, int) or isinstance(current_run, bool) or current_run <= 0:
            return False
        live_prs = live_queue_pr_numbers(queue_reply)
        if live_prs is None:
            return False
        runs = runs_reply['workflow_runs']
        if not isinstance(runs, list) or not runs:
            return False
        seen = set()
        older = []
        found_current = False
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
            if run_id in seen:
                return False
            seen.add(run_id)
            pull_number = branch_pr_number(run.get('head_branch'))
            if pull_number is None:
                return False
            if run_id == current_run:
                found_current = True
            elif run_id < current_run:
                older.append((run_id, pull_number))
        if not found_current:
            return False
        for run_id, pull_number in sorted(older):
            if pull_number not in live_prs:
                continue
            routed = run_routed_local(jobs_lookup(run_id))
            if routed is None:
                return False
            if routed:
                return False
        return True
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def _fork_free_merge_group_queue() -> object | None:
    group_pr = group_pr_number(os.environ.get('GITHUB_REF', ''))
    run_sha = os.environ.get('GITHUB_SHA', '')
    if group_pr is None or not _valid_sha(run_sha):
        return None
    queue_reply = fetch_queue()
    return queue_reply if queue_run_is_fork_free(queue_reply, group_pr, run_sha, commit_on_main) else None


def merge_group_fork_free() -> bool:
    """True only when this merge commit binds to a fork-free commit range on main."""
    return _fork_free_merge_group_queue() is not None


def merge_group_is_fork_free() -> bool:
    queue_reply = _fork_free_merge_group_queue()
    if queue_reply is None:
        return False
    try:
        current_run = int(os.environ.get('GITHUB_RUN_ID', ''))
    except ValueError:
        return False
    since = oldest_live_enqueue_time(queue_reply)
    if since is None:
        return False
    return local_wave_available(queue_reply, fetch_active_merge_group_runs(since), current_run,
                                fetch_run_jobs)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--light-pool', action='store_true',
                        help='check only the fork-free merge-group proof (no Docker wave listing)')
    args = parser.parse_args([] if argv is None else argv)
    local = local_available(os.environ.get('MJOBS_LOCAL_SWITCH', ''),
                            os.environ.get('MJOBS_LOCAL_UNTIL', ''), time.time())
    if local and os.environ.get('GITHUB_EVENT_NAME') == 'merge_group':
        local = merge_group_fork_free() if args.light_pool else merge_group_is_fork_free()
    line = f'local={str(local).lower()}'
    print(line)
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
