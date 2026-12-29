"""Configuration regression for the merge-group integration trial."""

from pathlib import Path

import yaml


def test_integration_shard_fail_fast_is_merge_group_only():
    workflow = Path(__file__).resolve().parents[2] / '.github/workflows/integration.yml'
    jobs = yaml.load(workflow.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)['jobs']

    assert jobs['shard']['strategy']['fail-fast'] == "${{ github.event_name == 'merge_group' }}"
