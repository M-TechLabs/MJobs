"""Bounded local GET resilience without launching Playwright or a runtime."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from cli import acceptance_onboarding, ui_e2e

EXACT_RESET = "APIRequestContext.get: socket hang up"


class Response:
    def __init__(self, payload=None, *, ok=True, status=200):
        self.payload = {"result": "ok"} if payload is None else payload
        self.ok, self.status, self.json_reads = ok, status, 0

    def json(self, **kwargs):
        self.json_reads += 1
        if isinstance(self.payload, BaseException):
            raise self.payload
        if kwargs:
            if isinstance(self.payload, (bytes, bytearray, str)):
                return json.loads(self.payload, **kwargs)
            return json.loads(json.dumps(self.payload), **kwargs)
        return self.payload


class Requests:
    def __init__(self, outcomes):
        self.outcomes = iter(outcomes)
        self.calls = []
        self.writes = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = next(self.outcomes)
        if isinstance(value, BaseException):
            raise value
        return value

    def post(self, *args, **kwargs):
        self.writes.append((args, kwargs))
        raise AssertionError("Read resilience must not send writes")


@pytest.mark.parametrize("origin", [
    "http://127.0.0.1:18700", "http://localhost:18700", "http://[::1]:18700",
])
def test_exact_reset_retries_once_with_same_get_and_explicit_timeout(origin):
    payload = {"applications": [{"id": "application-a"}]}
    requests = Requests([PlaywrightError(EXACT_RESET), Response(payload)])
    sleeps = []
    assert ui_e2e.request_local_json(
        requests, "GET", origin, "/applications?profile_id=profile-a", sleep=sleeps.append,
    ) == payload
    assert requests.calls == [
        (origin + "/applications?profile_id=profile-a", {"timeout": 10_000, "max_redirects": 0}),
        (origin + "/applications?profile_id=profile-a", {"timeout": 10_000, "max_redirects": 0}),
    ]
    assert sleeps == [0.1]
    assert requests.writes == []


def test_successful_first_get_is_not_replayed():
    requests = Requests([Response(), Response({"unexpected": True})])
    sleeps = []
    assert ui_e2e.request_local_json(
        requests, "get", "http://127.0.0.1:18700", "/health", sleep=sleeps.append,
    ) == {"result": "ok"}
    assert requests.calls == [("http://127.0.0.1:18700/health", {"timeout": 10_000, "max_redirects": 0})]
    assert sleeps == []


def test_second_exact_reset_propagates_without_a_third_get():
    first, second = PlaywrightError(EXACT_RESET), PlaywrightError(EXACT_RESET)
    requests = Requests([first, second, Response()])
    sleeps = []
    with pytest.raises(PlaywrightError) as caught:
        ui_e2e.request_local_json(
            requests, "GET", "http://127.0.0.1:18700", "/health", sleep=sleeps.append,
        )
    assert caught.value is second
    assert len(requests.calls) == 2
    assert all(options == {"timeout": 10_000, "max_redirects": 0} for _, options in requests.calls)
    assert sleeps == [0.1]
    assert requests.writes == []


@pytest.mark.parametrize("error", [
    PlaywrightError("apirequestcontext.get: socket hang up"),
    PlaywrightError(" APIRequestContext.get: socket hang up "),
    PlaywrightError(EXACT_RESET + "\nCall log: private detail"),
    PlaywrightError("APIRequestContext.get: context closed"),
    PlaywrightTimeoutError("APIRequestContext.get: timeout exceeded"),
    RuntimeError(EXACT_RESET),
])
def test_near_matches_timeouts_and_other_errors_do_not_retry(error):
    requests, sleeps = Requests([error, Response()]), []
    with pytest.raises(type(error)) as caught:
        ui_e2e.request_local_json(
            requests, "GET", "http://127.0.0.1:18700", "/health", sleep=sleeps.append,
        )
    assert caught.value is error
    assert len(requests.calls) == 1
    assert sleeps == [] and requests.writes == []


@pytest.mark.parametrize("status", [400, 429, 503])
def test_non_success_http_response_is_not_retried_or_decoded(status):
    response = Response({"private": "not returned"}, ok=False, status=status)
    requests, sleeps = Requests([response, Response()]), []
    with pytest.raises(AssertionError):
        ui_e2e.request_local_json(
            requests, "GET", "http://127.0.0.1:18700", "/health", sleep=sleeps.append,
        )
    assert len(requests.calls) == 1 and response.json_reads == 0
    assert sleeps == [] and requests.writes == []


def test_json_parse_failure_is_not_retried():
    error = ValueError("synthetic malformed JSON")
    response = Response(error)
    requests, sleeps = Requests([response, Response()]), []
    with pytest.raises(ValueError) as caught:
        ui_e2e.request_local_json(
            requests, "GET", "http://127.0.0.1:18700", "/health", sleep=sleeps.append,
        )
    assert caught.value is error
    assert response.json_reads == 1 and len(requests.calls) == 1
    assert sleeps == [] and requests.writes == []


def test_duplicate_json_keys_are_refused_and_not_retried():
    response = Response('{"result":"ok","result":"other"}')
    requests, sleeps = Requests([response, Response()]), []
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        ui_e2e.request_local_json(
            requests, "GET", "http://127.0.0.1:18700", "/settings", sleep=sleeps.append,
        )
    assert response.json_reads == 1 and len(requests.calls) == 1
    assert sleeps == [] and requests.writes == []


def test_playwright_body_duplicate_keys_are_refused():
    class BrowserResponse:
        def body(self):
            return b'{"state":"A","state":"B"}'

        def json(self):
            raise AssertionError("must decode the raw body strictly")

    with pytest.raises(ValueError, match="Duplicate JSON key"):
        ui_e2e._response_json(BrowserResponse())


@pytest.mark.parametrize("path", ["/settings", "/health", "/readiness"])
def test_onboarding_preflight_refuses_duplicate_keys(monkeypatch, path):
    class FakeResponse:
        status_code = 200

        def __init__(self, raw):
            self.content = raw

        def raise_for_status(self):
            pass

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, request_path):
            raw = b'{"mode":"FIXTURE","mode":"PERSONAL"}' if request_path == path else b'{}'
            return FakeResponse(raw)

    calls = []
    monkeypatch.setattr(ui_e2e.persistence, "configuration_env_sha256",
                        lambda *args, **kwargs: "a" * 64)
    monkeypatch.setattr(ui_e2e.httpx, "Client", FakeClient)
    monkeypatch.setattr(ui_e2e, "validate_onboarding_preflight",
                        lambda *args: calls.append(True))
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        ui_e2e._onboarding_preflight("http://127.0.0.1:18700")
    assert calls == []


def test_acceptance_onboarding_read_refuses_duplicate_keys():
    from cli import acceptance_onboarding

    class BrowserResponse:
        ok = True

        def body(self):
            return b'{"operation_mode":"FIXTURE","operation_mode":"PERSONAL"}'

        def json(self):
            raise AssertionError("must decode the raw body strictly")

    page = SimpleNamespace(request=SimpleNamespace(get=lambda *args, **kwargs: BrowserResponse()))
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        acceptance_onboarding._read(page, "http://127.0.0.1:18700", "/settings")


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "HEAD", " GET"])
def test_non_get_methods_are_rejected_before_any_request(method):
    requests = Requests([Response()])
    with pytest.raises(ValueError, match="idempotent GET"):
        ui_e2e.request_local_json(requests, method, "http://127.0.0.1:18700", "/health")
    assert requests.calls == [] and requests.writes == []


@pytest.mark.parametrize("origin", [
    "http://external.invalid:18700", "http://0.0.0.0:18700",
    "https://127.0.0.1:18700", "http://user:private@127.0.0.1:18700",
])
def test_existing_loopback_target_guard_precedes_any_request(origin):
    requests = Requests([Response()])
    with pytest.raises(ValueError, match="bare HTTP loopback origin"):
        ui_e2e.request_local_json(requests, "GET", origin, "/health")
    assert requests.calls == [] and requests.writes == []


def test_onboarding_read_uses_retry_after_preflight_without_browser_or_writes(
    monkeypatch, tmp_path,
):
    stop = ValueError("synthetic stop after recovered read")
    requests = Requests([PlaywrightError(EXACT_RESET), Response(stop)])
    events = []
    profile_id = "profile-a"

    class Page:
        def set_default_timeout(self, _timeout):
            pass

        def on(self, *_args):
            pass

        def goto(self, *_args, **_kwargs):
            events.append("fake_page")

        def get_by_role(self, *_args, **_kwargs):
            return object()

        def get_by_label(self, *_args, **_kwargs):
            return SimpleNamespace(input_value=lambda: profile_id)

    class Context:
        request = requests

        def route(self, *_args):
            events.append("route_guard")

        def new_page(self):
            return Page()

        def close(self):
            events.append("context_closed")

    class Browser:
        def new_context(self, **_kwargs):
            return Context()

        def close(self):
            events.append("browser_closed")

    def launch(**_kwargs):
        assert events == ["preflight"]
        events.append("fake_launch")
        return Browser()

    class FakePlaywright:
        chromium = SimpleNamespace(launch=launch)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    empty = hashlib.sha256(b"").hexdigest()
    source = {"commit": "a" * 40, "tree": "b" * 40,
              "working_tree_diff_sha256": empty, "working_tree_status_sha256": empty}
    monkeypatch.setattr(ui_e2e, "_source_binding", lambda: source)
    monkeypatch.setattr(ui_e2e, "_onboarding_preflight", lambda _: events.append("preflight"))
    monkeypatch.setattr(ui_e2e, "sync_playwright", FakePlaywright)
    monkeypatch.setattr(ui_e2e, "expect", lambda _: SimpleNamespace(to_be_visible=lambda: None))
    monkeypatch.setattr(ui_e2e, "capture_redacted_screenshot", lambda *_: None)
    monkeypatch.setattr(
        acceptance_onboarding, "begin_first_run",
        lambda *_args, **_kwargs: {"first_run_started": True, "profile_id": profile_id},
    )
    output = tmp_path / "ui.json"
    with pytest.raises(ValueError) as caught:
        ui_e2e.run(
            "http://127.0.0.1:18700", output, onboarding=True,
            acceptance_run_id="bounded-ui-read-retry",
        )
    assert caught.value is stop
    assert requests.calls == [
        ("http://127.0.0.1:18700/profiles/profile-a", {"timeout": 10_000, "max_redirects": 0}),
        ("http://127.0.0.1:18700/profiles/profile-a", {"timeout": 10_000, "max_redirects": 0}),
    ]
    assert requests.writes == []
    assert events[-2:] == ["context_closed", "browser_closed"]
    evidence = json.loads(output.read_text(encoding="utf-8"))
    assert evidence["overall_state"] == "FAIL"
    assert evidence["remaining_state"] == "NOT_RUN"
    assert evidence["failure"]["type"] == "ValueError"
    assert "synthetic stop" not in output.read_text(encoding="utf-8")
