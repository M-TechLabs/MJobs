"""MJ-REQ-004: real TCP source reads below HTTPX's 64KiB aggregate.

Public admission and execute_operation create the production cancellation/deadline
check. Its timeout, provider endpoint and SSL-context readiness are fixture seams.
HTTPX transport, response streams, sockets, worker check and watchdog are real.
"""
from contextlib import contextmanager
import os
import ipaddress
from pathlib import Path
import socket
import ssl
import select as socket_select
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import httpx._transports.default as httpx_default
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE
from workers import tasks as worker_tasks
from workers.tasks import execute_operation
from services.discovery.sources import http_transport
from services.discovery.sources.remotive import Remotive, SourceError
from tests.unit.test_ai_tls_handshake import tls_contexts


# The worker budget is 0.8 s and the owning request timeout is 2 s. Allow
# scheduler/observer jitter while staying below the fallback timeout; the
# negative controls below inject a deadline miss that must still fail.
_TRANSPORT_DEADLINE_ASSERTION_SECONDS = 1.8
_DEADLINE_OBSERVATION_SLACK_SECONDS = 0.4


def peer_closed_within(connection, timeout):
    """Observe peer EOF/reset without charging a fixture thread's scheduling."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if not socket_select.select([connection], [], [], remaining)[0]:
            return False
        try:
            if not connection.recv(4096):
                return True
        except (ConnectionResetError, ConnectionAbortedError):
            return True


def tls_socket_evidence(stream):
    """Report descriptor state from the stream's current TLS socket, if available."""
    connection = getattr(stream, "connection", None) if stream is not None else None
    socket_type = type(connection).__name__ if connection is not None else None
    if not isinstance(connection, ssl.SSLSocket):
        return {"available": False, "socket_type": socket_type,
                "reason": "current stream connection is not an SSLSocket"}
    try:
        descriptor = connection.fileno()
    except (OSError, ValueError) as error:
        return {"available": False, "socket_type": socket_type, "fileno": None,
                "reason": f"SSLSocket.fileno unavailable: {type(error).__name__}: {error}"}
    return {"available": True, "socket_type": socket_type, "fileno": descriptor,
            "closed": descriptor < 0}


