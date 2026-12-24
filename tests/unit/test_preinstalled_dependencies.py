"""Offline contracts for preinstalled runner dependencies and their rebuild plan."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

from tools.ci import preinstalled, runner_image

ROOT = Path(__file__).resolve().parents[2]
INPUTS = {
    'requirements.lock': b'# Compatible entry point\n-r requirements.txt\n',
    'requirements.txt': b'fastapi==0.142.1\nplaywright==1.63.0\n',
    '.github/test-requirements.txt': b'pytest==9.0.3\n-r docs-requirements.txt\n',
    '.github/docs-requirements.txt': b'Markdown==3.9\n',
    'apps/web/package.json': b'{"name":"mjobs-web","version":"0.1.0"}\n',
    'apps/web/package-lock.json': b'{"name":"mjobs-web","lockfileVersion":3}\n',
}
ACTIONS = ('actions/checkout d23441a48e516b6c34aea4fa41551a30e30af803',)
PIP_COMMAND = ['python', '-m', 'pip', 'install', '-r', 'requirements.lock',
               '-r', '.github/test-requirements.txt']
NPM_COMMAND = ['npm', 'ci', '--prefix', 'apps/web', '--no-audit', '--no-fund']


def _write_checkout(root: Path, files: dict[str, bytes] | None = None,
                    actions: tuple[str, ...] = ACTIONS) -> None:
    for relative, content in (files or INPUTS).items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    workflow = root / '.github/workflows/ci.yml'
    workflow.parent.mkdir(parents=True, exist_ok=True)
    lines = ['jobs:', '  test:', '    steps:']
    for entry in actions:
        repo, sha = entry.split(' ')
        lines.append(f'      - uses: {repo}@{sha}')
    workflow.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _manifest(files: dict[str, bytes] | None = None,
              actions: tuple[str, ...] = ACTIONS) -> dict:
    return runner_image.make_manifest(files or INPUTS, actions, 'a' * 40)


def _preinstalled(root: Path, files: dict[str, bytes] | None = None) -> Path:
    base = root / 'opt-preinstalled'
    base.mkdir(parents=True, exist_ok=True)
    manifest = _manifest(files)
    (base / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    (base / 'python.complete').write_text('ok\n', encoding='utf-8')
    (base / 'npm.complete').write_text('ok\n', encoding='utf-8')
    modules = base / 'web' / 'node_modules'
    modules.mkdir(parents=True, exist_ok=True)
    (modules / 'marker.txt').write_text('preinstalled\n', encoding='utf-8')
    return base


def _run_main(monkeypatch, argv: list[str]) -> tuple[int, list[list[str]]]:
    calls: list[list[str]] = []

    def run(command, *args, **kwargs):
        calls.append(list(command))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(preinstalled.subprocess, 'run', run)
    result = preinstalled.main(argv)
    return result, calls


def test_python_match_skips_install(tmp_path, monkeypatch, capsys):
    _write_checkout(tmp_path)
    base = _preinstalled(tmp_path)
    monkeypatch.setenv(preinstalled.MANIFEST_ENV, str(base / 'manifest.json'))

    result, calls = _run_main(monkeypatch, [
        'python', '--root', str(tmp_path), '--', *PIP_COMMAND,
    ])

    assert result == 0
    assert calls == []
    assert 'skipping install' in capsys.readouterr().out


@pytest.mark.parametrize('changed', sorted(INPUTS))
def test_python_changed_input_runs_the_original_install_command(
        tmp_path, monkeypatch, changed):
    # Only the Python inputs govern Python installs; npm-only changes do not trigger pip.
    _write_checkout(tmp_path, {**INPUTS, changed: INPUTS[changed] + b'# changed\n'})
    base = _preinstalled(tmp_path)
    monkeypatch.setenv(preinstalled.MANIFEST_ENV, str(base / 'manifest.json'))

    result, calls = _run_main(monkeypatch, [
        'python', '--root', str(tmp_path), '--', *PIP_COMMAND,
    ])

    assert result == 0
    if changed.startswith('apps/web/'):
        assert calls == []
    else:
        assert calls == [[sys.executable, *PIP_COMMAND[1:]]]


@pytest.mark.parametrize('state', ['missing', 'malformed', 'schema', 'hash', 'marker'])
def test_python_missing_or_invalid_preinstall_falls_back(tmp_path, monkeypatch, state):
    _write_checkout(tmp_path)
    base = _preinstalled(tmp_path)
    manifest_path = base / 'manifest.json'
    if state == 'missing':
        manifest_path.unlink()
    elif state == 'malformed':
        manifest_path.write_text('{not json', encoding='utf-8')
    elif state == 'schema':
        manifest = _manifest()
        manifest['schema'] = 2
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
    elif state == 'hash':
        manifest = _manifest()
        manifest['files']['requirements.lock'] = 'not-a-sha'
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
    else:
        (base / 'python.complete').unlink()
    monkeypatch.setenv(preinstalled.MANIFEST_ENV, str(manifest_path))

    result, calls = _run_main(monkeypatch, [
        'python', '--root', str(tmp_path), '--', *PIP_COMMAND,
    ])

    assert result == 0
    assert calls == [[sys.executable, *PIP_COMMAND[1:]]]


def test_python_install_exit_code_is_propagated(tmp_path, monkeypatch):
    _write_checkout(tmp_path)
    manifest = _preinstalled(tmp_path) / 'manifest.json'
    monkeypatch.setenv(preinstalled.MANIFEST_ENV, str(manifest))
    (tmp_path / 'requirements.txt').write_bytes(b'changed\n')
    monkeypatch.setattr(preinstalled.subprocess, 'run',
                        lambda command, *a, **k: SimpleNamespace(returncode=17))

    assert preinstalled.main(['python', '--root', str(tmp_path), '--', *PIP_COMMAND]) == 17


def test_npm_match_links_preinstalled_node_modules_without_install(
        tmp_path, monkeypatch, capsys):
    _write_checkout(tmp_path)
    base = _preinstalled(tmp_path)
    monkeypatch.setenv(preinstalled.MANIFEST_ENV, str(base / 'manifest.json'))

    result, calls = _run_main(monkeypatch, [
        'npm', '--root', str(tmp_path), '--prefix', 'apps/web', '--', *NPM_COMMAND,
    ])

    assert result == 0
    assert calls == []
    target = tmp_path / 'apps/web/node_modules'
    assert target.exists()
    assert (target / 'marker.txt').read_text(encoding='utf-8') == 'preinstalled\n'
    if target.is_symlink():
        assert target.resolve() == (base / 'web/node_modules').resolve()
    assert 'skipping install' in capsys.readouterr().out


@pytest.mark.parametrize('changed', sorted(INPUTS))
def test_npm_changed_input_runs_the_original_install_command(
        tmp_path, monkeypatch, changed):
    _write_checkout(tmp_path, {**INPUTS, changed: INPUTS[changed] + b'# changed\n'})
    base = _preinstalled(tmp_path)
    monkeypatch.setenv(preinstalled.MANIFEST_ENV, str(base / 'manifest.json'))

    result, calls = _run_main(monkeypatch, [
        'npm', '--root', str(tmp_path), '--prefix', 'apps/web', '--', *NPM_COMMAND,
    ])

    assert result == 0
    if changed.startswith('apps/web/'):
        assert calls == [NPM_COMMAND]
    else:
        assert calls == []


def test_npm_missing_preinstalled_modules_installs_and_clears_a_previous_link(
        tmp_path, monkeypatch):
    _write_checkout(tmp_path)
    base = _preinstalled(tmp_path)
    manifest = base / 'manifest.json'
    monkeypatch.setenv(preinstalled.MANIFEST_ENV, str(manifest))
    assert preinstalled.main([
        'npm', '--root', str(tmp_path), '--prefix', 'apps/web', '--', *NPM_COMMAND,
    ]) == 0
    target = tmp_path / 'apps/web/node_modules'
    assert target.exists()
    (base / 'web/node_modules/marker.txt').unlink()
    (base / 'web/node_modules').rmdir()

    result, calls = _run_main(monkeypatch, [
        'npm', '--root', str(tmp_path), '--prefix', 'apps/web', '--', *NPM_COMMAND,
    ])

    assert result == 0
    assert calls == [NPM_COMMAND]
    assert not target.is_symlink()


def test_manifest_ignores_unsafe_node_modules_path(tmp_path, monkeypatch):
    _write_checkout(tmp_path)
    base = _preinstalled(tmp_path)
    manifest = _manifest()
    manifest['node_modules'] = '../../outside'
    (base / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    monkeypatch.setenv(preinstalled.MANIFEST_ENV, str(base / 'manifest.json'))

    result, calls = _run_main(monkeypatch, [
        'npm', '--root', str(tmp_path), '--prefix', 'apps/web', '--', *NPM_COMMAND,
    ])

    assert result == 0
    assert calls == [NPM_COMMAND]


@pytest.mark.parametrize('mode', ['python', 'npm'])
@pytest.mark.parametrize('state', ['action-pin-changed', 'actions-missing',
                                   'actions-empty', 'fingerprint-mismatch'])
def test_action_or_fingerprint_mismatch_falls_back(tmp_path, monkeypatch, mode, state):
    _write_checkout(tmp_path)
    base = _preinstalled(tmp_path)
    manifest_path = base / 'manifest.json'
    if state == 'action-pin-changed':
        extra = tmp_path / '.github/workflows/extra.yml'
        extra.write_text(
            'steps:\n  - uses: actions/setup-python@' + 'b' * 40 + '\n',
            encoding='utf-8',
        )
    else:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if state == 'actions-missing':
            manifest.pop('actions')
        elif state == 'actions-empty':
            manifest['actions'] = []
            manifest['fingerprint'] = runner_image.fingerprint_from_hashes(
                manifest['files'], [])
        else:
            manifest['fingerprint'] = '0' * 64
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
    monkeypatch.setenv(preinstalled.MANIFEST_ENV, str(manifest_path))
    if mode == 'python':
        argv = ['python', '--root', str(tmp_path), '--', *PIP_COMMAND]
        expected = [[sys.executable, *PIP_COMMAND[1:]]]
    else:
        argv = ['npm', '--root', str(tmp_path), '--prefix', 'apps/web', '--', *NPM_COMMAND]
        expected = [NPM_COMMAND]

    result, calls = _run_main(monkeypatch, argv)

    assert result == 0
    assert calls == expected


def test_fingerprint_changes_for_each_input_and_action_pin():
    baseline = runner_image.dependency_fingerprint(INPUTS, ACTIONS)
    assert baseline == runner_image.dependency_fingerprint(dict(INPUTS), tuple(reversed(ACTIONS)))
    for path, content in INPUTS.items():
        changed = {**INPUTS, path: content + b'# changed\n'}
        assert runner_image.dependency_fingerprint(changed, ACTIONS) != baseline, path
    changed_actions = ('actions/checkout ' + 'b' * 40,)
    assert runner_image.dependency_fingerprint(INPUTS, changed_actions) != baseline
    assert runner_image.dependency_fingerprint(INPUTS, ACTIONS + ACTIONS) == baseline


def test_action_pin_normalization_handles_subpaths_and_deduplicates():
    lines = [
        'uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803',
        'uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803',
        '      - uses: actions/setup-node@249970729cb0ef3589644e2896645e5dc5ba9c38 # v6',
        'uses: docker/build-push-action/sub@10e90e3645eae34f1e60eeb005ba3a3d33f178e8',
        'uses: ./local-action',
        'uses: owner/repo@not-a-sha',
    ]
    assert runner_image.normalize_action_lines(lines) == (
        'actions/checkout d23441a48e516b6c34aea4fa41551a30e30af803',
        'actions/setup-node 249970729cb0ef3589644e2896645e5dc5ba9c38',
        'docker/build-push-action 10e90e3645eae34f1e60eeb005ba3a3d33f178e8',
    )


def _git(cwd: Path, *args: str) -> bytes:
    result = subprocess.run(['git', '-C', str(cwd), *args], check=True,
                            capture_output=True)
    return result.stdout


def _make_git_repo(root: Path, files: dict[str, bytes]) -> None:
    _git(root, 'init', '-q', '-b', 'main')
    _git(root, 'config', 'user.email', 'test@example.invalid')
    _git(root, 'config', 'user.name', 'Test')
    _git(root, 'config', 'commit.gpgsign', 'false')
    _write_checkout(root, files)
    workflow = root / '.github/workflows/ci.yml'
    workflow.parent.mkdir(parents=True, exist_ok=True)
    workflow.write_text(
        'jobs:\n  test:\n    steps:\n'
        '      - uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803\n',
        encoding='utf-8',
    )
    recipe = root / 'ops/local-runners/image/Dockerfile.cache'
    recipe.parent.mkdir(parents=True, exist_ok=True)
    recipe.write_text('FROM ${BASE}\n# recipe from main\n', encoding='utf-8')
    _git(root, 'add', '-A')
    _git(root, 'commit', '-q', '-m', 'main inputs')


def test_collect_origin_inputs_reads_the_ref_not_the_worktree_or_branch(tmp_path):
    _make_git_repo(tmp_path, INPUTS)
    main_recipe = runner_image.collect_origin_recipe(tmp_path, 'main')
    _git(tmp_path, 'checkout', '-q', '-b', 'feature')
    (tmp_path / 'requirements.txt').write_bytes(b'fastapi==9.9.9\n')
    (tmp_path / '.github/workflows/ci.yml').write_text(
        'jobs:\n  test:\n    steps:\n'
        '      - uses: actions/checkout@' + '0' * 40 + '\n',
        encoding='utf-8',
    )
    _git(tmp_path, 'add', '-A')
    _git(tmp_path, 'commit', '-q', '-m', 'feature inputs')
    (tmp_path / 'requirements.lock').write_bytes(b'uncommitted\n')

    files, actions = runner_image.collect_origin_inputs(tmp_path, 'main')

    assert files == INPUTS
    assert actions == ACTIONS
    assert runner_image.collect_origin_recipe(tmp_path, 'main') == main_recipe


def test_collect_origin_inputs_rejects_missing_origin_file(tmp_path):
    _make_git_repo(tmp_path, {k: v for k, v in INPUTS.items() if k != 'requirements.txt'})
    with pytest.raises(runner_image.InputError):
        runner_image.collect_origin_inputs(tmp_path, 'main')


def test_prepare_build_context_uses_origin_main_files_and_recipe(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    _make_git_repo(repo, INPUTS)
    context = tmp_path / 'context'
    context.mkdir()

    manifest = runner_image.prepare_build_context(repo, 'main', context)

    for relative, content in INPUTS.items():
        assert (context / 'inputs' / relative).read_bytes() == content
    assert (context / 'inputs/actions.txt').read_text(encoding='utf-8') == (
        'actions/checkout d23441a48e516b6c34aea4fa41551a30e30af803\n')
    written = json.loads((context / 'inputs/manifest.json').read_text(encoding='utf-8'))
    assert written == manifest
    assert written['fingerprint'] == runner_image.dependency_fingerprint(INPUTS, ACTIONS)
    assert written['files']['requirements.txt'] == hashlib.sha256(
        INPUTS['requirements.txt']).hexdigest()
    assert (context / 'Dockerfile').read_text(encoding='utf-8') == (
        'FROM ${BASE}\n# recipe from main\n')
    assert not (context / 'inputs/requirements.lock').read_bytes().startswith(b'uncommitted')


def test_prepare_build_context_ignores_a_branch_or_worktree_recipe(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    _make_git_repo(repo, INPUTS)
    _git(repo, 'checkout', '-q', '-b', 'feature')
    recipe = repo / 'ops/local-runners/image/Dockerfile.cache'
    recipe.write_text('FROM ${BASE}\n# branch recipe\n', encoding='utf-8')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', 'branch recipe')
    recipe.write_text('FROM ${BASE}\n# worktree recipe\n', encoding='utf-8')
    context = tmp_path / 'context'
    context.mkdir()

    manifest = runner_image.prepare_build_context(repo, 'main', context)

    assert (context / 'Dockerfile').read_text(encoding='utf-8') == (
        'FROM ${BASE}\n# recipe from main\n')
    assert manifest['recipe_sha256'] == hashlib.sha256(
        b'FROM ${BASE}\n# recipe from main\n').hexdigest()


def test_build_command_sets_labels_and_never_deletes_existing_images(tmp_path):
    context = tmp_path / 'context'
    context.mkdir()
    labels = {
        runner_image.LABEL_FINGERPRINT: 'f' * 64,
        runner_image.LABEL_RECIPE_SHA256: 'c' * 64,
        runner_image.LABEL_MAIN_SHA: 'a' * 40,
        runner_image.LABEL_BASE_REF: 'mtl-local-runner:ubuntu-2404-8',
        runner_image.LABEL_BASE_DIGEST: 'sha256:' + 'b' * 64,
        runner_image.LABEL_PREVIOUS: 'mtl-local-runner:ubuntu-2404-9',
    }
    command = runner_image.build_command(
        context, 'mtl-local-runner:ubuntu-2404-8',
        'mtl-local-runner:ubuntu-2404-10', labels)

    assert command[:3] == ['docker', 'build', '--build-arg']
    assert 'BASE=mtl-local-runner:ubuntu-2404-8' in command
    assert '-t' in command and command[command.index('-t') + 1] == (
        'mtl-local-runner:ubuntu-2404-10')
    assert '-f' in command and command[command.index('-f') + 1] == str(context / 'Dockerfile')
    for key, value in labels.items():
        assert f'{key}={value}' in command
    text = ' '.join(command)
    for forbidden in ('--force-rm', 'install cleanup', 'rmi', 'prune', 'volume rm'):
        assert forbidden not in text
    assert command[-1] == str(context)


def test_next_tag_increments_past_the_highest_existing_numeric_tag():
    prefix = runner_image.IMAGE_PREFIX
    assert runner_image.next_tag([
        f'{prefix}6', f'{prefix}8', 'mtl-local-runner:other', f'{prefix}2',
    ]) == f'{prefix}9'
    assert runner_image.next_tag([]) == f'{prefix}1'
    assert runner_image.next_tag(['other:1']) == f'{prefix}1'


def test_plan_rebuild_noops_when_the_latest_image_matches():
    prefix = runner_image.IMAGE_PREFIX
    images = {
        f'{prefix}8': {},
        f'{prefix}9': {runner_image.LABEL_FINGERPRINT: 'f' * 64,
                       runner_image.LABEL_RECIPE_SHA256: 'c' * 64,
                       runner_image.LABEL_BASE_REF: f'{prefix}8'},
    }
    assert runner_image.plan_rebuild(images, 'f' * 64, 'c' * 64) is None


def test_plan_rebuild_builds_new_tag_from_base_and_keeps_previous():
    prefix = runner_image.IMAGE_PREFIX
    base = f'{prefix}8'
    images = {
        f'{prefix}6': {},
        base: {},
        f'{prefix}9': {runner_image.LABEL_FINGERPRINT: 'e' * 64,
                       runner_image.LABEL_RECIPE_SHA256: 'd' * 64,
                       runner_image.LABEL_BASE_REF: base},
    }
    plan = runner_image.plan_rebuild(images, 'f' * 64, 'c' * 64)

    assert plan == {
        'base': base,
        'tag': f'{prefix}10',
        'previous': f'{prefix}9',
        'fingerprint': 'f' * 64,
        'recipe_sha256': 'c' * 64,
    }


def test_plan_rebuild_first_preinstalled_build_uses_the_latest_tag_as_base():
    prefix = runner_image.IMAGE_PREFIX
    plan = runner_image.plan_rebuild({f'{prefix}8': {}}, 'f' * 64, 'c' * 64)
    assert plan['base'] == f'{prefix}8'
    assert plan['tag'] == f'{prefix}9'
    assert plan['previous'] == f'{prefix}8'


def test_plan_rebuild_prefers_a_newer_base_image_over_the_old_base_label():
    prefix = runner_image.IMAGE_PREFIX
    images = {
        f'{prefix}8': {},
        f'{prefix}9': {runner_image.LABEL_FINGERPRINT: 'e' * 64,
                       runner_image.LABEL_RECIPE_SHA256: 'd' * 64,
                       runner_image.LABEL_BASE_REF: f'{prefix}8'},
        f'{prefix}10': {},
    }
    plan = runner_image.plan_rebuild(images, 'f' * 64, 'c' * 64)
    assert plan['base'] == f'{prefix}10'
    assert plan['tag'] == f'{prefix}11'
    assert plan['previous'] == f'{prefix}10'


def test_plan_rebuild_requires_a_base_when_no_image_exists():
    with pytest.raises(runner_image.InputError):
        runner_image.plan_rebuild({}, 'f' * 64, 'c' * 64)


@pytest.mark.parametrize('recipe_label', [None, 'd' * 64])
def test_plan_rebuild_rebuilds_when_recipe_is_missing_or_changed(recipe_label):
    prefix = runner_image.IMAGE_PREFIX
    labels = {
        runner_image.LABEL_FINGERPRINT: 'f' * 64,
        runner_image.LABEL_BASE_REF: f'{prefix}8',
    }
    if recipe_label is not None:
        labels[runner_image.LABEL_RECIPE_SHA256] = recipe_label
    images = {f'{prefix}8': {}, f'{prefix}9': labels}

    plan = runner_image.plan_rebuild(images, 'f' * 64, 'c' * 64)

    assert plan is not None
    assert plan['base'] == f'{prefix}8'
    assert plan['tag'] == f'{prefix}10'
    assert plan['previous'] == f'{prefix}9'
    assert plan['recipe_sha256'] == 'c' * 64


def test_build_image_refuses_an_existing_tag_before_running_docker(tmp_path, monkeypatch):
    tag = 'mtl-local-runner:ubuntu-2404-9'
    monkeypatch.setattr(runner_image, 'inspect_image',
                        lambda ref: {'labels': {}, 'id': 'sha256:existing'}
                        if ref == tag else None)

    def unexpected(*args, **kwargs):
        raise AssertionError('docker build must not run for an existing tag')

    monkeypatch.setattr(runner_image.subprocess, 'run', unexpected)

    with pytest.raises(runner_image.InputError, match='already exists'):
        runner_image.build_image(tmp_path, 'mtl-local-runner:ubuntu-2404-8', tag, fetch=False)


@pytest.mark.parametrize('extra', [('--ref', 'main'), ('--dockerfile', 'Dockerfile')])
def test_cli_rejects_arbitrary_ref_and_dockerfile_override(extra):
    with pytest.raises(SystemExit) as excinfo:
        runner_image.main(['build', '--base', 'b', '--tag', 't', *extra])
    assert excinfo.value.code == 2


def test_dockerfile_preinstalls_locked_packages_and_keeps_zoomies_cache_off():
    recipe = (ROOT / 'ops/local-runners/image/Dockerfile.cache').read_text(encoding='utf-8')
    instructions = '\n'.join(
        line for line in recipe.splitlines()
        if not line.lstrip().startswith('#'))
    assert 'FROM ${BASE}' in instructions
    assert 'COPY --chown=runner:runner inputs/ /tmp/warm/' in instructions
    assert 'requirements.lock' in instructions and '.github/test-requirements.txt' in instructions
    assert 'pip install' in instructions and '--cache-dir /opt/pip-cache' in instructions
    assert 'npm ci' in instructions and 'cd /tmp/warm/apps/web' in instructions
    assert '/opt/mjobs-preinstalled/web/node_modules' in instructions
    assert '/tmp/warm/manifest.json' in instructions
    assert '/opt/mjobs-preinstalled/manifest.json' in instructions
    assert 'python.complete' in instructions and 'npm.complete' in instructions
    assert '/opt/action-cache' in instructions and 'actions.txt' in instructions
    assert '/opt/zoomies-cache' not in instructions
    env_text = '\n'.join(line for line in instructions.splitlines()
                         if line.strip().startswith('ENV '))
    assert 'PIP_CACHE_DIR=/opt/pip-cache' in env_text
    assert 'npm_config_cache=/opt/npm-cache' in instructions
    assert 'zoomies' not in env_text.lower()


def test_routed_workflows_use_the_preinstalled_dependency_wrapper():
    ci = yaml.load((ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8'),
                   Loader=yaml.BaseLoader)
    integration = yaml.load(
        (ROOT / '.github/workflows/integration.yml').read_text(encoding='utf-8'),
        Loader=yaml.BaseLoader)
    python_runs = [step.get('run', '') for step in ci['jobs']['python']['steps']]
    web_runs = [step.get('run', '') for step in ci['jobs']['web']['steps']]
    repo_runs = [step.get('run', '') for step in ci['jobs']['repository']['steps']]
    shard_runs = [step.get('run', '') for step in integration['jobs']['shard']['steps']]

    pip_install = ('python -m tools.ci.preinstalled python -- '
                   'python -m pip install -r requirements.lock '
                   '-r .github/test-requirements.txt')
    npm_install = ('python -m tools.ci.preinstalled npm --prefix apps/web -- '
                   'npm ci --prefix apps/web --no-audit --no-fund')
    assert pip_install in python_runs and pip_install in shard_runs
    assert npm_install in web_runs and npm_install in shard_runs
    assert any('tools.ci.preinstalled python -- python -m pip install PyYAML=='
               in run and '-r .github/docs-requirements.txt' in run for run in repo_runs)
    assert 'npm run build --prefix apps/web' in shard_runs
    assert 'npm run build --prefix apps/web' in web_runs
    # Main-only hosted cache restore/save stays around the wrapped install steps.
    for doc in (ci, integration):
        steps = [step for job in doc['jobs'].values() for step in job.get('steps', [])]
        restores = [step for step in steps
                    if str(step.get('uses', '')).startswith('actions/cache/restore@')]
        saves = [step for step in steps
                 if str(step.get('uses', '')).startswith('actions/cache/save@')]
        assert restores and len(restores) == len(saves)
        assert all(step.get('if') == "runner.environment == 'github-hosted'"
                   for step in restores)
        assert all("github.ref == 'refs/heads/main'" in step.get('if', '')
                   and "runner.environment == 'github-hosted'" in step.get('if', '')
                   for step in saves)

    def names(job):
        return [step.get('name') or step.get('run', '') for step in job['steps']]

    def ordered(job, sequence):
        positions = [next(index for index, name in enumerate(names(job))
                          if name == expected)
                     for expected in sequence]
        assert positions == sorted(positions), (sequence, names(job))

    ordered(ci['jobs']['python'], [
        'Restore pip download cache',
        'Install locked Python dependencies',
        'Save pip download cache on main',
    ])
    ordered(ci['jobs']['web'], [
        'Restore npm download cache',
        'Install locked frontend dependencies',
        'Save npm download cache on main',
    ])
    ordered(integration['jobs']['shard'], [
        'Restore pip download cache',
        'Install locked Python dependencies',
        'Save pip download cache on main',
        'Restore npm download cache',
        'Install locked frontend dependencies',
        'Build the same SPA mounted by production API integration tests',
        'Save npm download cache on main',
    ])


def test_local_runner_scripts_never_delete_images_volumes_or_build_cache():
    for relative in ('ops/local-runners/build-cache-image.ps1',
                     'ops/local-runners/ensure-runner-image.ps1'):
        script = (ROOT / relative).read_text(encoding='utf-8')
        lowered = script.lower()
        for forbidden in ('docker rmi', 'docker image rm', 'docker volume rm',
                          'docker system prune', 'docker builder prune', 'docker image prune',
                          'start-process', 'invoke-item'):
            assert forbidden not in lowered, (relative, forbidden)
        assert 'tools/ci/runner_image.py' in script, relative
        assert 'origin/main' in script, relative
        assert 'git -C $repo archive' in script, relative
        assert 'python -m tools.ci.runner_image' not in script, relative
    ensure = (ROOT / 'ops/local-runners/ensure-runner-image.ps1').read_text(encoding='utf-8')
    assert '-Once' in ensure and '-Install' in ensure
    assert '-Ref' not in ensure and '--ref' not in ensure
    build = (ROOT / 'ops/local-runners/build-cache-image.ps1').read_text(encoding='utf-8')
    assert 'build' in build and '--base' in build and '--tag' in build
    for forbidden in ('-Dockerfile', '--dockerfile', '--ref', '-Ref'):
        assert forbidden not in build, forbidden
    module = (ROOT / 'tools/ci/runner_image.py').read_text(encoding='utf-8')
    for forbidden in ('docker rmi', 'image prune', 'volume rm', 'builder prune',
                      'system prune', '--force-rm'):
        assert forbidden not in module
