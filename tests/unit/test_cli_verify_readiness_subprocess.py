"""Readiness receipts bound to real fresh-subprocess outcomes (MJ-REF-040).

Each case runs the real CLI as a new process against an owned loopback synthetic
server, and records its own exact command, exit code, schema-validated stdout or
stderr document and a content digest. These receipts are for the readiness
surface only and are deliberately separate from the status-by-operation-id
receipts and from mocked unit collection.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest

from cli import contract

ROOT = Path(__file__).resolve().parents[2]

READY = {
    "status": "ready", "db_backend": "postgresql", "checks": {
        "configuration": True, "schema": True, "database": True, "queue": True,
        "scheduler": True, "worker": True,
        "workers": {"mjobs-application": True, "mjobs-company-discovery": True,
                    "mjobs-discovery": True, "mjobs-document": True},
        "private_marker": "SYNTHETIC_PRIVATE_READINESS",
    },
}
CONFIRMED_FAILURE = {
    "status": "ready", "db_backend": "postgresql", "checks": {
        "configuration": True, "schema": True, "database": False, "queue": True,
        "scheduler": True, "worker": True,
        "workers": {"mjobs-application": True, "mjobs-company-discovery": True,
                    "mjobs-discovery": True, "mjobs-document": True},
    },
}
INCOMPLETE = {
    "status": "ready", "db_backend": "postgresql", "checks": {
        "configuration": True, "schema": True, "database": True,
    },
}


def _serve(payload, *, status_code=200):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] != "/readiness":
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(payload).encode()
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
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


def _run(argv):
    command = [sys.executable, "-m", "cli.verify_readiness", *argv]
    completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True,
                               timeout=90)
    return command, completed


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ReadinessSubprocessReceiptTests(unittest.TestCase):
    """One real subprocess per evidence class, each its own receipt."""

    def _receipt(self, label, server_payload, expected_status, expected_exit,
                 expected_evidence, *, status_code=200):
        server, thread = _serve(server_payload, status_code=status_code)
        try:
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            command, completed = _run(["--json", "--api", origin, "--timeout", "5"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

        self.assertEqual(completed.returncode, expected_exit, completed.stderr)
        self.assertEqual(completed.stderr, "", "a readiness document goes to stdout")
        document = json.loads(completed.stdout)
        self.assertEqual(contract.validate_document(document), document)
        self.assertEqual(document["status"], expected_status)
        self.assertEqual(document["exit_code"], expected_exit)
        self.assertEqual(document["evidence"], expected_evidence)
        self.assertEqual(document["document"], "verification")
        self.assertEqual(document["api_origin"], origin)
        self.assertNotIn("SYNTHETIC_PRIVATE_READINESS", completed.stdout)
        receipt = {
            "receipt": f"readiness/{label}",
            "command": command,
            "exit_code": completed.returncode,
            "stream": "stdout",
            "document_sha256": _digest(completed.stdout),
            "document": document,
        }
        self.assertEqual(receipt["exit_code"], expected_exit)
        return receipt

    def test_ready_is_pass_exit_zero(self):
        receipt = self._receipt("ready", READY, "PASS", 0, "READY")
        self.assertEqual(receipt["document"]["provenance"]["source"],
                         "live_api_runtime_probe")
        self.assertTrue(all(value == "PASS"
                            for value in receipt["document"]["checks"].values()))

    def test_confirmed_failure_is_fail_exit_one(self):
        receipt = self._receipt("confirmed-failure", CONFIRMED_FAILURE, "FAIL", 1,
                                "CONFIRMED_NOT_READY")
        self.assertEqual(receipt["document"]["checks"]["PostgreSQL reachable"], "FAIL")

    def test_incomplete_is_not_run_exit_two(self):
        receipt = self._receipt("incomplete", INCOMPLETE, "NOT_RUN", 2, "INCOMPLETE")
        statuses = set(receipt["document"]["checks"].values())
        self.assertIn("PASS", statuses)
        self.assertIn("NOT_RUN", statuses)
        self.assertNotIn("FAIL", statuses)

    def test_unavailable_is_not_run_exit_two(self):
        origin = _closed_origin()
        command, completed = _run(["--json", "--api", origin, "--timeout", "1"])
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertEqual(completed.stderr, "")
        document = json.loads(completed.stdout)
        self.assertEqual(contract.validate_document(document), document)
        self.assertEqual((document["status"], document["exit_code"], document["evidence"]),
                         ("NOT_RUN", 2, "UNAVAILABLE"))
        self.assertTrue(all(value == "NOT_RUN" for value in document["checks"].values()))

    def test_confirmed_failure_wins_over_unavailable_siblings(self):
        receipt = self._receipt("mixed-blocker-and-unavailable", {
            "status": "ready", "db_backend": "postgresql",
            "checks": {"configuration": True, "database": False},
        }, "FAIL", 1, "CONFIRMED_NOT_READY")
        statuses = set(receipt["document"]["checks"].values())
        self.assertIn("FAIL", statuses)
        self.assertIn("NOT_RUN", statuses)

    def test_degraded_answer_is_a_confirmed_negative(self):
        payload = json.loads(json.dumps(READY))
        payload["status"] = "degraded"
        self._receipt("degraded", payload, "FAIL", 1, "CONFIRMED_NOT_READY")

    def test_http_error_is_unavailable_because_the_body_is_not_validated(self):
        """A non-200 response is refused before its body counts as evidence."""
        receipt = self._receipt("http-error", READY, "NOT_RUN", 2, "UNAVAILABLE",
                                status_code=503)
        self.assertTrue(all(value == "NOT_RUN"
                            for value in receipt["document"]["checks"].values()))

    def test_refusal_is_a_versioned_error_on_stderr_exit_two(self):
        command, completed = _run(["--json", "--api",
                                   "https://user:synthetic-secret@example.invalid"])
        self.assertEqual(completed.returncode, 2)
        self.assertEqual(completed.stdout, "")
        document = json.loads(completed.stderr)
        self.assertEqual(contract.validate_document(document), document)
        self.assertEqual(document["document"], "error")
        self.assertEqual(document["error"]["code"], contract.ERROR_CODE_API_INVALID)
        self.assertNotIn("synthetic-secret", completed.stderr)

    def test_dual_mode_control_on_the_same_incomplete_fixture(self):
        """Text keeps historical 0/1 while JSON keeps the truthful tri-state."""
        server, thread = _serve(INCOMPLETE)
        try:
            origin = f"http://127.0.0.1:{server.server_address[1]}"
            json_command, json_run = _run(["--json", "--api", origin, "--timeout", "5"])
            text_command, text_run = _run(["--api", origin, "--timeout", "5"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

        # Same owned fixture, same origin, two modes.
        self.assertIn(origin, json_command)
        self.assertIn(origin, text_command)
        self.assertNotIn("--json", text_command)
        self.assertEqual(text_run.returncode, 1, text_run.stderr)
        self.assertEqual(text_run.stderr, "")
        self.assertIn("[NOT_RUN]", text_run.stdout)
        self.assertFalse(text_run.stdout.lstrip().startswith("{"),
                         "text mode must not emit a JSON document")

        self.assertEqual(json_run.returncode, 2, json_run.stderr)
        self.assertEqual(json_run.stderr, "")
        document = json.loads(json_run.stdout)
        self.assertEqual(contract.validate_document(document), document)
        self.assertEqual((document["status"], document["exit_code"],
                          document["evidence"]), ("NOT_RUN", 2, "INCOMPLETE"))
        statuses = set(document["checks"].values())
        self.assertIn("PASS", statuses)
        self.assertIn("NOT_RUN", statuses)

    def test_dual_mode_control_on_the_same_unavailable_fixture(self):
        origin = _closed_origin()
        json_command, json_run = _run(["--json", "--api", origin, "--timeout", "1"])
        text_command, text_run = _run(["--api", origin, "--timeout", "1"])

        self.assertIn(origin, json_command)
        self.assertIn(origin, text_command)
        self.assertEqual(text_run.returncode, 1, text_run.stderr)
        self.assertEqual(text_run.stderr, "")
        self.assertIn("[NOT_RUN]", text_run.stdout)
        self.assertFalse(text_run.stdout.lstrip().startswith("{"))

        self.assertEqual(json_run.returncode, 2, json_run.stderr)
        self.assertEqual(json_run.stderr, "")
        document = json.loads(json_run.stdout)
        self.assertEqual(contract.validate_document(document), document)
        self.assertEqual((document["status"], document["exit_code"],
                          document["evidence"]), ("NOT_RUN", 2, "UNAVAILABLE"))

    def test_readiness_receipts_do_not_overlap_operation_receipts(self):
        """The two receipt families answer different questions and stay distinct."""
        readiness = self._receipt("separation", READY, "PASS", 0, "READY")
        self.assertEqual(readiness["document"]["document"], "verification")
        self.assertEqual(readiness["document"]["mode"], "READINESS")
        self.assertNotIn("operation_id", readiness["document"])
        self.assertFalse(readiness["document"]["resumable"])


if __name__ == "__main__":
    unittest.main()
