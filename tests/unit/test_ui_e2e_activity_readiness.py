"""Activity readiness and overflow diagnostics used by the connected browser journey."""
from unittest.mock import Mock, call, patch

from cli import ui_e2e


def test_wait_for_activity_ready_waits_for_busy_regions_and_loading_messages():
    page = Mock()
    region = Mock()
    page.get_by_role.return_value = region
    loading_text = Mock()
    page.get_by_text.return_value = loading_text

    with patch("cli.ui_e2e.expect", side_effect=lambda target: target) as expect:
        ui_e2e.wait_for_activity_ready(page, timeout=12)

    assert page.get_by_role.call_args_list == [
        call("region", name=name, exact=True)
        for name in ui_e2e.ACTIVITY_READY_REGIONS
    ] + [call("region", name="Retention settings", exact=True)]
    assert region.to_have_attribute.call_args_list == [
        call("aria-busy", "false", timeout=12)
        for _ in ui_e2e.ACTIVITY_READY_REGIONS
    ]
    assert page.get_by_text.call_args_list == [
        call(message, exact=True) for message in ui_e2e.ACTIVITY_LOADING_MESSAGES
    ]
    assert loading_text.to_have_count.call_args_list == [
        call(0, timeout=12) for _ in ui_e2e.ACTIVITY_LOADING_MESSAGES
    ]
    region.to_be_visible.assert_called_once_with(timeout=12)
    assert expect.call_count == (
        len(ui_e2e.ACTIVITY_READY_REGIONS) + len(ui_e2e.ACTIVITY_LOADING_MESSAGES) + 1)
    assert "Loading audit history…" in ui_e2e.ACTIVITY_LOADING_MESSAGES
    assert "Audit history" in ui_e2e.ACTIVITY_READY_REGIONS
    assert "Worker health" in ui_e2e.ACTIVITY_READY_REGIONS


def test_activity_mobile_overflow_reports_viewport_and_offending_elements():
    page = Mock()
    measured = {"width": 390, "scrollWidth": 429, "outside": [
        {"tag": "STRONG", "className": "", "text": "0" * 32, "right": 429, "width": 340}]}
    page.evaluate.return_value = measured

    assert ui_e2e.activity_mobile_overflow(page) == measured
    script = page.evaluate.call_args.args[0]
    assert "scrollWidth" in script and "getBoundingClientRect" in script
    assert "outside" in script
