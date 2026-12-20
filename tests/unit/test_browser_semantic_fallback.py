"""Synthetic coverage for the opt-in browser's narrow semantic fallback."""
from __future__ import annotations

import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from services.discovery.sources.browser import BrowserCollection, _semantic_job_postings
from services.discovery.sources.errors import SourceError


ORIGIN = "https://employer.example"
PAGE_URL = ORIGIN + "/careers"


def _card(*, title="Data Engineer", extra_title="", href="/jobs/data-17",
          extra_link="", company="Example Co", identifier="data-17"):
    return f'''<article itemscope itemtype="https://schema.org/JobPosting">
      <h2 itemprop="title">{title}</h2>{extra_title}
      <div itemprop="hiringOrganization" itemscope
           itemtype="https://schema.org/Organization">
        <span itemprop="name">{company}</span>
      </div>
      <div itemprop="description">Build reliable systems.</div>
      <meta itemprop="identifier" content="{identifier}">
      <a itemprop="url" href="{href}">View role</a>{extra_link}
      <span itemprop="jobLocation">Remote</span>
    </article>'''


class _Check:
    def __init__(self):
        self.pages = 0

    def __call__(self):
        pass

    def consume_page(self):
        self.pages += 1

    def remaining_seconds(self):
        return 10


class _Route:
    def __init__(self, url):
        self.request = SimpleNamespace(
            url=url, method="GET", resource_type="document",
            is_navigation_request=lambda: True,
            frame=SimpleNamespace(parent_frame=None),
        )
        self.action = None

    def fulfill(self, **_kwargs):
        self.action = "fulfill"

    def abort(self):
        self.action = "abort"


class _Locator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    def all_text_contents(self):
        if self.selector != 'script[type="application/ld+json"]':
            raise AssertionError(f"Unexpected all_text_contents selector: {self.selector}")
        return self.page.json_ld

    def count(self):
        if self.selector != 'a[rel="next"]':
            raise AssertionError(f"Unexpected count selector: {self.selector}")
        return 0


class _Page:
    def __init__(self, html, json_ld):
        self.html = html
        self.json_ld = json_ld
        self.url = None
        self.context = None

    def on(self, _event, _handler):
        pass

    def set_default_timeout(self, _timeout):
        pass

    def set_default_navigation_timeout(self, _timeout):
        pass

    def goto(self, url, **kwargs):
        self.url = url
        self.goto_kwargs = kwargs
        self.context.seen.append(url)
        route = _Route(url)
        self.context.route_handler(route)
        self.context.route_results.append(route)
        return SimpleNamespace(status=200)

    def content(self):
        return self.html

    def locator(self, selector):
        return _Locator(self, selector)


class _Context:
    def __init__(self, page):
        self.page = page
        page.context = self
        self.seen = []
        self.route_results = []
        self.route_handler = None
        self.options = None
        self.close_count = 0

    def route(self, _pattern, handler):
        self.route_handler = handler

    def route_web_socket(self, _pattern, _handler):
        pass

    def new_page(self):
        return self.page

    def close(self):
        self.close_count += 1


class _Browser:
    def __init__(self, context):
        self.context = context
        self.close_count = 0

    def new_context(self, **kwargs):
        self.context.options = kwargs
        return self.context

    def close(self):
        self.close_count += 1


class _Playwright:
    def __init__(self, browser):
        self.chromium = SimpleNamespace(launch=self._launch)
        self.browser = browser
        self.launch_kwargs = None

    def _launch(self, **kwargs):
        self.launch_kwargs = kwargs
        return self.browser


@contextmanager
def _playwright_fixture(playwright):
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


