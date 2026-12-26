"""Fake-file tests for the pilot entrypoint's installed-documents loader. No Windows ACLs or Docker."""
from __future__ import annotations

import base64
import json
import os
from types import SimpleNamespace

import pytest

from tools.local_runner import activation_receipts as core
from tools.local_runner import pilot_adapters as adapters
from tools.local_runner import pilot_entrypoint as entrypoint


def _approval():
    return {'kind': 'k', 'receipt_sha256': 'h' * 64}


def _row(**overrides):
    row = {name: base64.b64encode(name.encode()).decode()
           for name in ('binding', 'ownership', 'release', 'config', 'input_receipt')}
    for name in ('binding_approval', 'ownership_approval', 'release_approval', 'config_approval'):
        row[name] = _approval()
    row['input_result'] = {'status': 'INPUTS_MATCH'}
    row.update(overrides)
    return row


@pytest.fixture
def installed(tmp_path, monkeypatch):
    root = tmp_path
    monkeypatch.setattr(entrypoint.WindowsAdminApprovalLoader, 'ROOT', root)
    monkeypatch.setattr(entrypoint.WindowsAdminApprovalLoader, 'check_directories',
                        lambda self: None)
    monkeypatch.setattr(entrypoint.WindowsAdminApprovalLoader, '_checked',
                        lambda self, path, *, directory, **kwargs: os.lstat(path))
    monkeypatch.setattr(adapters, '_secure_open', lambda path, flags, **kwargs: os.open(path, flags))
    return root


def _write(root, value):
    (root / 'documents.json').write_bytes(json.dumps(value).encode('utf-8'))


def test_loads_installed_documents_on_the_normal_path(installed):
    _write(installed, _row())
    documents = entrypoint._load_installed_documents()
    assert documents.binding == b'binding'
    assert documents.config == b'config'
    assert documents.input_result == {'status': 'INPUTS_MATCH'}
    assert documents.binding_approval == core.Approval('k', 'h' * 64)


def test_changed_file_identity_refuses(installed, monkeypatch):
    _write(installed, _row())
    monkeypatch.setattr(entrypoint.WindowsAdminApprovalLoader, '_checked',
                        lambda self, path, *, directory, **kwargs: SimpleNamespace(st_dev=-1, st_ino=-1))
    with pytest.raises(core.ReceiptRefused, match='installed documents changed'):
        entrypoint._load_installed_documents()


def test_oversize_documents_refuse(installed):
    (installed / 'documents.json').write_bytes(b'{' + b' ' * (1024 * 1024 + 1) + b'}')
    with pytest.raises(core.ReceiptRefused):
        entrypoint._load_installed_documents()


def test_schema_mismatch_refuses(installed):
    row = _row()
    del row['config']
    _write(installed, row)
    with pytest.raises(core.ReceiptRefused, match='schema refused'):
        entrypoint._load_installed_documents()
