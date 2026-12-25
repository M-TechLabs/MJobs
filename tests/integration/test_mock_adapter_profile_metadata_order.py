"""Review-always mock runs stop before opening a persistent browser profile.

The persistent-profile metadata ordering used to be checked after a sign-in
barrier. Saved answers now always require review, so the preflight review gate
stops the run before any browser starts and no profile metadata is recorded.
"""
from unittest.mock import MagicMock, patch

import pytest

from services.applications import browser_profile_metadata as metadata
from services.applications import browser_profiles
from services.applications.mock_adapter import apply_mock
from tests.review_required_fixtures import assert_review_required_application


@pytest.fixture
def mock_run():
    from tests.integration import test_mock_fixture_context_boundary_295 as source

    fixture = source.MockFixtureContextBoundary295Tests()
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.doCleanups()


def _run(fixture, *, close_error=None):
    """Drive one persistent-profile attempt that now stops for answer review."""
    context = MagicMock()
    context.new_page.return_value.locator.return_value.count.return_value = 1
    playwright = MagicMock()
    playwright.__enter__.return_value = playwright
    playwright.__exit__.return_value = False
    playwright.chromium.launch_persistent_context.return_value = context
    original = browser_profiles._check_cookie_database_acls

    def gate(path):
        original(path)

    with patch("services.applications.mock_adapter.sync_playwright", return_value=playwright) as browser, \
            patch.object(browser_profiles, "_check_cookie_database_acls", side_effect=gate):
        result = apply_mock(fixture.store, fixture.application_id, fixture.origin, fixture.root,
                            submit=False)
        return result, browser, playwright


def _saved(fixture):
    root = fixture.root / fixture.application_id
    return metadata.read_browser_profile_metadata(
        root, browser_profiles.browser_profile_path(root),
        provider="mock-ats", site=fixture.origin)


def test_sign_in_barrier_is_recorded_after_the_browser_closes(mock_run):
    result, browser, playwright = _run(mock_run)
    report = assert_review_required_application(
        result, mock_run.store, mock_run.application_id,
        question_id="country", reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
    assert report["answer_review"][0]["review_required"] is True
    browser.assert_not_called()
    playwright.chromium.launch_persistent_context.assert_not_called()
    root = mock_run.root / mock_run.application_id
    assert not list(root.rglob(metadata.METADATA_FILENAME))
    assert mock_run.store.count("application_attempts") == 0
    assert mock_run.store.application(mock_run.application_id)["confirmation"] is None


def test_unconfirmed_close_records_nothing_and_keeps_the_profile_closed(mock_run):
    result, browser, playwright = _run(
        mock_run, close_error=RuntimeError("SYNTHETIC_CLOSE_FAILURE"))
    report = assert_review_required_application(
        result, mock_run.store, mock_run.application_id,
        question_id="country", reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
    assert report["answer_review"][0]["review_required"] is True
    browser.assert_not_called()
    playwright.chromium.launch_persistent_context.assert_not_called()
    root = mock_run.root / mock_run.application_id
    assert not list(root.rglob(metadata.METADATA_FILENAME))
    assert mock_run.store.count("application_attempts") == 0
    assert mock_run.store.application(mock_run.application_id)["confirmation"] is None
    assert mock_run.store.application(mock_run.application_id)["state"] == "REVIEW_REQUIRED"
