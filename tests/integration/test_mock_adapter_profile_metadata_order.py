"""The persistent mock run records profile metadata only after its browser is gone.

A live Chromium adds a Windows capability ACE that the reuse gate refuses. The
browser here is faked and the refusal is simulated, so the order is checked on
every platform.
"""
from unittest.mock import MagicMock, patch

import pytest

from services.applications import browser_profile_metadata as metadata
from services.applications import browser_profiles
from services.applications.mock_adapter import apply_mock


import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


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
    """Drive one persistent-profile run that stops at a sign-in barrier."""
    live = [False]
    context = MagicMock()
    context.new_page.return_value.locator.return_value.count.return_value = 1

    def launch(*args, **kwargs):
        live[0] = True
        return context

    def close():
        if close_error is not None:
            raise close_error
        live[0] = False

    context.close.side_effect = close
    playwright = MagicMock()
    playwright.__enter__.return_value = playwright
    playwright.__exit__.return_value = False
    playwright.chromium.launch_persistent_context.side_effect = launch
    original = browser_profiles._check_cookie_database_acls

    def gate(path):
        if live[0]:
            raise browser_profiles.BrowserProfileUnsafe()
        original(path)

    with patch("services.applications.mock_adapter.sync_playwright", return_value=playwright), \
            patch.object(browser_profiles, "_check_cookie_database_acls", side_effect=gate):
        return apply_mock(fixture.store, fixture.application_id, fixture.origin, fixture.root,
                          submit=False)


def _saved(fixture):
    root = fixture.root / fixture.application_id
    return metadata.read_browser_profile_metadata(
        root, browser_profiles.browser_profile_path(root),
        provider="mock-ats", site=fixture.origin)


def test_sign_in_barrier_is_recorded_after_the_browser_closes(mock_run):
    assert _run(mock_run)["state"] == "AUTH_REQUIRED"
    saved = _saved(mock_run)
    assert saved["status"] == "AUTH_REQUIRED"
    assert saved["likely_authenticated"] is False


def test_unconfirmed_close_records_nothing_and_keeps_the_profile_closed(mock_run):
    with pytest.raises(RuntimeError, match="SYNTHETIC_CLOSE_FAILURE"):
        _run(mock_run, close_error=RuntimeError("SYNTHETIC_CLOSE_FAILURE"))
    root = mock_run.root / mock_run.application_id
    assert not list(root.rglob(metadata.METADATA_FILENAME))
    with pytest.raises(browser_profiles.BrowserProfileUnsafe):
        browser_profiles.browser_profile_path(root, initialize=True)
