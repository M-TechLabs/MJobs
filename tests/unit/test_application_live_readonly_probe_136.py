from unittest.mock import patch
import pytest

from tools import application_live_readonly_probe as probe


def test_probe_rejects_non_public_or_ambiguous_url_without_network_access():
    for url in (
        "http://boards.greenhouse.io/acme/jobs/123",
        "https://user:pass@boards.greenhouse.io/acme/jobs/123",
        "https://boards.greenhouse.io/acme/jobs/123?token=secret",
        "https://boards.greenhouse.io/acme/jobs/123#application",
    ):
        with patch.object(probe, "_read_robots") as robots:
            result = probe.probe_url(url)
        assert result["detection"] == "REJECTED_URL"
        assert result["analysis"]["reason"] == "PUBLIC_CLEAN_HTTPS_URL_REQUIRED"
        robots.assert_not_called()


def test_probe_detects_provider_without_returning_form_or_applicant_data():
    detected = probe._detect("https://boards.greenhouse.io/acme/jobs/123")
    assert detected is not None
    provider, _adapter, normalized = detected
    assert provider == "greenhouse"
    assert normalized["url"] == "https://boards.greenhouse.io/acme/jobs/123"
    assert probe.NOT_PROVEN_BY_READ_ONLY[0] == "required_fields_are_complete_for_this_applicant"
    assert probe.NOT_PROVEN_BY_READ_ONLY[-1] == "submission_was_accepted_or_completed"


def test_probe_fails_closed_when_robots_is_unavailable():
    with patch.object(probe, "_read_robots", side_effect=ValueError("ROBOTS_UNAVAILABLE")):
        result = probe.probe_url("https://boards.greenhouse.io/acme/jobs/123")
    assert result["detection"] == "PASS"
    assert result["analysis"]["reason"] == "ROBOTS_UNAVAILABLE"
    assert result["validation"]["status"] == "NOT_RUN"


def test_robots_fetch_uses_validator_user_agent():
    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def geturl(self):
            return "https://boards.greenhouse.io/robots.txt"

        def read(self, _limit):
            return b"User-agent: *\nAllow: /\n"

    class Opener:
        def open(self, request, timeout):
            assert timeout == 15.0
            self.request = request
            return Response()

    opener = Opener()
    with patch.object(probe.urllib.request, "build_opener", return_value=opener) as build_opener:
        probe._read_robots("https://boards.greenhouse.io/acme/jobs/123")

    handler = build_opener.call_args.args[0]
    assert isinstance(handler, probe._SameHostRobotsRedirectHandler)
    assert opener.request.get_header("User-agent") == probe.USER_AGENT

    request = probe.urllib.request.Request("https://boards.greenhouse.io/robots.txt")
    with pytest.raises(ValueError, match="^ROBOTS_REDIRECT_BLOCKED$"):
        handler.redirect_request(
            request, None, 302, "Found", {}, "https://other.example/robots.txt")


def test_result_marks_detected_provider_mismatch_as_not_run():
    fake_result = {
        "requested_url": "https://boards.greenhouse.io/acme/jobs/123",
        "detected_provider": "greenhouse",
        "detection": "PASS",
        "analysis": {"status": "PASS", "reason": None, "field_count": 1},
        "validation": {"status": "PASS", "reason": None},
        "submission": "NOT_ATTEMPTED",
        "criteria_not_proven_by_read_only_probe": list(probe.NOT_PROVEN_BY_READ_ONLY),
        "requires_submission_to_prove": ["submission_was_accepted_or_completed"],
    }
    with patch.object(probe, "probe_url", return_value=fake_result):
        result = probe.run_probe({"lever": "https://boards.greenhouse.io/acme/jobs/123"})
    row = result["results"][0]
    assert row["detection"] == "PROVIDER_MISMATCH"
    assert row["analysis"]["status"] == "NOT_RUN"
    assert row["validation"]["status"] == "NOT_RUN"


