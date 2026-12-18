import json

import httpx
import pytest

from services.discovery.sources.contract import CollectionStrategy, SourceCapability
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import source_adapter
from services.discovery.sources.remoterocketship import SANDBOX_URL
from tools.remoterocketship_preview import main, run_preview
from io import StringIO


def documented_sandbox_response():
    # Fields follow the provider's published Jobs API success-response example;
    # the fictional values are fixture data, never a live listing.
    return {
        "jobOpenings": [{
            "id": 123456,
            "roleTitle": "Senior Software Engineer",
            "url": "https://company.example/jobs/123",
            "company": {"id": 9988, "name": "Acme"},
        }],
        "totalCount": 1,
        "paginationCount": 1,
        "pagination": {"page": 1, "itemsPerPage": 1, "totalPages": 1,
                       "hasNextPage": False, "hasPreviousPage": False},
    }


def test_registry_routes_explicit_sandbox_preview_with_fixed_contract():
    calls = []

    def handler(request):
        calls.append(request)
        assert str(request.url) == SANDBOX_URL
        assert request.method == "POST"
        assert json.loads(request.content) == {"filters": {}}
        assert "authorization" not in request.headers
        return httpx.Response(200, json=documented_sandbox_response())

    adapter = source_adapter({"provider": "remoterocketship", "sandbox_preview": True},
                             transport=httpx.MockTransport(handler))
    batch = adapter.search()

    assert len(calls) == 1
    assert batch.endpoint == SANDBOX_URL
    assert batch.complete_inventory is False
    assert batch.items[0].raw["roleTitle"] == "Senior Software Engineer"
    assert batch.items[0].company.identity_parts == ("remote_rocketship_sandbox", "9988")
    assert adapter.health() == "SANDBOX_PREVIEW_ONLY"
    assert adapter.capabilities().strategy is CollectionStrategy.MANUAL
    assert adapter.capabilities().supports(SourceCapability.DISCOVERY)


def test_registry_forwards_worker_budget_to_request_timeout_and_keeps_deadline_guard(monkeypatch):
    from services.discovery.sources import remoterocketship

    class Clock:
        now = 0.0

    clock = Clock()
    monkeypatch.setattr(remoterocketship.time, "monotonic", lambda: clock.now)

    def worker_check():
        if clock.now >= 0.25:
            raise SourceError("SOURCE_TIME_LIMIT")

    worker_check.remaining_seconds = lambda: 0.25
    calls = []

    original_handle_request = remoterocketship._SandboxPostTransport.handle_request

    def capture_timeout_metadata(transport, request):
        calls.append(request.extensions["timeout"])
        return original_handle_request(transport, request)

    monkeypatch.setattr(remoterocketship._SandboxPostTransport,
                        "handle_request", capture_timeout_metadata)

    def handler(request):
        return httpx.Response(200, json=documented_sandbox_response())

    adapter = source_adapter(
        {"provider": "remoterocketship", "sandbox_preview": True,
         "request_timeout": 2},
        transport=httpx.MockTransport(handler), check=worker_check)
    batch = adapter.search()

    assert batch.items[0].raw["roleTitle"] == "Senior Software Engineer"
    assert len(calls) == 1
    assert calls[0] == {
        "connect": 0.25, "read": 0.25, "write": 0.25, "pool": 0.25,
    }, f"request timeout metadata did not match the worker budget: {calls[0]!r}"
    assert adapter.health() == "SANDBOX_PREVIEW_ONLY"

    class ExpiringBody(httpx.SyncByteStream):
        def __iter__(self):
            clock.now = 0.25
            yield json.dumps(documented_sandbox_response()).encode("utf-8")

        def close(self):
            pass

    expired_calls = []

    def expiring_handler(request):
        expired_calls.append(request)
        return httpx.Response(200, headers={"content-type": "application/json"},
                              stream=ExpiringBody())

    clock.now = 0.0
    expired_adapter = source_adapter(
        {"provider": "remoterocketship", "sandbox_preview": True,
         "request_timeout": 2},
        transport=httpx.MockTransport(expiring_handler), check=worker_check)
    with pytest.raises(SourceError, match="SOURCE_TIME_LIMIT"):
        expired_adapter.search()
    assert len(expired_calls) == 1
    assert expired_adapter.health() == "SOURCE_TIME_LIMIT"

    clock.now = 0.25
    refused_calls = []
    refused_adapter = source_adapter(
        {"provider": "remoterocketship", "sandbox_preview": True,
         "request_timeout": 2},
        transport=httpx.MockTransport(lambda request: refused_calls.append(request)),
        check=worker_check)
    with pytest.raises(SourceError, match="SOURCE_TIME_LIMIT"):
        refused_adapter.search()
    assert refused_calls == []


@pytest.mark.parametrize("source, code", [
    ({"provider": "remoterocketship"}, "SOURCE_PREVIEW_NOT_ENABLED"),
    ({"provider": "remoterocketship", "sandbox_preview": True, "api_key": "secret"},
     "SOURCE_CREDENTIALS_UNSUPPORTED"),
])
def test_registry_fails_closed_without_preview_opt_in_or_with_credentials(source, code):
    with pytest.raises(SourceError, match=code):
        source_adapter(source)


