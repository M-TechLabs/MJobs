#!/usr/bin/env python3
"""Fail/warn when the local runner image is at or beyond the 25-day alarm age.

Owner: MWorker/agents. This script is read-only and is intended for a manual or
future scheduled check (no Windows scheduled task/autostart is created here).
"""
from __future__ import annotations

import argparse
import datetime as dt
import subprocess
import sys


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default='mjobs-ci-runner:local')
    parser.add_argument('--max-age-days', type=float, default=25.0)
    parser.add_argument('--hard-max-days', type=float, default=30.0)
    parser.add_argument('--now', help='ISO-8601 UTC timestamp for deterministic tests')
    args = parser.parse_args(argv)
    result = subprocess.run(
        ['docker', 'image', 'inspect', args.image, '--format', '{{.Created}}'],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        print(f'NOT_RUN: image {args.image} is not present locally', file=sys.stderr)
        return 2
    now = dt.datetime.fromisoformat(args.now) if args.now else dt.datetime.now(dt.timezone.utc)
    try:
        age = image_age_days(result.stdout, now)
    except ValueError:
        print('ERROR: could not parse image creation timestamp', file=sys.stderr)
        return 2
    if age >= args.hard_max_days:
        print(
            f'ALERT: {args.image} is {age:.1f} days old (limit {args.hard_max_days:.0f}d); '
            'rebuild now (owner MWorker/agents).'
        )
        return 1
    if age >= args.max_age_days:
        print(
            f'ALERT: {args.image} is {age:.1f} days old (25-day staleness alarm); '
            'schedule the monthly rebuild (owner MWorker/agents).'
        )
        return 1
    print(f'OK: {args.image} is {age:.1f} days old (< {args.max_age_days:.0f}d)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
