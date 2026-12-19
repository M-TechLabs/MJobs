#!/usr/bin/env python3
"""Read a single-use JIT config from stdin and force pinned runner settings.

The GitHub generate-jitconfig response is base64(JSON mapping filenames to
base64 file contents).  We set disableUpdate=true and ephemeral=true in the
inner .runner JSON so the baked actions-runner version never self-updates and
accepts only one job.  This script never logs or prints input bytes; failures
emit only a generic message.
"""
from __future__ import annotations

import base64
import json
import sys


def _decode_json(value: object, label: str) -> dict:
    if not isinstance(value, str) or not value:
        raise ValueError(f'{label} missing')
    decoded = base64.b64decode(value, validate=True).decode('utf-8')
    parsed = json.loads(decoded)
    if not isinstance(parsed, dict):
        raise ValueError(f'{label} is not an object')
    return parsed


def normalize_jit_config(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        raise ValueError('empty jit config')
    outer = _decode_json(raw, 'outer jit config')
    if '.runner' not in outer:
        raise ValueError('jit config missing .runner')
    runner = _decode_json(outer['.runner'], '.runner')
    for key in list(runner):
        lower = key.lower()
        if lower == 'disableupdate':
            runner[key] = True
        elif lower == 'ephemeral':
            runner[key] = True
    if not any(key.lower() == 'disableupdate' for key in runner):
        runner['disableUpdate'] = True
    if not any(key.lower() == 'ephemeral' for key in runner):
        runner['ephemeral'] = True
    outer['.runner'] = base64.b64encode(
        json.dumps(runner, separators=(',', ':')).encode('utf-8')
    ).decode('ascii')
    result = base64.b64encode(
        json.dumps(outer, separators=(',', ':')).encode('utf-8')
    ).decode('ascii')
    return result


def main() -> int:
    try:
        raw = sys.stdin.read()
        result = normalize_jit_config(raw)
    except Exception:
        print('JIT config normalization failed', file=sys.stderr)
        return 1
    sys.stdout.write(result)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
