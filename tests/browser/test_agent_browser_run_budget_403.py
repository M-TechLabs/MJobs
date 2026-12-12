"""Queued DISCOVER proof for the opt-in, read-only JSON-LD browser source."""
from contextlib import contextmanager
from pathlib import Path
import json
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.browser import BrowserCollection
from services.discovery.sources.collect import configure_source
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import (
    DEFAULT_SOURCE_ADAPTER_REGISTRY, SourceAdapterRegistry,
)
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


ORIGIN = "http://127.0.0.1:18765"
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


class _Route:
    def __init__(self, url):
        self.request = SimpleNamespace(url=url, method="GET")
        self.action = None

    def continue_(self):
        self.action = "continue"

    def abort(self):
        self.action = "abort"


class _Response:
    status = 200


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
        route = _Route(url)
        self.context.route_handler(route)
        self.context.routes.append((url, route.action))
        if route.action != "continue":
            raise RuntimeError("fixture route was unexpectedly blocked")
        self.current = self.context.fixture_pages[url]
        if self.context.external_request:
            external = _Route("https://outside.invalid/tracker")
            self.context.route_handler(external)
            self.context.routes.append((external.request.url, external.action))
        return _Response()

    def content(self):
        return self.current["html"]

    def locator(self, selector):
        page = self
        if selector == 'script[type="application/ld+json"]':
            return SimpleNamespace(all_text_contents=lambda: self.current["json_ld"])
        if selector == 'a[rel="next"]':
            return SimpleNamespace(get_attribute=lambda _name: self.current.get("next"))
        raise AssertionError(f"Unexpected product selector: {selector}")


class _FixtureContext:
    def __init__(self, fixture_pages, *, external_request=False):
        self.fixture_pages = fixture_pages
        self.external_request = external_request
        self.route_handler = None
        self.web_socket_handler = None
        self.routes = []
        self.context_options = None

    def route(self, _pattern, handler):
        self.route_handler = handler

    def route_web_socket(self, _pattern, handler):
        self.web_socket_handler = handler

    def new_page(self):
        return _FixturePage(self)

    def close(self):
        pass


class _FixtureBrowser:
    def __init__(self, context):
        self.context = context

    def new_context(self, **kwargs):
        self.context.context_options = kwargs
        return self.context

    def close(self):
        pass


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
        disabled = (
            "lever", "greenhouse", "testedrecruits", "remotive", "wwr",
            "yubhub", "remoteok", "arbeitnow", "usajobs", "browser",
        )

        def fixture_factory(source, *, transport=None, check=None):
            self.assertIsNone(transport)
            return BrowserCollection(source["tenant"], check=check,
                                     trusted_origin=ORIGIN)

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

    def _execute(self, operation_id, *, external_request=False):
        self.browser_context.external_request = external_request
        with patch.dict(os.environ, self.environment), patch(
                "playwright.sync_api.sync_playwright",
                side_effect=lambda: _fixture_playwright(self.browser_context)):
            return execute_operation(operation_id, source_registry=self.registry)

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
            (f"{ORIGIN}/", "continue"),
            (f"{ORIGIN}/page/2", "continue"),
        ])
        self.assertEqual(self.browser_context.context_options, {"service_workers": "block"})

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
        self.assertEqual(self.browser_context.routes, [(f"{ORIGIN}/", "continue")])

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


if __name__ == "__main__":
    unittest.main()
