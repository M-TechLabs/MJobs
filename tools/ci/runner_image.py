"""Build and automatically roll the local runner dependency image from ``origin/main``.

Only dependency inputs from ``origin/main`` (lock files, package manifests and action pins) are
placed in the Docker build context. The build recipe itself also comes from ``origin/main`` unless
an explicit ``--dockerfile`` is supplied for pre-merge testing. The resulting image records the
input fingerprint in labels and in ``/opt/mjobs-preinstalled/manifest.json``; nothing is deleted,
and ``ensure`` builds a new numeric tag while keeping the previous tags available for rollback.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

IMAGE_PREFIX = 'mtl-local-runner:ubuntu-2404-'
RECIPE_PATH = 'ops/local-runners/image/Dockerfile.cache'
LABEL_FINGERPRINT = 'org.mjobs.runner-image.dependency-fingerprint'
LABEL_MAIN_SHA = 'org.mjobs.runner-image.main-sha'
LABEL_BASE_REF = 'org.mjobs.runner-image.base-ref'
LABEL_BASE_DIGEST = 'org.mjobs.runner-image.base-digest'
LABEL_PREVIOUS = 'org.mjobs.runner-image.previous-tag'
MANIFEST_SCHEMA = 1
NODE_MODULES_RELATIVE = 'web/node_modules'
ACTION_LINE = re.compile(r'uses:\s+([^ /]+/[^ /@]+)(?:/[^ @]+)?@([0-9a-f]{40})$')
SHA256 = re.compile(r'^[0-9a-f]{64}$')

# Keep this order stable: it defines the origin/main inputs baked into every image.
DEPENDENCY_FILES = (
    'requirements.lock',
    'requirements.txt',
    '.github/test-requirements.txt',
    '.github/docs-requirements.txt',
    'apps/web/package.json',
    'apps/web/package-lock.json',
)
ACTION_PATTERN = r'uses: [^ /]+/[^ /@]+(/[^ @]+)?@[0-9a-f]{40}'


class InputError(RuntimeError):
    """Inputs could not be read or a build plan could not be formed."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_action_lines(lines: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    entries: set[str] = set()
    for raw in lines:
        line = raw.strip()
        match = ACTION_LINE.fullmatch(line)
        if match:
            entries.add(f'{match.group(1)} {match.group(2)}')
    return tuple(sorted(entries))


def file_hashes(inputs: dict[str, bytes]) -> dict[str, str]:
    return {path: sha256_bytes(inputs[path]) for path in sorted(inputs)}


