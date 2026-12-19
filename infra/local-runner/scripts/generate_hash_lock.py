#!/usr/bin/env python3
"""Generate the hash-pinned Python dependency lock baked into the local runner image.

This script is a maintainer tool only. It reads the repository's pinned
requirements files, resolves the Linux/CPython 3.12 dependency closure from
PyPI metadata, and writes a requirements file with ``--require-hashes``.
It does not install packages and does not run during jobs.
"""
from __future__ import annotations

import argparse
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from packaging.markers import Marker, default_environment
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SOURCES = (
    'requirements.txt',
    '.github/test-requirements.txt',
    '.github/docs-requirements.txt',
)
WHEEL_RE = re.compile(r'^(?P<name>.+?)-(?P<version>[^-]+)(?:-(?P<build>\d[^-]*))?-(?P<py>[^-]+)-(?P<abi>[^-]+)-(?P<plat>[^-]+)\.whl$')


def _marker_environment() -> dict[str, str]:
    env = default_environment()
    env.update({
        'os_name': 'posix',
        'sys_platform': 'linux',
        'platform_system': 'Linux',
        'platform_machine': 'x86_64',
        'python_version': '3.12',
        'python_full_version': '3.12.0',
        'implementation_name': 'cpython',
        'implementation_version': '3.12.0',
    })
    return env


def _parse_requirements(root: Path, relative: str) -> dict[str, tuple[str, str]]:
    """Return canonical-name -> (display name, exact or vetted specifier)."""
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f'requirements include escapes repository: {relative}')
    pins: dict[str, tuple[str, str]] = {}
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith(('-r ', '--requirement ')):
            included = line.split(maxsplit=1)[1].strip()
            included_path = (path.parent / included).resolve()
            nested = included_path.relative_to(root.resolve()).as_posix()
            pins.update(_parse_requirements(root, nested))
            continue
        if line.startswith(('-c ', '--constraint ')):
            raise ValueError('constraint files are not supported by this generator')
        requirement = Requirement(line)
        if requirement.extras:
            raise ValueError(f'extras are not supported in image requirements: {line}')
        key = canonicalize_name(requirement.name)
        if key in pins:
            continue
        pins[key] = (requirement.name, str(requirement.specifier))
    return pins


def _fetch_json(url: str) -> dict:
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'mjobs-local-runner-lock/1'})
            with urllib.request.urlopen(request, timeout=45) as response:
                return json.load(response)
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(1 + attempt)
    raise RuntimeError(f'could not fetch PyPI metadata for {url}: {last_error}')


def _release_json(project: str, version: str) -> dict:
    data = _fetch_json(f'https://pypi.org/pypi/{project}/{version}/json')
    info = data.get('info') or {}
    if canonicalize_name(str(info.get('name', ''))) != project:
        raise ValueError(f'PyPI returned unexpected project for {project}')
    if str(info.get('version')) != version:
        raise ValueError(f'PyPI returned unexpected version for {project}=={version}')
    return data


def _resolve_pins(root: Path, sources: tuple[str, ...]) -> tuple[dict[str, tuple[str, str]], dict[str, list[str]]]:
    pins: dict[str, tuple[str, str]] = {}
    for source in sources:
        pins.update(_parse_requirements(root, source))
    env = _marker_environment()
    queue = list(pins.items())
    resolved: dict[str, tuple[str, str]] = dict(pins)
    via: dict[str, list[str]] = {key: ['direct'] for key in pins}
    seen_metadata: dict[str, dict] = {}
    while queue:
        key, (display_name, specifier_text) = queue.pop(0)
        if specifier_text.startswith('=='):
            version = specifier_text[2:].strip()
        else:
            project = _fetch_json(f'https://pypi.org/pypi/{key}/json')
            candidates = [
                value for value in project.get('releases', {})
                if not Version(value).is_prerelease
                and SpecifierSet(specifier_text).contains(Version(value), prereleases=True)
            ]
            if not candidates:
                raise ValueError(f'no release matches {display_name}{specifier_text}')
            version = str(max(candidates, key=Version))
        data = seen_metadata.get(key)
        if data is None:
            data = _release_json(key, version)
            seen_metadata[key] = data
        if not resolved[key][1].startswith('=='):
            resolved[key] = (resolved[key][0], f'=={version}')
        for requirement_text in data.get('info', {}).get('requires_dist') or []:
            requirement = Requirement(requirement_text)
            if requirement.marker and not requirement.marker.evaluate(env):
                continue
            if requirement.extras:
                continue
            dep_key = canonicalize_name(requirement.name)
            if dep_key in resolved:
                current = resolved[dep_key][1]
                if current.startswith('=='):
                    if not SpecifierSet(requirement.specifier).contains(
                        Version(current[2:]), prereleases=True
                    ):
                        raise ValueError(
                            f'{key} requires {requirement_text}, but lock has '
                            f'{resolved[dep_key][0]}{current}'
                        )
                continue
            project = _fetch_json(f'https://pypi.org/pypi/{dep_key}/json')
            candidates = [
                value for value in project.get('releases', {})
                if not Version(value).is_prerelease
                and SpecifierSet(requirement.specifier).contains(Version(value), prereleases=True)
            ]
            if not candidates:
                raise ValueError(f'no release satisfies transitive {requirement_text}')
            version = str(max(candidates, key=Version))
            resolved[dep_key] = (requirement.name, f'=={version}')
            via[dep_key] = [f'transitive via {key}: {requirement_text}']
            queue.append((dep_key, resolved[dep_key]))
    return resolved, via


