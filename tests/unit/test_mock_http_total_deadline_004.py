"""The fixture HTTP budget covers body reads and every redirect, without a worker."""
import time
from unittest.mock import patch

import httpx
import pytest

from services.discovery import pipeline
from workers.operations import OperationCancelled


@pytest.mark.parametrize('redirect', [False, True])
def test_total_budget_expires_without_worker_budget(redirect):
    clock = [100.0]
    calls = []

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(20):
                clock[0] += 3
                yield b'x' * 65536

    def handle(request):
        calls.append(request.url)
        if redirect:
            clock[0] += 6
            return httpx.Response(302, headers={'location': '/next'})
        return httpx.Response(200, stream=Body())

    with patch.object(
            pipeline, 'SourceTransport', return_value=httpx.MockTransport(handle)):
        client = pipeline.MockClient('http://127.0.0.1:8090')
    try:
        with patch('time.monotonic', side_effect=lambda: clock[0]):
            with pytest.raises(httpx.TimeoutException):
                client.get('http://127.0.0.1:8090/jobs')
        assert clock[0] <= 112
        assert len(calls) == (2 if redirect else 1)
    finally:
        client.close()


def test_worker_stop_keeps_identity_before_fixture_deadline():
    stop = OperationCancelled()
    def check():
        raise stop
    client = pipeline.MockClient('http://127.0.0.1:8090', check=check)
    try:
        with pytest.raises(OperationCancelled) as raised:
            client.get('http://127.0.0.1:8090/jobs')
        assert raised.value is stop
    finally:
        client.close()


def test_loopback_slow_body_stops_without_worker_and_releases_helpers():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    stop = threading.Event()
    headers = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header('Content-Length', '10000')
            self.end_headers()
            headers.set()
            try:
                for _ in range(10000):
                    self.wfile.write(b'x')
                    self.wfile.flush()
                    if stop.wait(.01):
                        break
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    origin = f'http://127.0.0.1:{server.server_port}'
    client = pipeline.MockClient(origin)
    started = time.monotonic()
    try:
        with patch.object(pipeline, 'MOCK_REQUEST_TIMEOUT', .4):
            with pytest.raises(httpx.TimeoutException):
                client.get(origin + '/jobs')
        assert headers.is_set()
        assert time.monotonic() - started < 3
        assert not hasattr(client._request_state, 'check')
    finally:
        stop.set()
        client.close()
        server.shutdown()
        server.server_close()
        serving.join(timeout=2)
    assert not any(t.name == 'mjobs-fixture-discovery-cancellation' and t.is_alive()
                   for t in threading.enumerate())


def test_fast_request_and_next_request_get_independent_budgets():
    clock = [100.0]
    def handle(request):
        clock[0] += 6
        return httpx.Response(200, json={'ok': True})
    with patch.object(pipeline, 'SourceTransport', return_value=httpx.MockTransport(handle)):
        client = pipeline.MockClient('http://127.0.0.1:8090')
    try:
        with patch('time.monotonic', side_effect=lambda: clock[0]):
            assert client.get(client.origin + '/one').json() == {'ok': True}
            assert client.get(client.origin + '/two').json() == {'ok': True}
        assert not hasattr(client._request_state, 'check')
    finally:
        client.close()


@pytest.mark.parametrize("status", [200, 500])
def test_late_headers_cannot_publish_success_or_replace_timeout(status):
    clock = [100.0]
    def handle(request):
        clock[0] += 11
        return httpx.Response(status, json={"ok": True})
    with patch.object(pipeline, "SourceTransport", return_value=httpx.MockTransport(handle)):
        client = pipeline.MockClient("http://127.0.0.1:8090")
    try:
        with patch("time.monotonic", side_effect=lambda: clock[0]):
            with pytest.raises(httpx.TimeoutException):
                client.get(client.origin + "/jobs")
    finally:
        client.close()
