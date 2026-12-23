"""Parallel integration group scheduling, isolation, and exact evidence controls."""
from __future__ import annotations

import json
import os
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from tools.ci import run_shard
from tools.ci.integration_split import CLOCK_FILES, SPLIT_NODES
from tools.ci.run_shard import (
    _allowed_missing_targets,
    _group_plan,
    _merge_manifests,
    invocation,
    isolate_clock_group_environments,
    run_integration_groups,
    select_files,
)
from tools.ci.junit_identity import canonical_junit_identity
from tools.ci.shard_evidence import reconcile

ROOT = Path(__file__).resolve().parents[2]


def test_schedule_covers_every_target_and_distributes_clock_groups():
    for count in (1, 3, 4, 6, 8, 10, 12):
        groups = [select_files(ROOT, 'integration', index, count) for index in range(count)]
        flat = [target for group in groups for target in group]
        assert len(flat) == len(set(flat))
        assert set(SPLIT_NODES) <= set(flat)
        clock_counts = [sum(target in SPLIT_NODES for target in group) for group in groups]
        assert max(clock_counts) - min(clock_counts) <= 1


def test_isolated_group_environments_have_unique_redis_and_postgres_targets():
    base = {
        'MJOBS_REDIS_URL': 'redis://127.0.0.1:6379/0',
        'MJOBS_T11_REDIS_URL': 'redis://127.0.0.1:6379/14',
        'MJOBS_PRIORITY_REDIS_URL': 'redis://127.0.0.1:6379/15',
        'MJOBS_AI_REDIS_TEST_URL': 'redis://127.0.0.1:6379/15',
        'MJOBS_TEST_POSTGRES_URL':
            'postgresql+psycopg://mjobs:synthetic-test-only@127.0.0.1:5432/mjobs_test',
        'MJOBS_WORKER_RECOVERY_POSTGRES_URL':
            'postgresql+psycopg://mjobs:synthetic-test-only@127.0.0.1:5432/mjobs_worker_recovery',
        'MJOBS_SHARED_ADMISSION_POSTGRES_URL':
            'postgresql+psycopg://mjobs:synthetic-test-only@127.0.0.1:5432/mjobs_test',
    }
    clock_targets = list(SPLIT_NODES[:2])
    specs, admin_url, databases = isolate_clock_group_environments(
        base, shard_index=3, clock_targets=clock_targets, token='abc12345')
    assert admin_url == base['MJOBS_TEST_POSTGRES_URL']
    assert [spec['redis_database'] for spec in specs] == [1, 2]
    redis_numbers = set()
    postgres_names = set()
    for spec, target in zip(specs, clock_targets, strict=True):
        assert spec['target'] == target
        env = spec['env']
        for key in ('MJOBS_REDIS_URL', 'MJOBS_T11_REDIS_URL',
                    'MJOBS_PRIORITY_REDIS_URL', 'MJOBS_AI_REDIS_TEST_URL'):
            assert env[key].endswith(f"/{spec['redis_database']}")
        redis_numbers.add(spec['redis_database'])
        group_databases = []
        for key in ('MJOBS_TEST_POSTGRES_URL', 'MJOBS_WORKER_RECOVERY_POSTGRES_URL',
                    'MJOBS_SHARED_ADMISSION_POSTGRES_URL'):
            database = env[key].rsplit('/', 1)[-1]
            assert database.startswith(
                base[key].rsplit('/', 1)[-1] + f"_p3g{spec['redis_database']}_abc12345")
            group_databases.append(database)
            postgres_names.add(database)
        assert len(set(group_databases)) == 2  # shared base database stays shared within a group
    assert len(redis_numbers) == 2
    assert len(postgres_names) == 4
    assert len(set(databases)) == 4
    for name in databases:
        assert name not in base['MJOBS_TEST_POSTGRES_URL']

    with pytest.raises(ValueError, match='Redis database numbers'):
        isolate_clock_group_environments(
            base, shard_index=0, clock_targets=list(SPLIT_NODES) * 2, token='abc12345')
    without_postgres = {key: value for key, value in base.items() if 'POSTGRES' not in key}
    with pytest.raises(ValueError, match='PostgreSQL'):
        isolate_clock_group_environments(
            without_postgres, shard_index=0, clock_targets=clock_targets, token='abc12345')


