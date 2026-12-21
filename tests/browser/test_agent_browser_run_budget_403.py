"""Queued DISCOVER proof for the opt-in, read-only JSON-LD browser source."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import json
import os
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch
import unittest

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.browser import (
    BrowserCollection, MAX_DOCUMENT_BYTES, MAX_ROUTED_REQUESTS,
)
from services.discovery.sources.collect import configure_source
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import (
    DEFAULT_SOURCE_ADAPTER_REGISTRY, SourceAdapterRegistry,
)
from tests.integration.test_spine import PROFILE
from workers.operations import OperationCancelled, OperationTimedOut
from workers.tasks import execute_operation


ORIGIN = "http://127.0.0.1:18765"


def _stop_loopback_fixture(server, thread):
    if thread.ident is not None:
        if thread.is_alive():
            server.shutdown()
        thread.join(timeout=3)
        if thread.is_alive():
            raise AssertionError("loopback fixture server thread did not stop")


def _start_loopback_fixture(cleanup, handler, *, server_factory=None, thread_factory=None):
    server_factory = server_factory or ThreadingHTTPServer
    thread_factory = thread_factory or Thread
    server = server_factory(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    cleanup.callback(server.server_close)
    thread = thread_factory(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
    )
    cleanup.callback(_stop_loopback_fixture, server, thread)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_address[1]}"


def _posting(identifier, title):
    return json.dumps({
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "identifier": {"value": identifier},
        "title": title,
        "description": f"Synthetic fixture description for {title}.",
        "hiringOrganization": {"@type": "Organization", "name": "Fixture Employer"},
        "jobLocation": {"address": {"addressLocality": "Fixture City"}},
        "url": f"{ORIGIN}/jobs/{identifier}",
    })


def start_loopback_collection_fixture(cleanup):
    """Serve bounded synthetic loopback JSON-LD pages and track exact GET counts."""
    state = {"requests": {}, "root": b"", "next": b"", "redirect": None}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"][self.path] = state["requests"].get(self.path, 0) + 1
            if self.path == "/" and state["redirect"]:
                status, body, content_type = 302, b"", "text/html"
            elif self.path == "/":
                status, body, content_type = 200, state["root"], "text/html; charset=utf-8"
            elif self.path == "/next":
                status, body, content_type = 200, state["next"], "text/html; charset=utf-8"
            elif self.path == "/pixel":
                status, body, content_type = 200, b"fixture pixel", "image/png"
            else:
                status, body, content_type = 404, b"not found", "text/plain"
            self.send_response(status)
            if self.path == "/" and state["redirect"]:
                self.send_header("Location", state["redirect"])
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            pass

    _server, _thread, origin = _start_loopback_fixture(cleanup, _Handler)
    return state, origin


def build_jsonld_posting_html(
    identifier,
    origin,
    *,
    title="Synthetic Systems Administrator",
    next_href=None,
    include_pixel=False,
    mutate_json_ld=False,
):
    """Build synthetic JobPosting HTML bound to the given loopback origin."""
    posting = json.loads(_posting(identifier, title))
    posting["url"] = f"{origin}/jobs/{identifier}"
    html = [
        "<html><body>",
        f"<script type='application/ld+json'>{json.dumps(posting)}</script>",
    ]
    if mutate_json_ld:
        html.append(
            "<script>document.querySelector('script[type=\"application/ld+json\"]').textContent='[]';</script>"
        )
    if include_pixel:
        html.append("<img src='/pixel' alt='fixture'>")
    if next_href is not None:
        html.append(f"<a rel='next' href='{next_href}'>Next</a>")
    html.append("</body></html>")
    return "".join(html).encode("utf-8")


def build_microdata_posting_html(identifier, origin, *, title="Synthetic Microdata Engineer"):
    """Build a rendered semantic card with no JSON-LD and no inferred fields."""
    return f'''<html><body>
      <h1>Careers</h1>
      <div>Ignore this unrelated text-only listing.</div>
      <article itemscope itemtype="https://schema.org/JobPosting">
        <h2 itemprop="title">{title}</h2>
        <div itemprop="hiringOrganization" itemscope
             itemtype="https://schema.org/Organization">
          <span itemprop="name">Fixture Microdata Employer</span>
        </div>
        <div itemprop="description">Synthetic microdata description for {title}.</div>
        <meta itemprop="identifier" content="{identifier}">
        <a itemprop="url" href="{origin}/jobs/{identifier}">View posting</a>
        <span itemprop="jobLocation">Fixture City</span>
        <meta itemprop="employmentType" content="FULL_TIME">
      </article>
    </body></html>'''.encode("utf-8")


def build_dynamic_jsonld_html(identifier, origin, *, title="Synthetic Dynamic Engineer"):
    """Render bounded JSON-LD from inline page code without network access."""
    posting = _posting(identifier, title).replace(ORIGIN, origin)
    return ("<html><body><main id='jobs'></main><script>"
            "const node=document.createElement('script');"
            "node.type='application/ld+json';"
            f"node.textContent={json.dumps(posting)};"
            "document.querySelector('#jobs').append(node);"
            "</script></body></html>").encode("utf-8")


class LoopbackFixtureLifecycleTests(unittest.TestCase):
    class _Server:
        server_address = ("127.0.0.1", 12345)

        def __init__(self):
            self.shutdown_count = 0
            self.close_count = 0

        def serve_forever(self, **_kwargs):
            pass

        def shutdown(self):
            self.shutdown_count += 1

        def server_close(self):
            self.close_count += 1

    class _Thread:
        def __init__(self, *, fail_start=False, **_kwargs):
            self.fail_start = fail_start
            self.started = False
            self.join_timeout = None

        @property
        def ident(self):
            return 1 if self.started else None

        def start(self):
            if self.fail_start:
                raise RuntimeError("synthetic thread startup failure")
            self.started = True

        def is_alive(self):
            return self.started

        def join(self, *, timeout):
            self.join_timeout = timeout
            self.started = False

    def test_second_server_and_thread_start_failures_release_registered_servers(self):
        first = self._Server()
        first_thread = self._Thread()
        calls = 0

        def fail_second_server(*_args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("synthetic second server startup failure")
            return first

        with self.assertRaisesRegex(OSError, "second server startup"):
            with ExitStack() as cleanup:
                _start_loopback_fixture(
                    cleanup, object(), server_factory=fail_second_server,
                    thread_factory=lambda **_kwargs: first_thread,
                )
                _start_loopback_fixture(
                    cleanup, object(), server_factory=fail_second_server,
                    thread_factory=lambda **_kwargs: self._Thread(),
                )

        self.assertEqual(first.shutdown_count, 1)
        self.assertEqual(first.close_count, 1)
        self.assertEqual(first_thread.join_timeout, 3)

        second = self._Server()
        failed_thread = self._Thread(fail_start=True)
        with self.assertRaisesRegex(RuntimeError, "thread startup"):
            with ExitStack() as cleanup:
                _start_loopback_fixture(
                    cleanup, object(), server_factory=lambda *_args: second,
                    thread_factory=lambda **_kwargs: failed_thread,
                )
        self.assertEqual(second.close_count, 1)
        self.assertEqual(second.shutdown_count, 0)


class _Route:
    def __init__(self, url, *, resource_type="document", navigation=True, parent_frame=None):
        self.request = SimpleNamespace(
            url=url, method="GET", resource_type=resource_type,
            is_navigation_request=lambda: navigation,
            frame=SimpleNamespace(parent_frame=parent_frame),
        )
        self.action = None
        self.fulfilled = None

    def continue_(self):
        self.action = "continue"

    def abort(self):
        self.action = "abort"

    def fulfill(self, **kwargs):
        self.action = "fulfill"
        self.fulfilled = kwargs


class _Response:
    status = 200


class _FixtureLocator:
    def __init__(self, value, *, get_attribute_error=None):
        self.values = [] if value is None else (value if isinstance(value, list) else [value])
        self.get_attribute_error = get_attribute_error
        self.get_attribute_calls = 0

    def count(self):
        return len(self.values)

    def get_attribute(self, name, **_kwargs):
        self.get_attribute_calls += 1
        if self.get_attribute_error is not None:
            raise self.get_attribute_error
        if len(self.values) == 0:
            raise TimeoutError("synthetic locator timeout: no matching element")
        if len(self.values) != 1:
            raise AssertionError("synthetic strict-mode violation for multiple matches")
        if name != "href":
            raise AssertionError(f"Unexpected attribute: {name}")
        value = self.values[0]
        return value.get(name) if isinstance(value, dict) else value


class _FixturePage:
    def __init__(self, context):
        self.context = context
        self.url = ""
        self.current = {}

    def set_default_timeout(self, _timeout):
        pass

    def set_default_navigation_timeout(self, _timeout):
        pass

    def goto(self, url, **_kwargs):
        self.url = url
        if self.context.stale_document_request:
            stale = _Route(f"{url}stale")
            self.context.route_handler(stale)
            self.context.routes.append((stale.request.url, stale.action))
            return _Response()
        route = _Route(url)
        self.context.route_handler(route)
        self.context.routes.append((url, route.action))
        if route.action != "fulfill":
            raise RuntimeError("fixture route was unexpectedly blocked")
        self.context.fulfilled_documents.append(route.fulfilled)
        self.current = self.context.fixture_pages[url]
        for index in range(self.context.same_origin_extra_requests):
            extra = _Route(f"{ORIGIN}/asset/{index}", resource_type="image")
            self.context.route_handler(extra)
            self.context.routes.append((extra.request.url, extra.action))
        for index in range(self.context.off_origin_extra_requests):
            extra = _Route(f"https://outside.invalid/asset/{index}")
            self.context.route_handler(extra)
            self.context.routes.append((extra.request.url, extra.action))
        if self.context.external_request:
            external = _Route("https://outside.invalid/tracker")
            self.context.route_handler(external)
            self.context.routes.append((external.request.url, external.action))
        if self.context.subframe_document_request:
            subframe = _Route(f"{ORIGIN}/embedded", parent_frame=object())
            self.context.route_handler(subframe)
            self.context.routes.append((subframe.request.url, subframe.action))
        if self.context.duplicate_main_frame_request:
            duplicate = _Route(url)
            self.context.route_handler(duplicate)
            self.context.routes.append((duplicate.request.url, duplicate.action))
        if self.context.hostile_inline_requests:
            # These are the request classes an inline script can initiate in
            # the JavaScript-enabled page. Exercise the production route guard
            # without allowing any fixture transport beyond the first page.
            for path in ("/fetch-probe", "/xhr-probe"):
                request = _Route(f"{ORIGIN}{path}", resource_type="xhr", navigation=False)
                self.context.route_handler(request)
                self.context.routes.append((request.request.url, request.action))
            iframe = _Route(f"{ORIGIN}/iframe-probe", parent_frame=object())
            self.context.route_handler(iframe)
            self.context.routes.append((iframe.request.url, iframe.action))
            navigation = _Route(f"{ORIGIN}/navigation-probe")
            self.context.route_handler(navigation)
            self.context.routes.append((navigation.request.url, navigation.action))
            web_socket = SimpleNamespace(closed=None)
            web_socket.close = lambda **kwargs: setattr(web_socket, "closed", kwargs)
            self.context.web_socket_handler(web_socket)
            self.context.web_socket = web_socket
        return _Response()

    def content(self):
        return self.current["html"]

    def locator(self, selector):
        if selector == 'script[type="application/ld+json"]':
            def all_text_contents():
                hook = getattr(self.context, "after_json_ld_read", None)
                if hook is not None:
                    hook()
                return self.current["json_ld"]
            return SimpleNamespace(all_text_contents=all_text_contents)
        if selector == 'a[rel="next"]':
            locator = _FixtureLocator(
                self.current.get("next"),
                get_attribute_error=(TimeoutError("synthetic matched-link timeout")
                                     if self.context.next_link_timeout else None),
            )
            self.context.next_locators.append(locator)
            return locator
        raise AssertionError(f"Unexpected product selector: {selector}")


class _FixtureContext:
    def __init__(self, fixture_pages, *, external_request=False):
        self.fixture_pages = fixture_pages
        self.external_request = external_request
        self.route_handler = None
        self.web_socket_handler = None
        self.routes = []
        self.fulfilled_documents = []
        self.next_locators = []
        self.next_link_timeout = False
        self.context_options = None
        self.same_origin_extra_requests = 0
        self.off_origin_extra_requests = 0
        self.subframe_document_request = False
        self.duplicate_main_frame_request = False
        self.hostile_inline_requests = False
        self.stale_document_request = False
        self.after_json_ld_read = None
        self.close_count = 0
        self.browser_close_count = 0

    def route(self, _pattern, handler):
        self.route_handler = handler

    def route_web_socket(self, _pattern, handler):
        self.web_socket_handler = handler

    def new_page(self):
        return _FixturePage(self)

    def close(self):
        self.close_count += 1


class _FixtureBrowser:
    def __init__(self, context):
        self.context = context

    def new_context(self, **kwargs):
        self.context.context_options = kwargs
        return self.context

    def close(self):
        self.context.browser_close_count += 1


class _FixtureChromium:
    def __init__(self, context):
        self.context = context
        self.launch_args = None

    def launch(self, **kwargs):
        self.launch_args = kwargs
        return _FixtureBrowser(self.context)


class _FixturePlaywright:
    def __init__(self, context):
        self.chromium = _FixtureChromium(context)


@contextmanager
def _fixture_playwright(context):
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
        yield _FixturePlaywright(context)


class BrowserBudgetQueuedOperationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-browser-budget-403-")
        self.root = Path(self.temp.name)
        self.database = self.root / "browser.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.fixture_pages = {
            f"{ORIGIN}/": {
                "html": "<html><script type='application/ld+json'>fixture</script></html>",
                "json_ld": [_posting("fixture-1", "Synthetic Systems Administrator")],
                "next": "/page/2",
            },
            f"{ORIGIN}/page/2": {
                "html": "<html><script type='application/ld+json'>fixture</script></html>",
                "json_ld": [_posting("fixture-2", "Synthetic Platform Administrator")],
                "next": None,
            },
        }
        self.browser_context = _FixtureContext(self.fixture_pages)
        self.fetched_documents = []
        self.browser_instance = None
        disabled = (
            "lever", "greenhouse", "testedrecruits", "remotive", "wwr",
            "yubhub", "remoteok", "arbeitnow", "usajobs", "browser",
        )

        def fixture_factory(source, *, transport=None, check=None):
            self.assertIsNone(transport)
            self.browser_instance = BrowserCollection(
                source["tenant"], check=check, trusted_origin=ORIGIN,
            )
            return self.browser_instance

        self.registry = SourceAdapterRegistry(
            (("browser_fixture", fixture_factory),), disabled=disabled,
        )
        self.source_id = configure_source(
            self.store, "fixture", provider="browser_fixture", registry=self.registry,
        )
        self.environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
        }

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _queued_operation(self, *, max_pages=2, expected_count=2):
        request = {
            "profile_id": "fixture",
            "source_id": self.source_id,
            "max_pages": max_pages,
            "collection_contract": {
                "expected_count": expected_count,
                "tail_key": "id",
                "expected_tail": "fixture-2",
                "required_item_fields": ["id", "position", "company"],
            },
        }
        with TestClient(create_app(
                self.store, "http://127.0.0.1:1", self.root,
                operation_mode="FIXTURE", source_registry=self.registry)) as client:
            response = client.post("/discovery", json=request)
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["operation_id"]
        with self.store.engine.connect() as connection:
            params = connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == operation_id)).scalar_one()
        self.assertEqual(params["source_id"], self.source_id)
        self.assertEqual(params["max_pages"], max_pages)
        return operation_id

    def _execute(self, operation_id, *, external_request=False, fetch_error=None):
        self.browser_context.external_request = external_request

        def fetch_fixture(url):
            self.fetched_documents.append(url)
            if fetch_error is not None:
                raise fetch_error
            return self.fixture_pages[url]["html"].encode("utf-8"), "text/html"

        with patch.dict(os.environ, self.environment), patch(
                "services.discovery.sources.browser_runtime.bounded_playwright",
                side_effect=lambda _budget: _fixture_playwright(self.browser_context)), patch.object(
                    BrowserCollection, "_fetch_document", side_effect=fetch_fixture):
            result = execute_operation(operation_id, source_registry=self.registry)
        self.assertEqual(self.browser_context.close_count, 1)
        self.assertEqual(self.browser_context.browser_close_count, 1)
        return result

    def _reopen_and_read_terminal(self, operation_id):
        database_url = self.store.url
        self.store.engine.dispose()
        self.store = Store(database_url)
        with self.store.engine.connect() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
            terminal = dict(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == operation_id,
                m.audit.c.action.in_(("OPERATION_ATTEMPT_FINISHED", "OPERATION_DEAD_LETTERED")),
            )).mappings().one())
            jobs = list(connection.execute(select(m.jobs.c.id)))
        return operation, terminal, jobs

    def test_deadline_is_rechecked_after_browser_output_extraction(self):
        class _Check:
            expired = False

            def __call__(self):
                if self.expired:
                    raise OperationTimedOut("OPERATION_TIMEOUT")

            def consume_page(self):
                pass

            def remaining_seconds(self):
                return 5

        check = _Check()
        single_page_fixture = {
            f"{ORIGIN}/": {**self.fixture_pages[f"{ORIGIN}/"], "next": None},
        }
        context = _FixtureContext(single_page_fixture)
        context.after_json_ld_read = lambda: setattr(check, "expired", True)
        source = BrowserCollection("fixture", check=check, trusted_origin=ORIGIN)

        with patch(
                "services.discovery.sources.browser_runtime.bounded_playwright",
                side_effect=lambda _budget: _fixture_playwright(context)), patch.object(
                    BrowserCollection, "_fetch_document",
                    return_value=(b"<html></html>", "text/html")):
            with self.assertRaises(OperationTimedOut):
                source.search()

        self.assertEqual(context.close_count, 1)
        self.assertEqual(context.browser_close_count, 1)

    def test_default_browser_provider_is_disabled_without_server_origin_config(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MJOBS_BROWSER_COLLECTION_ORIGINS", None)
            with self.assertRaises(SourceError) as failure:
                DEFAULT_SOURCE_ADAPTER_REGISTRY.create({
                    "provider": "browser", "tenant": "fixture",
                })
            self.assertEqual(failure.exception.code, "BROWSER_COLLECTION_DISABLED")

    def test_untrusted_non_loopback_http_origin_is_rejected_by_server_configuration(self):
        with patch.dict(os.environ, {
                "MJOBS_BROWSER_COLLECTION_ORIGINS":
                    '{"fixture":"http://outside.invalid/jobs"}'}, clear=False):
            with self.assertRaises(SourceError) as failure:
                DEFAULT_SOURCE_ADAPTER_REGISTRY.create({
                    "provider": "browser", "tenant": "fixture",
                })
        self.assertEqual(failure.exception.code, "BROWSER_ORIGIN_INVALID")

    def test_discovery_browser_artifact_and_budget_survive_database_reopen(self):
        operation_id = self._queued_operation()

        result = self._execute(operation_id)

        self.assertEqual(result["status"], "COMPLETED", result)
        operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(operation["state"], "COMPLETED")
        self.assertEqual(len(jobs), 2)
        evidence = terminal["payload"]["collection_budget"]
        self.assertEqual(evidence["stop_reason"], "SUCCESS_ARTIFACT_VERIFIED")
        self.assertEqual(evidence["max_pages"], 2)
        self.assertEqual(evidence["pages_consumed"], 2)
        self.assertEqual(evidence["collection_result"], {
            "code": "OUTPUT_VALID", "observed_count": 2, "tail_matches": True,
        })
        self.assertEqual(self.browser_context.routes, [
            (f"{ORIGIN}/", "fulfill"),
            (f"{ORIGIN}/page/2", "fulfill"),
        ])
        self.assertTrue(all(document["headers"]["content-length"]
                            for document in self.browser_context.fulfilled_documents))
        self.assertEqual(self.browser_context.next_locators[-1].count(), 0)
        self.assertEqual(self.browser_context.next_locators[-1].get_attribute_calls, 0)
        self.assertEqual(self.browser_context.context_options, {
            "service_workers": "block", "java_script_enabled": True,
        })

    def test_page_budget_exhaustion_is_durable_and_blocks_partial_import(self):
        operation_id = self._queued_operation(max_pages=1)

        result = self._execute(operation_id)

        self.assertEqual(result["status"], "BLOCKED", result)
        operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(jobs, [])
        evidence = terminal["payload"]["collection_budget"]
        self.assertEqual(evidence["stop_reason"], "PAGE_BUDGET_EXHAUSTED")
        self.assertEqual(evidence["max_pages"], 1)
        self.assertEqual(evidence["pages_consumed"], 1)
        self.assertIsNone(evidence["collection_result"])
        self.assertEqual(self.browser_context.routes, [(f"{ORIGIN}/", "fulfill")])

    def test_early_truncation_is_durable_count_mismatch_without_import(self):
        self.fixture_pages[f"{ORIGIN}/"]["next"] = None
        operation_id = self._queued_operation(max_pages=2, expected_count=2)

        result = self._execute(operation_id)

        self.assertEqual(result["status"], "BLOCKED", result)
        operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(jobs, [])
        evidence = terminal["payload"]["collection_budget"]
        self.assertEqual(evidence["stop_reason"], "COUNT_MISMATCH")
        self.assertEqual(evidence["pages_consumed"], 1)
        self.assertEqual(evidence["collection_result"]["observed_count"], 1)

    def test_next_link_to_first_page_stops_without_revisiting_it(self):
        self.fixture_pages[f"{ORIGIN}/"]["next"] = "/"
        operation_id = self._queued_operation()

        result = self._execute(operation_id)

        self.assertNotEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.fetched_documents, [f"{ORIGIN}/"])
        _operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(jobs, [])
        evidence = terminal["payload"]["collection_budget"]
        self.assertEqual(evidence["stop_reason"], "SOURCE_CHANGED")
        self.assertEqual(evidence["pages_consumed"], 1)

    def test_next_page_fragments_do_not_hide_a_return_to_first_page(self):
        self.fixture_pages[f"{ORIGIN}/"]["next"] = "/page/2#jobs"
        self.fixture_pages[f"{ORIGIN}/page/2"]["next"] = "/#jobs"
        operation_id = self._queued_operation(max_pages=3)

        result = self._execute(operation_id)

        self.assertNotEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.fetched_documents, [f"{ORIGIN}/", f"{ORIGIN}/page/2"])
        _operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(jobs, [])
        evidence = terminal["payload"]["collection_budget"]
        self.assertEqual(evidence["stop_reason"], "SOURCE_CHANGED")
        self.assertEqual(evidence["pages_consumed"], 2)

    def test_multiple_next_links_fail_closed_without_fetching_either_target(self):
        self.fixture_pages[f"{ORIGIN}/"]["next"] = ["/page/2", "/page/3"]
        operation_id = self._queued_operation()

        result = self._execute(operation_id)

        self.assertNotEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.browser_instance.status, "SOURCE_CHANGED")
        self.assertEqual(self.fetched_documents, [f"{ORIGIN}/"])
        self.assertEqual(self.browser_context.routes, [(f"{ORIGIN}/", "fulfill")])
        _operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(jobs, [])
        self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                         "SOURCE_CHANGED")

    def test_present_next_anchor_with_missing_empty_or_whitespace_href_fails_closed(self):
        class _Check:
            def __call__(self):
                pass

            def consume_page(self):
                pass

            def remaining_seconds(self):
                return 5

        malformed_hrefs = (
            ("missing", {"href": None}),
            ("empty", {"href": ""}),
            ("whitespace", {"href": " \t\r\n"}),
        )
        for name, anchor in malformed_hrefs:
            with self.subTest(href=name):
                context = _FixtureContext({
                    f"{ORIGIN}/": {
                        "html": "<html>synthetic page</html>",
                        "json_ld": [_posting(f"fixture-{name}", "Synthetic Systems Administrator")],
                        "next": anchor,
                    },
                })
                fetched_documents = []
                source = BrowserCollection("fixture", check=_Check(), trusted_origin=ORIGIN)

                def fetch_document(url):
                    fetched_documents.append(url)
                    return context.fixture_pages[url]["html"].encode("utf-8"), "text/html"

                with patch(
                        "services.discovery.sources.browser_runtime.bounded_playwright",
                        side_effect=lambda _budget: _fixture_playwright(context)), patch.object(
                            BrowserCollection, "_fetch_document",
                            side_effect=fetch_document):
                    with self.assertRaises(SourceError) as failure:
                        source.search()

                self.assertEqual(failure.exception.code, "SOURCE_CHANGED")
                self.assertEqual(source.status, "SOURCE_CHANGED")
                self.assertEqual(fetched_documents, [f"{ORIGIN}/"])
                self.assertEqual(context.routes, [(f"{ORIGIN}/", "fulfill")])
                self.assertEqual(context.close_count, 1)
                self.assertEqual(context.browser_close_count, 1)

    def test_matched_next_link_timeout_is_not_treated_as_end_of_list(self):
        self.browser_context.next_link_timeout = True
        operation_id = self._queued_operation()

        result = self._execute(operation_id)

        self.assertNotEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.browser_instance.status, "BROWSER_COLLECTION_FAILED")
        self.assertEqual(self.browser_context.next_locators[-1].count(), 1)
        self.assertEqual(self.browser_context.next_locators[-1].get_attribute_calls, 1)
        self.assertEqual(self.fetched_documents, [f"{ORIGIN}/"])
        self.assertEqual(self.browser_context.routes, [(f"{ORIGIN}/", "fulfill")])
        _operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(jobs, [])
        self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                         "SourceCollectionBoundaryError")

    def test_external_subresource_is_aborted_and_persisted_as_source_blocked(self):
        operation_id = self._queued_operation()

        result = self._execute(operation_id, external_request=True)

        self.assertEqual(result["status"], "DEAD_LETTERED", result)
        operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(operation["retry_count"], 0)
        self.assertEqual(jobs, [])
        self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                         "SOURCE_BLOCKED")
        self.assertIn(("https://outside.invalid/tracker", "abort"),
                      self.browser_context.routes)

    def test_same_origin_request_ceiling_is_enforced_for_subresources(self):
        self.browser_context.same_origin_extra_requests = MAX_ROUTED_REQUESTS
        operation_id = self._queued_operation()

        result = self._execute(operation_id)

        self.assertEqual(result["status"], "DEAD_LETTERED", result)
        operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(operation["state"], "DEAD_LETTERED")
        self.assertEqual(jobs, [])
        self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                         "SOURCE_BLOCKED")
        self.assertEqual(self.browser_context.routes[0], (f"{ORIGIN}/", "fulfill"))
        self.assertEqual(len(self.browser_context.routes), MAX_ROUTED_REQUESTS + 1)
        self.assertEqual(self.browser_context.routes[-1][1], "abort")

    def test_same_origin_subframe_document_is_denied_before_source_transport(self):
        self.browser_context.subframe_document_request = True
        operation_id = self._queued_operation()

        result = self._execute(operation_id)

        self.assertEqual(result["status"], "DEAD_LETTERED", result)
        _operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(jobs, [])
        self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                         "SOURCE_BLOCKED")
        self.assertEqual(self.fetched_documents, [f"{ORIGIN}/"])
        self.assertEqual(self.browser_context.routes[-1], (f"{ORIGIN}/embedded", "abort"))

    def test_hostile_inline_script_transports_are_blocked_before_source_io(self):
        self.browser_context.hostile_inline_requests = True
        operation_id = self._queued_operation()

        result = self._execute(operation_id)

        self.assertEqual(result["status"], "DEAD_LETTERED", result)
        _operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(jobs, [])
        self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                         "SOURCE_BLOCKED")
        self.assertEqual(self.fetched_documents, [f"{ORIGIN}/"])
        self.assertEqual(self.browser_context.routes, [
            (f"{ORIGIN}/", "fulfill"),
            (f"{ORIGIN}/fetch-probe", "abort"),
            (f"{ORIGIN}/xhr-probe", "abort"),
            (f"{ORIGIN}/iframe-probe", "abort"),
            (f"{ORIGIN}/navigation-probe", "abort"),
        ])
        self.assertEqual(self.browser_context.web_socket.closed, {
            "code": 1008, "reason": "read-only collection",
        })

    def test_denied_off_origin_request_flood_counts_every_request_and_keeps_first_failure(self):
        self.browser_context.off_origin_extra_requests = MAX_ROUTED_REQUESTS + 2
        operation_id = self._queued_operation()

        result = self._execute(operation_id)

        self.assertEqual(result["status"], "DEAD_LETTERED", result)
        self.assertEqual(self.browser_instance.status, "SOURCE_REDIRECT_BLOCKED")
        _operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(jobs, [])
        self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                         "SOURCE_BLOCKED")
        self.assertEqual(len(self.browser_context.routes),
                         1 + self.browser_context.off_origin_extra_requests)
        self.assertEqual(self.browser_context.routes[0], (f"{ORIGIN}/", "fulfill"))
        self.assertTrue(all(action == "abort" for _url, action in self.browser_context.routes[1:]))
        self.assertEqual(self.fetched_documents, [f"{ORIGIN}/"])

    def test_duplicate_same_page_main_frame_request_consumes_permit_once(self):
        self.browser_context.duplicate_main_frame_request = True
        operation_id = self._queued_operation()

        result = self._execute(operation_id)

        self.assertEqual(result["status"], "DEAD_LETTERED", result)
        _operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(jobs, [])
        self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                         "SOURCE_BLOCKED")
        self.assertEqual(self.fetched_documents, [f"{ORIGIN}/"])
        self.assertEqual(self.browser_context.routes[-1], (f"{ORIGIN}/", "abort"))

    def test_stale_main_frame_url_cannot_use_current_page_permit(self):
        self.browser_context.stale_document_request = True
        operation_id = self._queued_operation()

        result = self._execute(operation_id)

        self.assertEqual(result["status"], "DEAD_LETTERED", result)
        self.assertEqual(self.fetched_documents, [])
        self.assertEqual(self.browser_context.routes, [(f"{ORIGIN}/stale", "abort")])

    def test_cancellation_during_fetch_is_durable_and_closes_browser_context(self):
        operation_id = self._queued_operation()

        result = self._execute(operation_id, fetch_error=OperationCancelled())

        self.assertEqual(result["status"], "CANCELLED", result)
        operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
        self.assertEqual(operation["state"], "CANCELLED")
        self.assertEqual(jobs, [])
        self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                         "CANCEL_REQUESTED")
        self.assertEqual(self.browser_context.close_count, 1)
        self.assertEqual(self.browser_context.browser_close_count, 1)

    def test_redirect_response_is_rejected_before_body_read(self):
        class _Check:
            def __call__(self):
                pass

            def remaining_seconds(self):
                return 5

        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.is_redirect = True
        response.status_code = 302
        response.headers = httpx.Headers({"location": "https://outside.invalid/"})
        response.iter_bytes = Mock(side_effect=AssertionError("redirect body must not be read"))
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        client.stream.return_value = response

        with patch("services.discovery.sources.http_client.httpx.Client", return_value=client):
            source = BrowserCollection("fixture", check=_Check(), trusted_origin=ORIGIN)
            with self.assertRaises(SourceError) as failure:
                source._fetch_document(ORIGIN + "/")

        self.assertEqual(failure.exception.code, "SOURCE_REDIRECT_BLOCKED")
        response.iter_bytes.assert_not_called()
        response.__exit__.assert_called_once()
        client.__exit__.assert_called_once()

    def test_document_size_rejection_happens_before_body_read_and_closes_resources(self):
        class _Check:
            def __call__(self):
                pass

            def remaining_seconds(self):
                return 5

        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.is_redirect = False
        response.status_code = 200
        response.headers = httpx.Headers({
            "content-type": "text/html",
            "content-length": str(MAX_DOCUMENT_BYTES + 1),
        })
        response.iter_bytes = Mock(side_effect=AssertionError("body must not be read"))
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        client.stream.return_value = response

        with patch("services.discovery.sources.http_client.httpx.Client", return_value=client):
            source = BrowserCollection("fixture", check=_Check(), trusted_origin=ORIGIN)
            with self.assertRaises(SourceError) as failure:
                source._fetch_document(ORIGIN + "/")

        self.assertEqual(failure.exception.code, "SOURCE_PAYLOAD_LIMIT")
        response.iter_bytes.assert_not_called()
        response.__exit__.assert_called_once()
        client.__exit__.assert_called_once()

    def test_streamed_document_overflow_closes_response_and_client(self):
        class _Check:
            def __call__(self):
                pass

            def remaining_seconds(self):
                return 5

        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.is_redirect = False
        response.status_code = 200
        response.headers = httpx.Headers({"content-type": "text/html"})
        response.iter_bytes.return_value = iter((b"a" * MAX_DOCUMENT_BYTES, b"b"))
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        client.stream.return_value = response

        with patch("services.discovery.sources.http_client.httpx.Client", return_value=client):
            source = BrowserCollection("fixture", check=_Check(), trusted_origin=ORIGIN)
            with self.assertRaises(SourceError) as failure:
                source._fetch_document(ORIGIN + "/")

        self.assertEqual(failure.exception.code, "SOURCE_PAYLOAD_LIMIT")
        response.__exit__.assert_called_once()
        client.__exit__.assert_called_once()

    @unittest.skipUnless(
        os.environ.get("MJOBS_BROWSER_BUDGET_403_LIVE") == "1",
        "set MJOBS_BROWSER_BUDGET_403_LIVE=1 only in a coordinated Chromium slot",
    )
    def test_opt_in_real_playwright_default_registry_loopback_discovery(self):
        start_fixture_server = start_loopback_collection_fixture
        posting_html = build_jsonld_posting_html

        def run_default_registry_case(tenant, origin, *, expected_count,
                                      expected_tail, max_pages=1):
            primary["requests"] = {}
            environment = {
                **self.environment,
                "MJOBS_OPERATION_TIMEOUT": "30",
                "MJOBS_BROWSER_COLLECTION_ORIGINS": json.dumps({tenant: origin}),
            }
            with patch.dict(os.environ, environment):
                source_id = configure_source(
                    self.store, tenant, provider="browser", request_timeout=4,
                )
                request = {
                    "profile_id": "fixture",
                    "source_id": source_id,
                    "max_pages": max_pages,
                    "collection_contract": {
                        "expected_count": expected_count,
                        "tail_key": "id",
                        "expected_tail": expected_tail,
                        "required_item_fields": ["id", "position", "company"],
                    },
                }
                with TestClient(create_app(
                        self.store, "http://127.0.0.1:1", self.root,
                        operation_mode="FIXTURE")) as client:
                    response = client.post("/discovery", json=request)
                self.assertEqual(response.status_code, 202, response.text)
                operation_id = response.json()["operation_id"]
                result = execute_operation(operation_id)
            return operation_id, result

        cleanup = ExitStack()
        try:
            primary, primary_origin = start_fixture_server(cleanup)
            redirect_target, redirect_target_origin = start_fixture_server(cleanup)
            primary["root"] = posting_html(
                "fixture-live-success", primary_origin, include_pixel=True,
            )
            primary["next"] = posting_html("fixture-live-next", primary_origin)

            operation_id, result = run_default_registry_case(
                "fixture-success", primary_origin,
                expected_count=1, expected_tail="fixture-live-success",
            )
            self.assertEqual(result["status"], "COMPLETED", result)
            operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
            self.assertEqual(operation["state"], "COMPLETED")
            self.assertEqual(len(jobs), 1)
            self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                             "SUCCESS_ARTIFACT_VERIFIED")
            self.assertEqual(terminal["payload"]["collection_budget"]["collection_result"], {
                "code": "OUTPUT_VALID", "observed_count": 1, "tail_matches": True,
            })
            self.assertEqual(primary["requests"].get("/"), 1)
            self.assertEqual(primary["requests"].get("/pixel", 0), 0)

            primary["root"] = posting_html(
                "fixture-live-budget", primary_origin, next_href="/next",
            )
            operation_id, result = run_default_registry_case(
                "fixture-budget", primary_origin,
                expected_count=2, expected_tail="fixture-live-next", max_pages=1,
            )
            self.assertEqual(result["status"], "BLOCKED", result)
            operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
            self.assertEqual(operation["state"], "BLOCKED")
            self.assertEqual(len(jobs), 1)
            self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                             "PAGE_BUDGET_EXHAUSTED")
            self.assertEqual(terminal["payload"]["collection_budget"]["pages_consumed"], 1)
            self.assertEqual(primary["requests"].get("/"), 1)
            self.assertEqual(primary["requests"].get("/next", 0), 0)

            primary["root"] = posting_html(
                "fixture-live-cycle-first", primary_origin, next_href="/next#jobs",
            )
            primary["next"] = posting_html(
                "fixture-live-cycle-next", primary_origin, next_href="/#jobs",
            )
            operation_id, result = run_default_registry_case(
                "fixture-cycle", primary_origin,
                expected_count=2, expected_tail="fixture-live-cycle-next", max_pages=3,
            )
            self.assertNotEqual(result["status"], "COMPLETED", result)
            _operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
            self.assertEqual(len(jobs), 1)
            self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                             "SOURCE_CHANGED")
            self.assertEqual(terminal["payload"]["collection_budget"]["pages_consumed"], 2)
            self.assertEqual(primary["requests"], {"/": 1, "/next": 1})

            primary["root"] = posting_html("fixture-live-count", primary_origin)
            operation_id, result = run_default_registry_case(
                "fixture-count-mismatch", primary_origin,
                expected_count=2, expected_tail=None,
            )
            self.assertEqual(result["status"], "BLOCKED", result)
            operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
            self.assertEqual(operation["state"], "BLOCKED")
            self.assertEqual(len(jobs), 1)
            self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                             "COUNT_MISMATCH")
            self.assertEqual(terminal["payload"]["collection_budget"]["collection_result"], {
                "code": "COUNT_MISMATCH", "observed_count": 1, "tail_matches": None,
            })

            primary["root"] = posting_html("fixture-live-tail", primary_origin)
            operation_id, result = run_default_registry_case(
                "fixture-tail-mismatch", primary_origin,
                expected_count=1, expected_tail="wrong-tail",
            )
            self.assertEqual(result["status"], "BLOCKED", result)
            operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
            self.assertEqual(operation["state"], "BLOCKED")
            self.assertEqual(len(jobs), 1)
            self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                             "TAIL_MISMATCH")
            self.assertEqual(terminal["payload"]["collection_budget"]["collection_result"], {
                "code": "TAIL_MISMATCH", "observed_count": 1, "tail_matches": False,
            })

            primary["redirect"] = f"{redirect_target_origin}/redirected"
            operation_id, result = run_default_registry_case(
                "fixture-redirect", primary_origin,
                expected_count=1, expected_tail="fixture-live-success",
            )
            self.assertEqual(result["status"], "DEAD_LETTERED", result)
            operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
            self.assertEqual(operation["state"], "DEAD_LETTERED")
            self.assertEqual(len(jobs), 1)
            self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                             "SOURCE_BLOCKED")
            self.assertEqual(primary["requests"].get("/"), 1)
            self.assertEqual(redirect_target["requests"], {})

            # Exercise the configured default registry against the owned loopback
            # server. This page has no JSON-LD: only explicit bounded JobPosting
            # microdata can produce the one expected canonical posting.
            primary["redirect"] = None
            microdata_id = "fixture-rendered-microdata"
            primary["root"] = build_microdata_posting_html(
                microdata_id, primary_origin,
            )
            self.assertNotIn(b"application/ld+json", primary["root"])
            operation_id, result = run_default_registry_case(
                "fixture-rendered-microdata", primary_origin,
                expected_count=1, expected_tail=microdata_id,
            )
            self.assertEqual(result["status"], "COMPLETED", result)
            operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
            self.assertEqual(operation["state"], "COMPLETED")
            self.assertEqual(len(jobs), 2)  # one prior JSON-LD item plus this item
            budget = terminal["payload"]["collection_budget"]
            self.assertEqual(budget["stop_reason"], "SUCCESS_ARTIFACT_VERIFIED")
            self.assertEqual(budget["max_pages"], 1)
            self.assertEqual(budget["pages_consumed"], 1)
            self.assertEqual(budget["collection_result"], {
                "code": "OUTPUT_VALID", "observed_count": 1, "tail_matches": True,
            })
            self.assertEqual(primary["requests"], {"/": 1})
            source_id = operation["params"]["source_id"]
            endpoint = f"{primary_origin}/"
            application_url = f"{primary_origin}/jobs/{microdata_id}"
            with self.store.engine.connect() as connection:
                persisted_postings = list(connection.execute(select(m.postings).where(
                    m.postings.c.source == endpoint,
                    m.postings.c.source_url == endpoint,
                    m.postings.c.source_job_id == microdata_id,
                    m.postings.c.application_url == application_url,
                )).mappings())
                persisted_jobs = list(connection.execute(
                    select(m.jobs).select_from(m.jobs.join(
                        m.postings, m.jobs.c.id == m.postings.c.job_id,
                    )).where(
                        m.postings.c.source == endpoint,
                        m.postings.c.source_url == endpoint,
                        m.postings.c.source_job_id == microdata_id,
                        m.postings.c.application_url == application_url,
                    )
                ).mappings())
            self.assertEqual(len(persisted_postings), 1)
            self.assertEqual(len(persisted_jobs), 1)
            raw = persisted_postings[0]["raw"]
            self.assertEqual(set(raw), {
                "id", "position", "company", "description", "location", "url", "date",
            })
            self.assertEqual(raw["id"], microdata_id)
            self.assertEqual(raw["url"], f"{primary_origin}/jobs/{microdata_id}")
            self.assertEqual(raw["company"], "Fixture Microdata Employer")
            self.assertEqual(persisted_jobs[0]["title"], "Synthetic Microdata Engineer")
            self.assertEqual(persisted_jobs[0]["location"], "Fixture City")
            self.assertEqual(persisted_jobs[0]["remote_type"], "UNKNOWN")
            self.assertEqual(persisted_jobs[0]["attributes"]["source_id"], source_id)
            self.assertEqual(persisted_jobs[0]["attributes"]["source_endpoint"], endpoint)
            self.assertEqual(persisted_jobs[0]["attributes"]["provider"], "browser")
            self.assertEqual(persisted_jobs[0]["attributes"]["tenant"],
                             "fixture-rendered-microdata")

            # Inline JavaScript may render the structured artifact. The page
            # still receives only its single admitted document; no fetched
            # assets, XHR, service worker or WebSocket is allowed.
            dynamic_id = "fixture-dynamic-inline"
            primary["root"] = build_dynamic_jsonld_html(dynamic_id, primary_origin)
            operation_id, result = run_default_registry_case(
                "fixture-dynamic-inline", primary_origin,
                expected_count=1, expected_tail=dynamic_id,
            )
            self.assertEqual(result["status"], "COMPLETED", result)
            operation, terminal, jobs = self._reopen_and_read_terminal(operation_id)
            self.assertEqual(operation["state"], "COMPLETED")
            self.assertEqual(len(jobs), 3)
            self.assertEqual(terminal["payload"]["collection_budget"]["stop_reason"],
                             "SUCCESS_ARTIFACT_VERIFIED")
            self.assertEqual(primary["requests"], {"/": 1})

        finally:
            cleanup.close()


if __name__ == "__main__":
    unittest.main()
