"""The browser-only adapter must not change unrelated server entry points."""
import asyncio
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from tests.browser import conftest as transport
from fixtures.browser_ports import run_owned_browser_server


def test_fixture_adapter_only_selects_owned_loopback_worker_thread():
    original = Mock(return_value="original")
    server = uvicorn.Server(uvicorn.Config(FastAPI(), loop="auto"))
    run = transport.browser_fixture_run(original)
    with socket.socket() as bound, socket.socket() as unbound:
        bound.bind(("127.0.0.1", 0))
        with patch.object(transport, "run_owned_browser_server", return_value="selector") as selected:
            assert run(server, [bound]) == "original"  # main thread
            with ThreadPoolExecutor(max_workers=1) as worker:
                assert worker.submit(run, server, [bound]).result() == "selector"
                for sockets in (None, [], [unbound], [bound, unbound]):
                    assert worker.submit(run, server, sockets).result() == "original"
                server.config.loop = "asyncio"
                assert worker.submit(run, server, [bound]).result() == "original"
                server.config.loop = "auto"
                server.config.workers = 2
                assert worker.submit(run, server, [bound]).result() == "original"
            selected.assert_called_once_with(server, sockets=[bound])
            assert original.call_count == 7


def test_fixture_adapter_accepts_only_loopback_tcp_sockets():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        assert transport.is_owned_fixture_socket(sock)
    assert not transport.is_owned_fixture_socket(sock)

    class NonLoopbackSocket(socket.socket):
        def getsockname(self):
            return ("192.0.2.1", 12345)

    with NonLoopbackSocket() as non_loopback:
        assert not transport.is_owned_fixture_socket(non_loopback)

    with socket.socket(type=socket.SOCK_DGRAM) as datagram:
        datagram.bind(("127.0.0.1", 0))
        assert not transport.is_owned_fixture_socket(datagram)


def test_fixture_adapter_disconnect_cancels_response_and_stops_real_server():
    app = FastAPI()
    disconnected = threading.Event()

    @app.get("/loop")
    async def loop():
        return {"selector": isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop)}

    @app.get("/stream")
    async def stream():
        async def chunks():
            try:
                yield b"first chunk"
                await asyncio.sleep(60)
            finally:
                disconnected.set()
        return StreamingResponse(chunks())

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, loop="auto", log_level="error"))
        run = transport.browser_fixture_run(uvicorn.Server.run)
        thread = threading.Thread(target=run, args=(server,), kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(.02)
            with httpx.Client(trust_env=False, timeout=5) as client:
                assert client.get(origin + "/loop").json() == {"selector": True}
                with client.stream("GET", origin + "/stream") as response:
                    assert next(response.iter_bytes()) == b"first chunk"
                assert disconnected.wait(5), "Canceled response did not release its generator"
        finally:
            server.should_exit = True
            thread.join(timeout=5)
        assert not thread.is_alive(), "Owned API fixture did not stop"


def test_owned_browser_fixture_bounds_graceful_shutdown_with_active_request():
    app = FastAPI()
    request_started = threading.Event()
    request_cancelled = threading.Event()

    @app.get("/held")
    async def held():
        request_started.set()
        try:
            await asyncio.sleep(60)
        finally:
            request_cancelled.set()
        return {"ok": True}

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, loop="auto", log_level="error"))
        thread = threading.Thread(
            target=run_owned_browser_server,
            args=(server,),
            kwargs={"sockets": [sock]},
            daemon=True,
        )
        thread.start()
        client = None
        request_thread = None
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(.02)
            client = httpx.Client(trust_env=False, timeout=None)

            def send_held_request():
                try:
                    client.get(origin + "/held")
                except Exception:
                    pass

            request_thread = threading.Thread(target=send_held_request, daemon=True)
            request_thread.start()
            assert request_started.wait(5), "Synthetic request did not reach the fixture server"
            assert server.config.timeout_graceful_shutdown is not None
            server.should_exit = True
            thread.join(timeout=8)
            assert not thread.is_alive(), (
                "Unbounded graceful shutdown left the owned browser fixture thread alive past the join deadline"
            )
            assert request_cancelled.is_set(), "Bounded shutdown did not cancel the active synthetic request"
        finally:
            server.force_exit = True
            server.should_exit = True
            if client is not None:
                client.close()
            thread.join(timeout=5)
            if request_thread is not None:
                request_thread.join(timeout=1)
        assert not thread.is_alive(), "Fixture server did not stop"
