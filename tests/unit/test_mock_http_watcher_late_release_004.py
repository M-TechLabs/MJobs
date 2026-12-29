"""MJ-REQ-004: a late fixture watcher cannot close a shared MockClient."""
import threading
import time
from unittest.mock import patch

import httpx

from services.discovery import pipeline
from workers.operations import OperationCancelled


def test_blocked_watcher_cannot_close_shared_fixture_client_after_completion():
    entered = threading.Event()
    release = threading.Event()
    raised = threading.Event()

    def check():
        if threading.current_thread().name == "mjobs-fixture-discovery-cancellation":
            entered.set()
            release.wait(5)
            raised.set()
            raise OperationCancelled("synthetic late cancellation")

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            entered.wait(2)
            yield b'{"ok": true}'

    def handle(request):
        if request.url.path == "/jobs":
            return httpx.Response(
                200, stream=Body(), headers={"content-type": "application/json"},
            )
        return httpx.Response(200, json={"ok": True})

    with patch.object(
            pipeline, "SourceTransport", return_value=httpx.MockTransport(handle)):
        client = pipeline.MockClient("http://127.0.0.1:8090", check=check)
    try:
        started = time.monotonic()
        response = client.get(client.origin + "/jobs")
        elapsed = time.monotonic() - started
        assert response.status_code == 200
        assert elapsed < 0.5
        release.set()
        assert raised.wait(2)
        for _ in range(100):
            if not any(
                    thread.name == "mjobs-fixture-discovery-cancellation"
                    and thread.is_alive()
                    for thread in threading.enumerate()):
                break
            time.sleep(0.01)
        assert client.get(client.origin + "/next").json() == {"ok": True}
    finally:
        release.set()
        client.close()
