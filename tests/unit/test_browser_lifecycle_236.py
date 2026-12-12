"""Offline ownership checks for the controlled browser lifecycle."""
from types import ModuleType
import sys

import pytest

from services.applications import controlled_dry_run
from workers.operations import OperationCancelled, OperationTimedOut


class _Browser:
    def __init__(self, *, context_error=None, page_error=None):
        self.context_error = context_error
        self.page_error = page_error
        self.closed = False
        self.close_count = 0
        self.context = _Context(self)
        self.pages = []
        self.frames = []

    def new_context(self, **_kwargs):
        if self.context_error:
            raise self.context_error
        return self.context

    def new_page(self):
        if self.page_error:
            raise self.page_error
        return _Page()

    def close(self):
        self.close_count += 1
        self.closed = True
        self.context.close()


class _Page:
    def set_default_timeout(self, *_args):
        pass


class _Context:
    def __init__(self, browser):
        self.browser = browser
        self.closed = False
        self.close_count = 0

    def new_page(self):
        if self.browser.page_error:
            raise self.browser.page_error
        return _Page()

    def route(self, *_args):
        pass

    def close(self):
        self.close_count += 1
        self.closed = True


class _Factory:
    def __init__(self, browser):
        self.browser = browser
        self.chromium = self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def launch(self, **_kwargs):
        return self.browser


@pytest.mark.parametrize("failure", ["context", "page"])
def test_setup_failure_closes_only_the_owned_browser(monkeypatch, failure):
    unrelated = _Browser()
    browser = _Browser(
        context_error=RuntimeError("context failed") if failure == "context" else None,
        page_error=RuntimeError("page failed") if failure == "page" else None,
    )
    package = ModuleType("playwright")
    package.__path__ = []
    sync_api = ModuleType("playwright.sync_api")
    sync_api.sync_playwright = lambda: _Factory(browser)
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    monkeypatch.setattr(controlled_dry_run, "template", lambda _provider: {
        "template_sha256": "same", "pages": []
    })

    with pytest.raises(RuntimeError, match="failed"):
        controlled_dry_run.run_browser(
            {"provider": "fixture", "template_sha256": "same"}, [], [], check=lambda: None
        )
    assert browser.closed
    assert browser.close_count == 1
    if failure == "page":
        assert browser.context.closed
        assert browser.context.close_count == 1
    assert not unrelated.closed


@pytest.mark.parametrize("error", [
    pytest.param(OperationCancelled(), id="cancel"),
    pytest.param(OperationTimedOut(), id="deadline"),
])
def test_cancellation_or_deadline_after_setup_releases_owned_resources(monkeypatch, error):
    unrelated = _Browser()
    browser = _Browser()
    package = ModuleType("playwright")
    package.__path__ = []
    sync_api = ModuleType("playwright.sync_api")
    sync_api.sync_playwright = lambda: _Factory(browser)
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    monkeypatch.setattr(controlled_dry_run, "template", lambda _provider: {
        "template_sha256": "same", "pages": []
    })
    calls = 0

    def check():
        nonlocal calls
        calls += 1
        if calls == 2:  # launch budget passed; context and page exist
            raise error

    with pytest.raises(type(error)):
        controlled_dry_run.run_browser(
            {"provider": "fixture", "template_sha256": "same"}, [], [], check=check
        )
    assert browser.close_count == 1
    assert browser.context.close_count == 1
    assert browser.context.closed
    assert not unrelated.closed