@contextmanager
def tcp_connect_stall():
    """Fill only this listener's accept backlog; never accept a connection."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    address = listener.getsockname()
    owned = []
    attempted = threading.Event()
    state = {"bytes": 0, "requests": 0, "connection": None, "address": address, "connects": 0}
    try:
        for _ in range(16):
            filler = socket.socket()
            filler.settimeout(.05)
            try:
                filler.connect(address)
            except socket.timeout:
                filler.close()
                break
            owned.append(filler)
        else:
            raise AssertionError("Owned loopback listener backlog did not saturate within16 sockets")
        yield f"http://127.0.0.1:{address[1]}/source", attempted, state
    finally:
        listener.close()
        for connection in owned:
            connection.close()


@contextmanager
def tcp_source(mode, *, tls_context=None, hold_tls_peer_observer=False):
    if mode == "positive-hostname":
        # Bind the hosts-file lookup's preferred loopback family. A listener
        # restricted to IPv4 cannot serve the preferred ::1 address on Windows.
        family, kind, proto, _name, target = socket.getaddrinfo("localhost", 0, type=socket.SOCK_STREAM)[0]
        self_address = target
        if not ipaddress.ip_address(target[0]).is_loopback:
            raise AssertionError("Refusing non-loopback localhost fixture")
    else:
        family, kind, proto, self_address = socket.AF_INET, socket.SOCK_STREAM, 0, ("127.0.0.1", 0)
    listener = socket.socket(family, kind, proto)
    listener.bind(self_address)
    listener.listen(1)
    listener.settimeout(.1)
    stop, engaged = threading.Event(), threading.Event()
    state = {"bytes": 0, "requests": 0, "connection": None, "address": listener.getsockname()[:2],
             "peer_closed": threading.Event(), "peer_observation_handoff": threading.Event(),
             "peer_observer_release": threading.Event()}

    def serve():
        connection = None
        try:
            # API/profile admission can delay the worker's first TCP connection.
            # Cleanup owns the idle listener; only an accepted connection
            # starts the existing bounded response lifetime.
            while not stop.is_set():
                try:
                    connection, _ = listener.accept()
                    break
                except socket.timeout:
                    continue
            if connection is None:
                return
            deadline = time.monotonic() + 3
            state["connection"] = connection
            if tls_context is not None:
                connection.settimeout(2)
                connection = tls_context.wrap_socket(connection, server_side=True)
                state["connection"] = connection
            connection.settimeout(.1)
            if mode == "tls-stall":
                # Observe a real TLS ClientHello before withholding handshake
                # bytes. There is no HTTP request or certificate exception seam.
                hello = connection.recv(4096)
                if hello[:1] != b"\x16":
                    raise AssertionError("Expected real TLS handshake record")
                state["bytes"] = len(hello)
                state["engaged_at"] = time.monotonic()
                # Hand the accepted socket to the assertion thread before
                # publishing engagement; this fixture thread must not race its
                # recv against the strict peer-close observation.
                state["peer_observation_handoff"].set()
                engaged.set()
                if hold_tls_peer_observer:
                    state["peer_observer_release"].wait()
                else:
                    stop.wait(max(0, deadline - time.monotonic()))
                return
            request = bytearray()
            while b"\r\n\r\n" not in request:
                if stop.is_set() or time.monotonic() > deadline:
                    return
                try:
                    part = connection.recv(1024)
                except socket.timeout:
                    continue
                if not part:
                    return
                request.extend(part)
            state["requests"] += 1
            if mode in {"positive", "positive-hostname"}:
                body = b'{"jobs": []}'
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                   + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
                state["bytes"] = len(body)
                engaged.set()
                return
            if mode == "body-drip":
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                   b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
            elif mode == "header-drip":
                connection.sendall(b"HTTP/1.1 200 OK\r\n")
            engaged.set()
            while not stop.wait(.02) and time.monotonic() < deadline:
                if mode == "body-drip":
                    payload = b" " * 8
                    connection.sendall(b"8\r\n" + payload + b"\r\n")
                    state["bytes"] += len(payload)
                elif mode == "header-drip":
                    connection.sendall(b"X-Fixture: 1\r\n")
                    state["bytes"] += 14
                # header-stall accepts TCP and reads the request, then sends
                # no response bytes. This is not a TCP-connect-stall claim.
        except OSError:
            # A body reader that honors cancellation closes its owned response
            # socket; expose that fact to the deadline integration oracle.
            if mode == "body-drip":
                state["peer_closed"].set()
            pass  # The real client watchdog can close its owned connection.
        finally:
            if connection is not None:
                connection.close()

    thread = threading.Thread(target=serve, name="mjobs-owned-source-tcp", daemon=True)
    thread.start()
    try:
        scheme = "https" if mode == "tls-stall" or tls_context is not None else "http"
        host = "localhost" if mode == "positive-hostname" else "127.0.0.1"
        yield f"{scheme}://{host}:{listener.getsockname()[1]}/source", engaged, state
    finally:
        stop.set()
        state["peer_observer_release"].set()
        connection = state["connection"]
        if connection is not None:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        listener.close()
        thread.join(timeout=2)
        if thread.is_alive():
            raise AssertionError("Owned loopback source server did not stop")


class SourceHttpSocketBudgetTests(unittest.TestCase):
    def _assert_tcp_deadline(self, phases, connect_exit):
        # Only the worker's timestamps count. The observer can wake later,
        # and entering connect_tcp must never restart the operation budget.
        origin = phases["deadline_configured_at"]
        elapsed = connect_exit["at"] - origin
        self.assertGreaterEqual(elapsed, 0)
        self.assertLess(connect_exit["at"], origin + _TRANSPORT_DEADLINE_ASSERTION_SECONDS,
                        f"TCP connect transport exceeded the operation deadline: "
                        f"{elapsed:.3f}s; exit={connect_exit}")
        self.assertEqual(connect_exit["fileno"], -1,
                         f"Timed-out TCP connect retained its socket: exit={connect_exit}")
        return elapsed

    def test_remotive_small_body_chunk_after_deadline_closes_response_before_check(self):
        closed = threading.Event()
        body_started = []

        class SmallChunkBody(httpx.SyncByteStream):
            def __iter__(self):
                body_started.append(time.monotonic())
                for index in range(400):
                    if index == 70:
                        time.sleep(.2)
                    yield b" " * 8
                    time.sleep(.01)

            def close(self):
                closed.set()

        def check():
            if (threading.current_thread() is threading.main_thread() and body_started
                    and time.monotonic() - body_started[0] >= .85):
                raise AssertionError("body deadline must be checked before durable control")

        check.remaining_seconds = lambda: .8
        transport = httpx.MockTransport(lambda request: httpx.Response(
            200, headers={"content-type": "application/json"}, stream=SmallChunkBody()))
        adapter = Remotive(transport=transport, check=check, request_timeout=2)

        started = time.monotonic()
        with self.assertRaisesRegex(SourceError, "SOURCE_TIME_LIMIT"):
            adapter._request()
        elapsed = time.monotonic() - started

        self.assertTrue(closed.is_set(), "Expired Remotive response was not closed")
        self.assertLess(elapsed, 2.5, f"Body deadline did not stop promptly: {elapsed:.3f}s")

    def test_transport_close_closes_owned_pending_connect_socket(self):
        connect_check_entered = threading.Event()
        release_connect_check = threading.Event()
        created_sockets = []
        errors = []
        checks = 0

        class ConnectCancelled(Exception):
            pass

        def check():
            nonlocal checks
            checks += 1
            if checks == 2:
                connect_check_entered.set()
                if not release_connect_check.wait(2):
                    raise AssertionError("Connect check was not released")
                raise ConnectCancelled()

        with tcp_connect_stall() as (endpoint, _attempted, _state):
            host, port = endpoint.removeprefix("http://").split("/")[0].split(":")
            transport = http_transport.SourceTransport(check)
            backend = transport._pool._network_backend
            original_socket = socket.socket

            def record_socket(*args, **kwargs):
                connection = original_socket(*args, **kwargs)
                created_sockets.append(connection)
                return connection

            def connect():
                try:
                    backend.connect_tcp(host, int(port), timeout=5)
                except BaseException as error:
                    errors.append(error)

            with patch.object(http_transport.socket, "socket", side_effect=record_socket):
                worker = threading.Thread(target=connect, name="mjobs-owned-pending-connect")
                worker.start()
                try:
                    self.assertTrue(connect_check_entered.wait(2), "TCP connect did not reach pending poll")
                    self.assertEqual(len(created_sockets), 1)
                    connection = created_sockets[0]
                    self.assertGreaterEqual(connection.fileno(), 0)

                    transport.close()

                    self.assertEqual(connection.fileno(), -1,
                                     "Closing the source transport left its pending TCP socket open")
                finally:
                    release_connect_check.set()
                    worker.join(timeout=1)
            self.assertFalse(worker.is_alive(), "Owned pending connect thread did not finish")
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], ConnectCancelled)

    def test_pending_connect_close_race_preserves_worker_control_error(self):
        cancellation_requested = threading.Event()
        select_returned_closed_socket = threading.Event()
        errors = []

        class ConnectCancelled(Exception):
            pass

        def check():
            if cancellation_requested.is_set():
                raise ConnectCancelled()

        with tcp_connect_stall() as (endpoint, _attempted, _state):
            host, port = endpoint.removeprefix("http://").split("/")[0].split(":")
            transport = http_transport.SourceTransport(check)
            backend = transport._pool._network_backend
            original_select = http_transport.select.select

            def close_before_readiness_handling(reading, writing, exceptional, timeout):
                if threading.current_thread().name == "mjobs-connect-close-race":
                    if not writing:
                        raise AssertionError("connect select had no pending socket")
                    cancellation_requested.set()
                    transport.close()
                    select_returned_closed_socket.set()
                    return [], list(writing), []
                return original_select(reading, writing, exceptional, timeout)

            def connect():
                try:
                    backend.connect_tcp(host, int(port), timeout=5)
                except BaseException as error:
                    errors.append(error)

            with patch.object(http_transport.select, "select",
                              side_effect=close_before_readiness_handling):
                worker = threading.Thread(target=connect, name="mjobs-connect-close-race")
                worker.start()
                worker.join(timeout=2)
                if worker.is_alive():
                    transport.close()
                    worker.join(timeout=1)

            self.assertTrue(select_returned_closed_socket.is_set(),
                            "pending connect did not reach the controlled close/readiness race")
            self.assertFalse(worker.is_alive(), "closed pending connect did not unwind")
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], ConnectCancelled)
            transport.close()

    def test_pending_connect_so_error_close_race_preserves_worker_control_error(self):
        cancellation_requested = threading.Event()
        readiness_reported = threading.Event()
        errors = []

        class ConnectCancelled(Exception):
            pass

        def check():
            if cancellation_requested.is_set():
                raise ConnectCancelled()

        with tcp_connect_stall() as (endpoint, _attempted, _state):
            host, port = endpoint.removeprefix("http://").split("/")[0].split(":")
            transport = http_transport.SourceTransport(check)
            backend = transport._pool._network_backend
            original_socket = socket.socket
            original_select = http_transport.select.select

            class CloseDuringSocketError(original_socket):
                def getsockopt(self, *args):
                    if threading.current_thread().name == "mjobs-connect-so-error-race":
                        cancellation_requested.set()
                        transport.close()
                    return super().getsockopt(*args)

            def report_pending_socket_ready(reading, writing, exceptional, timeout):
                if threading.current_thread().name == "mjobs-connect-so-error-race":
                    if not writing:
                        raise AssertionError("connect select had no pending socket")
                    readiness_reported.set()
                    return [], list(writing), []
                return original_select(reading, writing, exceptional, timeout)

            def connect():
                try:
                    backend.connect_tcp(host, int(port), timeout=5)
                except BaseException as error:
                    errors.append(error)

            with patch.object(http_transport.socket, "socket", CloseDuringSocketError), \
                    patch.object(http_transport.select, "select",
                                 side_effect=report_pending_socket_ready):
                worker = threading.Thread(target=connect, name="mjobs-connect-so-error-race")
                worker.start()
                worker.join(timeout=2)
                if worker.is_alive():
                    transport.close()
                    worker.join(timeout=1)

            self.assertTrue(readiness_reported.is_set(),
                            "pending connect did not reach controlled SO_ERROR race")
            self.assertFalse(worker.is_alive(), "closed pending connect did not unwind")
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], ConnectCancelled)
            transport.close()

    def run_source(self, mode, *, cancel=False, worker_budget=.8, setup_delay=0,
                   unwind_delay=0, worker_entry_delay=0,
                   retryable_failure_after_transport=False, log_context_delay=0,
                   hold_tls_peer_observer=False, ssl_setup_delay=0,
                   hold_terminal_cleanup=False):
        with tempfile.TemporaryDirectory(prefix="mjobs-source-tcp-") as directory:
            root = Path(directory)
            database_url = f"sqlite:///{(root / 'source.db').as_posix()}"
            store = Store(database_url)
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            outcome, errors = [], []
            worker = None
            phases = {}
            terminal_cleanup_entered = threading.Event()
            terminal_cleanup_release = threading.Event()
            original_ssl_context = httpx_default.create_ssl_context
            context_uses = []

            def ready_ssl_context(verify=True, cert=None, trust_env=True):
                if (threading.current_thread() is worker and verify is True
                        and cert is None and trust_env is False):
                    context_uses.append(time.monotonic())
                    return ready_context
                return original_ssl_context(verify=verify, cert=cert, trust_env=trust_env)

            def record_timeout():
                phases.setdefault("deadline_configured_at", time.monotonic())
                return worker_budget

            try:
                # These cases measure real socket interruption. Prepare the
                # real verifying trust context before the unchanged worker
                # budget, as the adjacent adapter-connect fixture does. Its
                # separate cold-SSL case keeps initialization deadline coverage.
                phases["ssl_setup_started_at"] = time.monotonic()
                ssl_ready_deadline = time.monotonic() + ssl_setup_delay
                while (remaining := ssl_ready_deadline - time.monotonic()) > 0:
                    time.sleep(remaining)
                ready_context = original_ssl_context(verify=True, cert=None, trust_env=False)
                phases["ssl_ready_at"] = time.monotonic()
                self.assertEqual(ready_context.verify_mode, ssl.CERT_REQUIRED)
                self.assertTrue(ready_context.check_hostname)
                self.assertGreaterEqual(phases["ssl_ready_at"] - phases["ssl_setup_started_at"],
                                        ssl_setup_delay)
                source = (tcp_connect_stall() if mode == "connect-stall"
                          else tcp_source(mode, hold_tls_peer_observer=hold_tls_peer_observer))
                original_connect = socket.socket.connect
                original_connect_ex = socket.socket.connect_ex
                original_collect_source = worker_tasks.collect_source
                original_log_context = worker_tasks._resolve_application_log_context
                original_log_finished = worker_tasks.log_operation_finished
                original_connect_tcp = http_transport._Backend.connect_tcp
                original_start_tls = http_transport._Stream.start_tls
                original_stream_close = http_transport._Stream.close
                transport_entered = threading.Event()
                transport_entry = {}
                stream_closed = threading.Event()
                stream_close = {}
                connect_exited = threading.Event()
                connect_exit = {}
                tls_entered = threading.Event()
                tls_entry = {}
                tls_exited = threading.Event()
                tls_exit = {}

                def delayed_collect_source(*args, **kwargs):
                    phases.setdefault("collector_entered_at", time.monotonic())
                    try:
                        if setup_delay:
                            time.sleep(setup_delay)
                        return original_collect_source(*args, **kwargs)
                    except Exception as failure:
                        if retryable_failure_after_transport:
                            self.assertTrue(tls_exited.is_set(),
                                            "Retryable adapter error preceded TLS transport exit")
                            raise SourceError("SOURCE_NETWORK_ERROR", retry_seconds=120) from failure
                        raise
                    finally:
                        # Model a loaded shard delaying worker bookkeeping only
                        # after the transport has already honored its deadline.
                        # Production must reassert deadline authority before it
                        # classifies any earlier adapter error for retry.
                        if unwind_delay:
                            time.sleep(unwind_delay)

                def delayed_log_context(*args, **kwargs):
                    if log_context_delay:
                        time.sleep(log_context_delay)
                    return original_log_context(*args, **kwargs)

                def held_log_finished(*args, **kwargs):
                    result = original_log_finished(*args, **kwargs)
                    if hold_terminal_cleanup:
                        # The real worker has committed its terminal transaction
                        # before this logging tail. Do not delay transport checks,
                        # cancellation admission, or terminal persistence.
                        phases["terminal_cleanup_held_at"] = time.monotonic()
                        terminal_cleanup_entered.set()
                        if not terminal_cleanup_release.wait(5):
                            raise AssertionError("Owned terminal-cleanup hold was not released")
                        phases["terminal_cleanup_released_at"] = time.monotonic()
                    return result

                def observe_connect_tcp(backend, *args, **kwargs):
                    transport_entry.setdefault("at", time.monotonic())
                    transport_entry["connects"] = transport_entry.get("connects", 0) + 1
                    transport_entered.set()
                    try:
                        return original_connect_tcp(backend, *args, **kwargs)
                    finally:
                        connecting = socket_state.get("connecting_socket")
                        connect_exit["at"] = time.monotonic()
                        connect_exit["fileno"] = (connecting.fileno()
                                                  if connecting is not None else None)
                        connect_exited.set()

                def observe_stream_close(stream):
                    original_stream_close(stream)
                    if (stream.connection is socket_state.get("connecting_socket")
                            and not stream_closed.is_set()):
                        stream_close["at"] = time.monotonic()
                        stream_close["fileno"] = stream.connection.fileno()
                        stream_closed.set()

                def observe_start_tls(stream, *args, **kwargs):
                    tls_entry["at"] = time.monotonic()
                    tls_entry["stream"] = stream
                    tls_entered.set()
                    try:
                        return original_start_tls(stream, *args, **kwargs)
                    finally:
                        tls_exit["at"] = time.monotonic()
                        tls_exit["socket_type"] = type(stream.connection).__name__
                        tls_exit["fileno"] = stream.connection.fileno()
                        tls_exited.set()

                def observe_connect(connection, address):
                    if mode == "connect-stall" and address[:2] == socket_state["address"]:
                        socket_state["connects"] += 1
                        socket_state["connecting_socket"] = connection
                        engaged.set()
                    return original_connect(connection, address)

                def observe_connect_ex(connection, address):
                    status = original_connect_ex(connection, address)
                    if address[:2] == socket_state["address"]:
                        socket_state["connecting_socket"] = connection
                    if mode == "connect-stall" and address[:2] == socket_state["address"]:
                        socket_state["connects"] += 1
                        socket_state["connecting_socket"] = connection
                        engaged.set()
                    return status

                with source as (endpoint, engaged, socket_state), patch.dict(os.environ, {
                    "MJOBS_DATABASE_URL": database_url, "MJOBS_OPERATION_MODE": "FIXTURE",
                    "MJOBS_OUTPUT_DIR": directory, "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
                }), patch("socket.socket.connect", new=observe_connect), patch(
                        "socket.socket.connect_ex", new=observe_connect_ex), patch(
                        "workers.tasks.collect_source", new=delayed_collect_source), patch(
                        "workers.tasks._resolve_application_log_context",
                        new=delayed_log_context), patch(
                        "workers.tasks.log_operation_finished", new=held_log_finished), patch(
                        "services.discovery.sources.http_transport._Backend.connect_tcp",
                        new=observe_connect_tcp), patch(
                        "services.discovery.sources.http_transport._Stream.start_tls",
                        new=observe_start_tls), patch(
                        "services.discovery.sources.http_transport._Stream.close",
                        new=observe_stream_close), patch(
                        "services.discovery.sources.remotive.API_URL", endpoint), patch(
                        "workers.tasks.timeout", side_effect=record_timeout), patch(
                        "httpx._transports.default.create_ssl_context", new=ready_ssl_context):
                    with TestClient(create_app(store, "http://127.0.0.1:1", root,
                                               "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as client:
                        self.assertEqual(client.put("/profiles", json=PROFILE).status_code, 200)
                        configured = client.put("/sources", json={
                            "provider": "remotive", "tenant": "default", "request_timeout": 2,
                        })
                        self.assertEqual(configured.status_code, 200, configured.text)
                        source_id = configured.json()["id"]
                        admitted = client.post(f"/sources/{source_id}/collect", json={
                            "profile_id": PROFILE["id"], "request_id": uuid4().hex,
                        })
                        self.assertEqual(admitted.status_code, 202, admitted.text)
                        identifier = admitted.json()["operation_id"]

                        def execute():
                            phases.setdefault("worker_entered_at", time.monotonic())
                            try:
                                if worker_entry_delay:
                                    time.sleep(worker_entry_delay)
                                outcome.append(execute_operation(identifier))
                            except BaseException as error:
                                errors.append(error)
                            finally:
                                phases.setdefault("worker_finished_at", time.monotonic())

                        def phase_diagnostic():
                            # Read only this fixture's operation, and only on a
                            # failed phase assertion. Do not delay passing
                            # transport clocks with diagnostic persistence reads.
                            with store.engine.connect() as connection:
                                saved = connection.execute(select(
                                    m.operations.c.state, m.operations.c.error,
                                    m.operations.c.attempt_count).where(
                                    m.operations.c.id == identifier)).mappings().one()
                            recorded_phases = dict(phases)
                            origin = recorded_phases.get("deadline_configured_at", started)
                            elapsed_ms = {key: round((value-origin)*1000, 1)
                                          for key, value in recorded_phases.items()}
                            return (f"state={saved['state']} error={saved['error']} "
                                    f"attempts={saved['attempt_count']} alive={worker.is_alive()} "
                                    f"exceptions={[type(error).__name__ for error in errors]} "
                                    f"outcomes={[value.get('status') for value in outcome]} "
                                    f"connects={transport_entry.get('connects', 0)} "
                                    f"requests={socket_state['requests']} phases_ms={elapsed_ms}")

                        def require_phase(event, timeout, message):
                            if not event.wait(timeout):
                                self.fail(message + "; " + phase_diagnostic())

                        # Reclaim closed API fixture cycles before the strict
                        # socket/worker timing window. Do not disable GC or
                        # charge prior tests' deferred collection to this worker.
                        import gc
                        gc_started = time.monotonic()
                        collected = gc.collect()
                        phases["fixture_gc_complete_at"] = time.monotonic()
                        gc_setup_seconds = phases["fixture_gc_complete_at"] - gc_started
                        started = time.monotonic()
                        worker = threading.Thread(target=execute, name="mjobs-owned-source-worker", daemon=True)
                        worker.start()
                        try:
                            transport_elapsed = None
                            if mode in {"connect-stall", "body-drip", "header-drip", "header-stall"}:
                                # Setup precedes the existing engagement/deadline clocks.
                                require_phase(transport_entered, 3,
                                              "Worker did not reach source HTTP transport")
                            if mode == "tls-stall" and not cancel:
                                require_phase(tls_entered, 3,
                                              "Worker did not reach TLS transport after fixture setup")
                                tls_deadline_end = tls_entry["at"] + _TRANSPORT_DEADLINE_ASSERTION_SECONDS
                                engagement_wait = max(0, tls_deadline_end - time.monotonic())
                                self.assertTrue(engaged.wait(engagement_wait),
                                                f"Real loopback TLS operation did not engage within "
                                                f"the transport deadline; entry={tls_entry}")
                                engagement_elapsed = socket_state["engaged_at"] - tls_entry["at"]
                                self.assertLess(engagement_elapsed, _TRANSPORT_DEADLINE_ASSERTION_SECONDS,
                                                f"TLS ClientHello engagement exceeded the transport "
                                                f"deadline: {engagement_elapsed:.3f}s")
                            else:
                                self.assertTrue(engaged.wait(10),
                                                "Real loopback TCP operation did not engage")
                            if cancel:
                                if mode == "tls-stall":
                                    raw_socket = socket_state.get("connecting_socket")
                                    self.assertIsNotNone(raw_socket)
                                    self.assertLess(raw_socket.fileno(), 0,
                                                    "TLS wrapping should detach the raw connect socket")
                                    live_tls = tls_socket_evidence(tls_entry.get("stream"))
                                    self.assertTrue(live_tls["available"], live_tls)
                                    self.assertGreaterEqual(live_tls["fileno"], 0,
                                                            "The active TLS wrapper closed before cancellation")
                                if mode == "connect-stall":
                                    connecting = socket_state["connecting_socket"]
                                    self.assertGreaterEqual(connecting.fileno(), 0)
                                    self.assertFalse(socket_select.select([], [connecting], [], 0)[1],
                                                     "Connect must still be pending at public cancellation")
                                requested = time.monotonic()
                                response = client.post(f"/operations/{identifier}/cancel")
                                response_received_at = time.monotonic()
                                phases["cancel_response_received_at"] = response_received_at
                                cancel_deadline_at = response_received_at + .35
                                try:
                                    self.assertEqual(response.status_code, 202, response.text)
                                    cancel_response_snapshot = response.json()
                                    self.assertEqual(cancel_response_snapshot.get("state"), "RUNNING",
                                                     f"Cancellation response did not retain the active lifecycle: "
                                                     f"{cancel_response_snapshot}")
                                    self.assertIs(cancel_response_snapshot.get("cancel_requested"), True,
                                                  f"Cancellation response omitted the accepted cancel flag: "
                                                  f"{cancel_response_snapshot}")
                                finally:
                                    if mode in {"connect-stall", "tls-stall"}:
                                        self.assertEqual(socket_state["requests"], 0,
                                                         "HTTP request escaped before cancellation response assertion")
                                # Keep the transport-close deadline anchored to
                                # the response, separate from worker bookkeeping.
                                phases["cancel_transport_deadline_at"] = cancel_deadline_at
                                if mode == "connect-stall":
                                    interrupted, interruption, phase = connect_exited, connect_exit, "TCP connect"
                                elif mode == "tls-stall":
                                    interrupted, interruption, phase = tls_exited, tls_exit, "TLS"
                                else:
                                    interrupted, interruption, phase = stream_closed, stream_close, "HTTP"
                                require_phase(interrupted, max(0.0, cancel_deadline_at - time.monotonic()),
                                              f"{phase} transport ignored public cancellation")
                                self.assertLess(interruption["at"], cancel_deadline_at,
                                                f"{phase} transport exceeded the cancellation bound")
                                self.assertEqual(interruption["fileno"], -1,
                                                 f"Cancelled {phase} transport retained its socket")
                                transport_elapsed = max(0, interruption["at"] - response_received_at)
                                # As in the deadline cases, terminal persistence
                                # and the logging/disposal tail get their own
                                # finite bound. A held-tail regression proves the
                                # transport oracle does not await thread exit.
                                settled_end = time.monotonic() + 3
                                try:
                                    if hold_terminal_cleanup:
                                        require_phase(terminal_cleanup_entered,
                                                      max(0, settled_end - time.monotonic()),
                                                      "Worker did not reach its post-terminal hold")
                                        self.assertTrue(worker.is_alive(),
                                                        "Post-terminal fixture hold was not active")
                                        terminal = client.get(f"/operations/{identifier}")
                                        self.assertEqual(terminal.status_code, 200, terminal.text)
                                        persisted = terminal.json()
                                        self.assertEqual((persisted["state"], persisted["error"],
                                                          persisted["attempt_count"]),
                                                         ("CANCELLED", "CANCEL_REQUESTED", 1))
                                        self.assertTrue(persisted["cancel_requested"])
                                        print("OWNED_SOURCE_CANCELLED_BEFORE_TAIL_RELEASE "
                                              f"state={persisted['state']} error={persisted['error']} "
                                              f"attempts={persisted['attempt_count']} "
                                              f"transport_after_ack={transport_elapsed:.3f}s "
                                              f"socket_fileno={interruption['fileno']} "
                                              f"worker_alive={worker.is_alive()}")
                                finally:
                                    terminal_cleanup_release.set()
                                worker.join(timeout=max(0, settled_end - time.monotonic()))
                                self.assertFalse(worker.is_alive(),
                                                 f"Cancelled worker did not finish bounded cleanup during {mode}")
                            else:
                                if mode == "connect-stall":
                                    # The worker records its exit timestamp before
                                    # signaling; only the observer wait gets slack.
                                    require_phase(connect_exited, _TRANSPORT_DEADLINE_ASSERTION_SECONDS
                                                  + _DEADLINE_OBSERVATION_SLACK_SECONDS,
                                                  "TCP connect transport ignored the operation deadline")
                                    transport_elapsed = self._assert_tcp_deadline(phases, connect_exit)
                                    # Terminal persistence is separately bounded:
                                    # loaded shards may schedule it after the
                                    # transport has already closed on deadline.
                                    worker.join(timeout=3)
                                elif mode == "tls-stall":
                                    self.assertTrue(tls_exited.wait(
                                        _TRANSPORT_DEADLINE_ASSERTION_SECONDS
                                        + _DEADLINE_OBSERVATION_SLACK_SECONDS),
                                                    "TLS transport ignored the operation deadline")
                                    transport_elapsed = tls_exit["at"] - tls_entry["at"]
                                    self.assertLess(transport_elapsed, _TRANSPORT_DEADLINE_ASSERTION_SECONDS,
                                                    "TLS transport exceeded the operation deadline")
                                    self.assertEqual(tls_exit["fileno"], -1,
                                                     "Timed-out TLS transport retained its socket")
                                    # Terminal persistence is separately bounded:
                                    # loaded shards may schedule it after the
                                    # transport has already closed on deadline.
                                    worker.join(timeout=3)
                                elif mode in {"body-drip", "header-drip", "header-stall"}:
                                    self.assertTrue(stream_closed.wait(
                                        _TRANSPORT_DEADLINE_ASSERTION_SECONDS
                                        + _DEADLINE_OBSERVATION_SLACK_SECONDS),
                                                    "HTTP transport ignored the operation deadline")
                                    transport_elapsed = stream_close["at"] - transport_entry["at"]
                                    self.assertLess(transport_elapsed, _TRANSPORT_DEADLINE_ASSERTION_SECONDS,
                                                    f"HTTP transport exceeded the operation deadline: "
                                                    f"{transport_elapsed:.3f}s; close={stream_close}")
                                    self.assertEqual(stream_close["fileno"], -1,
                                                     "Interrupted HTTP transport retained its socket")
                                    # Keep the strict network deadline separate
                                    # from durable terminal bookkeeping, as the
                                    # connect/TLS cases above already do.
                                    worker.join(timeout=3)
                                else:
                                    worker.join(timeout=10)
                                self.assertFalse(worker.is_alive(),
                                                 f"Operation deadline ignored during {mode} for {time.monotonic()-started:.3f}s")
                            if mode in {"body-drip", "header-drip", "header-stall"}:
                                self.assertEqual(transport_entry["connects"], 1,
                                                 "A reconnect must not reset the HTTP deadline oracle")
                            if mode == "tls-stall":
                                self.assertTrue(tls_exited.is_set(),
                                                "TLS transport did not exit before peer observation")
                                self.assertEqual(tls_exit["fileno"], -1,
                                                 "Interrupted TLS transport retained its socket")
                                self.assertTrue(socket_state["peer_observation_handoff"].is_set(),
                                                "TLS fixture did not hand off peer observation")
                                self.assertTrue(peer_closed_within(
                                    socket_state["connection"], .3),
                                    "Owned TLS connection remained alive after interruption")
                                socket_state["peer_closed"].set()
                            settled_elapsed = time.monotonic() - (requested if cancel else started)
                            self.assertEqual(errors, [])
                            self.assertEqual(len(outcome), 1)
                            self.assertEqual(len(context_uses), 1,
                                             "Owned source must use exactly one prepared verifying context")
                            self.assertLessEqual(phases["ssl_ready_at"],
                                                 phases["deadline_configured_at"])
                            self.assertGreaterEqual(context_uses[0], phases["deadline_configured_at"])
                            saved = client.get(f"/operations/{identifier}").json()
                            expected = "COMPLETED" if mode.startswith("positive") else "CANCELLED" if cancel else "DEAD_LETTERED"
                            if saved["state"] != expected:
                                self.fail(f"Expected {expected}; {saved}; {phase_diagnostic()}; "
                                          f"fixture_gc={gc_setup_seconds:.3f}s/{collected} objects")
                            if expected != "COMPLETED":
                                self.assertEqual(saved["error"], "CANCEL_REQUESTED" if cancel else "OPERATION_TIMEOUT")
                            self.assertEqual(saved["attempt_count"], 1)
                            reopened = Store(database_url)
                            try:
                                with TestClient(create_app(reopened, "http://127.0.0.1:1", root,
                                        "redis://127.0.0.1:1/0", operation_mode="FIXTURE")) as fresh:
                                    durable = fresh.get(f"/operations/{identifier}").json()
                                    self.assertEqual((durable["state"], durable["error"], durable["attempt_count"]),
                                                     (saved["state"], saved["error"], 1))
                            finally:
                                reopened.engine.dispose()
                            self.assertEqual(socket_state["requests"], 0 if mode in {"connect-stall", "tls-stall"} else 1)
                            if mode == "connect-stall":
                                self.assertEqual(socket_state["connects"], 1)
                            if "connecting_socket" in socket_state:
                                self.assertEqual(socket_state["connecting_socket"].fileno(), -1)
                            if mode == "tls-stall":
                                self.assertTrue(socket_state["peer_closed"].is_set(),
                                                "TLS peer-close observation was not retained")
                                tls_stream = tls_entry.get("stream")
                                self.assertIsNotNone(tls_stream)
                                self.assertIsNot(tls_stream.connection, socket_state["connecting_socket"],
                                                 "TLS evidence must inspect the wrapper, not the detached raw socket")
                                closed_tls = tls_socket_evidence(tls_stream)
                                self.assertTrue(closed_tls["available"], closed_tls)
                                self.assertEqual(closed_tls["socket_type"], "SSLSocket", closed_tls)
                                self.assertEqual(closed_tls["fileno"], -1, closed_tls)
                                self.assertTrue(closed_tls["closed"], closed_tls)
                            if mode == "body-drip":
                                self.assertTrue(socket_state["peer_closed"].wait(10),
                                                "Remotive body response remained open after worker deadline")
                            print(f"OWNED_SOURCE_BUDGET mode={mode} cancel={cancel} "
                                  f"latency={settled_elapsed:.3f}s"
                                  + (f" transport={transport_elapsed:.3f}s"
                                     if transport_elapsed is not None else ""))
                            self.assertLess(socket_state["bytes"], 65536)
                            with store.engine.connect() as connection:
                                source = connection.execute(select(m.job_sources).where(
                                    m.job_sources.c.id == source_id)).mappings().one()
                            self.assertEqual(source["health_status"], "HEALTHY" if expected == "COMPLETED" else "NOT_CHECKED")
                            self.assertEqual(source["consecutive_failures"], 0)
                            self.assertIsNone(source["last_error"])
                            self.assertEqual(store.count("canonical_jobs"), 0)
                            return saved
                        finally:
                            # Release only our post-terminal fixture hold before
                            # joining, including when the transport oracle fails.
                            terminal_cleanup_release.set()
                            # Close only this fixture's accepted socket to bound
                            # even a failed cancellation/deadline oracle.
                            connection = socket_state["connection"]
                            if connection is not None:
                                try:
                                    connection.shutdown(socket.SHUT_RDWR)
                                except OSError:
                                    pass
                            worker.join(timeout=3)
                            if mode in {"connect-stall", "tls-stall"}:
                                self.assertEqual(socket_state["requests"], 0,
                                                 "HTTP request escaped before fixture worker cleanup completed")
                            self.assertFalse(worker.is_alive(), "Owned worker leaked after fixture socket shutdown")
                            if hold_terminal_cleanup:
                                print("OWNED_SOURCE_TERMINAL_HOLD "
                                      f"entered={terminal_cleanup_entered.is_set()} "
                                      f"released={terminal_cleanup_release.is_set()} "
                                      f"connect_fileno={connect_exit.get('fileno')} "
                                      f"connect_exit={connect_exit.get('at')} "
                                      f"held_at={phases.get('terminal_cleanup_held_at')} "
                                      f"released_at={phases.get('terminal_cleanup_released_at')} "
                                      f"worker_alive={worker.is_alive()}")
            finally:
                store.engine.dispose()

    def test_positive_public_worker_source_uses_real_socket(self):
        self.run_source("positive")

    def test_source_fixture_lifetime_starts_after_connection(self):
        with tcp_source("positive") as (endpoint, _engaged, state):
            # Exceed the old server-start lifetime before any client connects.
            time.sleep(3.1)
            with httpx.Client(transport=http_transport.SourceTransport(lambda: None),
                              timeout=.5, trust_env=False) as client:
                self.assertEqual(client.get(endpoint).json(), {"jobs": []})
            self.assertEqual(state["requests"], 1)

    def test_positive_public_worker_source_uses_owned_localhost_dns(self):
        # DNS uses the real owned subprocess; keep production source timeout.
        self.run_source("positive-hostname", worker_budget=30)

    def test_worker_deadline_under_continuous_sub_64k_body_and_header_stall(self):
        for mode in ("body-drip", "header-drip", "header-stall"):
            with self.subTest(mode=mode):
                self.run_source(mode, log_context_delay=.8 if mode == "header-drip" else 0,
                                worker_entry_delay=1.1 if mode == "header-stall" else 0)

    def test_public_cancel_under_continuous_sub_64k_body_and_header_stall(self):
        for mode in ("body-drip", "header-drip", "header-stall"):
            with self.subTest(mode=mode):
                self.run_source(mode, cancel=True, log_context_delay=.8 if mode == "body-drip" else 0,
                                worker_entry_delay=1.1 if mode == "header-stall" else 0)

    def test_body_and_header_deadline_precedes_delayed_finalization(self):
        for mode in ("body-drip", "header-drip", "header-stall"):
            with self.subTest(mode=mode):
                self.run_source(mode, unwind_delay=.8)

    def test_slow_ssl_setup_precedes_strict_header_transport_deadline(self):
        self.run_source("header-drip", ssl_setup_delay=1.1, unwind_delay=.8)

    def test_pre_transport_timeout_diagnostic_retains_real_terminal_state(self):
        # A correct operation timeout before any socket must not masquerade as
        # a transport-close timing regression. The transport-focused oracle
        # still refuses that case; its diagnostic now explains the boundary.
        with self.assertRaisesRegex(AssertionError,
                r"Worker did not reach source HTTP transport; "
                r"state=DEAD_LETTERED error=OPERATION_TIMEOUT attempts=1 alive=False "
                r"exceptions=\[\] outcomes=\['DEAD_LETTERED'\] connects=0 requests=0"):
            self.run_source("header-drip", setup_delay=1.1)

    def test_public_connect_cancel_precedes_held_terminal_cleanup(self):
        self.run_source("connect-stall", cancel=True, worker_budget=30,
                        hold_terminal_cleanup=True)

    def test_public_cancel_during_real_tcp_connect_stall(self):
        # Valid production operation budget; the source's minimum supported
        # two-second connect timeout must not become the cancellation latency.
        self.run_source("connect-stall", cancel=True, worker_budget=30)

    def test_connect_stall_oracle_starts_after_worker_setup(self):
        self.run_source("connect-stall", cancel=True, worker_budget=30, setup_delay=1.1)

    def test_worker_deadline_during_real_tcp_connect_stall(self):
        self.run_source("connect-stall", unwind_delay=.8)

    def test_tcp_deadline_excludes_setup_but_never_spends_observer_slack(self):
        phases = {"worker_entered_at": 0, "deadline_configured_at": 1.24}
        self.assertAlmostEqual(self._assert_tcp_deadline(phases, {"at": 2.04, "fileno": -1}), .8)
        # An exit exactly at the bound must fail even if floating point
        # subtraction would round elapsed time down. The observer gets 2.2s.
        for elapsed in (1.8, 1.9, 2.0):
            with self.subTest(elapsed=elapsed), self.assertRaisesRegex(
                    AssertionError, "TCP connect transport exceeded the operation deadline"):
                self._assert_tcp_deadline(phases, {"at": 1.24 + elapsed, "fileno": -1})
        with self.assertRaisesRegex(AssertionError, "retained its socket"):
            self._assert_tcp_deadline(phases, {"at": 2.04, "fileno": 5})

    def test_tcp_deadline_oracle_rejects_delayed_transport_exit(self):
        connect_tcp = http_transport._Backend.connect_tcp

        def delayed_transport_exit(backend, *args, **kwargs):
            entry = time.monotonic()
            try:
                return connect_tcp(backend, *args, **kwargs)
            finally:
                # Deliberately exceed 1.8s from budget start, but land inside
                # the 2.2s observer window even when the real stall returns
                # early. Adding a fixed sleep to a delayed return can instead
                # time out the observer and never exercise the exit timestamp.
                while (remaining := entry + 2.0 - time.monotonic()) > 0:
                    time.sleep(remaining)

        with patch.object(http_transport._Backend, "connect_tcp", delayed_transport_exit):
            with self.assertRaisesRegex(AssertionError, "TCP connect transport exceeded the operation deadline"):
                self.run_source("connect-stall", worker_entry_delay=.55)

    def test_tls_deadline_oracle_rejects_delayed_transport_exit(self):
        start_tls = http_transport._Stream.start_tls

        def delayed_transport_exit(stream, *args, **kwargs):
            entry = time.monotonic()
            try:
                return start_tls(stream, *args, **kwargs)
            finally:
                # Complete the injected exit 2.0 s after start_tls entry, the
                # clock the oracle uses: above its strict 1.8 s deadline bound
                # and below its 2.2 s observation window. The production budget
                # starts earlier, so pre-transport setup delay on a loaded
                # runner must not shrink the deliberate violation.
                remaining = entry + 2.0 - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)

        with patch.object(http_transport._Stream, "start_tls", delayed_transport_exit):
            with self.assertRaisesRegex(AssertionError, "TLS transport exceeded the operation deadline"):
                self.run_source("tls-stall", hold_tls_peer_observer=True)

    def test_http_deadline_oracle_rejects_delayed_stream_close(self):
        stream_close = http_transport._Stream.close
        connect_tcp = http_transport._Backend.connect_tcp
        transport_entries = []

        def record_transport_entry(backend, *args, **kwargs):
            transport_entries.append(time.monotonic())
            return connect_tcp(backend, *args, **kwargs)

        def delayed_stream_close(stream):
            stream_close(stream)
            # Complete the injected close 2.0 s after transport entry, the
            # clock the oracle uses: above its strict 1.8 s deadline bound and
            # below its 2.2 s observation window. The production budget starts
            # earlier, so pre-transport setup delay on a loaded runner must not
            # shrink the deliberate violation below the assertion threshold.
            if transport_entries:
                remaining = transport_entries[0] + 2.0 - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)

        with patch.object(http_transport._Backend, "connect_tcp", record_transport_entry), \
                patch.object(http_transport._Stream, "close", delayed_stream_close):
            with self.assertRaisesRegex(AssertionError, "HTTP transport exceeded the operation deadline"):
                self.run_source("body-drip")

    def test_connect_deadline_elapsed_ignores_pre_budget_worker_delay(self):
        # This deterministic 1.24s delay precedes the worker's timeout callback.
        # Anchoring transport elapsed to fixture/thread start would fail even
        # though the transport honors its full deadline after budget start.
        self.run_source("connect-stall", worker_entry_delay=1.24)

    def test_public_cancel_during_real_tls_handshake_stall(self):
        self.run_source("tls-stall", cancel=True, worker_budget=30)

    def test_tls_cancel_close_bound_precedes_delayed_finalization(self):
        # Recovered diagnostics must preserve the current separation: the socket
        # closes within 350ms after acknowledgment; a later worker tail is distinct.
        self.run_source("tls-stall", cancel=True, worker_budget=30,
                        unwind_delay=.55, hold_tls_peer_observer=True,
                        hold_terminal_cleanup=True)

    def test_tls_cancel_oracle_rejects_delayed_transport_exit(self):
        start_tls = http_transport._Stream.start_tls

        def delayed_transport_exit(stream, *args, **kwargs):
            try:
                return start_tls(stream, *args, **kwargs)
            finally:
                time.sleep(.55)

        with patch.object(http_transport._Stream, "start_tls", delayed_transport_exit):
            with self.assertRaisesRegex(AssertionError, "TLS transport (ignored public cancellation|exceeded the cancellation bound)"):
                self.run_source("tls-stall", cancel=True, worker_budget=30,
                                hold_tls_peer_observer=True)

    def test_worker_deadline_during_real_tls_handshake_stall(self):
        self.run_source("tls-stall", unwind_delay=.8, worker_entry_delay=1.1,
                        retryable_failure_after_transport=True,
                        hold_tls_peer_observer=True)

    def test_owned_dns_child_is_reaped_on_cancel_or_deadline_without_resolver_threads(self):
        class Cancelled(Exception):
            pass

        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                children = []
                original = subprocess.Popen

                def spawn(*args, **kwargs):
                    child = original(*args, **kwargs)
                    self.assertIsNone(child.poll())
                    children.append(child)
                    return child

                def check():
                    if cancel and children:
                        raise Cancelled()

                before = {thread.ident for thread in threading.enumerate()}
                with patch.object(http_transport, "_RESOLVER_CODE", "import time; time.sleep(10)"), patch.object(
                        http_transport.subprocess, "Popen", side_effect=spawn):
                    expected = Cancelled if cancel else http_transport.httpcore.ConnectTimeout
                    started = time.monotonic()
                    with self.assertRaises(expected):
                        http_transport._resolve("localhost", 80, check, started + .15)
                    self.assertLess(time.monotonic() - started, 8)
                self.assertEqual(len(children), 1)
                self.assertIsNotNone(children[0].poll())
                self.assertTrue(children[0].stdout.closed)
                self.assertEqual({thread.ident for thread in threading.enumerate()}, before)
                # A subsequent real hosts-file lookup proves the slot and
                # subprocess output resources were released after interruption.
                addresses = http_transport._resolve("localhost", 80, lambda: None, time.monotonic() + 2)
                self.assertTrue(addresses)

    def test_dns_capacity_wait_is_bounded_without_spawning_an_extra_resolver(self):
        with patch.object(http_transport, "_DNS_SLOTS", threading.BoundedSemaphore(0)), patch.object(
                http_transport.subprocess, "Popen") as spawn:
            started = time.monotonic()
            with self.assertRaises(http_transport.httpcore.ConnectTimeout):
                http_transport._resolve("localhost", 80, lambda: None, started + .08)
            self.assertLess(time.monotonic() - started, 8)
            spawn.assert_not_called()

    def test_dns_launch_failure_is_classified_and_releases_capacity(self):
        with patch.object(http_transport.subprocess, "Popen", side_effect=OSError("synthetic process denial")):
            with self.assertRaises(http_transport.httpcore.ConnectError):
                http_transport._resolve("localhost", 80, lambda: None, time.monotonic() + 1)
        self.assertTrue(http_transport._resolve("localhost", 80, lambda: None, time.monotonic() + 2))

    def test_default_transport_preserves_source_trust_env_false(self):
        with patch.dict(os.environ, {"SSL_CERT_FILE": "synthetic-nonexistent-certificate.pem"}):
            transport = http_transport.SourceTransport(lambda: None)
            transport.close()

    def test_pending_first_address_preserves_other_address_opportunity_and_closes_losers(self):
        with tcp_connect_stall() as (_blocked, _engaged, blocked), tcp_source("positive") as (endpoint, _ready, healthy):
            addresses = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", state["address"])
                         for state in (blocked, healthy)]
            created = []
            original = socket.socket
            owner_thread = threading.get_ident()

            def record(*args, **kwargs):
                connection = original(*args, **kwargs)
                if threading.get_ident() == owner_thread:
                    created.append(connection)
                return connection

            with patch.object(http_transport, "_resolve", return_value=addresses), patch.object(
                    http_transport.socket, "socket", side_effect=record):
                with httpx.Client(transport=http_transport.SourceTransport(lambda: None), timeout=.5,
                                  trust_env=False) as client:
                    self.assertEqual(client.get(endpoint).json(), {"jobs": []})
            self.assertEqual(len(created), 2)
            self.assertTrue(all(connection.fileno() == -1 for connection in created))

    def test_real_tls_preserves_certificate_and_hostname_verification(self):
        with tls_contexts() as (server_context, client_context):
            for scenario in ("trusted", "untrusted", "hostname_mismatch"):
                mode = "positive-hostname" if scenario == "hostname_mismatch" else "positive"
                with self.subTest(scenario=scenario), tcp_source(mode, tls_context=server_context) as (
                        endpoint, _engaged, state), patch("services.discovery.sources.remotive.API_URL", endpoint):
                    transport = http_transport.SourceTransport(
                        lambda: None, verify=True if scenario == "untrusted" else client_context)
                    adapter = Remotive(transport=transport, request_timeout=2)
                    if scenario == "trusted":
                        self.assertEqual(adapter.search().items, ())
                        self.assertEqual(state["requests"], 1)
                        self.assertEqual(adapter.health(), "HEALTHY")
                    else:
                        with self.assertRaisesRegex(SourceError, "SOURCE_NETWORK_ERROR"):
                            adapter.search()
                        self.assertEqual(state["requests"], 0)
                    self.assertTrue(transport._pool._connections == [])