def test_group_plan_excludes_all_clock_nodes_from_the_regular_group():
    file = 'tests/integration/test_company_monitoring_policy_transport.py'
    clock = list(CLOCK_FILES[file])
    plan = _group_plan(['tests/integration/test_other.py', file, *clock])
    assert plan[0]['name'] == 'regular'
    assert plan[0]['paths'] == ['tests/integration/test_other.py', file]
    assert plan[0]['excluded'] == clock
    assert [group['targets'] for group in plan[1:]] == [[node] for node in clock]
    assert all(group['excluded'] == [] for group in plan[1:])


def test_merged_manifests_reject_duplicate_selected_tests():
    node = 'tests/integration/test_pair.py::test_a'
    manifest = {
        'inventory': [node], 'excluded': [],
        'selected': [{'nodeid': node, 'classname': 'tests.integration.test_pair', 'name': 'test_a'}],
        'completed': [node],
    }
    with pytest.raises(ValueError, match='Duplicate test across parallel groups'):
        _merge_manifests([({'name': 'a'}, manifest), ({'name': 'b'}, manifest)], [node])


def test_full_split_matrix_reconcile_finds_every_test_exactly_once(tmp_path):
    nodes_by_file = {
        'tests/integration/test_regular.py': ['tests/integration/test_regular.py::test_regular'],
        **CLOCK_FILES,
    }
    nodes_by_file['tests/integration/test_rq_workhorse_recovery.py'] = [
        *CLOCK_FILES['tests/integration/test_rq_workhorse_recovery.py'],
        'tests/integration/test_rq_workhorse_recovery.py::WorkhorseFixtureAdmissionTests::test_fixture',
    ]
    nodes_by_file['tests/integration/test_company_monitoring_policy_transport.py'] = [
        *CLOCK_FILES['tests/integration/test_company_monitoring_policy_transport.py'],
        'tests/integration/test_company_monitoring_policy_transport.py::ControlReadDiagnosticsTests::test_fixture',
    ]
    for file, nodes in nodes_by_file.items():
        path = tmp_path / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('', encoding='utf-8')
    profile = tmp_path / 'tools/ci/integration_timings.json'
    profile.parent.mkdir(parents=True)
    profile.write_text(json.dumps({
        'seconds': {
            'tests/integration/test_regular.py': 5,
            'tests/integration/test_rq_ack_redis_reconnect_sustain_009.py': 366,
            'tests/integration/test_rq_workhorse_recovery.py': 433,
        },
        'case_seconds': {node: 10 for node in SPLIT_NODES},
    }), encoding='utf-8')
    artifacts = tmp_path / 'matrix'
    artifacts.mkdir()
    count = 3
    all_nodes = set()
    for index in range(count):
        targets = select_files(tmp_path, 'integration', index, count)
        excluded = invocation(targets)[1]
        inventory = set()
        for target in targets:
            if target in SPLIT_NODES:
                inventory.add(target)
            else:
                inventory.update(nodes_by_file[target])
        selected = sorted(inventory - set(excluded))
        all_nodes.update(selected)
        manifest = {
            'suite': 'integration', 'index': index, 'count': count, 'targets': targets,
            'inventory': sorted(inventory), 'excluded': excluded,
            'selected': [{'nodeid': node,
                          'classname': canonical_junit_identity(node)[0],
                          'name': canonical_junit_identity(node)[1]} for node in selected],
            'completed': selected,
        }
        folder = artifacts / f'integration-results-{index}'
        folder.mkdir()
        (folder / f'integration-{index}-collection.json').write_text(
            json.dumps(manifest), encoding='utf-8')
        report = ET.Element('testsuites', {'name': 'pytest tests'})
        suite = ET.SubElement(report, 'testsuite', {
            'name': 'pytest', 'tests': str(len(selected)), 'failures': '0',
            'errors': '0', 'skipped': '0',
        })
        for node in selected:
            classname, name = canonical_junit_identity(node)
            ET.SubElement(suite, 'testcase', {'classname': classname, 'name': name, 'time': '0.1'})
        ET.ElementTree(report).write(folder / f'integration-{index}.xml', encoding='utf-8')
    expected_nodes = {node for nodes in nodes_by_file.values() for node in nodes}
    assert all_nodes == expected_nodes
    assert reconcile(artifacts, 'integration', count, root=tmp_path) == len(expected_nodes)


