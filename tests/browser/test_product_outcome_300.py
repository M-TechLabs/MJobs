"""Synthetic mounted readback of a persisted failed operation."""
from pathlib import Path
import tempfile

import pytest
from playwright.sync_api import expect
from sqlalchemy import update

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
from workers.operations import discard_dead_letter, recover_expired, retry_dead_letter


ROOT = Path(__file__).resolve().parents[2]


def _persist_canonical_dead_letter(store, operation_id):
    with store.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id).values(
            state="DEAD_LETTERED", error="DOCUMENT_NO_APPROVED_FACTS",
            attempt_count=3, retry_count=2, current_step="FINALIZING",
            recovery_metadata={"action": "MANUAL_REVIEW", "error_category": "DOCUMENT_ERROR"},
            dead_lettered_at="2026-12-28T00:00:00+00:00",
            completed_at="2026-12-28T00:00:00+00:00",
            lease_expires_at=None))


def _persist_expired_canonical_failure(store, operation_id):
    with store.engine.begin() as connection:
        connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id).values(
            state="RUNNING", error="DOCUMENT_NO_APPROVED_FACTS",
            attempt_count=3, retry_count=2, current_step="RETRY_WAIT",
            recovery_metadata={"action": "RESUME", "error_category": "DOCUMENT_ERROR"},
            lease_expires_at="2000-01-01T00:00:00+00:00"))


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
        _persist_canonical_dead_letter(store, operation)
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
                    expect(card).to_contain_text("Document preparation failed.")
                    expect(card).to_contain_text(
                        "This operation was discarded. Its saved failure record remains available.")
                    expect(card).not_to_contain_text("Status unavailable")
                    expect(card).not_to_contain_text("Manual review is required before continuing.")
                    expect(card).not_to_contain_text("DOCUMENT_NO_APPROVED_FACTS")
                    assert "PRIVATE_SENTINEL" not in panel.inner_text()
                    assert not mounted.external_requests
                    assert not mounted.page_errors
        finally:
            reopened.engine.dispose()


@pytest.mark.skipif(not (ROOT / "apps/web/dist/index.html").is_file(),
                    reason="Build apps/web before browser acceptance")
def test_retried_canonical_failure_reads_back_queued_status_and_saved_reason():
    harness = operation_browser.OperationProgressBrowserTests()
    with tempfile.TemporaryDirectory(prefix="mjobs-300-retried-") as directory:
        root = Path(directory)
        database = root / "fixture.db"
        store = Store(f"sqlite:///{database.as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE))
        operation = enqueue_operation(store, "DISCOVER", "fixture", {"query": "PRIVATE_SENTINEL"})
        _persist_canonical_dead_letter(store, operation)
        retry_dead_letter(store, operation)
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
                    expect(card.get_by_label("Operation status: Queued", exact=True)).to_be_visible()
                    expect(card).to_contain_text("Current step: Retrying")
                    expect(card).to_contain_text("A retry is planned.")
                    expect(card).not_to_contain_text("Status unavailable")
                    expect(card).not_to_contain_text("Needs attention")
                    expect(card).not_to_contain_text("DOCUMENT_NO_APPROVED_FACTS")
                    readback = page.evaluate(
                        "async () => (await fetch('/profiles/fixture/operations/progress')).json()")
                    entry = next(row for row in readback["operations"]
                                 if row["operation_id"] == operation)
                    assert entry["state"] == "QUEUED"
                    assert entry["error_category"] == "DOCUMENT_ERROR"
                    assert entry["recovery_summary"] == "RETRY"
                    assert "PRIVATE_SENTINEL" not in panel.inner_text()
                    assert not mounted.external_requests
                    assert not mounted.page_errors
        finally:
            reopened.engine.dispose()


@pytest.mark.skipif(not (ROOT / "apps/web/dist/index.html").is_file(),
                    reason="Build apps/web before browser acceptance")
def test_restart_recovery_preserves_canonical_reason_after_reopen():
    harness = operation_browser.OperationProgressBrowserTests()
    with tempfile.TemporaryDirectory(prefix="mjobs-300-recovered-") as directory:
        root = Path(directory)
        database = root / "fixture.db"
        store = Store(f"sqlite:///{database.as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(dict(PROFILE))
        operation = enqueue_operation(store, "DISCOVER", "fixture", {"query": "PRIVATE_SENTINEL"})
        _persist_expired_canonical_failure(store, operation)
        assert recover_expired(store) == 1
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
                    expect(card.get_by_label("Operation status: Needs attention",
                                             exact=True)).to_be_visible()
                    expect(card).to_contain_text("Reason:")
                    expect(card).to_contain_text("Document preparation failed.")
                    expect(card).to_contain_text("Current step: Recovering")
                    expect(card).to_contain_text("Manual review is required before continuing.")
                    expect(card).not_to_contain_text("Status unavailable")
                    expect(card).not_to_contain_text("RETRY_LIMIT")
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