class BrowserSemanticFallbackTests(unittest.TestCase):
    def _search(self, html, json_ld=()):
        page = _Page(html, list(json_ld))
        context = _Context(page)
        browser = _Browser(context)
        playwright = _Playwright(browser)
        check = _Check()
        source = None
        with patch.dict("os.environ", {
                "MJOBS_BROWSER_COLLECTION_ORIGINS": '{"fixture":"' + ORIGIN + '"}',
        }), patch("services.discovery.sources.browser_runtime.bounded_playwright",
                  return_value=_playwright_fixture(playwright)), \
             patch.object(BrowserCollection, "_fetch_document",
                          return_value=(html.encode("utf-8"), "text/html")) as fetch:
            source = BrowserCollection("fixture", check=check)
            try:
                batch = source.search()
            except SourceError as failure:
                return failure, source, check, page, context, browser, playwright, fetch
        return batch, source, check, page, context, browser, playwright, fetch

    def test_explicit_microdata_card_has_stable_identity_and_exact_local_link(self):
        postings = _semantic_job_postings(_card(), PAGE_URL, ORIGIN)

        self.assertEqual(len(postings), 1)
        posting = postings[0]
        self.assertEqual(posting["identifier"], "data-17")
        self.assertEqual(posting["url"], ORIGIN + "/jobs/data-17")
        self.assertEqual(posting["title"], "Data Engineer")
        self.assertEqual(posting["hiringOrganization"]["name"], "Example Co")
        self.assertEqual(posting["jobLocation"], "Remote")

    def test_no_explicit_semantic_job_card_does_not_guess_from_text(self):
        self.assertEqual(
            _semantic_job_postings(
                "<main><h1>Open roles</h1><a href='/jobs/1'>Engineer</a></main>",
                PAGE_URL, ORIGIN,
            ),
            [],
        )

    def test_nested_organization_fields_do_not_shadow_job_fields(self):
        html = _card().replace(
            '<span itemprop="name">Example Co</span>',
            '<span itemprop="name">Example Co</span>'
            '<a itemprop="url" href="https://company.example">Company</a>'
            '<span itemprop="identifier">company-1</span>'
            '<span itemprop="description">Company description</span>',
        )
        batch, source, *_ = self._search(html)
        self.assertNotIsInstance(batch, SourceError)
        self.assertEqual(len(batch.items), 1)
        self.assertEqual(batch.items[0].raw["id"], "data-17")
        self.assertEqual(batch.items[0].raw["description"], "Build reliable systems.")
        self.assertEqual(source.normalize(batch.items[0].raw)["application_url"],
                         ORIGIN + "/jobs/data-17")

    def test_nested_entity_cannot_supply_missing_job_title(self):
        html = _card().replace('<h2 itemprop="title">Data Engineer</h2>', '')
        html = html.replace('<span itemprop="name">Example Co</span>',
                            '<span itemprop="name">Example Co</span>'
                            '<span itemprop="title">Company title</span>')
        with self.assertRaises(SourceError):
            _semantic_job_postings(html, PAGE_URL, ORIGIN)

    def test_ambiguous_title_or_job_link_fails_closed(self):
        for html in (
            _card(extra_title='<h3 itemprop="title">Other role</h3>'),
            _card(extra_link='<a itemprop="url" href="/jobs/other">Other</a>'),
        ):
            with self.subTest(html=html), self.assertRaises(SourceError) as raised:
                _semantic_job_postings(html, PAGE_URL, ORIGIN)
            self.assertEqual(raised.exception.code, "SOURCE_PAYLOAD_INVALID")

    def test_cross_origin_or_root_job_link_fails_closed(self):
        for href in (
            "https://other.example/jobs/data-17",
            "/",
            "https://user:secret@employer.example/jobs/data-17",
        ):
            with self.subTest(href=href), self.assertRaises(SourceError):
                _semantic_job_postings(_card(href=href), PAGE_URL, ORIGIN)

    def test_duplicate_identity_or_url_fails_closed(self):
        html = _card() + _card(title="Second role", identifier="data-18")
        with self.assertRaises(SourceError) as raised:
            _semantic_job_postings(html, PAGE_URL, ORIGIN)
        self.assertEqual(raised.exception.code, "SOURCE_PAYLOAD_INVALID")

    def test_missing_identity_or_nested_organization_is_rejected(self):
        for html in (
            _card(identifier=""),
            _card().replace('itemtype="https://schema.org/Organization"',
                            'itemtype="https://schema.org/Thing"'),
        ):
            with self.subTest(html=html), self.assertRaises(SourceError):
                _semantic_job_postings(html, PAGE_URL, ORIGIN)

    def test_configured_search_uses_microdata_under_existing_page_and_origin_guards(self):
        batch, source, check, page, context, browser, playwright, fetch = self._search(_card())

        self.assertEqual(batch.endpoint, ORIGIN + "/")
        self.assertEqual(len(batch.items), 1)
        self.assertEqual(check.pages, 1)
        self.assertEqual(context.seen, [ORIGIN + "/"])
        self.assertEqual([route.action for route in context.route_results], ["fulfill"])
        self.assertEqual(fetch.call_args.args, (ORIGIN + "/",))
        self.assertEqual(context.options, {
            "service_workers": "block", "java_script_enabled": True,
        })
        self.assertTrue(playwright.launch_kwargs["headless"])
        self.assertEqual((context.close_count, browser.close_count), (1, 1))
        item = batch.items[0]
        self.assertEqual(item.raw["url"], ORIGIN + "/jobs/data-17")
        self.assertEqual(item.company.domain, ORIGIN)
        normalized = source.normalize(item.raw)
        self.assertEqual(normalized["application_url"], ORIGIN + "/jobs/data-17")
        self.assertEqual(normalized["attributes"]["native_posting_id"], "data-17")

    def test_valid_json_ld_posting_keeps_precedence_over_microdata(self):
        json_ld = '{"@type":"JobPosting","identifier":"json-2",' \
            '"title":"JSON role","hiringOrganization":{"name":"JSON Co"},' \
            '"description":"JSON description","url":"' + ORIGIN + '/jobs/json-2"}'
        batch, source, check, _page, _context, _browser, _playwright, _fetch = self._search(
            _card(), [json_ld],
        )

        self.assertEqual(check.pages, 1)
        self.assertEqual(len(batch.items), 1)
        self.assertEqual(batch.items[0].raw["id"], "json-2")
        self.assertEqual(batch.items[0].raw["position"], "JSON role")
        self.assertEqual(source.normalize(batch.items[0].raw)["application_url"],
                         ORIGIN + "/jobs/json-2")

    def test_malformed_json_ld_fails_closed_without_using_valid_microdata(self):
        failure, _source, check, _page, context, browser, _playwright, _fetch = self._search(
            _card(), ["{not-json"],
        )

        self.assertIsInstance(failure, SourceError)
        self.assertEqual(failure.code, "SOURCE_PAYLOAD_INVALID")
        self.assertEqual(check.pages, 1)
        self.assertEqual((context.close_count, browser.close_count), (1, 1))

    def test_uninterpretable_page_is_not_a_complete_empty_inventory(self):
        failure, _, _, _, context, browser, _, _ = self._search(
            '<main id="jobs"></main><script>renderJobs()</script>',
        )
        self.assertIsInstance(failure, SourceError)
        self.assertEqual(failure.code, "SOURCE_PAYLOAD_INVALID")
        self.assertEqual((context.close_count, browser.close_count), (1, 1))


if __name__ == "__main__":
    unittest.main()
