"""Synthetic accessibility snapshots must be validated in their entirety (Refs #132)."""

from unittest.mock import MagicMock, patch

import pytest

from services.applications.form_rendered_observer import (
    SYNTHETIC_ORIGIN,
    classify_accessibility_observation,
    observe_rendered_form,
)


@pytest.mark.parametrize(
    "snapshot",
    [
        '- textbox "Synthetic field"\nnot-a-bullet',
        '- text: Synthetic label\n- ',
        '- textbox "Synthetic field"\n- text:',
        '- unknownrole "Synthetic name"',
        '- genericwidget: Synthetic detail',
    ],
)
def test_unrecognized_snapshot_content_requires_review(snapshot):
    assert classify_accessibility_observation(snapshot) == (None, "OBSERVER_AX_UNCERTAIN")


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        ('- textbox "Synthetic field"', ("USABLE", "AX_INTERACTIVE_ROLE_PRESENT")),
        ('- text: Synthetic label', ("USABLE", "AX_TEXT_PRESENT")),
        ('- form', ("ABSENT", "AX_TREE_ABSENT")),
    ],
)
def test_valid_snapshots_keep_existing_classification(snapshot, expected):
    assert classify_accessibility_observation(snapshot) == expected


@pytest.mark.parametrize(
    ("snapshot", "status", "reason"),
    [
        ('- textbox "Synthetic field"', "OBSERVED", "OBSERVED_SOURCE_DATA_AVAILABLE"),
        ('- textbox "Synthetic field"\n- unknownrole "Synthetic name"',
         "UNCERTAIN", "OBSERVER_AX_UNCERTAIN"),
    ],
)
def test_observer_holds_malformed_later_ax_line_without_capture(snapshot, status, reason):
    page = MagicMock()
    context = MagicMock()
    browser = MagicMock()
    playwright = MagicMock()
    playwright.chromium.launch.return_value = browser
    browser.new_context.return_value = context
    context.new_page.return_value = page
    context.pages = [page]
    page.frames = [object()]
    page.url = SYNTHETIC_ORIGIN
    page.locator.return_value.aria_snapshot.return_value = snapshot
    request = MagicMock(url=SYNTHETIC_ORIGIN, method="GET", redirected_from=None)
    request.is_navigation_request.return_value = True
    request.frame = page.main_frame
    route = MagicMock(request=request)

    def register_route(_pattern, handler):
        page.goto.side_effect = lambda *args, **kwargs: handler(route)

    context.route.side_effect = register_route
    metrics = {
        "visible_controls": 0, "total_controls": 0, "has_visible_text": False,
        "visible_text_nodes": 0, "script_count": 0, "embedded_count": 0,
        "form_count": 1, "custom_visual_count": 1, "challenge_count": 0,
        "shadow_host_count": 0, "incomplete_resource_count": 0,
    }
    with patch("playwright.sync_api.sync_playwright") as sync_playwright, patch(
        "services.applications.form_rendered_observer.call_bounded_browser_operation",
        return_value=metrics,
    ):
        sync_playwright.return_value.__enter__.return_value = playwright
        result = observe_rendered_form("<form></form>", capture_screenshot=True)

    assert (result.status, result.reason) == (status, reason)
    assert result.screenshot_png is None
    if status == "UNCERTAIN":
        assert result.dom_available is None
        assert result.accessibility_available is None
    page.locator.return_value.first.screenshot.assert_not_called()
