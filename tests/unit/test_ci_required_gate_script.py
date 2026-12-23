"""Regression tests for the CI / required aggregate script (light readiness, no pre-GO requirement)."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _required_script():
    doc = yaml.load((ROOT / '.github/workflows/ci.yml').read_text('utf-8'), Loader=yaml.BaseLoader)
    steps = doc['jobs']['required']['steps']
    return next(step['run'] for step in steps if step.get('name', '').startswith('Require every local gate'))


def _run(results, *, draft, heavy='true', audit_go='false'):
    bash = shutil.which('bash') if os.name != 'nt' else r'C:\Program Files\Git\bin\bash.exe'
    # The step body is a bash script that runs a Python heredoc; execute it verbatim from the repo root.
    env = dict(os.environ, RESULTS=json.dumps(results), IS_DRAFT='true' if draft else 'false',
               HEAVY=heavy, AUDIT_GO=audit_go, PYTHONPATH=str(ROOT))
    return subprocess.run([bash, '-c', _required_script()], cwd=ROOT, env=env,
                          capture_output=True, text=True, check=False)


def _results(**overrides):
    results = {name: {'result': 'success'} for name in ('changes', 'python', 'web', 'repository')}
    for name, value in overrides.items():
        results[name] = {'result': value}
    return results


def test_ready_pr_before_audit_go_passes_when_fast_gates_succeed():
    run = _run(_results(), draft=False, audit_go='false')
    assert run.returncode == 0, run.stderr + run.stdout
    assert 'All required fast gates passed.' in run.stdout


def test_draft_pr_with_skipped_python_and_web_passes():
    run = _run(_results(python='skipped', web='skipped'), draft=True)
    assert run.returncode == 0, run.stderr + run.stdout


def test_ready_pr_with_skipped_python_fails():
    run = _run(_results(python='skipped'), draft=False)
    assert run.returncode != 0
    assert 'Required gates failed' in run.stderr + run.stdout


def test_failed_or_cancelled_fast_gate_fails_even_for_draft():
    assert _run(_results(repository='failure'), draft=True).returncode != 0
    assert _run(_results(python='cancelled'), draft=True).returncode != 0


def test_inventory_mismatch_fails_closed():
    results = _results()
    del results['web']
    run = _run(results, draft=False)
    assert run.returncode != 0
    assert 'inventory mismatch' in run.stderr + run.stdout
