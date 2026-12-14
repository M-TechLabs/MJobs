"""Resumable machine-readable operation reads for authorized agents (MJ-REF-040)."""
import io
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

from cli import contract
from cli.operation_progress import ProgressReadError, run_status

ROOT = Path(__file__).resolve().parents[2]
PROFILE = "profile-status"
FOREIGN_PROFILE = "profile-other"
OPERATION = "operation-status-1"
DOCUMENT_KEYS = {
    "schema_version", "document", "mode", "profile_id", "api_origin", "observed_at",
    "scope", "operation_id", "operation_type", "entity_id", "state", "terminal",
    "resumable", "current_step", "progress", "retry_count", "recovery_summary",
    "error_category", "provenance",
}
PRIVATE_MARKERS = (
    "SYNTHETIC_PRIVATE_TOKEN", "SYNTHETIC_PRIVATE_ERROR",
    "SYNTHETIC_PRIVATE_OWNER", "SYNTHETIC_RESUME_RESULT",
)


def _create_database(directory, *, state="RUNNING", progress=40):
    from packages.persistence import models as m
    from packages.persistence.store import Store, now

    store = Store(f"sqlite:///{(Path(directory) / 'status.db').as_posix()}")
    store.migrate()
    with store.engine.begin() as connection:
        connection.execute(m.profiles.insert(), [
            {"id": PROFILE, "name": "Synthetic", "email": "synthetic@example.test",
             "version": "v1"},
            {"id": FOREIGN_PROFILE, "name": "Other", "email": "other@example.test",
             "version": "v1"},
        ])
        connection.execute(m.operations.insert().values(
            id=OPERATION, kind="PREPARE", entity_id=PROFILE,
            params={"profile_ids": [PROFILE], "api_token": "SYNTHETIC_PRIVATE_TOKEN"},
            state=state, error="SYNTHETIC_PRIVATE_ERROR", updated_at=now(),
            attempt_count=2, current_step="FINALIZING", progress=progress,
            started_at=now(), completed_at=None, retry_count=1,
            recovery_metadata={"action": "RETRY", "reason_code": "NETWORK_ERROR",
                               "manual_auth_owner": "SYNTHETIC_PRIVATE_OWNER"},
            cancel_requested=False, lease_expires_at="2099-01-01T00:00:00+00:00",
            last_attempt_at=now(), dead_lettered_at=None, next_attempt_at=None,
            discarded_at=None,
        ))
    store.engine.dispose()
    return Path(directory) / "status.db"


def _snapshot(database):
    with closing(sqlite3.connect(database, timeout=5)) as connection:
        row = connection.execute(
            "SELECT state, progress, updated_at, attempt_count, retry_count, "
            "lease_expires_at, completed_at FROM worker_operations WHERE id = ?",
            (OPERATION,)).fetchone()
    return tuple(row)


