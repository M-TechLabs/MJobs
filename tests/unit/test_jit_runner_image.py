"""Static and pure-contract tests for the ephemeral JIT runner image recipe."""
from __future__ import annotations

import base64
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
JIT_DIR = ROOT / 'infra' / 'local-runner' / 'jit-runner'
SPEC = importlib.util.spec_from_file_location(
    'mjobs_jit_config', JIT_DIR / 'jit_config.py'
)
assert SPEC is not None and SPEC.loader is not None
jit_config = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(jit_config)

SECRET = 'SYNTHETIC_JIT_MARKER_DO_NOT_LEAK_9c1e'


def _b64_json(value: object) -> str:
    return base64.b64encode(
        json.dumps(value, separators=(',', ':')).encode('utf-8')
    ).decode('ascii')


def _fixture(**runner_overrides: object) -> str:
    runner = {
        'AgentId': '1',
        'AgentName': 'synthetic-jit-runner',
        'DisableUpdate': 'False',
        'Ephemeral': 'False',
        'PoolId': '1',
        'PoolName': None,
        'ServerUrl': 'https://127.0.0.1:9/',
        'WorkFolder': '/tmp/escape',
    }
    runner.update(runner_overrides)
    outer = {
        '.runner': _b64_json(runner),
        '.credentials': _b64_json({
            'Scheme': 'OAuth',
            'Data': {'Token': SECRET},
        }),
        '.credentials_rsaparams': _b64_json({'d': 'AA=='}),
    }
    return base64.b64encode(
        json.dumps(outer, separators=(',', ':')).encode('utf-8')
    ).decode('ascii')


def _decode_outer(token: str) -> dict[str, dict]:
    outer = json.loads(base64.b64decode(token))
    assert set(outer) == {'.runner', '.credentials', '.credentials_rsaparams'}
    return {
        name: json.loads(base64.b64decode(value))
        for name, value in outer.items()
    }


def test_normalize_forces_single_job_non_updating_and_tmpfs_work():
    normalized = jit_config.normalize_jit_config(_fixture())
    decoded = _decode_outer(normalized)
    assert decoded['.runner']['Ephemeral'] is True
    assert decoded['.runner']['DisableUpdate'] is True
    assert decoded['.runner']['WorkFolder'] == '_work'
    assert decoded['.runner']['ServerUrl'] == 'https://127.0.0.1:9/'
    assert decoded['.credentials']['Data']['Token'] == SECRET
    assert len(normalized) < jit_config.MAX_JIT_CONFIG_BYTES


def test_normalize_replaces_case_variants_and_preserves_credentials():
    token = _fixture(ephemeral='False', disableupdate='False', workfolder='/x')
    normalized = jit_config.normalize_jit_config(token)
    decoded = _decode_outer(normalized)
    lowered = {key.lower(): value for key, value in decoded['.runner'].items()}
    assert lowered['ephemeral'] is True
    assert lowered['disableupdate'] is True
    assert lowered['workfolder'] == '_work'
    assert sum(1 for key in decoded['.runner']
               if key.lower() == 'workfolder') == 1
    assert decoded['.credentials']['Scheme'] == 'OAuth'


def test_outer_config_is_pipeline_safe_ascii_without_whitespace():
    normalized = jit_config.normalize_jit_config(_fixture() + '\r\n')
    assert normalized
    assert normalized.strip() == normalized
    assert not any(char.isspace() for char in normalized)
    normalized.encode('ascii')


@pytest.mark.parametrize(
    'raw',
    [
        b'',
        b'   \r\n',
        b'not base64 !!!',
        base64.b64encode(b'[]'),
        base64.b64encode(b'not-json'),
        base64.b64encode(json.dumps({'.runner': _b64_json({'ServerUrl': 'x'})}).encode()),
        base64.b64encode(json.dumps({
            '.credentials': _b64_json({'Scheme': 'OAuth'}),
        }).encode()),
        base64.b64encode(json.dumps({
            '.runner': _b64_json({'ServerUrl': 'x'}),
            '.credentials': _b64_json({'Scheme': 'OAuth'}),
            '../escape': _b64_json({'x': 1}),
        }).encode()),
        base64.b64encode(json.dumps({
            '.runner': _b64_json({'ServerUrl': 'x'}),
            '.credentials': _b64_json({'Scheme': 'OAuth'}),
            '/etc/passwd': _b64_json({'x': 1}),
        }).encode()),
        base64.b64encode(json.dumps({
            '.runner': 'not-base64!!!',
            '.credentials': _b64_json({'Scheme': 'OAuth'}),
        }).encode()),
        base64.b64encode(json.dumps({
            '.runner': _b64_json({'NoServer': 'x'}),
            '.credentials': _b64_json({'Scheme': 'OAuth'}),
        }).encode()),
        base64.b64encode(json.dumps({
            '.runner': _b64_json({'ServerUrl': ''}),
            '.credentials': _b64_json({'Scheme': 'OAuth'}),
        }).encode()),
        pytest.param(None, id='oversized_input'),
    ],
)
def test_invalid_input_fails_closed_without_echoing_input(
        raw: bytes | None):
    if raw is None:
        raw = b'A' * (jit_config.MAX_JIT_CONFIG_BYTES + 1)
    with pytest.raises(jit_config.JitConfigError) as excinfo:
        jit_config.normalize_jit_config(raw)
    message = str(excinfo.value)
    assert SECRET not in message
    assert 'SYNTHETIC' not in message
    assert len(message) < 80


