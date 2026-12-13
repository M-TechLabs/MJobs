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