def dependency_fingerprint(inputs: dict[str, bytes], actions: tuple[str, ...] | list[str]) -> str:
    payload = {
        'version': MANIFEST_SCHEMA,
        'files': file_hashes(inputs),
        'actions': sorted(set(actions)),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return sha256_bytes(encoded)


def make_manifest(inputs: dict[str, bytes], actions: tuple[str, ...] | list[str],
                  main_sha: str) -> dict:
    actions_sorted = sorted(set(actions))
    return {
        'schema': MANIFEST_SCHEMA,
        'fingerprint': dependency_fingerprint(inputs, actions_sorted),
        'main_sha': main_sha,
        'files': file_hashes(inputs),
        'actions': actions_sorted,
        'node_modules': NODE_MODULES_RELATIVE,
    }


def _git(repo: Path, *args: str, allowed: tuple[int, ...] = (0,)) -> bytes:
    result = subprocess.run(['git', '-C', str(repo), *args],
                            check=False, capture_output=True)
    if result.returncode not in allowed:
        raise InputError(f'git command failed ({result.returncode}): {args[0]}')
    return result.stdout


def _git_show(repo: Path, ref: str, path: str) -> bytes:
    result = subprocess.run(['git', '-C', str(repo), 'show', f'{ref}:{path}'],
                            check=False, capture_output=True)
    if result.returncode != 0:
        raise InputError(f'Could not read {path} from {ref}')
    return result.stdout


def _origin_sha(repo: Path, ref: str) -> str:
    sha = _git(repo, 'rev-parse', '--verify', ref).decode('ascii', 'replace').strip()
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise InputError(f'{ref} does not resolve to a commit SHA')
    return sha


def collect_origin_inputs(repo: Path, ref: str = 'origin/main') -> tuple[dict[str, bytes], tuple[str, ...]]:
    files = {path: _git_show(repo, ref, path) for path in DEPENDENCY_FILES}
    raw = _git(repo, 'grep', '-h', '-o', '-E', ACTION_PATTERN, ref, '--', '.github/workflows',
               allowed=(0, 1))
    actions = normalize_action_lines(raw.decode('utf-8', 'replace').splitlines())
    return files, actions


def collect_origin_recipe(repo: Path, ref: str = 'origin/main') -> bytes:
    return _git_show(repo, ref, RECIPE_PATH)


def prepare_build_context(repo: Path, ref: str, context: Path,
                          dockerfile: Path | None = None) -> dict:
    files, actions = collect_origin_inputs(repo, ref)
    main_sha = _origin_sha(repo, ref)
    inputs = context / 'inputs'
    for relative, content in files.items():
        target = inputs / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    (inputs / 'actions.txt').write_bytes(('\n'.join(actions) + '\n').encode('utf-8'))
    manifest = make_manifest(files, actions, main_sha)
    (inputs / 'manifest.json').write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    recipe = dockerfile.read_bytes() if dockerfile is not None else collect_origin_recipe(repo, ref)
    (context / 'Dockerfile').write_bytes(recipe)
    return manifest


def next_tag(existing: list[str] | tuple[str, ...] | set[str],
             prefix: str = IMAGE_PREFIX) -> str:
    pattern = re.compile(re.escape(prefix) + r'(\d+)$')
    numbers = [int(match.group(1)) for tag in existing
               if (match := pattern.fullmatch(tag))]
    return f'{prefix}{max(numbers, default=0) + 1}'


def plan_rebuild(images: dict[str, dict[str, str]], wanted_fingerprint: str,
                 prefix: str = IMAGE_PREFIX, base_override: str | None = None) -> dict | None:
    pattern = re.compile(re.escape(prefix) + r'(\d+)$')
    numeric = []
    for tag, labels in images.items():
        match = pattern.fullmatch(tag)
        if match:
            numeric.append((int(match.group(1)), tag, labels or {}))
    numeric.sort(key=lambda row: row[0])
    preinstalled = [row for row in numeric if row[2].get(LABEL_FINGERPRINT)]
    latest_pre = preinstalled[-1] if preinstalled else None
    if latest_pre and latest_pre[2].get(LABEL_FINGERPRINT) == wanted_fingerprint:
        return None
    newest = numeric[-1] if numeric else None
    if base_override:
        base = base_override
    elif (newest is not None
          and (latest_pre is None
               or (newest[0] > latest_pre[0] and not newest[2].get(LABEL_FINGERPRINT)))):
        base = newest[1]
    elif latest_pre and latest_pre[2].get(LABEL_BASE_REF):
        base = latest_pre[2][LABEL_BASE_REF]
    elif newest is not None:
        base = newest[1]
    else:
        raise InputError('No base runner image tag is available')
    return {
        'base': base,
        'tag': next_tag([row[1] for row in numeric], prefix),
        'previous': newest[1] if newest is not None else None,
        'fingerprint': wanted_fingerprint,
    }


def image_labels(fingerprint: str, main_sha: str, base_ref: str,
                 base_digest: str | None = None, previous_tag: str | None = None) -> dict[str, str]:
    labels = {
        LABEL_FINGERPRINT: fingerprint,
        LABEL_MAIN_SHA: main_sha,
        LABEL_BASE_REF: base_ref,
    }
    if base_digest:
        labels[LABEL_BASE_DIGEST] = base_digest
    if previous_tag:
        labels[LABEL_PREVIOUS] = previous_tag
    return labels


def build_command(context: Path, base: str, tag: str, labels: dict[str, str]) -> list[str]:
    command = ['docker', 'build', '--build-arg', f'BASE={base}']
    for key in sorted(labels):
        command.extend(['--label', f'{key}={labels[key]}'])
    command.extend(['-t', tag, '-f', str(context / 'Dockerfile'), str(context)])
    return command


def inspect_image(ref: str) -> dict | None:
    result = subprocess.run(
        ['docker', 'image', 'inspect', '--format',
         '{{json .Config.Labels}}\t{{.Id}}', ref],
        check=False, capture_output=True, text=True)
    if result.returncode != 0:
        return None
    raw_labels, _, image_id = result.stdout.strip().partition('\t')
    try:
        labels = json.loads(raw_labels) if raw_labels else {}
    except json.JSONDecodeError:
        labels = {}
    if not isinstance(labels, dict):
        labels = {}
    return {'labels': labels, 'id': image_id.strip()}


def list_runner_images(prefix: str = IMAGE_PREFIX) -> dict[str, dict[str, str]]:
    result = subprocess.run(
        ['docker', 'image', 'ls', '--format', '{{.Repository}}:{{.Tag}}'],
        check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise InputError('docker image ls failed')
    images: dict[str, dict[str, str]] = {}
    for tag in sorted(set(result.stdout.splitlines())):
        if not tag.startswith(prefix) or tag.endswith(':<none>'):
            continue
        info = inspect_image(tag)
        if info is not None:
            images[tag] = {str(k): str(v) for k, v in info['labels'].items()}
    return images


def _fetch_origin_main(repo: Path) -> None:
    result = subprocess.run(['git', '-C', str(repo), 'fetch', '-q', 'origin', 'main'],
                            check=False, capture_output=True)
    if result.returncode != 0:
        raise InputError('Could not fetch origin/main')


def build_image(repo: Path, ref: str, base: str, tag: str, *, dockerfile: Path | None = None,
                previous_tag: str | None = None, fetch: bool = True) -> dict:
    if fetch:
        _fetch_origin_main(repo)
    with tempfile.TemporaryDirectory(prefix='mtl-runner-image-') as directory:
        context = Path(directory)
        manifest = prepare_build_context(repo, ref, context, dockerfile=dockerfile)
        base_info = inspect_image(base)
        base_digest = base_info['id'] if base_info else None
        labels = image_labels(manifest['fingerprint'], manifest['main_sha'], base, base_digest,
                              previous_tag)
        command = build_command(context, base, tag, labels)
        result = subprocess.run(command, check=False)
        if result.returncode != 0:
            raise InputError(f'docker build failed for {tag}')
    return {'tag': tag, 'base': base, 'fingerprint': manifest['fingerprint'],
            'previous': previous_tag, 'labels': labels}


def ensure_image(repo: Path, ref: str = 'origin/main', prefix: str = IMAGE_PREFIX,
                 base: str | None = None, *, fetch: bool = True, dry_run: bool = False) -> dict:
    if fetch:
        _fetch_origin_main(repo)
    files, actions = collect_origin_inputs(repo, ref)
    wanted = dependency_fingerprint(files, actions)
    images = list_runner_images(prefix)
    plan = plan_rebuild(images, wanted, prefix=prefix, base_override=base)
    if plan is None:
        print(f'Runner image already matches {ref} dependency fingerprint {wanted}')
        return {'up_to_date': True, 'fingerprint': wanted}
    print(f"Runner image rebuild needed: {plan['tag']} from {plan['base']} "
          f"(previous tag kept: {plan['previous']})")
    if dry_run:
        return plan
    built = build_image(repo, ref, plan['base'], plan['tag'],
                        previous_tag=plan['previous'], fetch=False)
    print(f"Built {built['tag']} from {built['base']}; kept previous tag {built['previous']}")
    return built


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m tools.ci.runner_image')
    subparsers = parser.add_subparsers(dest='command', required=True)

    build = subparsers.add_parser('build', help='build one new runner image tag')
    build.add_argument('--repo', type=Path, default=Path('.'))
    build.add_argument('--ref', default='origin/main')
    build.add_argument('--base', required=True)
    build.add_argument('--tag', required=True)
    build.add_argument('--dockerfile', type=Path)
    build.add_argument('--no-fetch', action='store_true')

    ensure = subparsers.add_parser('ensure', help='rebuild only when origin/main inputs changed')
    ensure.add_argument('--repo', type=Path, default=Path('.'))
    ensure.add_argument('--ref', default='origin/main')
    ensure.add_argument('--prefix', default=IMAGE_PREFIX)
    ensure.add_argument('--base')
    ensure.add_argument('--no-fetch', action='store_true')
    ensure.add_argument('--dry-run', action='store_true')

    fingerprint = subparsers.add_parser('fingerprint', help='print the origin/main input manifest')
    fingerprint.add_argument('--repo', type=Path, default=Path('.'))
    fingerprint.add_argument('--ref', default='origin/main')

    args = parser.parse_args(argv)
    try:
        if args.command == 'build':
            result = build_image(args.repo, args.ref, args.base, args.tag,
                                 dockerfile=args.dockerfile, fetch=not args.no_fetch)
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.command == 'ensure':
            ensure_image(args.repo, args.ref, args.prefix, args.base,
                         fetch=not args.no_fetch, dry_run=args.dry_run)
            return 0
        files, actions = collect_origin_inputs(args.repo, args.ref)
        manifest = make_manifest(files, actions, _origin_sha(args.repo, args.ref))
        print(json.dumps(manifest, indent=2, sort_keys=True))
        return 0
    except InputError as error:
        print(f'runner image: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
