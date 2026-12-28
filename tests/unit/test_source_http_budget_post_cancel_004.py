"""MJ-REQ-004: worker HTTP budgets and post-cancellation recovery."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources import http_client
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.errors import SourceError
from services.discovery.sources.http_client import RequestPolicy, SourceHttpClient
from services.discovery.sources.remotive import Remotive
from workers.operations import OperationCancelled, OperationTimedOut


class PendingWatcher:
    """Keep the synthetic watcher out of the deterministic transport-race tests."""

    def __init__(self, **_kwargs):
        pass

    def start(self):
        pass

    def is_alive(self):
        return False


def pending_watchers():
    return SimpleNamespace(
        Event=http_client.threading.Event,
        Lock=http_client.threading.Lock,
        BoundedSemaphore=http_client.threading.BoundedSemaphore,
        local=http_client.threading.local,
        Thread=PendingWatcher,
    )


class StalledBody(httpx.SyncByteStream):
    """Yield one blocked JSON fragment until cancellation closes the response."""

    def __init__(self, started, release, payload=b'{"jobs": []}'):
        self.started = started
        self.release = release
        self.payload = payload

    def __iter__(self):
        self.started.set()
        self.release.wait(10)
        yield self.payload

    def close(self):
        self.release.set()


@pytest.fixture
def source_store(tmp_path: Path):
    store = Store(f"sqlite:///{(tmp_path / 'budget-post-cancel.db').as_posix()}")
    store.migrate()
    store.save_profile({
        "id": "fixture",
        "name": "Synthetic profile",
        "email": "synthetic@example.invalid",
        "answers": [],
        "facts": [],
    })
    try:
        yield store
    finally:
        store.engine.dispose()


RAW_GREENHOUSE_JOB = {
    "id": 1234,
    "internal_job_id": 5678,
    "title": "Python Engineer",
    "location": {"name": "Remote - United States"},
    "content": "Build services with Python and SQL.",
    "updated_at": "2026-09-29T12:00:00Z",
    "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1234",
    "company_name": "Example Public Employer",
}


@pytest.mark.parametrize("method", ["get_json", "get_bytes", "get_bytes_with_content_type"])
@pytest.mark.parametrize("stopped", [False, True])
def test_exhausted_non_late_worker_budget_never_dispatches(method, stopped):
    requests = []
    stop = OperationTimedOut("OPERATION_TIMEOUT")

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    def check():
        if stopped:
            raise stop

    check.remaining_seconds = lambda: 0.0
    client = SourceHttpClient(
        transport=httpx.MockTransport(handler), check=check,
        request_timeout=2, rate_limit=600,
    )
    with pytest.raises((SourceError, OperationTimedOut)) as raised:
        getattr(client, method)("https://example.invalid/jobs")

    if stopped:
        assert raised.value is stop
    else:
        assert raised.value.code == "SOURCE_TIME_LIMIT"
    assert requests == []


@pytest.mark.parametrize(
    "error_type", [httpx.ConnectError, httpx.ConnectTimeout],
)
def test_non_late_raw_policy_late_failure_uses_worker_budget(error_type):
    clock = [100.0]
    failures = []

    def handler(request):
        clock[0] = 100.04
        failure = error_type("synthetic late transport failure", request=request)
        failures.append(failure)
        raise failure

    def check():
        return None

    check.remaining_seconds = lambda: max(0.0, 100.04 - clock[0])
    client = SourceHttpClient(
        transport=httpx.MockTransport(handler), check=check,
        request_timeout=2, rate_limit=600,
        policy=RequestPolicy(
            raw_transport_errors=True,
            budget_exhausted_error=lambda: OperationTimedOut("OPERATION_TIMEOUT"),
        ),
    )
    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(OperationTimedOut) as raised:
            client.get_json("https://example.invalid/jobs")

    assert str(raised.value) == "OPERATION_TIMEOUT"
    assert raised.value.__cause__ is failures[0]


@pytest.mark.parametrize(
    "error_type", [httpx.ConnectError, httpx.ConnectTimeout],
)
def test_non_late_raw_policy_early_provider_failure_keeps_identity(error_type):
    clock = [100.0]
    failures = []

    def handler(request):
        failure = error_type("synthetic early transport failure", request=request)
        failures.append(failure)
        raise failure

    def check():
        return None

    check.remaining_seconds = lambda: 10.0
    client = SourceHttpClient(
        transport=httpx.MockTransport(handler), check=check,
        request_timeout=2, rate_limit=600,
        policy=RequestPolicy(raw_transport_errors=True),
    )
    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client, "threading", pending_watchers()):
        with pytest.raises(error_type) as raised:
            client.get_json("https://example.invalid/jobs")

    assert raised.value is failures[0]


def test_remotive_recaps_worker_budget_after_slow_client_setup():
    clock = [100.0]
    observed = []
    real_client = httpx.Client

    def check():
        return None

    check.remaining_seconds = lambda: max(0.0, 101.0 - clock[0])

    def handler(request):
        observed.append((clock[0], dict(request.extensions["timeout"])))
        return httpx.Response(200, json={"jobs": []})

    def delayed_client(*args, **kwargs):
        client = real_client(*args, **kwargs)
        clock[0] += 0.02
        return client

    adapter = Remotive(
        transport=httpx.MockTransport(handler), check=check,
        request_timeout=10, rate_limit=600,
    )
    with patch.object(http_client, "time",
                      SimpleNamespace(monotonic=lambda: clock[0], sleep=Mock())), \
            patch.object(http_client.httpx, "Client", side_effect=delayed_client):
        batch = adapter.search()

    assert batch.items == ()
    assert adapter.health() == "HEALTHY"
    assert len(observed) == 1
    dispatched_at, timeouts = observed[0]
    for kind in ("connect", "read", "write", "pool"):
        assert timeouts[kind] == pytest.approx(101.0 - dispatched_at)
    assert timeouts["read"] < 1.0


def test_remotive_exhausted_worker_budget_never_dispatches():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"jobs": []})

    def check():
        return None

    check.remaining_seconds = lambda: 0.0
    adapter = Remotive(
        transport=httpx.MockTransport(handler), check=check,
        request_timeout=2, rate_limit=600,
    )
    with pytest.raises(SourceError) as raised:
        adapter.search()

    assert raised.value.code == "SOURCE_TIME_LIMIT"
    assert requests == []
    assert adapter.health() == "SOURCE_TIME_LIMIT"


def test_pooled_client_recovers_after_cancellation_during_body_read():
    started = threading.Event()
    release = threading.Event()
    cancelled = [False]
    stop = OperationCancelled("synthetic pooled cancel")
    requests = []

    def check():
        if cancelled[0]:
            raise stop
        return None

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, stream=StalledBody(started, release))
        return httpx.Response(200, json={"ok": True})

    client = SourceHttpClient(
        transport=httpx.MockTransport(handler), check=check,
        request_timeout=2, rate_limit=600, pool=True,
        policy=RequestPolicy(pool_injected_transport=True),
    )
    errors = []

    def first_request():
        try:
            client.get_json("https://example.invalid/jobs", poll_interval=0.01)
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=first_request)
    thread.start()
    try:
        assert started.wait(5)
        cancelled[0] = True
        thread.join(5)
    finally:
        release.set()
        cancelled[0] = False

    assert not thread.is_alive()
    assert errors == [stop]
    assert len(requests) == 1
    assert not client.is_closed

    assert client.get_json("https://example.invalid/jobs", poll_interval=0.01) == {"ok": True}
    assert len(requests) == 2
    client.close()


def test_client_recovers_after_cancellation_during_rate_admission():
    clock = [0.0]
    cancelled = [False]
    fired = [False]
    requests = []
    stop = OperationCancelled("synthetic rate admission cancel")

    def check():
        if cancelled[0]:
            raise stop
        return None

    def sleep(seconds):
        clock[0] += seconds
        if not fired[0]:
            fired[0] = True
            cancelled[0] = True

    def handler(request):
        requests.append(clock[0])
        return httpx.Response(200, json={"ok": True})

    client = SourceHttpClient(
        transport=None, check=check, request_timeout=2, rate_limit=600,
    )
    client._last_request = 0.0
    fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
    with patch.object(http_client, "time", fake_time), \
            patch.object(http_client, "SourceTransport",
                         side_effect=lambda _check: httpx.MockTransport(handler)):
        with pytest.raises(OperationCancelled) as raised:
            client.get_json("https://example.invalid/jobs")
        assert raised.value is stop
        assert requests == []
        cancelled[0] = False
        result = client.get_json("https://example.invalid/jobs")

    assert result == {"ok": True}
    assert requests == [pytest.approx(0.2)]


def test_remotive_pooled_client_recovers_after_body_cancellation():
    started = threading.Event()
    release = threading.Event()
    cancelled = [False]
    stop = OperationCancelled("synthetic remotive cancel")
    requests = []

    def check():
        if cancelled[0]:
            raise stop
        return None

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                200, headers={"content-type": "application/json"},
                stream=StalledBody(started, release),
            )
        return httpx.Response(200, json={"jobs": []})

    adapter = Remotive(
        transport=None, check=check, request_timeout=2, rate_limit=600,
    )
    errors = []

    def first_search():
        try:
            adapter.search()
        except BaseException as error:
            errors.append(error)

    with patch.object(http_client, "SourceTransport",
                      side_effect=lambda _check: httpx.MockTransport(handler)):
        thread = threading.Thread(target=first_search)
        thread.start()
        try:
            assert started.wait(5)
            cancelled[0] = True
            thread.join(5)
        finally:
            release.set()
            cancelled[0] = False
        assert not thread.is_alive()
        assert errors == [stop]
        assert len(requests) == 1
        second = adapter.search()
        adapter.close()

    assert second.items == ()
    assert len(requests) == 2
    assert adapter.health() == "HEALTHY"


def test_greenhouse_cancellation_restores_failure_state_then_next_collection_succeeds(
        source_store):
    store = source_store
    source_id = configure_source(
        store, "example", provider="greenhouse", request_timeout=2,
        rate_limit=600, jitter_seconds=0,
    )
    prior_attempt = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    prior_backoff = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with store.engine.begin() as connection:
        connection.execute(update(m.job_sources).where(
            m.job_sources.c.id == source_id,
        ).values(
            health_status="FAILED", consecutive_failures=2,
            last_error="NETWORK_ERROR", backoff_until=prior_backoff,
            last_attempt=prior_attempt,
        ))

    started = threading.Event()
    release = threading.Event()
    cancelled = [False]
    stop = OperationCancelled("synthetic greenhouse cancel")
    stage = [1]

    def check():
        if cancelled[0]:
            raise stop
        return None

    def handler(request):
        if stage[0] == 1:
            if request.url.path.endswith("/jobs"):
                return httpx.Response(
                    200, headers={"content-type": "application/json"},
                    stream=StalledBody(started, release),
                )
            return httpx.Response(200, json={"name": "Example Public Employer"})
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, json={"jobs": [RAW_GREENHOUSE_JOB]})
        return httpx.Response(200, json={"name": "Example Public Employer"})

    errors = []

    def first_collection():
        try:
            collect_source(
                store, source_id, "fixture",
                check=check, transport=httpx.MockTransport(handler),
            )
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=first_collection)
    thread.start()
    try:
        assert started.wait(5)
        cancelled[0] = True
        thread.join(10)
    finally:
        release.set()
        cancelled[0] = False

    assert not thread.is_alive()
    assert errors == [stop]
    with store.engine.connect() as connection:
        source = dict(connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id,
        )).mappings().one())
        observations = list(connection.execute(
            select(m.source_quality_observations).where(
                m.source_quality_observations.c.configured_source_id == source_id,
            )
        ).mappings())
        jobs = list(connection.execute(select(m.jobs.c.id)).mappings())
    assert source["health_status"] == "FAILED"
    assert source["consecutive_failures"] == 2
    assert source["last_error"] == "NETWORK_ERROR"
    assert source["backoff_until"] == prior_backoff
    assert source["last_attempt"] == prior_attempt
    assert observations == []
    assert jobs == []

    stage[0] = 2
    result = collect_source(
        store, source_id, "fixture",
        check=check, transport=httpx.MockTransport(handler),
    )
    assert result["jobs_seen"] == 1
    with store.engine.connect() as connection:
        source = dict(connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id,
        )).mappings().one())
        observations = list(connection.execute(
            select(m.source_quality_observations).where(
                m.source_quality_observations.c.configured_source_id == source_id,
            )
        ).mappings())
        jobs = list(connection.execute(select(m.jobs.c.id)).mappings())
    assert source["health_status"] == "HEALTHY"
    assert source["consecutive_failures"] == 0
    assert source["last_error"] is None
    assert source["backoff_until"] is None
    assert len(observations) == 1
    assert observations[0]["succeeded"] is True
    assert len(jobs) == 1


def test_lever_pooled_collection_recovers_after_body_cancellation(source_store):
    store = source_store
    source_id = configure_source(
        store, "global:synthetic", provider="lever", request_timeout=2,
        rate_limit=600, jitter_seconds=0,
    )
    started = threading.Event()
    release = threading.Event()
    cancelled = [False]
    stop = OperationCancelled("synthetic lever cancel")
    stage = [1]
    requests = []

    def check():
        if cancelled[0]:
            raise stop
        return None

    def handler(request):
        requests.append(request)
        if stage[0] == 1:
            return httpx.Response(
                200, headers={"content-type": "application/json"},
                stream=StalledBody(started, release, b"[]"),
            )
        return httpx.Response(200, json=[])

    errors = []

    def first_collection():
        try:
            collect_source(
                store, source_id, "fixture",
                check=check, transport=httpx.MockTransport(handler),
            )
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=first_collection)
    thread.start()
    try:
        assert started.wait(5)
        cancelled[0] = True
        thread.join(10)
    finally:
        release.set()
        cancelled[0] = False

    assert not thread.is_alive()
    assert errors == [stop]
    assert len(requests) == 1
    with store.engine.connect() as connection:
        source = dict(connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id,
        )).mappings().one())
        observations = list(connection.execute(
            select(m.source_quality_observations).where(
                m.source_quality_observations.c.configured_source_id == source_id,
            )
        ).mappings())
    assert source["health_status"] == "NOT_CHECKED"
    assert source["consecutive_failures"] == 0
    assert source["last_error"] is None
    assert source["backoff_until"] is None
    assert observations == []

    stage[0] = 2
    result = collect_source(
        store, source_id, "fixture",
        check=check, transport=httpx.MockTransport(handler),
    )
    assert result["jobs_seen"] == 0
    with store.engine.connect() as connection:
        source = dict(connection.execute(select(m.job_sources).where(
            m.job_sources.c.id == source_id,
        )).mappings().one())
        observations = list(connection.execute(
            select(m.source_quality_observations).where(
                m.source_quality_observations.c.configured_source_id == source_id,
            )
        ).mappings())
    assert source["health_status"] == "HEALTHY"
    assert source["consecutive_failures"] == 0
    assert source["last_error"] is None
    assert source["backoff_until"] is None
    assert len(observations) == 1
    assert observations[0]["succeeded"] is True
