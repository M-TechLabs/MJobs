"""Run a checksum-pinned Gitleaks release and retain only redacted local results."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import tarfile
import tempfile
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
# Main-only history scanning starts at the merge commit that landed PR #1775
# (the commit that cleared the synthetic fixtures from the current tree).
# Older reviewed main history is already covered by the exact historical
# fingerprints in .gitleaksignore; scanning it again would require re-adding
# fingerprints for transient PR branch commits that never reached main's tree.
DEFAULT_MAIN_HISTORY_FLOOR = '4bc80a7600faf60d9aab90f812771c865cce4144'


def _run_git(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ['git', *arguments], cwd=root,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
    )


def _commit(root: Path, revision: object) -> str | None:
    if not isinstance(revision, str):
        return None
    value = revision.strip()
    if not value or value.startswith('-') or any(character.isspace() for character in value):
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
    candidates: list[str] = []
    for value in (env.get('PR_BASE_SHA'), env.get('MERGE_GROUP_BASE_SHA')):
        if value:
            candidates.append(value)
    pull_request = payload.get('pull_request')
    if isinstance(pull_request, dict):
        base = pull_request.get('base')
        if isinstance(base, dict) and isinstance(base.get('sha'), str):
            candidates.append(base['sha'])
    merge_group = payload.get('merge_group')
    if isinstance(merge_group, dict) and isinstance(merge_group.get('base_sha'), str):
        candidates.append(merge_group['base_sha'])
    for name in (env.get('GITHUB_BASE_REF'), env.get('PR_BASE_REF')):
        if name:
            candidates.extend((f'origin/{name}', name))
    candidates.extend(('origin/main', 'main'))
    for candidate in candidates:
        commit = _commit(root, candidate)
        if commit:
            return commit
    return None


def _tip_range(root: Path, head: str) -> str:
    parent = _commit(root, f'{head}^1')
    return f'{parent}..{head}' if parent else head


def resolve_log_opts(root: Path, env: dict[str, str], config: dict) -> str:
    """Return a git revision range limited to the commits relevant to this run."""
    payload = _event_payload(env)
    event = str(env.get('GITHUB_EVENT_NAME', '')).strip()
    head = _commit(root, env.get('GITHUB_SHA')) or _commit(root, 'HEAD')
    if event in {'pull_request', 'merge_group'}:
        base = _resolve_pull_request_base(root, env, payload)
        if base is None:
            raise RuntimeError('Unable to resolve the pull request base commit for a scoped secret scan')
        if head is None:
            raise RuntimeError('Unable to resolve the pull request head commit for a scoped secret scan')
        if _run_git(root, 'merge-base', base, head).returncode != 0:
            raise RuntimeError('Pull request base and head do not share history; refusing an unscoped secret scan')
        return f'{base}..{head}'
    if event == 'push':
        before = env.get('PUSH_BEFORE_SHA') or payload.get('before')
        before_commit = _commit(root, before)
        if head is None:
            raise RuntimeError('Unable to resolve the pushed commit for a scoped secret scan')
        if (before_commit and before_commit != head
                and _run_git(root, 'merge-base', '--is-ancestor', before_commit, head).returncode == 0):
            return f'{before_commit}..{head}'
        return _tip_range(root, head)
    if head is None:
        raise RuntimeError('Unable to resolve the main commit for a scoped secret scan')
    floor = config.get('main_history_floor') or env.get('SECRET_SCAN_MAIN_FLOOR') or DEFAULT_MAIN_HISTORY_FLOOR
    floor_commit = _commit(root, floor)
    if floor_commit is None:
        raise RuntimeError('Configured main history floor commit is unavailable; refusing an unscoped secret scan')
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
