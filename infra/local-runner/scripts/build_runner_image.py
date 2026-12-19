#!/usr/bin/env python3
"""Build the pinned local runner image and record build metadata.

Default metadata path: H:\\MJobs-Local\\runner\\image-build.json
Records built_at and digest so status/alarm checks can report
"runner image age: N days / not built yet" without guessing.

Owner: agents (MWorker/agents). Dylan approves changes; no runner container
is started by this builder and no image is pushed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_TAG = 'mjobs-ci-runner:local'
DEFAULT_METADATA_PATH = Path('H:/MJobs-Local/runner/image-build.json')
DOCKERFILE = ROOT / 'infra/local-runner/image/Dockerfile'
VERSIONS_LOCK = ROOT / 'infra/local-runner/versions.lock'


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_image(image: str, *, docker: str = 'docker', runner=subprocess.run) -> dict:
    result = runner(
        [
            docker, 'image', 'inspect', image, '--format',
            '{{.Id}}|{{.Created}}|{{.Size}}|{{json .RepoDigests}}',
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError(f'docker image inspect failed for {image} (exit {result.returncode})')
    line = next((item for item in result.stdout.splitlines() if item.strip()), '')
    fields = line.split('|', 3)
    if len(fields) != 4:
        raise RuntimeError('unexpected docker image inspect output')
    image_id, created, size_text, digests_text = fields
    image_id = image_id.strip()
    created = created.strip()
    if not image_id.startswith('sha256:') or len(image_id) != 71:
        raise RuntimeError('docker image inspect returned invalid image id')
    try:
        size_bytes = int(size_text.strip())
    except ValueError as exc:
        raise RuntimeError('docker image inspect returned invalid size') from exc
    try:
        digests = json.loads(digests_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError('docker image inspect returned invalid RepoDigests') from exc
    digest = image_id
    if isinstance(digests, list):
        for value in digests:
            if isinstance(value, str) and '@sha256:' in value:
                digest = value.split('@', 1)[1]
                break
    try:
        parsed = dt.datetime.fromisoformat(created.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        created_utc = parsed.astimezone(dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    except ValueError as exc:
        raise RuntimeError('docker image inspect returned invalid created timestamp') from exc
    return {
        'image_id': image_id,
        'created_at': created_utc,
        'size_bytes': size_bytes,
        'digest': digest,
    }


def build_image(
    tag: str,
    *,
    docker: str = 'docker',
    runner=subprocess.run,
    root: Path = ROOT,
) -> None:
    result = runner(
        [
            docker, 'build',
            '-f', str(root / 'infra/local-runner/image/Dockerfile'),
            '-t', tag,
            str(root),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=1800,
    )
    if result.returncode != 0:
        raise RuntimeError(f'docker build failed for {tag} (exit {result.returncode})')


def build_metadata(
    tag: str,
    *,
    docker: str = 'docker',
    runner=subprocess.run,
    root: Path = ROOT,
    built_at: str | None = None,
) -> dict:
    info = inspect_image(tag, docker=docker, runner=runner)
    stamp = built_at or dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    dockerfile = root / 'infra/local-runner/image/Dockerfile'
    versions = root / 'infra/local-runner/versions.lock'
    version_data = json.loads(versions.read_text(encoding='utf-8'))
    runner_version = str((version_data.get('actions_runner') or {}).get('version') or '')
    if not runner_version:
        raise RuntimeError('versions.lock is missing actions_runner.version')
    node_version = str((version_data.get('node') or {}).get('version') or '')
    python_version = str((version_data.get('python') or {}).get('version') or '')
    return {
        'schema_version': 1,
        'image': tag,
        'built_at': stamp,
        'created_at': info['created_at'],
        'image_id': info['image_id'],
        'digest': info['digest'],
        'size_bytes': info['size_bytes'],
        'runner_version': runner_version,
        'manifest': '/opt/mjobs/manifest.txt',
        'manifest_details': {
            'image_manifest_path': '/opt/mjobs/manifest.txt',
            'apt_manifest_path': '/opt/mjobs/apt-manifest.txt',
            'versions_lock_path': '/opt/mjobs/versions.lock',
            'node_version': node_version,
            'python_version': python_version,
        },
        'dockerfile_sha256': _sha256(dockerfile),
        'versions_lock_sha256': _sha256(versions),
        'maintained_by': 'agents (MWorker/agents); Dylan approves changes',
    }


def write_metadata(metadata_path: Path, metadata: dict) -> None:
    metadata_path = Path(metadata_path)
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = metadata_path.with_name(metadata_path.name + '.tmp')
    temporary.write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
    os.replace(temporary, metadata_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tag', default=DEFAULT_TAG)
    parser.add_argument(
        '--metadata',
        type=Path,
        default=Path(os.environ.get('MJOBS_RUNNER_IMAGE_METADATA', str(DEFAULT_METADATA_PATH))),
    )
    parser.add_argument('--no-build', action='store_true', help='record an existing local image only')
    parser.add_argument('--built-at', help='override built_at UTC timestamp (tests only)')
    args = parser.parse_args(argv)
    try:
        if not args.no_build:
            build_image(args.tag)
        metadata = build_metadata(args.tag, built_at=args.built_at)
        write_metadata(args.metadata, metadata)
    except Exception as exc:
        print(f'Runner image build/metadata failed: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1
    print(f'runner image: {metadata["image"]} digest={metadata["digest"]} built_at={metadata["built_at"]}')
    print(f'image build metadata written: {args.metadata}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
