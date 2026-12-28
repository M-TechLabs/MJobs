"""The #294 completion gate must refuse incomplete local verification."""

import pytest

from cli.verification_checks import checks_for, exit_status, new_report


@pytest.mark.parametrize("mode", ["CONNECTED", "DRY_RUN"])
def test_missing_required_local_check_cannot_report_success(mode):
    report = new_report("fixture", "revision", "hash", mode=mode)
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    assert exit_status(report) == 0
    del report["checks"][checks_for(mode)[0]]
    assert exit_status(report) != 0