def test_missing_time_targets_only_allow_split_only_remainders():
    recovery = CLOCK_FILES['tests/integration/test_rq_workhorse_recovery.py']
    mixed_manifest = {
        'inventory': list(recovery), 'excluded': list(recovery), 'selected': [],
    }
    assert _allowed_missing_targets(mixed_manifest, {
        'tests/integration/test_rq_workhorse_recovery.py'}) == set()
    split_file = 'tests/integration/test_rq_ack_redis_reconnect_sustain_009.py'
    nodes = CLOCK_FILES[split_file]
    split_manifest = {'inventory': list(nodes), 'excluded': list(nodes), 'selected': []}
    assert _allowed_missing_targets(split_manifest, {split_file}) == {split_file}


def test_parallel_groups_run_isolated_and_merge_exact_evidence(tmp_path, monkeypatch):
    folder = tmp_path / 'tests/integration'
    folder.mkdir(parents=True)
    (folder / 'test_regular.py').write_text(
        'def test_regular():\n    assert True\n', encoding='utf-8')
    split_file = 'tests/integration/test_rq_ack_redis_reconnect_sustain_009.py'
    nodes = CLOCK_FILES[split_file]
    (tmp_path / split_file).write_text(
        'import unittest\n'
        'class RqAckRedisReconnectRecoveryTests(unittest.TestCase):\n'
        '    def test_proxy_disconnect_natural_expiry_reclaims_and_fences_stale_attempt(self):\n'
        '        assert True\n'
        '    def test_terminal_commit_before_rq_ack_is_idempotent_after_natural_retry(self):\n'
        '        assert True\n',
        encoding='utf-8')
    monkeypatch.setenv('PYTHONPATH', str(ROOT))
    monkeypatch.setenv('MJOBS_REDIS_URL', 'redis://127.0.0.1:6379/0')
    monkeypatch.setenv('MJOBS_T11_REDIS_URL', 'redis://127.0.0.1:6379/14')
    monkeypatch.setenv('MJOBS_PRIORITY_REDIS_URL', 'redis://127.0.0.1:6379/15')
    monkeypatch.setenv('MJOBS_AI_REDIS_TEST_URL', 'redis://127.0.0.1:6379/15')
    monkeypatch.setenv(
        'MJOBS_TEST_POSTGRES_URL',
        'postgresql+psycopg://mjobs:synthetic-test-only@127.0.0.1:5432/mjobs_test')
    created, dropped = [], []
    monkeypatch.setattr(run_shard, 'create_group_databases',
                        lambda url, names: created.extend(names))
    monkeypatch.setattr(run_shard, 'drop_group_databases',
                        lambda url, names: dropped.extend(names))
    selected = ['tests/integration/test_regular.py', split_file, *nodes]
    report = tmp_path / 'integration-0.xml'
    manifest = tmp_path / 'integration-0-collection.json'
    assert run_integration_groups(
        selected, report=report, manifest_path=manifest, root=tmp_path, index=0, count=1) == 0
    assert len(created) == 2 and len(set(created)) == 2
    assert sorted(dropped) == sorted(created)
    saved = json.loads(manifest.read_text(encoding='utf-8'))
    assert saved['excluded'] == []
    expected_nodes = {
        'tests/integration/test_regular.py::test_regular',
        *nodes,
    }
    assert sorted(saved['completed']) == sorted(expected_nodes)
    cases = list(ET.parse(report).getroot().iter('testcase'))
    assert len(cases) == len(expected_nodes)
    assert len({(case.get('classname'), case.get('name')) for case in cases}) == len(expected_nodes)
