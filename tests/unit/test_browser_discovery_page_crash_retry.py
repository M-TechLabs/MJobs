"""MJ-REQ-160: only an independently observed page crash is a bounded transient.

The browser DISCOVER adapter must distinguish Playwright's typed ``crash`` page
event from a generic closed target, a missing runtime, a route denial, or a
worker control stop. The synthetic port below is deliberately smaller than the
browser fixture: it never starts Chromium, reads a network resource or writes a
database. Retry-plan assertions use the production durable policy directly.
"""
from contextlib import contextmanager
import json
import os
from types import SimpleNamespace
import sys
import time
import unittest
from unittest.mock import Mock, patch

from packages.domain.operation_errors import source_collection_error_category
from services.discovery.pause import DiscoveryPaused
from services.discovery.sources.browser import (
    BROWSER_PAGE_CRASH_CODE, MAX_DOCUMENT_BYTES, BrowserCollection,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import source_adapter
from workers.operations import (
    MAX_ATTEMPTS, OperationCancelled, OperationTimedOut,
)
from workers.retries import discovery_retry_plan
from tests.unit.test_browser_semantic_fallback import _card


ORIGIN = "https://jobs.example.test"
STAMP = "2026-12-12T00:00:00+00:00"


class _Check:
    def __init__(self):
        self.pages = 0

    def __call__(self):
        pass

    def consume_page(self):
        self.pages += 1

    def remaining_seconds(self):
        return 10


def _pacing_time(monotonic, sleep=None):
    """Replace only the browser adapter's clock, never the process-wide one.

    Patching ``...sources.browser.time.sleep`` mutates the shared ``time``
    module, so a background thread left by any other test would advance the
    fake clock and exhaust the operation budget under test.
    """
    return patch("services.discovery.sources.browser.time",
                 SimpleNamespace(monotonic=monotonic, sleep=sleep or time.sleep))


class _Route:
    def __init__(self, url):
        self.request = SimpleNamespace(
            url=url, method="GET", resource_type="document",
            is_navigation_request=lambda: True,
            frame=SimpleNamespace(parent_frame=None),
        )
        self.action = None

    def abort(self):
        self.action = "abort"

    def fulfill(self, **_kwargs):
        self.action = "fulfill"


class _Page:
    def __init__(self, *, fire_crash=False, error=None, deny_route=False,
                 on_supported=True, content=None, authorized_routes=False,
                 paginate=False):
        self.fire_crash = fire_crash
        self.error = error
        self.deny_route = deny_route
        self.content_value = content or "<html>synthetic page</html>"
        self.authorized_routes = authorized_routes
        self.paginate = paginate
        self.goto_count = 0
        self.url = None
        self.context = None
        self.events = []
        self.handlers = {}
        if on_supported:
            self.on = self._on

    def _on(self, event, handler):
        self.events.append(event)
        self.handlers[event] = handler

    def set_default_timeout(self, _timeout):
        pass

    def set_default_navigation_timeout(self, _timeout):
        pass

    def goto(self, url, **_kwargs):
        self.goto_count += 1
        self.url = url
        if self.fire_crash:
            handler = self.handlers.get("crash")
            if handler is None:
                raise AssertionError("crash event was not subscribed")
            handler(self)
        if self.deny_route:
            route = _Route("https://outside.invalid/tracker")
            self.context.route_handler(route)
            self.context.routes.append((route.request.url, route.action))
        elif self.context.fetch_error is not None:
            route = _Route(url)
            self.context.route_handler(route)
            self.context.routes.append((route.request.url, route.action))
        elif self.authorized_routes:
            route = _Route(url)
            self.context.route_handler(route)
            self.context.routes.append((route.request.url, route.action))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(status=200)

    def content(self):
        return self.content_value

    def locator(self, selector):
        if self.paginate:
            return _PageLocator(self, selector)
        raise AssertionError(f"Unexpected product selector: {selector}")


class _PageLocator:
    def __init__(self, page, selector):
        self.page, self.selector = page, selector

    def all_text_contents(self):
        return []

    def count(self):
        return 1 if self.page.goto_count == 1 else 0

    def get_attribute(self, _name, timeout=None):
        return "/page2"


class _EmptyPageLocator:
    def all_text_contents(self):
        return []

    def count(self):
        return 0


class _FreshFixturePage(_Page):
    def locator(self, _selector):
        return _EmptyPageLocator()


class _Context:
    def __init__(self, page):
        self.page = page
        self.page.context = self
        self.route_handler = None
        self.web_socket_handler = None
        self.routes = []
        self.fetch_error = None
        self.context_options = None
        self.close_count = 0
        self.close_error = None

    def route(self, _pattern, handler):
        self.route_handler = handler

    def route_web_socket(self, _pattern, handler):
        self.web_socket_handler = handler

    def new_page(self):
        return self.page

    def close(self):
        self.close_count += 1
        if self.close_error is not None:
            raise self.close_error


class _Browser:
    def __init__(self, context):
        self.context = context
        self.close_count = 0
        self.close_error = None

    def new_context(self, **kwargs):
        self.context.context_options = kwargs
        return self.context

    def close(self):
        self.close_count += 1
        if self.close_error is not None:
            raise self.close_error


class _Chromium:
    def __init__(self, browser):
        self.browser = browser

    def launch(self, **_kwargs):
        return self.browser


class _Playwright:
    def __init__(self, browser):
        self.chromium = _Chromium(browser)


@contextmanager
def _fixture_playwright(playwright):
    # This semantic port has no Playwright coroutine bridge. Lifecycle bounds
    # are exercised separately with native-shaped async ports and real Chromium.
    def synthetic_call(budget, target, method, *args, cleanup=False, **kwargs):
        if not cleanup:
            budget.checkpoint()
        if method == "evaluate":
            from services.discovery.sources.browser_runtime import CONTENT_SCRIPT
            result = (target.content() if args[0] == CONTENT_SCRIPT else
                      target.locator('script[type="application/ld+json"]').all_text_contents())
        else:
            result = getattr(target, method)(*args, **kwargs)
        if not cleanup:
            budget.checkpoint()
        return result

    with patch("services.discovery.sources.browser_bounds.BrowserBudget.call", synthetic_call):
        yield playwright


class BrowserDiscoveryPageCrashRetryTests(unittest.TestCase):
    def run_search(self, page, *, fetch_error=None, context_close_error=None,
                   browser_close_error=None, check=None):
        context = _Context(page)
        context.fetch_error = fetch_error
        context.close_error = context_close_error
        browser = _Browser(context)
        browser.close_error = browser_close_error
        source = BrowserCollection(
            "fixture", check=check or _Check(), trusted_origin=ORIGIN,
        )
        with patch(
                "services.discovery.sources.browser_runtime.bounded_playwright",
                side_effect=lambda _budget: _fixture_playwright(_Playwright(browser))):
            if fetch_error is not None:
                with patch.object(BrowserCollection, "_fetch_document",
                                  side_effect=fetch_error):
                    return source, context, browser, self._search(source)
            return source, context, browser, self._search(source)

    def _search(self, source):
        try:
            source.search()
        except Exception as failure:  # returned for type/code assertions
            return failure
        raise AssertionError("synthetic browser search unexpectedly succeeded")

    def test_each_search_recycles_owned_browser_context_and_page(self):
        first_page = _FreshFixturePage(authorized_routes=True, content=_card())
        second_page = _FreshFixturePage(authorized_routes=True, content=_card())
        first_context = _Context(first_page)
        second_context = _Context(second_page)
        first_browser = _Browser(first_context)
        second_browser = _Browser(second_context)
        playwrights = [_Playwright(first_browser), _Playwright(second_browser)]

        with patch.dict(os.environ, {
                "MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({"fixture": ORIGIN})}), \
             patch("services.discovery.sources.browser_runtime.bounded_playwright",
                   side_effect=lambda _budget: _fixture_playwright(playwrights.pop(0))), \
             patch.object(BrowserCollection, "_fetch_document",
                          return_value=(b"<html>synthetic page</html>", "text/html")):
            source = source_adapter({
                "provider": "browser", "tenant": "fixture", "request_timeout": 4,
            }, check=_Check())
            first_batch = source.search()
            second_batch = source.search()

        self.assertTrue(first_batch.complete_inventory)
        self.assertTrue(second_batch.complete_inventory)
        self.assertEqual((first_context.close_count, first_browser.close_count), (1, 1))
        self.assertEqual((second_context.close_count, second_browser.close_count), (1, 1))
        self.assertIsNot(first_browser, second_browser)
        self.assertIsNot(first_context, second_context)
        self.assertIsNot(first_page, second_page)
        self.assertIs(first_context.page, first_page)
        self.assertIs(second_context.page, second_page)
        self.assertEqual(first_page.goto_count, 1)
        self.assertEqual(second_page.goto_count, 1)
        self.assertEqual(first_context.routes, [(ORIGIN + "/", "fulfill")])
        self.assertEqual(second_context.routes, [(ORIGIN + "/", "fulfill")])
        self.assertEqual(playwrights, [])

    def plan(self, failure, *, attempt=1, kind="DISCOVER", params=None):
        return discovery_retry_plan(
            Mock(),
            {"kind": kind, "params": params or {}, "attempt_count": attempt},
            failure, STAMP,
        )

    def test_configured_rate_limit_paces_admission_and_respects_deadline(self):
        clock = {"now": 0.0}

        def sleep(seconds):
            clock["now"] += seconds

        check = _Check()
        check.remaining_seconds = lambda: max(0.0, 10.0 - clock["now"])
        source = BrowserCollection("fixture", check=check, trusted_origin=ORIGIN,
                                  rate_limit=60)
        with _pacing_time(lambda: clock["now"], sleep):
            source._wait_for_rate_limit()
            source._wait_for_rate_limit()

        self.assertGreaterEqual(clock["now"], 1.0)
        self.assertEqual(source.rate_limit, 60)

        check.remaining_seconds = lambda: 0.0
        with _pacing_time(lambda: clock["now"]):
            with self.assertRaises(SourceError) as failure:
                source._wait_for_rate_limit()
        self.assertEqual(failure.exception.code, "SOURCE_TIME_LIMIT")

    def test_real_route_admission_paces_pages_and_rejects_foreign_before_pacing(self):
        clock = {"now": 0.0}
        check = _Check()
        check.remaining_seconds = lambda: max(0.0, 10.0 - clock["now"])
        source = BrowserCollection("fixture", check=check, trusted_origin=ORIGIN,
                                  rate_limit=60)
        page = _Page(authorized_routes=True, paginate=True, content=_card())
        context = _Context(page)
        browser = _Browser(context)
        fetch_times = []
        real_time = (time.sleep, time.monotonic)

        def sleep(seconds):
            clock["now"] += seconds

        def fetch(url):
            fetch_times.append((url, clock["now"]))
            # Other threads share the ``time`` module, so it must stay real.
            self.assertEqual((time.sleep, time.monotonic), real_time)
            return b"<html>synthetic</html>", "text/html"

        with patch("services.discovery.sources.browser_runtime.bounded_playwright",
                   side_effect=lambda _budget: _fixture_playwright(_Playwright(browser))), \
             patch.object(source, "_fetch_document", side_effect=fetch), \
             _pacing_time(lambda: clock["now"], sleep):
            batch = source.search()

        self.assertEqual([item[0] for item in fetch_times], [ORIGIN + "/", ORIGIN + "/page2"])
        self.assertGreaterEqual(fetch_times[1][1] - fetch_times[0][1], 1.0)
        self.assertEqual(context.routes, [(ORIGIN + "/", "fulfill"),
                                          (ORIGIN + "/page2", "fulfill")])
        self.assertTrue(batch.complete_inventory)

        denied_source = BrowserCollection("fixture", check=_Check(), trusted_origin=ORIGIN,
                                          rate_limit=60)
        denied_page = _Page(deny_route=True)
        denied_context = _Context(denied_page)
        denied_browser = _Browser(denied_context)
        admitted = []
        fetched = []
        with patch("services.discovery.sources.browser_runtime.bounded_playwright",
                   side_effect=lambda _budget: _fixture_playwright(_Playwright(denied_browser))), \
             patch.object(denied_source, "_wait_for_rate_limit",
                          side_effect=lambda: admitted.append(True)), \
             patch.object(denied_source, "_fetch_document",
                          side_effect=lambda _url: fetched.append(True)):
            with self.assertRaises(SourceError) as failure:
                denied_source.search()

        self.assertEqual(failure.exception.code, "SOURCE_REDIRECT_BLOCKED")
        self.assertEqual(denied_context.routes,
                         [("https://outside.invalid/tracker", "abort")])
        self.assertEqual(admitted, [])
        self.assertEqual(fetched, [])

    def test_registry_passes_persisted_browser_rate_limit(self):
        with patch.dict(os.environ, {
                "MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({"fixture": ORIGIN})}):
            source = source_adapter({
                "provider": "browser", "tenant": "fixture", "rate_limit": 7,
            }, check=_Check())

        self.assertIsInstance(source, BrowserCollection)
        self.assertEqual(source.rate_limit, 7)

    def test_configured_rate_limit_wait_preserves_cancellation(self):
        check = _Check()
        source = BrowserCollection("fixture", check=check, trusted_origin=ORIGIN,
                                  rate_limit=1)
        with _pacing_time(Mock(side_effect=(0.0, 0.0)),
                          Mock(side_effect=OperationCancelled())):
            source._wait_for_rate_limit()
            with self.assertRaises(OperationCancelled):
                source._wait_for_rate_limit()

    def test_typed_crash_event_becomes_bounded_transient_even_behind_generic_error(self):
        page = _Page(
            fire_crash=True,
            error=RuntimeError("Target page, context or browser has been closed"),
        )

        source, context, browser, failure = self.run_search(page)

        self.assertEqual(page.events, ["crash"])
        self.assertIsInstance(failure, SourceError)
        self.assertEqual(failure.code, BROWSER_PAGE_CRASH_CODE)
        self.assertEqual(source.status, BROWSER_PAGE_CRASH_CODE)
        self.assertEqual(source_collection_error_category(BROWSER_PAGE_CRASH_CODE),
                         "NETWORK_ERROR")
        self.assertEqual((context.close_count, browser.close_count), (1, 1))
        plan = self.plan(failure)
        self.assertEqual(plan["error"], BROWSER_PAGE_CRASH_CODE)
        self.assertEqual(plan["next_attempt_at"], "2026-12-12T00:01:00+00:00")
        self.assertEqual(plan["recovery_metadata"], {
            "action": "RETRY", "reason_code": BROWSER_PAGE_CRASH_CODE,
            "retryable": True, "retry_after_seconds": 60,
        })
        self.assertIsNone(self.plan(failure, attempt=MAX_ATTEMPTS))

    def test_observed_crash_without_an_exception_is_checked_after_goto(self):
        source, _context, _browser, failure = self.run_search(
            _Page(fire_crash=True))

        self.assertEqual(failure.code, BROWSER_PAGE_CRASH_CODE)
        self.assertEqual(source.status, BROWSER_PAGE_CRASH_CODE)
        self.assertIsNotNone(self.plan(failure))

    def test_generic_closed_target_and_unobservable_port_stay_terminal(self):
        error = RuntimeError("Target page, context or browser has been closed")
        for name, page in (
            ("observed_event", _Page(error=error)),
            ("event_not_observable", _Page(error=error, on_supported=False)),
        ):
            with self.subTest(port=name):
                source, _context, _browser, failure = self.run_search(page)
                self.assertIsInstance(failure, SourceError)
                self.assertEqual(failure.code, "BROWSER_COLLECTION_FAILED")
                self.assertEqual(source.status, "BROWSER_COLLECTION_FAILED")
                self.assertIsNone(self.plan(failure))

    def test_cleanup_error_does_not_mask_primary_cancellation(self):
        source, context, browser, failure = self.run_search(
            _Page(fire_crash=True), fetch_error=OperationCancelled(),
            context_close_error=RuntimeError("context cleanup failed"),
            browser_close_error=RuntimeError("browser cleanup failed"))

        self.assertIsInstance(failure, OperationCancelled)
        self.assertEqual(source.status, "OPERATION_INTERRUPTED")
        self.assertEqual((context.close_count, browser.close_count), (1, 1))

    def test_cleanup_error_does_not_mask_primary_deadline(self):
        source, context, browser, failure = self.run_search(
            _Page(fire_crash=True),
            fetch_error=OperationTimedOut("OPERATION_TIMEOUT"),
            context_close_error=RuntimeError("context cleanup failed"),
            browser_close_error=RuntimeError("browser cleanup failed"))

        self.assertIsInstance(failure, OperationTimedOut)
        self.assertNotIsInstance(failure, SourceError)
        self.assertEqual(source.status, "OPERATION_INTERRUPTED")
        self.assertEqual((context.close_count, browser.close_count), (1, 1))

    def test_cleanup_error_does_not_convert_route_denial_into_a_crash_retry(self):
        source, context, _browser, failure = self.run_search(
            _Page(fire_crash=True, deny_route=True,
                  error=RuntimeError("page crashed")),
            context_close_error=RuntimeError("context cleanup failed"),
            browser_close_error=RuntimeError("browser cleanup failed"))

        self.assertEqual(failure.code, "SOURCE_REDIRECT_BLOCKED")
        self.assertEqual(source.status, "SOURCE_REDIRECT_BLOCKED")
        self.assertEqual(context.routes, [("https://outside.invalid/tracker", "abort")])
        self.assertIsNone(self.plan(failure))

    def test_cleanup_error_keeps_masking_a_non_control_primary_as_before(self):
        source, _context, _browser, failure = self.run_search(
            _Page(content="x" * (MAX_DOCUMENT_BYTES + 1)),
            context_close_error=RuntimeError("context cleanup failed"),
            browser_close_error=RuntimeError("browser cleanup failed"))

        self.assertEqual(failure.code, "BROWSER_COLLECTION_FAILED")
        self.assertEqual(source.status, "BROWSER_COLLECTION_FAILED")
        self.assertIsNone(self.plan(failure))

    def test_crash_with_a_cleanup_error_keeps_its_bounded_retry(self):
        source, context, _browser, failure = self.run_search(
            _Page(fire_crash=True),
            context_close_error=RuntimeError("context cleanup failed"),
            browser_close_error=RuntimeError("browser cleanup failed"))

        self.assertEqual(failure.code, BROWSER_PAGE_CRASH_CODE)
        self.assertEqual(source.status, BROWSER_PAGE_CRASH_CODE)
        self.assertIsNotNone(self.plan(failure))

    def test_missing_playwright_runtime_stays_terminal_and_unreplayed(self):
        source = BrowserCollection("fixture", check=_Check(), trusted_origin=ORIGIN)
        with patch.dict(sys.modules, {"playwright.sync_api": None}):
            with self.assertRaises(SourceError) as failure:
                source.search()

        self.assertEqual(failure.exception.code, "BROWSER_RUNTIME_UNAVAILABLE")
        self.assertEqual(source.status, "BROWSER_RUNTIME_UNAVAILABLE")
        self.assertIsNone(self.plan(failure.exception))

    def test_route_denial_keeps_precedence_over_a_later_crash(self):
        source, context, _browser, failure = self.run_search(
            _Page(fire_crash=True, deny_route=True, error=RuntimeError("page crashed")))

        self.assertEqual(failure.code, "SOURCE_REDIRECT_BLOCKED")
        self.assertEqual(source.status, "SOURCE_REDIRECT_BLOCKED")
        self.assertEqual(context.routes, [("https://outside.invalid/tracker", "abort")])
        self.assertIsNone(self.plan(failure))

    def test_cancellation_keeps_precedence_over_a_later_crash(self):
        source, _context, _browser, failure = self.run_search(
            _Page(fire_crash=True), fetch_error=OperationCancelled())

        self.assertIsInstance(failure, OperationCancelled)
        self.assertEqual(source.status, "OPERATION_INTERRUPTED")

    def test_saved_search_pause_is_control_failure_not_collection_failure(self):
        source, context, browser, failure = self.run_search(
            _Page(error=DiscoveryPaused("SAVED_SEARCH_PAUSED")),
            context_close_error=RuntimeError("context cleanup failed"),
            browser_close_error=RuntimeError("browser cleanup failed"),
        )

        self.assertIsInstance(failure, DiscoveryPaused)
        self.assertNotIsInstance(failure, SourceError)
        self.assertEqual(failure.code, "SAVED_SEARCH_PAUSED")
        self.assertEqual(source.status, "SAVED_SEARCH_PAUSED")
        self.assertEqual((context.close_count, browser.close_count), (1, 1))

    def test_saved_search_pause_during_route_fetch_is_not_network_error(self):
        source, context, browser, failure = self.run_search(
            _Page(authorized_routes=True, content=_card()),
            fetch_error=DiscoveryPaused("SAVED_SEARCH_PAUSED"),
            context_close_error=RuntimeError("context cleanup failed"),
            browser_close_error=RuntimeError("browser cleanup failed"),
        )

        self.assertIsInstance(failure, DiscoveryPaused)
        self.assertNotIsInstance(failure, SourceError)
        self.assertEqual(failure.code, "SAVED_SEARCH_PAUSED")
        self.assertEqual(source.status, "SAVED_SEARCH_PAUSED")
        self.assertEqual((context.close_count, browser.close_count), (1, 1))

    def test_retry_policy_does_not_broaden_to_runtime_content_or_denial_codes(self):
        for code in (
            "BROWSER_COLLECTION_FAILED", "BROWSER_RUNTIME_UNAVAILABLE",
            "BROWSER_PAGE_UNAVAILABLE", "BROWSER_PAGE_TOO_LARGE",
            "SOURCE_BLOCKED", "SOURCE_REDIRECT_BLOCKED", "SOURCE_CHANGED",
            "PAGE_BUDGET_EXHAUSTED",
        ):
            with self.subTest(code=code):
                self.assertIsNone(self.plan(SourceError(code)))

    def test_monitoring_and_non_discovery_kinds_keep_their_own_controllers(self):
        transient = SourceError(BROWSER_PAGE_CRASH_CODE)
        self.assertIsNone(self.plan(transient, params={"monitoring_source_id": "owned"}))
        for kind in ("APPLY_MOCK", "PREPARE", "AI_EVALUATE"):
            with self.subTest(kind=kind):
                self.assertIsNone(self.plan(transient, kind=kind))


if __name__ == "__main__":
    unittest.main()