def _read_payload(database, profile, operation_id):
    """Serve the row the way the API projects it, plus deliberately private fields."""
    with closing(sqlite3.connect(database, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        profile_row = connection.execute(
            "SELECT id FROM career_profiles WHERE id = ?", (profile,)).fetchone()
        if profile_row is None:
            return 404, {"detail": {"code": "OPERATION_PROFILE_NOT_FOUND"}}
        row = connection.execute(
            "SELECT * FROM worker_operations WHERE id = ?", (operation_id,)).fetchone()
        if row is None:
            return 404, {"detail": {"code": "OPERATION_NOT_FOUND"}}
        params = json.loads(row["params"] or "{}")
        owned = row["entity_id"] == profile or profile in (params.get("profile_ids") or [])
        if not owned:
            return 404, {"detail": {"code": "OPERATION_NOT_FOUND"}}
        metadata = json.loads(row["recovery_metadata"] or "{}")
        payload = {
            "operation_id": row["id"], "operation_type": row["kind"],
            "entity_id": row["entity_id"], "state": row["state"],
            "current_step": row["current_step"], "progress": row["progress"],
            "started_at": row["started_at"], "updated_at": row["updated_at"],
            "completed_at": row["completed_at"], "next_attempt_at": row["next_attempt_at"],
            "retry_count": row["retry_count"],
            "recovery_summary": ": ".join(
                part for part in (metadata.get("action"), metadata.get("reason_code")) if part),
            "error_category": metadata.get("error_category"),
            # Private fields the CLI must drop before emitting its document.
            "params": params, "error": row["error"], "recovery_metadata": metadata,
            "lease_expires_at": row["lease_expires_at"], "attempt_count": row["attempt_count"],
        }
        return 200, payload


def _serve(database, *, delay=0.0):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parts = [unquote(part) for part in self.path.split("?")[0].split("/")]
            # "", "profiles", <profile>, "operations", <operation>, "progress"
            if len(parts) != 6 or parts[1] != "profiles" or parts[3] != "operations" \
                    or parts[5] != "progress":
                status, payload = 404, {"detail": {"code": "OPERATION_NOT_FOUND"}}
            else:
                status, payload = _read_payload(database, parts[2], parts[4])
            if delay:
                # Delay only the response so the absolute-deadline case never
                # touches the database after the test has removed it.
                time.sleep(delay)
            body = json.dumps(payload).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                # The client's absolute deadline may close the socket first.
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    return server, thread


def _closed_origin():
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = server.server_address[1]
    server.server_close()
    return f"http://127.0.0.1:{port}"


def _run_cli(*arguments, timeout=90):
    return subprocess.run(
        [sys.executable, "-m", "cli.operation_progress", "status", *arguments],
        cwd=ROOT, capture_output=True, text=True, timeout=timeout,
    )


class OperationStatusUnitTests(unittest.TestCase):
    """Contract, exit mapping and redaction without a socket."""

    def setUp(self):
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()

    def _payload(self, state, **overrides):
        payload = {
            "operation_id": OPERATION, "operation_type": "PREPARE", "entity_id": PROFILE,
            "state": state, "current_step": "FINALIZING", "progress": 40,
            "retry_count": 1, "recovery_summary": "RETRY: NETWORK_ERROR",
            "error_category": "NETWORK_ERROR",
            "params": {"api_token": "SYNTHETIC_PRIVATE_TOKEN"},
            "error": "SYNTHETIC_PRIVATE_ERROR",
            "lease_expires_at": "2099-01-01T00:00:00+00:00", "attempt_count": 2,
        }
        payload.update(overrides)
        return payload

    def _invoke(self, payloads, **kwargs):
        queue = list(payloads)

        def request(api, path, deadline):
            self.assertIn(f"/profiles/{PROFILE}/operations/{OPERATION}/progress", path)
            return 200, json.dumps(queue.pop(0)).encode()

        return run_status(profile=PROFILE, operation_id=OPERATION, request=request,
                          stdout=self.stdout, stderr=self.stderr, **kwargs)

    def _document(self):
        lines = self.stdout.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1, "exactly one document per invocation")
        return json.loads(lines[0])

    def test_terminal_states_map_to_documented_exit_codes(self):
        for state, expected in (("COMPLETED", 0), ("FAILED", 1), ("BLOCKED", 1),
                                ("CANCELLED", 1), ("DEAD_LETTERED", 1), ("DISCARDED", 1)):
            with self.subTest(state=state):
                self.stdout = io.StringIO()
                self.stderr = io.StringIO()
                self.assertEqual(self._invoke([self._payload(state)]), expected)
                document = self._document()
                self.assertEqual(contract.validate_document(document), document)
                self.assertEqual(document["state"], state)
                self.assertTrue(document["terminal"])
                self.assertFalse(document["resumable"])
                self.assertEqual(document["provenance"]["source"],
                                 "live_operation_progress_probe")
                self.assertEqual(set(document), DOCUMENT_KEYS)
                self.assertEqual(self.stderr.getvalue(), "")

    def test_running_operation_is_resumable_and_one_document(self):
        self.assertEqual(self._invoke([self._payload("RUNNING")]), 3)
        document = self._document()
        self.assertFalse(document["terminal"])
        self.assertTrue(document["resumable"])
        self.assertEqual(document["document"], "operation")
        self.assertEqual(document["mode"], "STATUS")
        self.assertEqual(self.stderr.getvalue(), "")

    def test_private_fields_never_reach_the_document(self):
        self._invoke([self._payload("RUNNING")])
        emitted = self.stdout.getvalue()
        for marker in PRIVATE_MARKERS:
            self.assertNotIn(marker, emitted)
        document = self._document()
        for name in ("params", "error", "recovery_metadata", "lease_expires_at",
                     "attempt_count"):
            self.assertNotIn(name, document)
        self.assertEqual(set(document), DOCUMENT_KEYS)

    def test_wait_polls_until_terminal_and_emits_only_the_final_document(self):
        clock = [0.0]
        calls = []

        def request(api, path, deadline):
            calls.append(deadline)
            state = "RUNNING" if len(calls) < 3 else "COMPLETED"
            return 200, json.dumps(self._payload(state)).encode()

        code = run_status(
            profile=PROFILE, operation_id=OPERATION, wait=True, interval=0.25,
            max_wait=30.0, timeout=5.0, request=request,
            monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
            stdout=self.stdout, stderr=self.stderr)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self._document()["state"], "COMPLETED")

    def test_wait_budget_exhaustion_returns_in_progress(self):
        clock = [0.0]

        def request(api, path, deadline):
            return 200, json.dumps(self._payload("RUNNING")).encode()

        code = run_status(
            profile=PROFILE, operation_id=OPERATION, wait=True, interval=0.25,
            max_wait=1.0, timeout=1.0, request=request,
            monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
            stdout=self.stdout, stderr=self.stderr)
        self.assertEqual(code, 3)

    def test_refusals_are_versioned_and_never_reach_the_service(self):
        calls = []

        def forbidden(*_args, **_kwargs):
            calls.append(1)
            raise AssertionError("refused invocation reached the service")

        for kwargs, expected_code, expected_error in (
            ({"profile": ""}, 2, contract.ERROR_CODE_USAGE),
            ({"operation_id": ""}, 2, contract.ERROR_CODE_USAGE),
            ({"api": "http://192.0.2.1:18700"}, 2, contract.ERROR_CODE_USAGE),
            ({"timeout": "0"}, 2, contract.ERROR_CODE_USAGE),
            ({"max_wait": "1", "timeout": "5"}, 2, contract.ERROR_CODE_USAGE),
        ):
            with self.subTest(kwargs=kwargs):
                self.stdout = io.StringIO()
                self.stderr = io.StringIO()
                arguments = {"profile": PROFILE, "operation_id": OPERATION, "request": forbidden}
                arguments.update(kwargs)
                self.assertEqual(run_status(
                    stdout=self.stdout, stderr=self.stderr, **arguments), expected_code)
                self.assertEqual(self.stdout.getvalue(), "")
                document = json.loads(self.stderr.getvalue())
                self.assertEqual(contract.validate_document(document), document)
                self.assertEqual(document["error"]["code"], expected_error)
        self.assertEqual(calls, [])

    def test_unavailable_unknown_and_invalid_responses_are_distinguished(self):
        def unavailable(*_args):
            raise ProgressReadError

        scenarios = (
            ("unavailable", unavailable,
             contract.ERROR_CODE_OPERATION_UNAVAILABLE),
            ("not-found", lambda *_a: (404, None), contract.ERROR_CODE_OPERATION_NOT_FOUND),
            ("server-error", lambda *_a: (500, None), contract.ERROR_CODE_OPERATION_UNAVAILABLE),
            ("not-json", lambda *_a: (200, b"not json"), contract.ERROR_CODE_OPERATION_INVALID),
            ("wrong-shape", lambda *_a: (200, b'{"state": "RUNNING"}'),
             contract.ERROR_CODE_OPERATION_INVALID),
        )
        for label, request, expected in scenarios:
            with self.subTest(label=label):
                self.stdout = io.StringIO()
                self.stderr = io.StringIO()
                self.assertEqual(run_status(
                    profile=PROFILE, operation_id=OPERATION, request=request,
                    stdout=self.stdout, stderr=self.stderr), 2)
                self.assertEqual(self.stdout.getvalue(), "")
                document = json.loads(self.stderr.getvalue())
                contract.validate_document(document)
                self.assertEqual(document["error"]["code"], expected)
                self.assertFalse(document["resumable"])


