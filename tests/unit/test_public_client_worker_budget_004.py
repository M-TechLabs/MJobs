"""MJ-REQ-004: public-client caller worker budgets and bounded dispatch."""
import socket
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from services.company_discovery import public_client
from services.company_discovery.public_client import PublicCompanyClient, PublicFetchError
from services.discovery.sources import http_client
from services.discovery.sources.errors import SourceError
from services.discovery.sources.testedrecruits import TestedRecruits
from workers.operations import OperationTimedOut


class _PendingWatcher:
    def __init__(self, **_kwargs):
        pass

    def start(self):
        pass

    def is_alive(self):
        return False


def _pending_watchers():
    return SimpleNamespace(
        Event=http_client.threading.Event,
        Lock=http_client.threading.Lock,
        BoundedSemaphore=http_client.threading.BoundedSemaphore,
        local=http_client.threading.local,
        Thread=_PendingWatcher,
    )


def _fake_wire_factories(timeouts):
    class FakeSocket:
        def settimeout(self, value):
            timeouts.append(value)

        def connect(self, _address):
            pass

        def shutdown(self, _how):
            pass

        def close(self):
            pass

    class FakeTLS:
        def settimeout(self, value):
            timeouts.append(value)

        def do_handshake(self):
            pass

        def sendall(self, _wire):
            pass

        def shutdown(self, _how):
            pass

        def close(self):
            pass

    class FakeContext:
        minimum_version = None

        def wrap_socket(self, _sock, **_kwargs):
            return FakeTLS()

    class FakeResponse:
        status = 200

        def __init__(self, *_args, **_kwargs):
            self._chunks = iter([b"<html>public page</html>", b""])

        def begin(self):
            pass

        def getheaders(self):
            return [
                ("content-length", "24"),
                ("content-type", "text/html"),
            ]

        def read(self, _size):
            return next(self._chunks, b"")

        def close(self):
            pass

    return FakeSocket, FakeContext, FakeResponse


def test_public_company_client_exhausted_worker_budget_never_dispatches(monkeypatch):
    events = []

    def check():
        return None

    check.remaining_seconds = lambda: 0.0
    client = PublicCompanyClient("https://example.test/jobs", check=check)
    try:
        monkeypatch.setattr(client, "_wait", lambda *_args, **_kwargs: events.append("wait"))
        monkeypatch.setattr(client, "_resolve", lambda *_args, **_kwargs: events.append("resolve"))
        monkeypatch.setattr(
            public_client.socket, "socket",
            lambda *_args, **_kwargs: events.append("socket"),
        )
        with pytest.raises(PublicFetchError) as raised:
            client.get(client.website)
    finally:
        client.close()

    assert raised.value.code == "FETCH_DEADLINE"
    assert events == []


def test_public_company_client_preserves_worker_stop_identity(monkeypatch):
    stop = OperationTimedOut("OPERATION_TIMEOUT")
    events = []

    def check():
        return None

    def remaining_seconds():
        raise stop

    check.remaining_seconds = remaining_seconds
    client = PublicCompanyClient("https://example.test/jobs", check=check)
    try:
        monkeypatch.setattr(client, "_wait", lambda *_args, **_kwargs: events.append("wait"))
        monkeypatch.setattr(client, "_resolve", lambda *_args, **_kwargs: events.append("resolve"))
        with pytest.raises(OperationTimedOut) as raised:
            client.get(client.website)
    finally:
        client.close()

    assert raised.value is stop
    assert events == []


def test_public_company_client_caps_request_timeout_by_worker_budget(monkeypatch):
    timeouts = []
    fake_socket, fake_context, fake_response = _fake_wire_factories(timeouts)
    socket_instances = []

    def make_socket(*_args, **_kwargs):
        instance = fake_socket()
        socket_instances.append(instance)
        return instance

    def check():
        return None

    check.remaining_seconds = lambda: 4.0
    client = PublicCompanyClient("https://example.test/jobs", check=check, total_timeout=30)
    monkeypatch.setattr(client, "_wait", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(client, "_load_robots", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(client, "_resolve", lambda *_args, **_kwargs: [
        (socket.AF_INET, ("8.8.8.8", 443)),
    ])
    try:
        with patch.object(public_client.socket, "socket", side_effect=make_socket), \
                patch.object(public_client.ssl, "create_default_context", return_value=fake_context()), \
                patch.object(public_client.http.client, "HTTPResponse", fake_response):
            response = client.get(client.website)
    finally:
        client.close()

    assert response.status_code == 200
    assert response.content == b"<html>public page</html>"
    assert socket_instances
    assert timeouts
    assert all(3.0 < value <= 4.0 for value in timeouts), timeouts


def test_public_company_client_recaps_worker_budget_after_slow_client_setup(monkeypatch):
    clock = [100.0]
    events = []
    fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _seconds: None)
    real_client = http_client.httpx.Client

    def delayed_client(*args, **kwargs):
        client = real_client(*args, **kwargs)
        clock[0] = 101.01
        return client

    def check():
        return None

    check.remaining_seconds = lambda: max(0.0, 101.0 - clock[0])
    client = PublicCompanyClient("https://example.test/jobs", check=check, total_timeout=30)
    try:
        monkeypatch.setattr(client, "_wait", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(client, "_load_robots", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(client, "_resolve", lambda *_args, **_kwargs: events.append("resolve"))
        with patch.object(public_client, "time", fake_time), \
                patch.object(http_client, "time", fake_time), \
                patch.object(http_client, "threading", _pending_watchers()), \
                patch.object(http_client.httpx, "Client", side_effect=delayed_client):
            with pytest.raises(PublicFetchError) as raised:
                client.get(client.website)
    finally:
        client.close()

    assert raised.value.code == "FETCH_DEADLINE"
    assert events == []


def test_testedrecruits_production_path_honors_exhausted_worker_budget(monkeypatch):
    events = []

    def check():
        return None

    check.remaining_seconds = lambda: 0.0
    monkeypatch.setattr(
        "services.company_discovery.public_client.PublicCompanyClient._resolve",
        lambda *_args, **_kwargs: events.append("resolve") or [
            (socket.AF_INET, ("8.8.8.8", 443)),
        ],
    )
    monkeypatch.setattr(
        public_client.socket, "socket",
        lambda *_args, **_kwargs: events.append("socket"),
    )
    adapter = TestedRecruits("7/acme-company", check=check)
    with pytest.raises(SourceError) as raised:
        adapter.search()

    assert raised.value.code == "FETCH_DEADLINE"
    assert events == []