def test_browser_request_policy_allows_only_same_host_get_or_head():
    class Robots:
        def can_fetch(self, user_agent, url):
            return user_agent == probe.USER_AGENT and "/disallowed/" not in url

    assert probe._public_read_request_allowed(
        "GET", "https://boards.greenhouse.io/assets/form.css", "boards.greenhouse.io", Robots())
    assert probe._public_read_request_allowed(
        "HEAD", "https://boards.greenhouse.io/acme/jobs/123", "boards.greenhouse.io", Robots())
    assert not probe._public_read_request_allowed(
        "POST", "https://boards.greenhouse.io/acme/jobs/123", "boards.greenhouse.io", Robots())
    assert not probe._public_read_request_allowed(
        "GET", "https://cdn.example.org/form.css", "boards.greenhouse.io", Robots())
    assert not probe._public_read_request_allowed(
        "GET", "http://boards.greenhouse.io/acme/jobs/123", "boards.greenhouse.io", Robots())
    assert not probe._public_read_request_allowed(
        "GET", "https://boards.greenhouse.io/disallowed/form.css", "boards.greenhouse.io", Robots())


def test_live_probe_uses_validator_user_agent_and_robots_for_every_browser_request():
    calls = []

    class Robots:
        def can_fetch(self, user_agent, url):
            calls.append((user_agent, url))
            return "/disallowed/" not in url

    class Route:
        def __init__(self, url, method="GET"):
            self.request = type("Request", (), {"url": url, "method": method})()
            self.action = None

        def abort(self):
            self.action = "abort"

        def continue_(self):
            self.action = "continue"

    class Page:
        url = "https://boards.greenhouse.io/acme/jobs/123"

        def __init__(self, context):
            self.context = context

        def goto(self, url, **_kwargs):
            route = Route(url)
            self.context.route_handler(route)
            assert route.action == "continue"
            return type("Response", (), {"status": 200})()

    class Context:
        def __init__(self):
            self.route_handler = None

        def clear_cookies(self):
            pass

        def new_page(self):
            return Page(self)

        def route(self, _pattern, handler):
            self.route_handler = handler

        def close(self):
            pass

    class Browser:
        def __init__(self):
            self.context = Context()
            self.context_options = None

        def new_context(self, **kwargs):
            self.context_options = kwargs
            return self.context

        def close(self):
            pass

    class Chromium:
        def __init__(self, browser):
            self.browser = browser

        def launch(self, **kwargs):
            assert kwargs == {"headless": True}
            return self.browser

    class Playwright:
        def __init__(self, browser):
            self.chromium = Chromium(browser)

    class PlaywrightManager:
        def __init__(self, browser):
            self.playwright = Playwright(browser)

        def __enter__(self):
            return self.playwright

        def __exit__(self, *_args):
            return False

    class Adapter:
        def normalize_route(self, route):
            return {"provider": "greenhouse", "url": route["url"]}

        def analyze_page(self, _page):
            return {"status": "PASS", "fields": []}

        def validate_page(self, _page, _analysis):
            return {"status": "PASS", "reason": None}

    browser = Browser()
    with patch.object(probe, "_detect", return_value=(
            "greenhouse", Adapter(), {"url": "https://boards.greenhouse.io/acme/jobs/123"})), \
         patch.object(probe, "_read_robots", return_value=Robots()):
        result = probe.probe_url(
            "https://boards.greenhouse.io/acme/jobs/123",
            browser_factory=lambda: PlaywrightManager(browser),
        )

    assert result["analysis"]["status"] == "PASS"
    assert browser.context_options["user_agent"] == probe.USER_AGENT
    assert browser.context_options["service_workers"] == "block"
    assert all(user_agent == probe.USER_AGENT for user_agent, _url in calls)
    assert calls[0][1] == "https://boards.greenhouse.io/acme/jobs/123"

    disallowed = Route("https://boards.greenhouse.io/disallowed/form.css")
    browser.context.route_handler(disallowed)
    assert disallowed.action == "abort"
    assert calls[-1] == (probe.USER_AGENT, disallowed.request.url)

    allowed = Route("https://boards.greenhouse.io/assets/form.css")
    browser.context.route_handler(allowed)
    assert allowed.action == "continue"
    assert calls[-1] == (probe.USER_AGENT, allowed.request.url)
