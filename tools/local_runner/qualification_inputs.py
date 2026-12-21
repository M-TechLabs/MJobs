"""Versioned image-input comparison shared by window and B1 preflight.

Only compares qualification inputs. Callers must independently establish trusted
PASS provenance, current protected main, workload source and runtime admission.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import tempfile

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


@dataclass(frozen=True)
class QualificationApproval:
    """Owner-held approval loaded independently of the candidate receipt.

    The owner records these fields after verifying protected-main identity and
    qualification evidence. Never derive this object from an untrusted receipt
    during preflight. Storage authentication/access control belongs to the owner.
    """

    qualified_main_sha: str
    receipt_sha256: str


def receipt_digest(receipt: dict) -> str:
    """Canonical whole-receipt digest for the independent approval record."""
    try:
        return _digest(json.dumps(receipt, sort_keys=True, separators=(',', ':'),
                                  ensure_ascii=True, allow_nan=False).encode('ascii'))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError('malformed qualification receipt') from exc


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _tree_hash(components: dict) -> str:
    try:
        data = json.dumps({'schema_version': SCHEMA, 'components': components},
                          sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError('malformed receipt components') from exc
    return _digest(data.encode('ascii'))


def _sha(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{40}', value) is not None


def _git(root: Path, *args: str) -> bytes:
    """Read local objects in an isolated bare view, never repository config/refs.

    Manually resolve ordinary/linked-worktree metadata. This avoids invoking Git
    in a repository with attacker-influenced configuration. Missing objects fail;
    there are no remotes, credentials, replacement refs, grafts or lazy fetches.
    """
    try:
        metadata = root.resolve(strict=True) / '.git'
        if metadata.is_file():
            value = metadata.read_text(encoding='utf-8').strip()
            if not value.startswith('gitdir: '):
                raise ValueError('invalid worktree Git metadata')
            metadata = (metadata.parent / value[8:]).resolve(strict=True)
        common = metadata / 'commondir'
        if common.is_file():
            metadata = (metadata / common.read_text(encoding='utf-8').strip()).resolve(strict=True)
        objects = (metadata / 'objects').resolve(strict=True)
        for name in ('alternates', 'http-alternates'):
            if (objects / 'info' / name).exists():
                raise ValueError('alternate object stores are not supported')
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_SYSTEM=os.devnull,
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS='1',
                   GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0',
                   GIT_ALLOW_PROTOCOL='', GIT_OPTIONAL_LOCKS='0',
                   GIT_OBJECT_DIRECTORY=str(objects))
        with tempfile.TemporaryDirectory(prefix='mjobs-qualification-') as directory:
            view = Path(directory)
            (view / 'objects').mkdir()
            (view / 'refs').mkdir()
            (view / 'HEAD').write_text('ref: refs/heads/unused\n', encoding='ascii')
            return subprocess.run(
                ['git', '--no-replace-objects', '--git-dir=' + str(view),
                 '-c', 'core.bare=true', '-c', 'protocol.allow=never', *args],
                cwd=view, env=env, check=True, stdin=subprocess.DEVNULL,
                capture_output=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError('Git qualification input read failed') from exc


def snapshot(root: Path, main_sha: str, operator_root: Path) -> dict:
    """Hash immutable Git blobs (not checkout line endings) and operator bytes.

    main_sha must be a full commit ID already verified as current protected main
    by the owner. No refs, credentials, Docker operations or network are used.
    """
    if not _sha(main_sha):
        raise ValueError('full main SHA required')
    # The owner selects the bundle root; resolve its aliases once, but never
    # follow links within the selected bundle.
    operator_root = operator_root.resolve(strict=True)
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
        relative_parts = [operator_root.joinpath(*Path(name).parts[:index])
                          for index in range(1, len(Path(name).parts) + 1)]
        if any(part.is_symlink() for part in relative_parts):
            raise ValueError('operator input symlink forbidden')
        if not path.is_file():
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
                          operator_root: Path, *,
                          approval: QualificationApproval | None = None) -> dict:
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
    if (not isinstance(approval, QualificationApproval)
            or not _sha(approval.qualified_main_sha)
            or not isinstance(approval.receipt_sha256, str)
            or re.fullmatch('[0-9a-f]{64}', approval.receipt_sha256) is None):
        raise ValueError('independent qualification approval required')
    if (receipt['qualified_main_sha'] != approval.qualified_main_sha
            or receipt_digest(receipt) != approval.receipt_sha256):
        raise ValueError('receipt does not match approved qualification identity')
    qualified = snapshot(root, approval.qualified_main_sha, operator_root)
    if (receipt.get('components') != qualified['components']
            or receipt.get('qualified_input_tree_hash') != qualified['qualified_input_tree_hash']):
        raise ValueError('receipt does not bind qualified source inputs; requalify')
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
