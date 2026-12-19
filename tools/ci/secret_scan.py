"""Run a checksum-pinned Gitleaks release and retain only redacted local results."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tarfile
import tempfile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]


def _run_git(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ['git', *arguments], cwd=root,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
    )


def _commit(root: Path, revision: object) -> str | None:
    if not isinstance(revision, str):
        return None
    if not revision or revision.startswith('-') or any(character.isspace() for character in revision):
        return None
    value = revision
    if re.fullmatch(r'[0-9a-fA-F]{40}', value) and value != value.lower():
        return None
    if set(value) <= {'0'}:
        return None
    result = _run_git(root, 'rev-parse', '--verify', '--quiet', f'{value}^{{commit}}')
    commit = result.stdout.strip()
    return commit if result.returncode == 0 and commit else None


def _event_payload(env: dict[str, str]) -> dict:
    path = env.get('GITHUB_EVENT_PATH')
    if not path:
        return {}
    try:
        payload = json.loads(Path(path).read_text('utf-8'))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _resolve_pull_request_base(root: Path, env: dict[str, str], payload: dict) -> str | None:
    explicit_candidates: list[str] = []

    def add_explicit(value: object) -> None:
        if value is None:
            return
        if not isinstance(value, str):
            raise RuntimeError(
                'Provided explicit pull request base SHA is invalid; refusing an unscoped secret scan')
        if value == '':
            return
        explicit_candidates.append(value)

    add_explicit(env.get('PR_BASE_SHA'))
    add_explicit(env.get('MERGE_GROUP_BASE_SHA'))
    pull_request = payload.get('pull_request')
    if isinstance(pull_request, dict):
        base = pull_request.get('base')
        if isinstance(base, dict) and 'sha' in base:
            add_explicit(base.get('sha'))
    merge_group = payload.get('merge_group')
    if isinstance(merge_group, dict) and 'base_sha' in merge_group:
        add_explicit(merge_group.get('base_sha'))
    resolved_explicit: list[str] = []
    for candidate in explicit_candidates:
        commit = _commit(root, candidate)
        if commit is None:
            raise RuntimeError(
                'Provided explicit pull request base SHA could not be resolved; refusing an unscoped secret scan')
        resolved_explicit.append(commit)
    if resolved_explicit:
        if len(set(resolved_explicit)) > 1:
            raise RuntimeError(
                'Conflicting explicit pull request base SHAs were supplied; refusing an unscoped secret scan')
        return resolved_explicit[0]
    base_refs: list[str] = []
    for name in (env.get('GITHUB_BASE_REF'), env.get('PR_BASE_REF')):
        if isinstance(name, str) and name.strip():
            base_refs.append(name.strip())
    if base_refs:
        for name in base_refs:
            for candidate in (f'origin/{name}', name):
                commit = _commit(root, candidate)
                if commit:
                    return commit
        raise RuntimeError(
            'Provided pull request base ref could not be resolved; refusing an unscoped secret scan')
    for candidate in ('origin/main', 'main'):
        commit = _commit(root, candidate)
        if commit:
            return commit
    return None


def _tip_range(root: Path, head: str) -> str:
    parent = _commit(root, f'{head}^1')
    if parent is not None:
        return f'{parent}..{head}'
    shallow = _run_git(root, 'rev-parse', '--is-shallow-repository')
    if shallow.returncode == 0 and shallow.stdout.strip() == 'true':
        raise RuntimeError(
            'Shallow clone lacks the pushed commit first parent; refusing a partial secret scan')
    # A true root commit has no parent; scanning it alone is the complete tip range.
    return head


def _resolve_head(root: Path, env: dict[str, str]) -> str | None:
    github_sha = env.get('GITHUB_SHA')
    if github_sha is None or github_sha == '':
        return _commit(root, 'HEAD')
    head = _commit(root, github_sha)
    if head is None:
        raise RuntimeError(
            'Provided GITHUB_SHA commit is unavailable; refusing an unscoped secret scan')
    return head


def _require_nonempty_range(root: Path, base: str, head: str, label: str) -> None:
    if base == head:
        raise RuntimeError(f'{label} base equals head; refusing an empty secret scan')
    count = _run_git(root, 'rev-list', '--count', f'{base}..{head}')
    if count.returncode != 0:
        raise RuntimeError(f'Unable to count {label.lower()} commits; refusing an unscoped secret scan')
    if count.stdout.strip() in {'', '0'}:
        raise RuntimeError(f'{label} range contains no commits; refusing an empty secret scan')


def resolve_log_opts(root: Path, env: dict[str, str], config: dict) -> str:
    """Return a git revision range limited to the commits relevant to this run."""
    payload = _event_payload(env)
    event = str(env.get('GITHUB_EVENT_NAME', '')).strip()
    head = _resolve_head(root, env)
    if event in {'pull_request', 'merge_group'}:
        base = _resolve_pull_request_base(root, env, payload)
        if base is None:
            raise RuntimeError('Unable to resolve the pull request base commit for a scoped secret scan')
        if head is None:
            raise RuntimeError('Unable to resolve the pull request head commit for a scoped secret scan')
        _require_nonempty_range(root, base, head, 'Pull request')
        if _run_git(root, 'merge-base', base, head).returncode != 0:
            raise RuntimeError('Pull request base and head do not share history; refusing an unscoped secret scan')
        return f'{base}..{head}'
    if event == 'push':
        before = env.get('PUSH_BEFORE_SHA')
        if before is None or before == '':
            before = payload.get('before')
        if head is None:
            raise RuntimeError('Unable to resolve the pushed commit for a scoped secret scan')
        if before is None or before == '':
            return _tip_range(root, head)
        if not isinstance(before, str):
            raise RuntimeError('Pushed before value is invalid; refusing an unscoped secret scan')
        if set(before) <= {'0'}:
            return _tip_range(root, head)
        before_commit = _commit(root, before)
        if before_commit is None:
            raise RuntimeError('Unable to resolve the pushed before commit; refusing an unscoped secret scan')
        if before_commit == head:
            raise RuntimeError('Pushed before and head are identical; refusing an empty secret scan')
        if _run_git(root, 'merge-base', '--is-ancestor', before_commit, head).returncode != 0:
            raise RuntimeError(
                'Pushed before commit is not an ancestor of the pushed head; refusing an unscoped secret scan after a history rewrite')
        return f'{before_commit}..{head}'
    if head is None:
        raise RuntimeError('Unable to resolve the main commit for a scoped secret scan')
    # The main scan floor is strictly reviewed configuration; never infer or
    # fall back to another revision when it is missing, invalid or unavailable.
    floor = config.get('main_history_floor') if isinstance(config, dict) else None
    if not isinstance(floor, str) or not re.fullmatch(r'[0-9a-f]{40}', floor):
        raise RuntimeError('Configured main history floor must be a reviewed full commit SHA; refusing an unscoped secret scan')
    floor_commit = _commit(root, floor)
    if floor_commit is None:
        raise RuntimeError('Configured main history floor commit is unavailable; refusing an unscoped secret scan')
    _require_nonempty_range(root, floor_commit, head, 'Main history floor')
    if _run_git(root, 'merge-base', '--is-ancestor', floor_commit, head).returncode != 0:
        raise RuntimeError('Main history floor commit is not an ancestor of the target commit; refusing an unscoped secret scan')
    return f'{floor_commit}..{head}'


def main(env: dict[str, str] | None = None) -> int:
    config = json.loads((ROOT / '.github/secret-scanner.json').read_text('utf-8'))
    if platform.system() != 'Linux' or platform.machine() not in {'x86_64', 'AMD64'}:
        raise SystemExit('This pinned runner binary requires Linux x64; use the verified local platform binary for other hosts.')
    url = f'https://github.com/gitleaks/gitleaks/releases/download/v{config["version"]}/{config["archive"]}'
    with tempfile.TemporaryDirectory(prefix='mjobs-secret-scan-') as directory:
        root = Path(directory)
        archive = root / 'scanner.tar.gz'
        with urlopen(url, timeout=60) as response:
            data = response.read(50 * 1024 * 1024 + 1)
        if len(data) > 50 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != config['sha256']:
            raise RuntimeError('Downloaded scanner does not match the reviewed SHA-256')
        archive.write_bytes(data)
        with tarfile.open(archive, 'r:gz') as package:
            member = package.getmember('gitleaks')
            if not member.isfile() or member.size > 100 * 1024 * 1024:
                raise RuntimeError('Unexpected scanner archive member')
            stream = package.extractfile(member)
            if stream is None:
                raise RuntimeError('Scanner binary missing')
            executable = root / 'gitleaks'
            executable.write_bytes(stream.read())
            executable.chmod(0o700)
        log_opts = resolve_log_opts(ROOT, dict(os.environ) if env is None else dict(env), config)
        output = ROOT / 'outputs/ci'
        output.mkdir(parents=True, exist_ok=True)
        result = subprocess.run([str(executable), 'git', str(ROOT), f'--log-opts={log_opts}',
                                 '--redact', '--no-banner', '--report-format', 'json',
                                 '--report-path', str(output / 'secret-scan-redacted.json'),
                                 '--gitleaks-ignore-path', str(ROOT / '.gitleaksignore')],
                                cwd=ROOT, timeout=600,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print('Scanner result:', 'PASS' if result.returncode == 0 else 'FAIL - investigate redacted findings')
        return result.returncode


if __name__ == '__main__':
    raise SystemExit(main())
