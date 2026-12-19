#!/usr/bin/env python3
"""Fail closed when PR dependency files differ from the local runner image lock.

The local runner image bakes Python dependencies at build time.  This step runs
before any advisory Python test command and compares every dependency-defining
file in the checked-out PR with the hashes recorded in the image's versions.lock.
It is deliberately dependency-free (stdlib only) and never installs anything.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path


def _discover(root: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    patterns = (
        'requirements*',
        'pyproject.toml',
        'setup.py',
        'setup.cfg',
        'Pipfile',
        'Pipfile.lock',
        'poetry.lock',
        'uv.lock',
        'environment.yml',
        'environment.yaml',
        'conda*.yml',
        'conda*.yaml',
    )
    for pattern in patterns:
        for path in root.glob(pattern):
            if path.is_file():
                found[path.relative_to(root).as_posix()] = path
    github_dir = root / '.github'
    if github_dir.is_dir():
        for path in github_dir.iterdir():
            name = path.name.lower()
            if path.is_file() and 'requirements' in name and name.endswith(('.txt', '.lock')):
                found[path.relative_to(root).as_posix()] = path
    return found


def _sha256(path: Path) -> str:
    """Hash dependency text with CRLF/CR normalized to LF.

    Fresh checkouts differ by platform line endings (Windows CRLF vs Linux
    LF); normalization keeps drift detection semantic without trusting a
    platform-specific export.
    """
    data = path.read_bytes().replace(b'\r\n', b'\n').replace(b'\r', b'\n')
    return hashlib.sha256(data).hexdigest()


def check_dependency_drift(root: Path, lock_path: Path) -> list[str]:
    root = root.resolve()
    errors: list[str] = []
    try:
        lock = json.loads(lock_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        return [f'cannot read dependency lock {lock_path}: {exc.__class__.__name__}']
    if not isinstance(lock, dict) or lock.get('schema_version') != 1:
        return ['dependency lock must be a schema_version 1 JSON object']
    python_lock = lock.get('python')
    if not isinstance(python_lock, dict):
        return ['dependency lock is missing the python section']
    recorded = python_lock.get('repo_files')
    if not isinstance(recorded, dict) or not recorded:
        return ['dependency lock is missing python.repo_files hashes']

    discovered = _discover(root)
    expected_paths = set(recorded)
    actual_paths = set(discovered)
    for extra in sorted(actual_paths - expected_paths):
        errors.append(
            f'dependency file is not recorded in the runner image lock: {extra} '
            '(rebuild the pinned runner image before using local advisory CI)'
        )
    for missing in sorted(expected_paths - actual_paths):
        errors.append(
            f'dependency file recorded in the runner image lock is missing: {missing}'
        )
    for relative in sorted(expected_paths & actual_paths):
        expected = recorded[relative]
        actual = _sha256(discovered[relative])
        if not isinstance(expected, str) or len(expected) != 64:
            errors.append(f'dependency lock has invalid sha256 for {relative}')
        elif actual != expected:
            errors.append(
                f'dependency drift: {relative} sha256 {actual} != image lock {expected} '
                '(rebuild the pinned runner image before trusting local advisory CI)'
            )

    image_lock = python_lock.get('requirements_lock')
    image_lock_sha = python_lock.get('requirements_lock_sha256')
    if image_lock and image_lock_sha:
        path = (root / image_lock).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            errors.append(f'baked requirements lock is missing from checkout: {image_lock}')
        elif _sha256(path) != image_lock_sha:
            errors.append(
                f'dependency drift: {image_lock} differs from the pinned image lock hash'
            )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path.cwd())
    default_lock = Path('/opt/mjobs/versions.lock')
    if not default_lock.is_file():
        default_lock = Path.cwd() / 'infra/local-runner/versions.lock'
    parser.add_argument('--lock', type=Path, default=default_lock)
    args = parser.parse_args(argv)
    errors = check_dependency_drift(args.root, args.lock)
    if errors:
        for error in errors:
            print(f'DEPENDENCY DRIFT: {error}')
        return 1
    print('Dependency drift check: PASS (PR dependency files match the pinned runner image lock)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
