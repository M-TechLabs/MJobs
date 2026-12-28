"""Synthetic mounted readback of a persisted failed operation."""
from pathlib import Path
import tempfile

import pytest
from playwright.sync_api import expect

from cli.ui_navigation import navigate_to_tab
from packages.persistence.store import Store
from services.operations.progress import record_operation_progress
from tests.browser import test_operation_progress as operation_browser
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(not (ROOT / "apps/web/dist/index.html").is_file(),
                    reason="Build apps/web before browser acceptance")
def test_failed_category_survives_reopen():
    harness = operation_browser.OperationProgressBrowserTests()
    with tempfile.TemporaryDirectory(prefix="mjobs-300-") as directory:
        root = Path(directory)
        database = root / "fixture.db"
        store = Store(f"sqlite:///{database.as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE))
        operation = enqueue_operation(store, "DISCOVER", "fixture", {"query": "PRIVATE_SENTINEL"})
        record_operation_progress(store, operation, current_step="FETCHING_POSTINGS", progress=10,
                                  state="RUNNING")
        record_operation_progress(store, operation, current_step="FETCHING_POSTINGS", progress=10,
                                  state="FAILED", error="NETWORK_ERROR")
        store.engine.dispose()
        reopened = Store(f"sqlite:///{database.as_posix()}")
        try:
            with harness._mounted_uvicorn(reopened, root) as origin:
                with harness._mounted_browser(origin) as mounted:
                    page = mounted.page
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    page.reload(wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                    navigate_to_tab(page, "Activity")
                    panel = page.get_by_role("region", name="Saved operation progress", exact=True)
                    card = panel.get_by_role("article", name="Discovery operation", exact=True)
                    expect(card).to_contain_text("Failed")
                    expect(card).to_contain_text("The network connection failed.")
                    assert "PRIVATE_SENTINEL" not in panel.inner_text()
                    assert not mounted.external_requests
                    assert not mounted.page_errors
        finally:
            reopened.engine.dispose()
