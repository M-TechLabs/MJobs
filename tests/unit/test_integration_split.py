"""Exercise exact-node scheduling with real collection and synthetic JUnit evidence."""

import pytest

from tools.ci.integration_split import (
    CLOCK_FILES,
    RECOVERY_CASES,
    RECOVERY_CLASS,
    RECOVERY_FILE,
    SPLIT_NODES,
    invocation,
    target_weights,
)
from tools.ci.integration_timing_profile import complete_profile, complete_target_profile, report_timings
from tools.ci.run_shard import weighted_groups


def test_split_assigns_every_target_once():
    files = [RECOVERY_FILE, 'tests/integration/test_other.py']
    cases = dict.fromkeys(CLOCK_FILES[RECOVERY_FILE], 30)
    targets, weights = target_weights(files, {RECOVERY_FILE: 305, files[1]: 6}, cases)
    assert sum(weights[t] for t in targets) == 311
    groups = weighted_groups(targets, 3, weights, parallel_nodes=frozenset(SPLIT_NODES))
    assert sorted(t for group in groups for t in group) == sorted(targets)
    assert all(groups)
    assert not any(set(CLOCK_FILES[RECOVERY_FILE]) <= set(group) for group in groups)


def test_invocation_does_not_duplicate_or_drop_new_file_cases():
    recovery_nodes = CLOCK_FILES[RECOVERY_FILE]
    assert invocation([RECOVERY_FILE, recovery_nodes[0]]) == (
        [RECOVERY_FILE], list(recovery_nodes[1:]))
    assert invocation([RECOVERY_FILE]) == ([RECOVERY_FILE], list(recovery_nodes))
    assert invocation(list(SPLIT_NODES)) == (list(SPLIT_NODES), [])
    assert invocation([RECOVERY_FILE, *recovery_nodes]) == ([RECOVERY_FILE], [])
    all_split = CLOCK_FILES['tests/integration/test_rq_ack_redis_reconnect_sustain_009.py']
    assert invocation([all_split[0]]) == ([all_split[0]], [])


def test_profile_aggregates_split_reports_and_rejects_missing_case(tmp_path):
    module = RECOVERY_FILE.removesuffix('.py').replace('/', '.')
    recovery_nodes = CLOCK_FILES[RECOVERY_FILE]
    extra_names = [
        'test_frozen_workhorse_timeout_reaps_captured_browser_descendants',
        'test_frozen_mock_browser_timeout_reaps_captured_descendants',
    ]
    reports = []
    for i, (cls, name, seconds) in enumerate([
        ('OtherTests', 'test_future', 1), (RECOVERY_CLASS, RECOVERY_CASES[0], 152),
        (RECOVERY_CLASS, RECOVERY_CASES[1], 151),
        (RECOVERY_CLASS, extra_names[0], 92), (RECOVERY_CLASS, extra_names[1], 33),
    ]):
        path = tmp_path / f'integration-{i}.xml'
        path.write_text(f'<testsuite><testcase classname="{module}.{cls}" name="{name}" '
                        f'time="{seconds}"/></testsuite>', encoding='utf-8')
        reports.append(path)
    assert complete_profile([RECOVERY_FILE], reports) == {RECOVERY_FILE: 429}
    assert report_timings(reports[1], [recovery_nodes[0]], split=True) == {recovery_nodes[0]: 152}
    assert set(complete_target_profile([RECOVERY_FILE], reports)) == {
        RECOVERY_FILE, *recovery_nodes}
    with pytest.raises(ValueError, match='Missing test files'):
        complete_profile([RECOVERY_FILE], reports[:-1])
    with pytest.raises(ValueError, match='multiple shard reports'):
        complete_profile([RECOVERY_FILE], [*reports, reports[1]])


def test_profile_accepts_a_file_whose_every_case_is_a_split_node(tmp_path):
    file = 'tests/integration/test_rq_ack_redis_reconnect_sustain_009.py'
    nodes = CLOCK_FILES[file]
    module = file.removesuffix('.py').replace('/', '.')
    reports = []
    for i, (node, seconds) in enumerate(zip(nodes, (183.0, 182.0), strict=True)):
        path = tmp_path / f'integration-{i}.xml'
        cls = node.split('::')[1]
        name = node.split('::')[-1]
        path.write_text(f'<testsuite><testcase classname="{module}.{cls}" '
                        f'name="{name}" time="{seconds}"/></testsuite>', encoding='utf-8')
        reports.append(path)
    assert complete_target_profile([file], reports) == dict(zip(nodes, (183.0, 182.0), strict=True))
    assert complete_profile([file], reports) == {file: 365.0}


def test_exact_pytest_node_exclusion_preserves_future_prefix_matches(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tools.ci.shard_selection import pytest_collection_modifyitems

    node = SPLIT_NODES[0]
    items = [SimpleNamespace(nodeid=x) for x in (node, node + '_future', SPLIT_NODES[1])]
    hook = Mock()
    config = SimpleNamespace(hook=hook)
    monkeypatch.setenv('MJOBS_CI_EXCLUDE_NODES', __import__('json').dumps([node]))
    pytest_collection_modifyitems(config, items)
    assert [item.nodeid for item in items] == [node + '_future', SPLIT_NODES[1]]
    hook.pytest_deselected.assert_called_once()
    with pytest.raises(ValueError, match='not collected'):
        pytest_collection_modifyitems(config, items)
