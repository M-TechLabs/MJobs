"""Use the runner image's preinstalled locked packages when they match this checkout.

The local runner image records, in ``/opt/mjobs-preinstalled/manifest.json``, the SHA256 of every
dependency input taken from ``origin/main`` when the image was built. This wrapper compares the
job checkout with that manifest:

* match: the job installs nothing (Python skips ``pip install``; npm links the baked
  ``node_modules`` instead of running ``npm ci``);
* mismatch, missing manifest, changed action pins or a manifest whose fingerprint does not match
  its own files/actions or has no actions list (including every GitHub-hosted job): the exact
  original install command runs, so a pull request with different lock files or action pins still
  installs everything its own files request.

The manifest is the only trust input. Malformed or incomplete manifests fail safe to installing.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys

from tools.ci.runner_image import extract_action_pins, fingerprint_from_hashes

MANIFEST_ENV = 'MJOBS_PREINSTALLED_MANIFEST'
DEFAULT_MANIFEST = Path('/opt/mjobs-preinstalled/manifest.json')
SCHEMA = 1
SHA256 = re.compile(r'^[0-9a-f]{64}$')
ACTION_ENTRY = re.compile(r'^[^ /@]+/[^ /@]+ [0-9a-f]{40}$')
PYTHON_INPUTS = (
    'requirements.lock',
    'requirements.txt',
    '.github/test-requirements.txt',
    '.github/docs-requirements.txt',
)
NPM_INPUTS = (
    'apps/web/package.json',
    'apps/web/package-lock.json',
)
NODE_MODULES_RELATIVE = 'web/node_modules'
USAGE = (
    'usage: python -m tools.ci.preinstalled python [--root DIR] -- <pip command...>\n'
    '       python -m tools.ci.preinstalled npm [--root DIR] --prefix apps/web '
    '-- <npm ci command...>'
)


def _manifest_path() -> Path:
    return Path(os.environ.get(MANIFEST_ENV, str(DEFAULT_MANIFEST)))


def _safe_relative(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ('', '.', '..') for part in path.parts):
        return None
    if '\\' in value or ':' in value:
        return None
    return path.as_posix()


def _sha256_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open('rb') as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b''):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def load_manifest(path: Path) -> dict | None:
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or raw.get('schema') != SCHEMA:
        return None
    files = raw.get('files')
    if not isinstance(files, dict) or not files:
        return None
    if not all(isinstance(name, str) and isinstance(value, str) and SHA256.fullmatch(value)
               for name, value in files.items()):
        return None
    actions = raw.get('actions')
    if (not isinstance(actions, list)
            or not all(isinstance(entry, str) and ACTION_ENTRY.fullmatch(entry)
                       for entry in actions)
            or actions != sorted(set(actions))):
        return None
    fingerprint = raw.get('fingerprint')
    if not isinstance(fingerprint, str) or not SHA256.fullmatch(fingerprint):
        return None
    if fingerprint_from_hashes(files, actions) != fingerprint:
        return None
    if _safe_relative(raw.get('node_modules')) is None:
        return None
    return raw


def _matches(root: Path, manifest: dict, inputs: tuple[str, ...]) -> bool:
    files = manifest.get('files', {})
    for relative in inputs:
        expected = files.get(relative)
        if expected is None or _sha256_file(root / relative) != expected:
            return False
    return True


def _checkout_actions(root: Path) -> tuple[str, ...] | None:
    directory = root / '.github' / 'workflows'
    if not directory.is_dir():
        return ()
    entries: set[str] = set()
    try:
        for path in sorted(directory.iterdir()):
            if path.is_file() and path.suffix in {'.yml', '.yaml'}:
                entries.update(extract_action_pins(path.read_text(encoding='utf-8')))
    except (OSError, UnicodeError):
        return None
    return tuple(sorted(entries))


def _matching_manifest(root: Path, manifest_path: Path, inputs: tuple[str, ...],
                       marker: str) -> dict | None:
    manifest = load_manifest(manifest_path)
    if manifest is None:
        return None
    if not (manifest_path.parent / marker).is_file():
        return None
    if not _matches(root, manifest, inputs):
        return None
    actions = _checkout_actions(root)
    if actions is None or tuple(manifest['actions']) != actions:
        return None
    return manifest


def _normalize_command(command: list[str]) -> list[str]:
    if command and command[0] in {'python', 'python3'}:
        return [sys.executable, *command[1:]]
    return list(command)


def _run(command: list[str]) -> int:
    return int(subprocess.run(_normalize_command(command)).returncode)


def _link_or_copy(source: Path, target: Path) -> str:
    if target.is_symlink():
        try:
            if target.resolve() == source.resolve():
                return 'linked'
        except OSError:
            pass
        target.unlink()
    elif target.exists():
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(source, target, target_is_directory=True)
        return 'linked'
    except OSError:
        shutil.copytree(source, target, symlinks=True)
        return 'copied'


def _install_python(root: Path, manifest_path: Path, command: list[str]) -> int:
    if _matching_manifest(root, manifest_path, PYTHON_INPUTS, 'python.complete') is not None:
        print('python dependencies match the preinstalled origin/main manifest; skipping install')
        return 0
    print('python preinstalled dependencies unavailable or changed; running install')
    return _run(command)


def _install_npm(root: Path, prefix: str, manifest_path: Path, command: list[str]) -> int:
    manifest = _matching_manifest(root, manifest_path, NPM_INPUTS, 'npm.complete')
    target = root / prefix / 'node_modules'
    if manifest is not None:
        preinstalled = manifest_path.parent
        relative = _safe_relative(manifest.get('node_modules'))
        source = preinstalled / relative if relative else None
        if source is not None and source.is_dir():
            outcome = _link_or_copy(source, target)
            print(f'frontend dependencies match the preinstalled origin/main manifest; '
                  f'{outcome} node_modules and skipping install')
            return 0
    print('frontend preinstalled dependencies unavailable or changed; running install')
    # A previous link points into the immutable image layer; remove it before npm ci so npm
    # writes into the checkout's own tree instead of the baked copy.
    if target.is_symlink():
        target.unlink()
    return _run(command)


def _parse_options(options: list[str]) -> tuple[Path, str | None]:
    root = Path('.')
    prefix: str | None = None
    index = 0
    while index < len(options):
        option = options[index]
        if option in {'--root', '--prefix'}:
            if index + 1 >= len(options):
                raise ValueError(f'missing value for {option}')
            value = options[index + 1]
            index += 2
        elif option.startswith('--root=') or option.startswith('--prefix='):
            option, value = option.split('=', 1)
            index += 1
        else:
            raise ValueError(f'unknown option: {option}')
        if option == '--root':
            root = Path(value)
        else:
            prefix = value
    return root, prefix


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in {'python', 'npm'} or '--' not in argv:
        print(USAGE, file=sys.stderr)
        return 2
    mode = argv[0]
    separator = argv.index('--')
    try:
        root, prefix = _parse_options(argv[1:separator])
    except ValueError as error:
        print(f'{error}\n{USAGE}', file=sys.stderr)
        return 2
    command = argv[separator + 1:]
    if not command:
        print(USAGE, file=sys.stderr)
        return 2
    manifest_path = _manifest_path()
    if mode == 'python':
        return _install_python(root, manifest_path, command)
    if not prefix or _safe_relative(prefix) is None:
        print(f'missing or unsafe --prefix\n{USAGE}', file=sys.stderr)
        return 2
    return _install_npm(root, prefix, manifest_path, command)


if __name__ == '__main__':
    raise SystemExit(main())
