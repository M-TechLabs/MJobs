"""Dedicated synthetic differential controls for YubHub shared HTTP reuse."""
import socket

import httpx
import pytest

from services.discovery.sources.errors import SourceError
from services.discovery.sources.yubhub import API_URL, YubHub


@pytest.fixture(autouse=True)
def deny_real_network(monkeypatch):
    attempts = []

    def denied(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("real socket and DNS access is forbidden")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    yield
    assert attempts == []


def test_listing_and_detail_use_exact_synthetic_api_requests():
    row = {
        "id": "job_fixture-1", "title": "Backend Engineer", "company": "Fixture Co",
        "source_url": "https://careers.fixture.example/jobs/1", "location": "Remote",
        "work_arrangement": "remote",
    }
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/search":
            return httpx.Response(200, json={"data": {"jobs": [row]}})
        return httpx.Response(200, json={"data": {"job": {
            "id": row["id"], "title": row["title"], "company": row["company"],
            "source_url": row["source_url"], "description": "fixture detail",
        }}})

    batch = YubHub(transport=httpx.MockTransport(respond)).search()
    assert [str(request.url) for request in requests] == [
        API_URL, "https://api.yubhub.co/stats/job/job_fixture-1",
    ]
    assert all(request.method == "GET" and request.url.host == "api.yubhub.co" for request in requests)
    assert batch.items[0].raw["yubhub_detail"]["description"] == "fixture detail"


def test_cancelled_request_releases_slot_without_retry():
    requests = []
    cancelled = [False]

    def check():
        if cancelled[0]:
            raise RuntimeError("synthetic cancellation")

    def respond(request):
        requests.append(request)
        cancelled[0] = True
        raise httpx.ReadTimeout("private fixture detail")

    adapter = YubHub(transport=httpx.MockTransport(respond), check=check)
    with pytest.raises(RuntimeError, match="synthetic cancellation"):
        adapter.search()
    assert len(requests) == 1
    assert adapter.health() == "NOT_CHECKED"
    adapter.check = lambda: None
    adapter.transport = httpx.MockTransport(lambda _request: httpx.Response(
        200, json={"data": {"jobs": []}}))
    assert adapter.search().items == ()


def test_expired_budget_has_zero_requests_and_releases_slot():
    class Check:
        def __call__(self):
            pass

        def remaining_seconds(self):
            return 0

    requests = []
    adapter = YubHub(transport=httpx.MockTransport(
        lambda request: requests.append(request) or httpx.Response(
            200, json={"data": {"jobs": []}})), check=Check())
    with pytest.raises(SourceError, match="^SOURCE_TIME_LIMIT$"):
        adapter.search()
    assert requests == []
    assert adapter._request_slots.acquire(blocking=False)
    adapter._request_slots.release()