def _artifact_allowed(filename: str) -> bool:
    if filename.endswith(('.tar.gz', '.zip')):
        return True
    if not filename.endswith('.whl'):
        return False
    match = WHEEL_RE.match(filename)
    if not match:
        return False
    py = match.group('py')
    abi = match.group('abi')
    plat = match.group('plat')
    if not plat.endswith('any') and not (
        (plat.startswith('manylinux') or plat == 'linux_x86_64') and plat.endswith('x86_64')
    ):
        return False
    py_tags = py.split('.')
    abi_tags = abi.split('.')
    if 'none' in abi_tags:
        return any(tag in {'py3', 'cp312', f'cp3{minor}'} for tag in py_tags for minor in range(8, 13)) or (
            'py3' in py_tags
        )
    if any(tag.startswith('cp3') and tag[3:].isdigit() and int(tag[3:]) <= 12 for tag in py_tags):
        return 'abi3' in abi_tags or any(
            tag in {'cp312', 'cp312t'} for tag in abi_tags
        )
    return False


def build_lock(root: Path, sources: tuple[str, ...]) -> tuple[str, dict[str, str]]:
    pins, via = _resolve_pins(root, sources)
    lines = [
        '# Generated by infra/local-runner/scripts/generate_hash_lock.py.',
        '# Source pins: ' + ', '.join(sources),
        '# Target: Linux x86_64, CPython 3.12 (Ubuntu 24.04).',
        '# Install with: pip install --no-cache-dir --require-hashes -r <this file>',
        '--require-hashes',
        '',
    ]
    manifest: dict[str, str] = {}
    for key in sorted(pins):
        display_name, specifier = pins[key]
        if not specifier.startswith('=='):
            raise ValueError(f'lock entry is not exact: {display_name}{specifier}')
        version = specifier[2:].strip()
        data = _release_json(key, version)
        candidates = []
        for item in data.get('urls') or []:
            filename = str(item.get('filename', ''))
            digest = (item.get('digests') or {}).get('sha256')
            if digest and _artifact_allowed(filename):
                candidates.append((filename, str(digest)))
        if not candidates:
            raise ValueError(f'no Linux CPython 3.12 artifact found for {display_name}=={version}')
        hashes = sorted({digest for _, digest in candidates})
        manifest[f'{key}=={version}'] = hashes[0]
        via_text = ', '.join(sorted(set(via.get(key, ['direct']))))
        lines.append(f'# {via_text}')
        lines.append(f'{display_name}=={version} \\')
        for index, digest in enumerate(hashes):
            suffix = ' \\' if index < len(hashes) - 1 else ''
            lines.append(f'    --hash=sha256:{digest}{suffix}')
    lines.append('')
    return '\n'.join(lines), manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--output', type=Path, default=ROOT / 'infra/local-runner/image/requirements.lock.txt')
    parser.add_argument('--source', action='append', dest='sources')
    args = parser.parse_args()
    sources = tuple(args.sources or DEFAULT_SOURCES)
    text, _manifest = build_lock(args.root.resolve(), sources)
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding='utf-8', newline='\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