def test_oversized_input_boundary_is_rejected():
    raw = b'A' * (jit_config.MAX_JIT_CONFIG_BYTES + 1)
    with pytest.raises(jit_config.JitConfigError):
        jit_config.normalize_jit_config(raw)


def test_error_never_contains_secret_marker_from_bad_inner_config():
    token = base64.b64encode(json.dumps({
        '.runner': base64.b64encode(
            ('{"ServerUrl": "' + SECRET + '"}').encode()
        ).decode(),
        '.credentials': base64.b64encode(
            ('{"Secret": "' + SECRET + '"}').encode()
        ).decode(),
        'unexpected': base64.b64encode(SECRET.encode()).decode(),
    }).encode()).decode()
    with pytest.raises(jit_config.JitConfigError) as excinfo:
        jit_config.normalize_jit_config(token)
    assert SECRET not in str(excinfo.value)
    assert SECRET not in repr(excinfo.value.args)


def test_dockerfile_pins_base_and_contract():
    dockerfile = (JIT_DIR / 'Dockerfile').read_text(encoding='utf-8')
    instructions = '\n'.join(
        line for line in dockerfile.splitlines()
        if not line.lstrip().startswith('#')
    )
    assert 'FROM mjobs-ci-runner@sha256:' in instructions
    assert re.search(r'FROM mjobs-ci-runner@sha256:[0-9a-f]{64}\b', instructions)
    assert 'USER 1001:1001' in instructions
    assert 'ENTRYPOINT ["/usr/bin/python3.12", "-I", "-B", "/opt/mjobs/jit/entrypoint.py"]' in instructions
    assert 'VOLUME' not in instructions.upper()
    assert 'EXPOSE' not in instructions.upper()
    assert 'docker.sock' not in instructions
    env_lines = [line for line in instructions.splitlines()
                 if line.strip().startswith('ENV ')]
    assert env_lines
    env_text = '\n'.join(env_lines)
    assert 'ACTIONS_RUNNER_INPUT' not in env_text
    assert 'TOKEN' not in env_text.upper()
    assert 'SECRET' not in env_text.upper()
    assert 'PROXY' not in env_text.upper()


def test_recipe_files_bake_no_credentials_or_docker_socket():
    for path in sorted(JIT_DIR.rglob('*')):
        if not path.is_file():
            continue
        if path.suffix in {'.pyc'} or '__pycache__' in path.parts:
            continue
        text = path.read_text(encoding='utf-8')
        assert not re.search(r'\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b', text)
        assert not re.search(r'\bgithub_pat_[A-Za-z0-9_]{22,}\b', text)
        assert 'BEGIN PRIVATE KEY' not in text
        assert 'BEGIN RSA PRIVATE KEY' not in text
        assert 'SYNTHETIC_JIT_MARKER' not in text


def test_entrypoint_source_enforces_stdin_only_and_fails_closed():
    source = (JIT_DIR / 'entrypoint.py').read_text(encoding='utf-8')
    assert 'ACTIONS_RUNNER_INPUT_' in source
    assert "sys.stdin.buffer.read(MAX_JIT_CONFIG_BYTES + 1)" in source
    assert 'os.isatty(0)' in source
    assert 'len(sys.argv) != 1' in source
    assert 'os.geteuid() == 0' in source
    assert '_is_tmpfs_mount(RUNTIME_ROOT)' in source
    assert "RUNTIME_ROOT / 'toolcache' / 'node' / '24.24.0' / 'x64'" in source
    assert "node_cache / '.complete'" in source
    assert 'Runner.Listener' in source
    assert "'run'" in source
    assert 'os.umask(0o077)' in source
    assert 'set -x' not in source
    assert 'print(raw' not in source
    assert 'print(normalized' not in source
    assert 'except Exception:\n        return _fail(EXIT_BAD_JIT' in source
