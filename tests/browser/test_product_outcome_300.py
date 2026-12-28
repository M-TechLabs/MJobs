"""Synthetic mounted readback of a persisted failed operation."""
from pathlib import Path
import tempfile

import pytest
from playwright.sync_api import expect

from cli.ui_navigation import navigate_to_tab
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.manual_capture import capture_manual_job
from services.discovery.matching import recalculate
from services.matching.user_match_feedback import (
    apply_feedback_preference,
    record_feedback,
)
from services.operations.progress import record_operation_progress
from tests.browser import test_operation_progress as operation_browser
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.operations import discard_dead_letter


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


@pytest.mark.skipif(not (ROOT / "apps/web/dist/index.html").is_file(),
                    reason="Build apps/web before browser acceptance")
def test_discarded_failure_reason_survives_reopen():
    harness = operation_browser.OperationProgressBrowserTests()
    with tempfile.TemporaryDirectory(prefix="mjobs-300-discarded-") as directory:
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
        with store.engine.begin() as connection:
            connection.execute(m.operations.update().where(
                m.operations.c.id == operation).values(state="DEAD_LETTERED"))
        discard_dead_letter(store, operation)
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
                    expect(card.get_by_label("Operation status: Discarded",
                                             exact=True)).to_be_visible()
                    expect(card).to_contain_text("The network connection failed.")
                    expect(card).to_contain_text(
                        "This operation was discarded. Its saved failure record remains available.")
                    expect(card).not_to_contain_text("Status unavailable")
                    expect(card).not_to_contain_text("Manual review is required before continuing.")
                    assert "PRIVATE_SENTINEL" not in panel.inner_text()
                    assert not mounted.external_requests
                    assert not mounted.page_errors
        finally:
            reopened.engine.dispose()


@pytest.mark.skipif(not (ROOT / "apps/web/dist/index.html").is_file(),
                    reason="Build apps/web before browser acceptance")
def test_learned_feedback_history_survives_activity_reopen():
    harness = operation_browser.OperationProgressBrowserTests()
    with tempfile.TemporaryDirectory(prefix="mjobs-300-learned-") as directory:
        root = Path(directory)
        database = root / "fixture.db"
        store = Store(f"sqlite:///{database.as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE))
        job = capture_manual_job(store, {
            "request_id": "learned-browser-job",
            "title": "Backend Engineer",
            "company": "Example One",
            "description": "Build synthetic Python services.",
            "reference_url": "https://jobs.example.invalid/learned-browser",
            "profile_id": "fixture",
        })["job"]
        recalculate(store, "fixture")
        feedback = record_feedback(
            store, "fixture", job["id"], "GOOD_MATCH",
            "private-browser-feedback-request")
        apply_feedback_preference(
            store, "fixture", feedback["feedback"]["id"],
            "company", "increase", "private-browser-preference-request")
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
                    history = page.get_by_role("list", name="Audit history")
                    expect(history).to_contain_text("Match feedback recorded: good match")
                    expect(history).to_contain_text(
                        "Reviewed preference applied: more weight on company")
                    expect(history).to_contain_text("Backend Engineer")
                    expect(history).to_contain_text("Example One")
                    content = page.content()
                    assert "private-browser-feedback-request" not in content
                    assert "private-browser-preference-request" not in content
                    page.reload(wait_until="domcontentloaded")
                    navigate_to_tab(page, "Activity")
                    history = page.get_by_role("list", name="Audit history")
                    expect(history).to_contain_text("Match feedback recorded: good match")
                    expect(history).to_contain_text(
                        "Reviewed preference applied: more weight on company")
                    assert not mounted.external_requests
                    assert not mounted.page_errors
        finally:
            reopened.engine.dispose()
