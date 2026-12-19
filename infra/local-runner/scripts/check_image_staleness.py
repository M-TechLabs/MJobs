#!/usr/bin/env python3
"""Report runner image age and alert at the 25-day staleness threshold.

Owner: agents (MWorker/agents); Dylan approves changes. Metadata is written by
build_runner_image.py to H:\\MJobs-Local\\runner\\image-build.json. This script
is read-only; no Windows scheduled task/autostart is created here.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path


DEFAULT_METADATA_PATH = Path(
    os.environ.get('MJOBS_RUNNER_IMAGE_METADATA', 'H:/MJobs-Local/runner/image-build.json')
)


def image_age_days(created: str, now: dt.datetime) -> float:
    value = created.strip()
    if value.endswith('Z'):
        value = value[:-1] + '+00:00'
    timestamp = dt.datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    return (now - timestamp.astimezone(dt.timezone.utc)).total_seconds() / 86400


def metadata_age(metadata_path: Path, now: dt.datetime) -> tuple[float, dict]:
    raw = json.loads(Path(metadata_path).read_text(encoding='utf-8'))
    if not isinstance(raw, dict) or not isinstance(raw.get('built_at'), str):
        raise ValueError('metadata is missing built_at')
    return image_age_days(raw['built_at'], now), raw


def inspect_local_image(
    image: str,
    *,
    docker: str = 'docker',
    runner=None,
) -> dict | None:
    """Return local image id/created/repo digests, or None when not present."""
    if runner is None:
        runner = subprocess.run
    result = runner(
        [
            docker, 'image', 'inspect', image, '--format',
            '{{.Id}}|{{.Created}}|{{json .RepoDigests}}',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    line = next((item for item in result.stdout.splitlines() if item.strip()), '')
    fields = line.split('|', 2)
    if len(fields) != 3:
        return None
    image_id, created, digests_text = (field.strip() for field in fields)
    if not image_id.startswith('sha256:') or len(image_id) != 71:
        return None
    try:
        digests = json.loads(digests_text)
    except json.JSONDecodeError:
        return None
    if not isinstance(digests, list):
        digests = []
    return {
        'id': image_id,
        'created': created,
        'repo_digests': [value for value in digests if isinstance(value, str)],
    }


def _image_matches_digest(info: dict, digest: object) -> bool:
    if not isinstance(digest, str) or not digest.startswith('sha256:'):
        return False
    valid = {info['id']}
    for value in info.get('repo_digests', []):
        if isinstance(value, str) and '@' in value:
            valid.add(value.split('@', 1)[1])
    return digest in valid


def _emit_status(status: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(status))
    else:
        print(status['text'])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default='mjobs-ci-runner:local')
    parser.add_argument('--metadata', type=Path, default=DEFAULT_METADATA_PATH)
    parser.add_argument('--max-age-days', type=float, default=25.0)
    parser.add_argument('--hard-max-days', type=float, default=30.0)
    parser.add_argument('--now', help='ISO-8601 UTC timestamp for deterministic tests')
    parser.add_argument('--json', action='store_true', help='emit machine-readable status')
    args = parser.parse_args(argv)
    now = dt.datetime.fromisoformat(args.now) if args.now else dt.datetime.now(dt.timezone.utc)
    age: float | None = None
    metadata: dict = {}
    source = 'none'
    info: dict | None = None
    if Path(args.metadata).is_file():
        try:
            age, metadata = metadata_age(args.metadata, now)
            source = 'metadata'
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f'ERROR: could not read image metadata: {type(exc).__name__}', file=sys.stderr)
            return 2
        metadata_image = str(metadata.get('image') or args.image)
        if metadata_image != args.image:
            _emit_status({
                'schema_version': 1,
                'image': args.image,
                'state': 'metadata_mismatch',
                'text': 'runner image age: metadata mismatch (image name differs)',
            }, args.json)
            return 2
        info = inspect_local_image(args.image)
        if info is None:
            _emit_status({
                'schema_version': 1,
                'image': args.image,
                'state': 'not_built',
                'text': 'runner image age: not built yet (metadata present but local image missing)',
            }, args.json)
            return 2
        if not _image_matches_digest(info, metadata.get('digest')):
            _emit_status({
                'schema_version': 1,
                'image': args.image,
                'state': 'metadata_mismatch',
                'text': 'runner image age: metadata mismatch (digest does not match local image)',
            }, args.json)
            return 2
    else:
        info = inspect_local_image(args.image)
        if info is not None:
            try:
                age = image_age_days(info['created'], now)
                metadata = {'digest': info['id'], 'built_at': info['created']}
                source = 'docker'
            except ValueError:
                age = None
    if age is None:
        status = {
            'schema_version': 1,
            'image': args.image,
            'state': 'not_built',
            'text': 'runner image age: not built yet',
        }
        _emit_status(status, args.json)
        return 2
    state = 'stale' if age >= args.max_age_days else 'current'
    text = f'runner image age: {age:.1f} days'
    status = {
        'schema_version': 1,
        'image': args.image,
        'state': state,
        'age_days': round(age, 2),
        'source': source,
        'built_at': metadata.get('built_at'),
        'digest': metadata.get('digest'),
        'text': text,
    }
    if age >= args.hard_max_days:
        alert = (
            f'ALERT: {args.image} is {age:.1f} days old (limit {args.hard_max_days:.0f}d); '
            'rebuild now (owner agents/MWorker/agents).'
        )
        status['alert'] = alert
        if args.json:
            print(json.dumps(status))
        else:
            print(f'{text} (source={source}, digest={status["digest"] or "unknown"})')
            print(alert)
        return 1
    if age >= args.max_age_days:
        alert = (
            f'ALERT: {args.image} is {age:.1f} days old (25-day staleness alarm); '
            'schedule the monthly rebuild (owner agents/MWorker/agents).'
        )
        status['alert'] = alert
        if args.json:
            print(json.dumps(status))
        else:
            print(f'{text} (source={source}, digest={status["digest"] or "unknown"})')
            print(alert)
        return 1
    if args.json:
        print(json.dumps(status))
    else:
        print(f'{text} (source={source}, digest={status["digest"] or "unknown"})')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
