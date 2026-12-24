"""Canonical numeric IPv6 maintenance reads without widening API admission."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from apps.api.main import create_app
from cli import __main__ as maintenance
from packages.persistence.store import Store

HEALTH = {
    "status": "ok", "check": "liveness", "mode": "LOCAL_FIRST",
    "operation_mode": "FIXTURE", "external_submission_enabled": False,
}


@pytest.fixture
def api(tmp_path):
    store = Store(f"sqlite:///{(tmp_path / 'cli-api.sqlite').as_posix()}")
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    try:
        yield create_app(
            store, "http://127.0.0.1:1", tmp_path,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
    finally:
        store.engine.dispose()


class RecordedASGI(httpx.AsyncBaseTransport):
    def __init__(self, app):
        self.inner = httpx.ASGITransport(app=app)
        self.requests = []
        self.closed = False

    async def handle_async_request(self, request):
        self.requests.append(request)
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        self.closed = True
        await self.inner.aclose()


@pytest.mark.parametrize(("origin", "host"), [
    ("http://127.0.0.1:4321", "127.0.0.1:4321"),
    ("http://[::1]:4321", "localhost:4321"),
])
@pytest.mark.parametrize(("command", "path", "expected"), [
    (["health"], "/health", HEALTH),
    (["source", "list"], "/sources", {"sources": []}),
])
def test_numeric_loopback_readbacks_meet_unchanged_api_host_policy(
    api, origin, host, command, path, expected, monkeypatch, capsys,
):
    options = []
    client_type = httpx.AsyncClient

    def client(**kwargs):
        options.append(kwargs)
        return client_type(**kwargs)

    def unexpected_proxy(*_args, **_kwargs):
        raise AssertionError("Maintenance must not initialize an environment proxy")

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://private-proxy.invalid:9999")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setattr(client_type, "_init_proxy_transport", unexpected_proxy)
    monkeypatch.setattr(maintenance.httpx, "AsyncClient", client)
    # The wall-clock deadline is production policy, exercised by the stalled
    # transport test. Here a cold in-process first request must not race it.
    monkeypatch.setattr(maintenance, "REQUEST_TIMEOUT_SECONDS", 30.0)
    transport = RecordedASGI(api)
    assert maintenance.main(
        ["--base-url", origin, *command], transport=transport,
    ) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == expected
    assert output.err == ""
    assert len(transport.requests) == 1
    request = transport.requests[0]
    # Header compatibility never changes the numeric connection destination.
    assert str(request.url) == origin + path
    assert request.url.host == ("::1" if "[::1]" in origin else "127.0.0.1")
    assert request.headers["host"] == host
    assert request.method == "GET"
    assert "authorization" not in request.headers and "cookie" not in request.headers
    assert options[0]["trust_env"] is False
    assert options[0]["follow_redirects"] is False
    assert options[0]["timeout"].connect == min(1.0, maintenance.REQUEST_TIMEOUT_SECONDS)
    assert options[0]["timeout"].read == maintenance.REQUEST_TIMEOUT_SECONDS
    assert transport.closed


def test_api_host_allowlist_still_rejects_literal_ipv6_host_header(api):
    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api), trust_env=False,
        ) as client:
            return await client.get("http://[::1]:4321/health")

    # Compatibility is local to the CLI's Host header; API admission stays strict.
    assert asyncio.run(request()).status_code == 400


@pytest.mark.parametrize("origin", [
    "http://[0:0:0:0:0:0:0:1]:4321",
    "http://[::01]:4321",
    "http://[::1%25eth0]:4321",
    "http://[::ffff:127.0.0.1]:4321",
    "http://[::]:4321",
    "http://[::2]:4321",
    "http://[2001:db8::1]:4321",
    "http://localhost:4321",
    "http://localhost.:4321",
    "http://[::1]:04321",
    "http://[::1]:0",
    "http://[::1]:65536",
    "http://[::1]",
    "https://[::1]:4321",
    "http://user:private@[::1]:4321",
    "http://[::1]:4321/path",
    "http://[::1]:4321?next=https://private.invalid",
    "http://[::1]:4321#private",
    "http://[::1]:4321\\private",
    "http://[::1]:4321\n",
])
def test_ambiguous_or_nonliteral_ipv6_origin_never_reaches_transport(origin, capsys):
    def unexpected(_request):
        raise AssertionError("Invalid origin must be refused before transport")

    assert maintenance.main(
        ["--base-url", origin, "health"],
        transport=httpx.MockTransport(unexpected),
    ) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "CLI_ORIGIN_INVALID\n"


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_ipv6_readback_never_follows_redirect(status, capsys):
    observed = []

    def response(request):
        observed.append(request)
        return httpx.Response(
            status, headers={"location": "https://private.invalid/secret"},
            content=b"private redirect response",
        )

    assert maintenance.main(
        ["--base-url", "http://[::1]:4321", "health"],
        transport=httpx.MockTransport(response),
    ) == 2
    output = capsys.readouterr()
    assert len(observed) == 1
    assert str(observed[0].url) == "http://[::1]:4321/health"
    assert observed[0].headers["host"] == "localhost:4321"
    assert output.out == ""
    assert output.err == "CLI_REMOTE_UNAVAILABLE\n"


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_ipv6_total_deadline_closes_stalled_transport(phase, monkeypatch, capsys):
    closed = {"transport": False, "stream": False, "headers_cancelled": False}

    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"status":'
            await asyncio.sleep(5)
            yield b'"ok"}'

        async def aclose(self):
            closed["stream"] = True

    class StalledTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            assert request.url.host == "::1"
            assert request.headers["host"] == "localhost:4321"
            if phase == "headers":
                try:
                    await asyncio.sleep(5)
                finally:
                    closed["headers_cancelled"] = True
            return httpx.Response(
                200, headers={"content-type": "application/json"},
                stream=SlowStream(),
            )

        async def aclose(self):
            closed["transport"] = True

    monkeypatch.setattr(maintenance, "REQUEST_TIMEOUT_SECONDS", 0.05)
    started = time.monotonic()
    assert maintenance.main(
        ["--base-url", "http://[::1]:4321", "health"],
        transport=StalledTransport(),
    ) == 2
    elapsed = time.monotonic() - started
    output = capsys.readouterr()
    assert elapsed < 4.0  # The synthetic stall would otherwise last five seconds.
    assert closed["transport"]
    assert closed["headers_cancelled"] if phase == "headers" else closed["stream"]
    assert output.out == ""
    assert output.err == "CLI_REMOTE_UNAVAILABLE\n"


@pytest.mark.parametrize("streamed", [False, True])
def test_ipv6_response_budget_still_fails_closed(streamed, monkeypatch, capsys):
    observed = []

    class OversizedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b" " * 60
            yield b" " * 60

    class OversizedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            observed.append(request)
            if streamed:
                return httpx.Response(
                    200, headers={"content-type": "application/json"},
                    stream=OversizedStream(),
                )
            return httpx.Response(200, content=b" " * 120,
                                  headers={"content-type": "application/json"})

    monkeypatch.setattr(maintenance, "MAX_RESPONSE_BYTES", 100)
    assert maintenance.main(
        ["--base-url", "http://[::1]:4321", "health"],
        transport=OversizedTransport(),
    ) == 2
    output = capsys.readouterr()
    assert len(observed) == 1
    assert observed[0].url.host == "::1"
    assert output.out == ""
    assert output.err == "CLI_RESPONSE_TOO_LARGE\n"