class OperationStatusSubprocessTests(unittest.TestCase):
    """Two fresh CLI processes resume observation of one persisted operation."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-operation-status-")
        self.database = _create_database(self.directory.name)
        self.server, self.thread = _serve(self.database)
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.directory.cleanup()

    def _invoke(self, *extra):
        return _run_cli("--profile", PROFILE, "--operation-id", OPERATION,
                        "--api", self.origin, *extra)

    def _document(self, process):
        lines = process.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, process.stdout)
        document = json.loads(lines[0])
        self.assertEqual(contract.validate_document(document), document)
        return document

    def test_two_fresh_processes_resume_observation_without_changing_state(self):
        before = _snapshot(self.database)
        first = self._invoke()
        second = self._invoke()

        self.assertEqual(first.returncode, 3, first.stderr)
        self.assertEqual(second.returncode, 3, second.stderr)
        self.assertEqual(first.stderr, "")
        self.assertEqual(second.stderr, "")
        documents = [self._document(first), self._document(second)]
        for document in documents:
            self.assertEqual(document["document"], "operation")
            self.assertEqual(document["operation_id"], OPERATION)
            self.assertEqual(document["state"], "RUNNING")
            self.assertFalse(document["terminal"])
            self.assertTrue(document["resumable"])
            self.assertEqual(document["profile_id"], PROFILE)
            self.assertEqual(document["api_origin"], self.origin)
            self.assertEqual(set(document), DOCUMENT_KEYS)
        # A client restart changes nothing but the observation timestamp.
        for name in DOCUMENT_KEYS - {"observed_at"}:
            self.assertEqual(documents[0][name], documents[1][name], name)
        self.assertEqual(_snapshot(self.database), before)

    def test_terminal_controls_through_the_real_entry_point(self):
        with closing(sqlite3.connect(self.database, timeout=5)) as connection:
            connection.execute(
                "UPDATE worker_operations SET state = 'COMPLETED', progress = 100, "
                "completed_at = '2026-12-14T00:00:00+00:00' WHERE id = ?", (OPERATION,))
            connection.commit()
        process = self._invoke()
        self.assertEqual(process.returncode, 0, process.stderr)
        document = self._document(process)
        self.assertTrue(document["terminal"])
        self.assertFalse(document["resumable"])
        self.assertEqual(document["state"], "COMPLETED")

        with closing(sqlite3.connect(self.database, timeout=5)) as connection:
            connection.execute(
                "UPDATE worker_operations SET state = 'FAILED', completed_at = NULL "
                "WHERE id = ?", (OPERATION,))
            connection.commit()
        failed = self._invoke()
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertEqual(self._document(failed)["state"], "FAILED")

    def test_wrong_profile_and_unknown_ids_share_the_not_found_document(self):
        responses = (
            _run_cli("--profile", FOREIGN_PROFILE, "--operation-id", OPERATION,
                     "--api", self.origin),
            _run_cli("--profile", PROFILE, "--operation-id", "operation-does-not-exist",
                     "--api", self.origin),
            _run_cli("--profile", "no-such-profile", "--operation-id", OPERATION,
                     "--api", self.origin),
        )
        bodies = set()
        for process in responses:
            self.assertEqual(process.returncode, 2, process.stderr)
            self.assertEqual(process.stdout, "")
            document = json.loads(process.stderr)
            contract.validate_document(document)
            self.assertEqual(document["error"]["code"],
                             contract.ERROR_CODE_OPERATION_NOT_FOUND)
            bodies.add(document["error"]["message"])
        self.assertEqual(len(bodies), 1, "foreign, unknown and unknown-profile share one answer")

    def test_unavailable_service_and_deadline_are_bounded(self):
        unavailable = _run_cli("--profile", PROFILE, "--operation-id", OPERATION,
                               "--api", _closed_origin())
        self.assertEqual(unavailable.returncode, 2, unavailable.stderr)
        self.assertEqual(unavailable.stdout, "")
        self.assertEqual(json.loads(unavailable.stderr)["error"]["code"],
                         contract.ERROR_CODE_OPERATION_UNAVAILABLE)

        slow_server, slow_thread = _serve(self.database, delay=2.0)
        try:
            slow_origin = f"http://127.0.0.1:{slow_server.server_address[1]}"
            started = time.monotonic()
            process = _run_cli("--profile", PROFILE, "--operation-id", OPERATION,
                               "--api", slow_origin, "--timeout", "0.3")
            elapsed = time.monotonic() - started
            self.assertEqual(process.returncode, 2, process.stderr)
            self.assertLess(elapsed, 1.5, "the absolute deadline must stop the read")
            self.assertEqual(json.loads(process.stderr)["error"]["code"],
                             contract.ERROR_CODE_OPERATION_UNAVAILABLE)
        finally:
            slow_server.shutdown()
            slow_server.server_close()
            slow_thread.join(timeout=3)

    def test_cli_syntax_refusal_is_versioned_for_status(self):
        process = _run_cli("--profile", PROFILE, "--api", self.origin)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        document = json.loads(process.stderr)
        contract.validate_document(document)
        self.assertEqual(document["error"]["code"], contract.ERROR_CODE_USAGE)

    def test_legacy_list_refusal_bytes_are_preserved(self):
        process = subprocess.run(
            [sys.executable, "-m", "cli.operation_progress", "list"],
            cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertEqual(process.stderr, '{"error":"operation progress unavailable"}\n')


if __name__ == "__main__":
    unittest.main()