def test_sandbox_rejects_undocumented_response_shapes():
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={"jobs": []}))
    adapter = source_adapter({"provider": "remoterocketship", "sandbox_preview": True},
                             transport=transport)
    with pytest.raises(SourceError, match="SOURCE_INVALID_RESPONSE"):
        adapter.search()


def test_sandbox_rejects_invalid_media_type_before_json_parsing():
    transport = httpx.MockTransport(lambda _request: httpx.Response(
        200, headers={"content-type": "text/html"}, content=b"<html>not JSON</html>"))
    adapter = source_adapter({"provider": "remoterocketship", "sandbox_preview": True},
                             transport=transport)
    with pytest.raises(SourceError, match="SOURCE_PAYLOAD_INVALID"):
        adapter.search()


def test_sandbox_whole_command_deadline_stops_drip_before_retaining_chunk(monkeypatch):
    from services.discovery.sources import remoterocketship

    class Clock:
        now = 0.0

    clock = Clock()
    monkeypatch.setattr(remoterocketship.time, "monotonic", lambda: clock.now)

    class Drip(httpx.SyncByteStream):
        def __iter__(self):
            clock.now = 3.0
            yield b'{"jobOpenings":[]}'

        def close(self):
            pass

    transport = httpx.MockTransport(lambda _request: httpx.Response(
        200, headers={"content-type": "application/json"}, stream=Drip()))
    adapter = source_adapter({"provider": "remoterocketship", "sandbox_preview": True,
                              "request_timeout": 2}, transport=transport)
    with pytest.raises(SourceError, match="SOURCE_TIME_LIMIT"):
        adapter.search()


def test_sandbox_worker_remaining_budget_caps_http_and_body_deadline(monkeypatch):
    from services.discovery.sources import remoterocketship

    class Clock:
        now = 0.0

    clock = Clock()
    monkeypatch.setattr(remoterocketship.time, "monotonic", lambda: clock.now)

    class Drip(httpx.SyncByteStream):
        def __iter__(self):
            clock.now = 0.26
            yield b'{"jobOpenings":[]}'

        def close(self):
            pass

    transport = httpx.MockTransport(lambda _request: httpx.Response(
        200, headers={"content-type": "application/json"}, stream=Drip()))

    def check():
        return None

    check.remaining_seconds = lambda: 0.25
    adapter = source_adapter(
        {"provider": "remoterocketship", "sandbox_preview": True,
         "request_timeout": 10},
        transport=transport,
        check=check,
    )
    with pytest.raises(SourceError, match="SOURCE_TIME_LIMIT"):
        adapter.search()


def test_operator_preview_entrypoint_is_explicit_and_prints_only_safe_fields():
    output = StringIO()

    def handler(request):
        assert str(request.url) == SANDBOX_URL
        assert request.method == "POST"
        assert json.loads(request.content) == {"filters": {}}
        return httpx.Response(200, json=documented_sandbox_response())

    assert run_preview(transport=httpx.MockTransport(handler), environ={}, stdout=output) == 0
    rendered = json.loads(output.getvalue())
    assert rendered == {
        "provider": "Remote Rocketship",
        "scope": "fictional sandbox preview only",
        "count": 1,
        "jobs": [{"title": "Senior Software Engineer", "company": "Acme"}],
    }
    assert "url" not in output.getvalue()
    assert "roleDescription" not in output.getvalue()


def test_cli_requires_explicit_sandbox_verb(monkeypatch):
    monkeypatch.setattr("tools.remoterocketship_preview.run_preview", lambda **_kwargs: 0)
    with pytest.raises(SystemExit) as error:
        main([])
    assert error.value.code == 2
    assert main(["--sandbox-preview"]) == 0


def test_sandbox_tolerates_malformed_optional_location_and_salary_fields():
    # Optional metadata is not interpreted by this sandbox adapter. A provider
    # value in an unexpected shape must not discard the job identity or the
    # adjacent good row, and it may remain an unusable/unknown metadata value.
    payload = documented_sandbox_response()
    payload["jobOpenings"].append({
        "id": 123457,
        "roleTitle": "Staff Engineer",
        "url": "https://company.example/jobs/124",
        "company": {"id": 9988, "name": "Acme"},
        "location": {"city": ["Remote", None]},
        "salary": "not a salary",
    })
    payload["totalCount"] = 2

    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=payload))
    adapter = source_adapter({"provider": "remoterocketship", "sandbox_preview": True},
                             transport=transport)
    batch = adapter.search()

    assert adapter.health() == "SANDBOX_PREVIEW_ONLY"
    assert [item.raw["id"] for item in batch.items] == [123456, 123457]
    assert batch.items[0].company.identity_parts == ("remote_rocketship_sandbox", "9988")
    assert batch.items[1].company.identity_parts == ("remote_rocketship_sandbox", "9988")
    assert batch.items[1].raw["roleTitle"] == "Staff Engineer"
