"""Cancellation closes a stalled request, rather than waiting for its read timeout."""
import socket
import ssl
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from services.ai.providers import AIProviderError, AzureOpenAIProvider, OpenAIProvider
from services.ai.providers.local_endpoint import LocalEndpointProvider
from services.ai.providers.openai_compatible import OpenAICompatibleProvider
from tests.unit.test_ai_tls_handshake import tls_contexts


class RemoteProviderCancellationTests(unittest.TestCase):
    def test_deadline_exits_stalled_read_while_request_thread_observer_is_blocked(self):
        import time

        started, closed, finish = (threading.Event() for _ in range(3))
        observer_release = threading.Event()
        observer_entered = threading.Event()

        class BlockingObserver:
            def is_set(self):
                frame = sys._getframe(1)
                while frame is not None:
                    if (frame.f_code.co_name == "read"
                            and frame.f_globals.get("__name__") == "services.ai.providers.transport"):
                        observer_entered.set()
                        observer_release.wait()
                        break
                    frame = frame.f_back
                return False

        observer = BlockingObserver()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self, started=started, closed=closed, finish=finish):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", "1000")
                self.end_headers()
                self.wfile.flush()
                started.set()
                self.connection.settimeout(.1)
                while not finish.is_set():
                    try:
                        if self.connection.recv(1) == b"":
                            closed.set()
                            return
                    except TimeoutError:
                        continue
                    except (ConnectionResetError, BrokenPipeError,
                            ConnectionAbortedError):
                        closed.set()
                        return

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        provider = OpenAICompatibleProvider(base_url=f"http://127.0.0.1:{server.server_port}",
                                            api_key="synthetic-key")
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                work = pool.submit(provider.generate, task="test", model="fixture", prompt="synthetic",
                                   timeout_seconds=2, cancellation_event=observer)
                try:
                    # Keep setup and observation bounds well clear of CI
                    # scheduling jitter; the 2 s deadline still proves prompt
                    # request interruption against the real loopback stall.
                    self.assertTrue(started.wait(10), "Loopback response body never started")
                    wait_started = time.monotonic()
                    self.assertTrue(closed.wait(10), "Deadline did not close the stalled peer")
                    with self.assertRaises(AIProviderError) as error:
                        work.result(timeout=15)
                    self.assertLess(time.monotonic() - wait_started, 10,
                                    "Deadline request exit exceeded bounded wait")
                    self.assertEqual(error.exception.code, "AI_PROVIDER_TIMEOUT")
                    self.assertFalse(observer_entered.is_set(), "Read loop synchronously invoked the observer")
                finally:
                    observer_release.set()
                    finish.set()
        finally:
            observer_release.set()
            finish.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_stalled_tls_body_deadline_read_timeout_and_cancellation_close_peer(self):
        with tls_contexts() as (server_context, client_context):
            for mode in ("deadline", "read-timeout", "cancel"):
                with self.subTest(mode=mode):
                    started, closed, finish = (threading.Event() for _ in range(3))

                    class Handler(BaseHTTPRequestHandler):
                        protocol_version = "HTTP/1.1"

                        def do_POST(self, started=started, closed=closed, finish=finish):
                            self.rfile.read(int(self.headers["Content-Length"]))
                            self.send_response(200)
                            self.send_header("Content-Length", "1000")
                            self.end_headers()
                            self.wfile.write(b"{")
                            self.wfile.flush()
                            started.set()
                            self.connection.settimeout(.1)
                            while not finish.is_set():
                                try:
                                    if self.connection.recv(1) == b"":
                                        closed.set()
                                        return
                                except TimeoutError:
                                    continue
                                except (ConnectionResetError, BrokenPipeError,
                                        ConnectionAbortedError, ssl.SSLError):
                                    closed.set()
                                    return

                        def log_message(self, *_args):
                            pass

                    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                    server.daemon_threads = True
                    server.socket = server_context.wrap_socket(server.socket, server_side=True)
                    thread = threading.Thread(target=server.serve_forever,
                                              kwargs={"poll_interval": .01}, daemon=True)
                    thread.start()

                    def start_body_timeout(response):
                        # HTTPX runs response hooks after headers and before streaming.
                        self.assertTrue(started.wait(10), "TLS loopback response body never started")
                        response.request.extensions["timeout"]["read"] = .15

                    def client_factory(**kwargs):
                        if mode == "read-timeout":
                            # Keep fixture startup well outside the body timeout so
                            # CI scheduling delay cannot be mistaken for body stall.
                            kwargs["timeout"] = httpx.Timeout(30)
                            kwargs["event_hooks"] = {"response": [start_body_timeout]}
                        return httpx.Client(verify=client_context, **kwargs)

                    provider = OpenAICompatibleProvider(
                        base_url=f"https://127.0.0.1:{server.server_port}",
                        api_key="synthetic-key", client_factory=client_factory,
                    )
                    cancellation = threading.Event() if mode == "cancel" else None
                    # The deadline mode still proves a prompt timeout; the other
                    # modes use a budget far beyond the behavior they exercise.
                    budget = 2 if mode == "deadline" else 60
                    try:
                        with ThreadPoolExecutor(max_workers=1) as pool:
                            work = pool.submit(provider.generate, task="test", model="fixture", prompt="synthetic",
                                               timeout_seconds=budget, cancellation_event=cancellation)
                            self.assertTrue(started.wait(10), "TLS loopback response body never started")
                            wait_started = time.monotonic()
                            if cancellation is not None:
                                cancellation.set()
                            with self.assertRaises(AIProviderError) as error:
                                work.result(timeout=15)
                            self.assertLess(time.monotonic() - wait_started, 10,
                                            "TLS request exit exceeded bounded wait")
                            self.assertEqual(error.exception.code, "AI_PROVIDER_CANCELLED"
                                             if mode == "cancel" else "AI_PROVIDER_TIMEOUT")
                            self.assertTrue(closed.wait(10), "TLS peer remained connected after request exit")
                    finally:
                        finish.set()
                        server.shutdown()
                        server.server_close()
                        thread.join(timeout=2)

    def test_cancel_interrupts_stalled_body_and_closes_peer(self):
        import time

        for provider_type in (OpenAICompatibleProvider, OpenAIProvider,
                              AzureOpenAIProvider, LocalEndpointProvider):
            with self.subTest(provider=provider_type.name):
                started, closed, finish = (threading.Event() for _ in range(3))
                cancelled = threading.Event()

                class Handler(BaseHTTPRequestHandler):
                    protocol_version = 'HTTP/1.1'

                    def do_POST(self):
                        self.rfile.read(int(self.headers['Content-Length']))
                        self.send_response(200)
                        self.send_header('Content-Length', '1000')
                        self.end_headers()
                        self.wfile.write(b'{')
                        self.wfile.flush()
                        started.set()
                        self.connection.settimeout(.1)
                        while not finish.is_set():
                            try:
                                if self.connection.recv(1) == b'':
                                    closed.set()
                                    return
                            except socket.timeout:
                                continue
                            except (ConnectionResetError, BrokenPipeError,
                                    ConnectionAbortedError):
                                closed.set()
                                return

                    def log_message(self, *_args):
                        pass

                server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
                server.daemon_threads = True
                thread = threading.Thread(target=server.serve_forever,
                                          kwargs={'poll_interval': .01}, daemon=True)
                thread.start()
                provider = provider_type(base_url=f'http://127.0.0.1:{server.server_port}',
                                         api_key='synthetic-key')
                try:
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        work = pool.submit(provider.generate, task='test', model='fixture',
                                           prompt='synthetic', timeout_seconds=60,
                                           cancellation_event=cancelled)
                        try:
                            self.assertTrue(started.wait(10))
                            wait_started = time.monotonic()
                            cancelled.set()
                            with self.assertRaises(AIProviderError) as error:
                                work.result(timeout=15)
                            self.assertLess(time.monotonic() - wait_started, 10,
                                            'Cancellation request exit exceeded bounded wait')
                            self.assertEqual(error.exception.code, 'AI_PROVIDER_CANCELLED')
                            self.assertTrue(closed.wait(10), 'Provider left its peer connected')
                        finally:
                            finish.set()
                finally:
                    finish.set()
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=2)

    def test_stalled_body_without_cancellation_keeps_read_timeout(self):
        import time

        started, closed, finish = (threading.Event() for _ in range(3))

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(200)
                self.send_header('Content-Length', '1000')
                self.end_headers()
                self.wfile.write(b'{')
                self.wfile.flush()
                started.set()
                self.connection.settimeout(.1)
                while not finish.is_set():
                    try:
                        if self.connection.recv(1) == b'':
                            closed.set()
                            return
                    except socket.timeout:
                        continue
                    except (ConnectionResetError, BrokenPipeError,
                            ConnectionAbortedError):
                        closed.set()
                        return

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={'poll_interval': .01}, daemon=True)
        thread.start()

        def start_body_timeout(response):
            # HTTPX runs response hooks after headers and before streaming.
            # Arm the body read timeout only once the stalled body started so
            # CI scheduling delay before the first byte cannot consume it.
            self.assertTrue(started.wait(10), 'Loopback response body never started')
            response.request.extensions['timeout']['read'] = .2

        def client_factory(**kwargs):
            # Keep connect, request and header phases well outside the body
            # read timeout; only the stalled body should trigger it.
            kwargs['timeout'] = httpx.Timeout(30)
            kwargs['event_hooks'] = {'response': [start_body_timeout]}
            return httpx.Client(**kwargs)

        provider = OpenAICompatibleProvider(
            base_url=f'http://127.0.0.1:{server.server_port}',
            api_key='synthetic-key', client_factory=client_factory,
        )
        try:
            wait_started = time.monotonic()
            with self.assertRaises(AIProviderError) as error:
                provider.generate(task='test', model='fixture', prompt='synthetic',
                                  timeout_seconds=60)
            self.assertLess(time.monotonic() - wait_started, 10,
                            'Read timeout waited for the overall request budget')
            self.assertEqual(error.exception.code, 'AI_PROVIDER_TIMEOUT')
            self.assertTrue(started.is_set(), 'Loopback response body never started')
            self.assertTrue(closed.wait(10), 'Provider left its peer connected after read timeout')
        finally:
            finish.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
