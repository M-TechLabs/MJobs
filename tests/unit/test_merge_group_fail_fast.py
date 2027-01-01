"""Configuration regression for the merge-group integration trial."""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / '.github/workflows/integration.yml'


def _integration_jobs():
    return yaml.load(WORKFLOW.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)['jobs']


def test_integration_shard_fail_fast_is_merge_group_only():
    assert _integration_jobs()['shard']['strategy']['fail-fast'] == (
        "${{ github.event_name == 'merge_group' }}"
    )


def test_integration_upload_only_ignores_missing_files_on_cancelled_merge_groups():
    upload = next(
        step for step in _integration_jobs()['shard']['steps']
        if step.get('with', {}).get('name') == 'integration-results-${{ matrix.shard }}'
    )

    assert upload['if'] == 'always()'
    assert 'continue-on-error' not in upload
    assert upload['with']['if-no-files-found'] == (
        "${{ github.event_name == 'merge_group' && job.status == 'cancelled' && 'ignore' || 'error' }}"
    )
