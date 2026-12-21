"""Versioned image-input comparison shared by window and B1 preflight.

Only compares qualification inputs. Callers must independently establish trusted
PASS provenance, current protected main, workload source and runtime admission.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess

SCHEMA = 1
WORKFLOWS = tuple('.github/workflows/' + name for name in (
    'local-runner-main-integration.yml', 'integration.yml', 'ci.yml'))
OPERATOR_FILES = (
    'MainIntegrationPolicy.json', 'MANIFEST.sha256', 'MainIntegrationLib.ps1',
    'Start-MainIntegrationPair.ps1', 'Complete-MainIntegrationPair.ps1',
    'Invoke-MainIntegrationControllerRearm.ps1',
    'controller/compose.main-integration.staged.yaml',
    'controller/controller-policy.json', 'controller/zoomies-mjobs-main-integration.patch',
)
PINS = ('controller_image_sha256', 'runner_image_sha256', 'proxy_image_sha256')


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _tree_hash(components: dict) -> str:
    return _digest(json.dumps({'schema_version': SCHEMA, 'components': components},
                             sort_keys=True, separators=(',', ':'),
                             ensure_ascii=True).encode('ascii'))


def _sha(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{40}', value) is not None


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(['git', '-C', str(root), *args], check=True,
                          capture_output=True, timeout=60).stdout


def snapshot(root: Path, main_sha: str, operator_root: Path) -> dict:
    """Hash immutable Git blobs (not checkout line endings) and operator bytes.

    main_sha must be a full commit ID already verified as current protected main
    by the owner. No refs, credentials, Docker operations or network are used.
    """
    if not _sha(main_sha):
        raise ValueError('full main SHA required')
    if _git(root, 'cat-file', '-t', main_sha).strip() != b'commit':
        raise ValueError('main SHA must identify a commit')
    entries = {}
    for record in _git(root, 'ls-tree', '-rz', main_sha).split(b'\0'):
        if not record:
            continue
        metadata, raw_path = record.split(b'\t', 1)
        path = raw_path.decode('utf-8')
        if path.startswith('infra/local-runner/') or path in WORKFLOWS or path == 'infra/local-runner':
            mode, kind, oid = metadata.decode('ascii').split()
            if kind != 'blob' or mode not in {'100644', '100755'}:
                raise ValueError('qualification inputs must be regular Git files')
            entries[path] = {'mode': mode, 'sha256': _digest(_git(root, 'cat-file', 'blob', oid))}
    if not set(WORKFLOWS) <= entries.keys():
        raise ValueError('required workflow missing')
    if 'infra/local-runner' in entries:
        raise ValueError('runner tree is not a directory')
    if not any(path.startswith('infra/local-runner/') for path in entries):
        entries['infra/local-runner/'] = {'state': 'ABSENT'}
    external = {}
    policy_bytes = None
    for name in OPERATOR_FILES:
        path = operator_root / name
        if any(part.is_symlink() for part in (path, *path.parents)) or not path.is_file():
            raise ValueError('required regular operator input missing')
        data = path.read_bytes()
        external[name] = _digest(data)
        if name == 'MainIntegrationPolicy.json':
            policy_bytes = data
    policy = json.loads(policy_bytes)
    pins = policy.get('image_pins') if isinstance(policy, dict) else None
    if not isinstance(pins, dict) or set(pins) != set(PINS) or any(
        not isinstance(value, str) or re.fullmatch('sha256:[0-9a-f]{64}', value) is None
        for value in pins.values()
    ):
        raise ValueError('exact controller, runner and proxy pins required')
    components = {'repository': entries, 'operator': external, 'image_pins': pins}
    return {'schema_version': SCHEMA, 'qualified_main_sha': main_sha,
            'qualified_input_tree_hash': _tree_hash(components), 'components': components}


def compare_qualification(receipt: object, root: Path, current_main_sha: str,
                          operator_root: Path) -> dict:
    """Return INPUTS_MATCH only; never grants activation or manufactures PASS.

    Receipt is the trusted last PASS record augmented with snapshot() fields.
    Old receipts lacking the hash must be requalified, never backfilled from
    current inputs. Extra qualification evidence fields are retained by callers.
    """
    if not isinstance(receipt, dict) or receipt.get('status') != 'PASS':
        raise ValueError('trusted PASS qualification receipt required')
    if type(receipt.get('schema_version')) is not int or receipt['schema_version'] != SCHEMA:
        raise ValueError('unsupported qualification input schema')
    if not _sha(receipt.get('qualified_main_sha')):
        raise ValueError('qualified main SHA missing')
    current = snapshot(root, current_main_sha, operator_root)
    components = receipt.get('components')
    if (not isinstance(components, dict)
            or receipt.get('qualified_input_tree_hash') != _tree_hash(components)
            or components != current['components']
            or receipt['qualified_input_tree_hash'] != current['qualified_input_tree_hash']):
        raise ValueError('qualification inputs changed or receipt malformed; requalify')
    return {'status': 'INPUTS_MATCH', 'current_main_sha': current_main_sha,
            'qualified_main_sha': receipt['qualified_main_sha'],
            'qualified_input_tree_hash': current['qualified_input_tree_hash'],
            'activation': 'NOT_AUTHORIZED'}
