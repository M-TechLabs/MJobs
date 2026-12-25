"""Fail-closed tests for uvicorn access logging, RQ log sanitization, and backup artifact permissions."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml

from cli import local_backup
from tools import exact_image_canary
from workers import main as worker_main


ROOT = Path(__file__).resolve().parents[2]
CANARY = "synthetic-mj127-log-canary-9f3a1c"


class UvicornAccessLogContractTests(unittest.TestCase):
    def test_compose_api_disables_uvicorn_access_log(self):
        compose = yaml.safe_load((ROOT / "compose.yml").read_text(encoding="utf-8"))
        command = compose["services"]["api"]["command"]
        self.assertIn("uvicorn", command)
        self.assertIn("--no-access-log", command)
        canary_command = list(exact_image_canary.SERVICE_EXECUTION["api"][1])
        self.assertEqual(command, canary_command)

    def test_app_access_log_guard_drops_synthetic_credential_request_line(self):
        import apps.api.main as api_main

        api_main.install_http_access_log_guard()
        logger = logging.getLogger("uvicorn.access")
        self.assertTrue(
            any(isinstance(f, api_main._SuppressHttpAccessLog) for f in logger.filters)
        )

        class Collect(logging.Handler):
            def __init__(self):
                super().__init__()
                self.records = []

            def emit(self, record):
                self.records.append(record)

        direct, root = Collect(), Collect()
        root_logger = logging.getLogger()
        previous_level = logger.level
        root_logger.addHandler(root)
        logger.addHandler(direct)
        logger.setLevel(logging.INFO)
        try:
            record = logger.makeRecord(
                "uvicorn.access", logging.INFO, __file__, 1,
                '%s - "%s %s HTTP/%s" %d',
                ("127.0.0.1", "GET", "/ready?token=" + CANARY, "1.1", 200),
                None,
            )
            # Negative control: an unfiltered access record contains the canary.
            self.assertIn(CANARY, logging.Formatter().format(record))
            logger.handle(record)
        finally:
            logger.removeHandler(direct)
            root_logger.removeHandler(root)
            logger.setLevel(previous_level)
        self.assertEqual(direct.records, [])
        self.assertEqual(root.records, [])

    def test_real_uvicorn_access_log_drops_synthetic_credential_query(self):
        import http.client
        import socket
        import threading
        import time

        import uvicorn
        from fastapi import FastAPI

        import apps.api.main as api_main

        app = FastAPI()

        @app.get("/ready")
        def ready():
            return {"status": "ready"}

        class Collect(logging.Handler):
            def __init__(self):
                super().__init__()
                self.records = []

            def emit(self, record):
                self.records.append(record)

        logger = logging.getLogger("uvicorn.access")
        handler = Collect()
        previous_level = logger.level
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="info", access_log=True, log_config=None,
            headers=[("Connection", "close")]))
        api_main.install_http_access_log_guard()
        previous_filters = list(logger.filters)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 20
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("synthetic uvicorn fixture failed to start")
                time.sleep(0.02)

            def request():
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    connection.request("GET", "/ready?token=" + CANARY)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read()), {"status": "ready"})
                finally:
                    connection.close()

            request()
            self.assertEqual(handler.records, [])
            # Negative control: with the guard removed, the real uvicorn access
            # logger emits the query-string credential.
            logger.filters[:] = [
                existing for existing in logger.filters
                if not isinstance(existing, api_main._SuppressHttpAccessLog)
            ]
            try:
                request()
            finally:
                logger.filters[:] = previous_filters
            self.assertTrue(any(
                CANARY in record.getMessage() for record in handler.records))
        finally:
            server.should_exit = True
            thread.join(timeout=20)
            sock.close()
            logger.removeHandler(handler)
            logger.setLevel(previous_level)
            logger.filters[:] = previous_filters
        self.assertFalse(thread.is_alive())


class RQWorkerLogSanitizationTests(unittest.TestCase):
    def _filter_record(self, msg, args=(), level=logging.ERROR, exc_info=None):
        sanitizer = worker_main._RQLogSanitizer()
        record = logging.LogRecord(
            name="rq.worker", level=level, pathname=__file__, lineno=1,
            msg=msg, args=args, exc_info=exc_info,
        )
        self.assertTrue(sanitizer.filter(record))
        formatter = logging.Formatter()
        return formatter.format(record), record

    def test_worker_log_sanitizer_redacts_result_payload_message_and_exceptions(self):
        cases = [
            ("Worker %s: result: %r", ("w1", {"secret": CANARY}), logging.DEBUG),
            ("Worker %s: received message: %s", ("w1", f"token={CANARY}"), logging.DEBUG),
            ("Worker %s: job %s: exception raised while executing (%s)\n%s",
             ("w1", "job-1", "workers.tasks.execute_operation", f"RuntimeError: {CANARY}"),
             logging.ERROR),
            ("Worker %s: job %s failed (%s)", ("w1", "job-1", f"ValueError: {CANARY}"),
             logging.WARNING),
        ]
        for msg, args, level in cases:
            with self.subTest(msg=msg):
                rendered, _ = self._filter_record(msg, args, level=level)
                self.assertNotIn(CANARY, rendered)
                self.assertIn("<redacted>", rendered)

    def test_worker_log_sanitizer_strips_exc_info_and_keeps_type_name(self):
        try:
            raise RuntimeError(f"boom {CANARY}")
        except RuntimeError:
            exc_info = sys.exc_info()
        rendered, record = self._filter_record(
            "Worker %s: failed to persist failure of job %s",
            ("w1", "job-1"),
            exc_info=exc_info,
        )
        self.assertNotIn(CANARY, rendered)
        self.assertIsNone(record.exc_info)
        self.assertIsNone(record.exc_text)
        self.assertIn("exception=RuntimeError", rendered)

    def test_worker_log_sanitizer_fails_closed_on_unexpected_args_shape(self):
        rendered, _ = self._filter_record("Worker %s: result: %r", (), level=logging.DEBUG)
        self.assertEqual(rendered, "Worker: <redacted>")

    def test_install_rq_log_sanitizer_is_idempotent(self):
        worker_logger = logging.getLogger("mjobs.test.rq_worker_sanitizer")
        worker_logger.filters.clear()
        loggers = [worker_logger, *(
            logging.getLogger(name) for name in worker_main._RQLogSanitizer._LOGGERS)]
        saved = [(logger, list(logger.filters)) for logger in loggers]
        try:
            dummy = Mock(log=worker_logger)
            worker_main._install_rq_log_sanitizer(dummy)
            worker_main._install_rq_log_sanitizer(dummy)
            for logger in loggers:
                self.assertEqual(
                    sum(isinstance(f, worker_main._RQLogSanitizer)
                        for f in logger.filters),
                    1,
                    logger.name,
                )
        finally:
            for logger, filters in saved:
                logger.filters[:] = filters

    def test_actual_rq_failed_job_and_result_logs_redact_payload_and_record_extras(self):
        from rq import Worker

        class Collect(logging.Handler):
            def __init__(self):
                super().__init__()
                self.records = []

            def emit(self, record):
                self.records.append(record)

        connection = Mock()
        connection.connection_pool.connection_kwargs = {"socket_timeout": 100000}
        worker = Worker(["synthetic-queue"], connection=connection, prepare_for_work=False)
        loggers = [logging.getLogger(name)
                   for name in worker_main._RQLogSanitizer._LOGGERS]
        saved_loggers = [(logger, list(logger.filters), logger.level) for logger in loggers]
        root = logging.getLogger()
        previous_root_level = root.level
        handler = Collect()
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            worker_main._install_rq_log_sanitizer(worker)
            for logger in loggers:
                logger.setLevel(logging.DEBUG)
            job = SimpleNamespace(
                func_name="workers.tasks.execute_operation",
                args=(CANARY,), kwargs={"token": CANARY},
                origin="synthetic-queue", id="job-1",
            )
            try:
                raise RuntimeError("boom " + CANARY)
            except RuntimeError:
                worker.handle_exception(job, *sys.exc_info())
            logging.getLogger("rq.job").debug(
                "Job %s: handling failure: %s", "job-1",
                "Traceback (most recent call last): RuntimeError(" + CANARY + ")",
            )
            logging.getLogger("rq.worker").debug(
                "Worker %s: result: %r", "w1", {"secret": CANARY})
        finally:
            root.removeHandler(handler)
            root.setLevel(previous_root_level)
            for logger, filters, level in saved_loggers:
                logger.filters[:] = filters
                logger.setLevel(level)
        rq_records = [record for record in handler.records
                      if record.name.startswith("rq.")]
        self.assertTrue(any("<redacted>" in record.getMessage() for record in rq_records))
        self.assertTrue(any(record.name == "rq.job" for record in rq_records))
        for record in rq_records:
            formatted = logging.Formatter("%(asctime)s %(message)s").format(record)
            self.assertNotIn(CANARY, formatted)
            self.assertNotIn(CANARY, repr(record.__dict__))
            self.assertNotIn("arguments", record.__dict__)
            self.assertNotIn("kwargs", record.__dict__)
            self.assertIsNone(record.exc_info)
            self.assertIsNone(record.exc_text)

    def test_rq_registry_cleanup_keeps_job_and_error_class_but_redacts_payloads(self):
        sanitizer = worker_main._RQLogSanitizer()
        job_id = "synthetic-job-7f1a"
        record = logging.LogRecord(
            name="rq.registry", level=logging.WARNING, pathname=__file__, lineno=1,
            msg="%s cleanup: %s %s",
            args=(
                "FailedJobRegistry", job_id,
                "Moved to FailedJobRegistry, due to AbandonedJobError, "
                "at 2026-12-25T00:00:00Z",
            ),
            exc_info=None,
        )
        self.assertTrue(sanitizer.filter(record))
        rendered = logging.Formatter("%(asctime)s %(message)s").format(record)
        self.assertIn(job_id, rendered)
        self.assertIn("AbandonedJobError", rendered)
        self.assertNotIn("2026-12-25T00:00:00Z", rendered)

        leaked = logging.LogRecord(
            name="rq.registry", level=logging.WARNING, pathname=__file__, lineno=1,
            msg="%s cleanup: %s %s",
            args=("FailedJobRegistry", job_id, "RuntimeError(" + CANARY + ")"),
            exc_info=None,
        )
        self.assertTrue(sanitizer.filter(leaked))
        self.assertNotIn(CANARY, leaked.getMessage())
        self.assertIn(job_id, leaked.getMessage())

        for error in ("CustomerEmail", "AbandonedJobErrorish",
                      "SecretTokenError", "RuntimeError"):
            with self.subTest(error=error):
                adversarial = logging.LogRecord(
                    name="rq.registry", level=logging.WARNING,
                    pathname=__file__, lineno=1,
                    msg="%s cleanup: %s %s",
                    args=(
                        "FailedJobRegistry", job_id,
                        f"Moved to FailedJobRegistry, due to {error}, "
                        f"at 2026-12-25T00:00:00Z {CANARY}",
                    ),
                    exc_info=None,
                )
                self.assertTrue(sanitizer.filter(adversarial))
                rendered = logging.Formatter("%(asctime)s %(message)s").format(
                    adversarial)
                self.assertIn(job_id, rendered)
                self.assertIn("<redacted>", rendered)
                self.assertNotIn(error, rendered)
                self.assertNotIn(CANARY, rendered)

        trailing_payload = logging.LogRecord(
            name="rq.registry", level=logging.WARNING, pathname=__file__, lineno=1,
            msg="%s cleanup: %s %s",
            args=(
                "FailedJobRegistry", job_id,
                "Moved to FailedJobRegistry, due to AbandonedJobError, at "
                "2026-12-25T00:00:00Z " + CANARY,
            ),
            exc_info=None,
        )
        self.assertTrue(sanitizer.filter(trailing_payload))
        rendered = logging.Formatter("%(asctime)s %(message)s").format(
            trailing_payload)
        self.assertIn(job_id, rendered)
        self.assertIn("AbandonedJobError", rendered)
        self.assertNotIn(CANARY, rendered)
        self.assertNotIn("2026-12-25T00:00:00Z", rendered)

    def test_worker_startup_disables_job_description_logging(self):
        store = Mock()
        store.engine = Mock()
        worker = Mock()
        worker.log = logging.getLogger("mjobs.test.rq_worker_startup")
        redis = Mock()
        stopped = Mock()
        stopped.is_set.return_value = True
        thread = Mock()
        environment = {
            "MJOBS_DATABASE_URL": "sqlite:///unused.db",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_WORKER_QUEUE": "mjobs-application",
            "MJOBS_OPERATION_MODE": "FIXTURE",
            **{"MJOBS_" + category.upper() + "_CONCURRENCY": "1"
               for category in worker_main.CATEGORIES},
        }
        with patch.dict(os.environ, environment, clear=True), \
                patch("workers.main.Redis.from_url", return_value=redis), \
                patch("workers.main.Worker", return_value=worker) as worker_cls, \
                patch("workers.main.threading.Event", return_value=stopped), \
                patch("workers.main.threading.Thread", return_value=thread), \
                patch("workers.main.configure_operation_logger"), \
                patch("workers.main.timeout"), \
                patch("workers.main.category_limit"), \
                patch("workers.main.configured_extension_registry_module", return_value=None), \
                patch("workers.main.configured_source_registry"), \
                patch("workers.main.configured_application_registry"):
            worker_main._run_with_store(store, "FIXTURE", "WARNING")
        self.assertEqual(worker_cls.call_args.kwargs.get("log_job_description"), False)
        self.assertTrue(
            any(isinstance(f, worker_main._RQLogSanitizer) for f in worker.log.filters)
        )
        worker.log.filters.clear()


class BackupArtifactPermissionTests(unittest.TestCase):
    @staticmethod
    def _windows_file_acl(path):
        import msvcrt
        from services.documents import private_storage

        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            handle = msvcrt.get_osfhandle(descriptor)
            advapi, kernel, wintypes = private_storage._win32()
            owner, trustees = private_storage._dacl_sid_sets(handle)
            current = private_storage._token_user_sid(advapi, kernel, wintypes)
            return (private_storage.file_handle_acl_verdict(handle),
                    owner == current, trustees, current)
        finally:
            os.close(descriptor)

    @staticmethod
    def _create_artifact_tree(root):
        documents = root / "documents"
        documents.mkdir(parents=True)
        configuration = root / "configuration"
        configuration.mkdir()
        mock = root / "mock"
        mock.mkdir()
        (root / "database.dump").write_bytes(b"synthetic-postgres-dump")
        (documents / "resume.pdf").write_bytes(b"synthetic-document")
        (configuration / "runtime.json").write_text("{}", encoding="utf-8")
        (mock / "receipts.json").write_text("{}", encoding="utf-8")
        (root / "manifest.json").write_text("{}", encoding="utf-8")

    @staticmethod
    def _broaden_artifact_tree(root):
        if os.name == "nt":
            for path in [root, *sorted(root.rglob("*"))]:
                subprocess.run(
                    ["icacls", str(path), "/grant", "*S-1-1-0:(R)"],
                    capture_output=True, text=True, check=True, timeout=30,
                )
            return
        os.chmod(root, 0o755)
        for path in sorted(root.rglob("*")):
            os.chmod(path, 0o755 if path.is_dir() else 0o644)

    def _assert_private_artifact_tree(self, root):
        root = Path(root)
        if os.name == "posix":
            for path in [root, *sorted(root.rglob("*"))]:
                self.assertEqual(
                    stat.S_IMODE(path.stat().st_mode),
                    0o700 if path.is_dir() else 0o600,
                    path,
                )
            return
        from services.documents import private_storage

        for path in [root, *sorted(root.rglob("*"))]:
            if path.is_dir():
                private_storage.require_private_directory(path)
            else:
                verdict, owner_current, trustees, current = self._windows_file_acl(path)
                self.assertEqual(verdict, "private", path)
                self.assertTrue(owner_current, path)
                self.assertEqual(trustees, [(0, 0, current)], path)

    def test_open_private_binary_refuses_existing_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "database.dump"
            target.write_bytes(b"existing")
            with self.assertRaises(FileExistsError):
                local_backup._open_private_binary(target)

    def test_open_private_binary_creates_owner_only_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "database.dump"
            with local_backup._open_private_binary(target) as stream:
                stream.write(b"synthetic-dump")
            self.assertEqual(target.read_bytes(), b"synthetic-dump")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            else:
                verdict, owner_current, trustees, current = self._windows_file_acl(target)
                self.assertEqual(verdict, "private")
                self.assertTrue(owner_current)
                self.assertEqual(trustees, [(0, 0, current)])

    def test_restrict_private_artifact_tree_rejects_missing_or_file_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "missing"
            with self.assertRaises(local_backup.BackupError):
                local_backup._restrict_private_artifact_tree(missing)
            file_root = Path(temporary) / "file.txt"
            file_root.write_text("x", encoding="utf-8")
            with self.assertRaises(local_backup.BackupError):
                local_backup._restrict_private_artifact_tree(file_root)

    @unittest.skipUnless(os.name == "posix", "POSIX mode enforcement check")
    def test_restrict_private_artifact_tree_tightens_modes_and_refuses_hardlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "archive"
            docs = root / "documents"
            docs.mkdir(parents=True, mode=0o755)
            os.chmod(root, 0o755)
            os.chmod(docs, 0o755)
            dump = root / "database.dump"
            dump.write_bytes(b"synthetic")
            os.chmod(dump, 0o644)
            doc = docs / "resume.pdf"
            doc.write_bytes(b"synthetic")
            os.chmod(doc, 0o644)

            local_backup._restrict_private_artifact_tree(root)
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(docs.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(dump.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(doc.stat().st_mode), 0o600)

            alias = Path(temporary) / "alias.dump"
            os.link(dump, alias)
            with self.assertRaises(local_backup.BackupError):
                local_backup._restrict_private_artifact_tree(root)

    @unittest.skipUnless(os.name == "posix", "POSIX symlink refusal check")
    def test_restrict_private_artifact_tree_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "archive"
            root.mkdir(mode=0o700)
            outside = Path(temporary) / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            (root / "leak.txt").symlink_to(outside)
            with self.assertRaises(local_backup.BackupError):
                local_backup._restrict_private_artifact_tree(root)

    def test_restore_verified_snapshot_protects_mock_receipt_permissions(self):
        calls = []

        def fake_compose(project, *args, **kwargs):
            calls.append(args)
            return b""

        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary)
            (archive / "documents").mkdir()
            (archive / "database.dump").write_bytes(b"dump")
            (archive / "mock").mkdir()
            (archive / "mock" / "receipts.json").write_text("{}", encoding="utf-8")
            manifest = {
                "schema_version": 3,
                "source_project": "mjobs-src",
                "operation_mode": "FIXTURE",
                "alembic_revision": "rev1",
                "compose_sha256": local_backup.checksum(ROOT / "compose.yml"),
                "files": {
                    "database.dump": local_backup.checksum(archive / "database.dump"),
                    "mock/receipts.json": local_backup.checksum(archive / "mock" / "receipts.json"),
                },
            }
            (archive / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with patch.object(local_backup, "_config", return_value={}), \
                    patch.object(local_backup, "_compose", side_effect=fake_compose), \
                    patch.object(local_backup, "_volumes", return_value=[]), \
                    patch.object(local_backup, "_run", return_value=b""), \
                    patch.object(local_backup, "_container", return_value="container-id"), \
                    patch.object(local_backup, "_sql", side_effect=["0", "rev1", "FIXTURE", "[]"]), \
                    patch.object(local_backup, "require_empty_target"):
                local_backup._restore_verified_snapshot(
                    archive, manifest, "mjobs-dst", 18700, start_application=False,
                )
        self.assertTrue(
            any("/data/receipts.json" in args and "chown" in args for args in calls),
            calls,
        )
        self.assertTrue(
            any("/data/receipts.json" in args and "chmod" in args and "600" in args
                for args in calls),
            calls,
        )

    def test_restrict_private_artifact_tree_enforces_private_permissions_on_every_platform(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "archive"
            self._create_artifact_tree(root)
            self._broaden_artifact_tree(root)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE((root / "database.dump").stat().st_mode), 0o644)
            else:
                self.assertEqual(self._windows_file_acl(root / "database.dump")[0], "broad")

            local_backup._restrict_private_artifact_tree(root)
            self._assert_private_artifact_tree(root)

            # Restriction is idempotent and preserves artifact bytes.
            local_backup._restrict_private_artifact_tree(root)
            self._assert_private_artifact_tree(root)
            self.assertEqual((root / "database.dump").read_bytes(), b"synthetic-postgres-dump")
            self.assertEqual((root / "documents" / "resume.pdf").read_bytes(), b"synthetic-document")

    def test_restrict_private_artifact_tree_refuses_hardlink_on_every_platform(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "archive"
            root.mkdir()
            dump = root / "database.dump"
            dump.write_bytes(b"synthetic-postgres-dump")
            os.link(dump, Path(temporary) / "alias.dump")
            with self.assertRaises(local_backup.BackupError):
                local_backup._restrict_private_artifact_tree(root)
            self.assertEqual(dump.read_bytes(), b"synthetic-postgres-dump")

    def test_create_backup_artifacts_are_owner_only_on_every_platform(self):
        from tests.unit.test_backup_config_snapshot import SAFE_SETTINGS

        states = {service: "exited" for service in local_backup.WRITERS}
        states["postgres"] = "running"

        def fake_compose(_project, *_arguments, stdout=None, **_kwargs):
            if stdout is not None:
                stdout.write(b"synthetic-database-dump")
            return b""

        def fake_run(command, **_kwargs):
            if command[:2] == ["docker", "inspect"]:
                return json.dumps([]).encode("utf-8")
            self.assertEqual(command[:2], ["docker", "cp"])
            destination = Path(command[-1])
            (destination / "synthetic.pdf").write_bytes(b"synthetic-document")
            return b""

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "backup"
            with patch.object(local_backup, "_config", return_value={}), \
                 patch.object(local_backup, "_service_states", return_value=states), \
                 patch.object(local_backup, "_container",
                              return_value="synthetic-api-container"), \
                 patch.object(local_backup, "_sql",
                              side_effect=("PERSONAL", "synthetic-revision")), \
                 patch.object(local_backup, "_compose", side_effect=fake_compose), \
                 patch.object(local_backup, "_run", side_effect=fake_run), \
                 patch.object(local_backup, "_runtime_configuration_snapshot", return_value={
                     "schema_version": 1,
                     "operation_mode": "PERSONAL",
                     "settings": dict(SAFE_SETTINGS),
                 }):
                manifest = local_backup.create_backup("synthetic-source", archive)
            self.assertEqual(local_backup.verify_backup(archive), manifest)
            self._assert_private_artifact_tree(archive)
            self.assertEqual((archive / "database.dump").read_bytes(),
                             b"synthetic-database-dump")

    def test_restore_snapshot_artifacts_are_owner_only_before_docker_use(self):
        from tests.unit.test_local_backup import LocalBackupTests

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            archive.mkdir()
            manifest = LocalBackupTests.archive_fixture(archive)
            checked = []

            def fake_compose(_project, *_arguments, **_kwargs):
                return b""

            def fake_run(arguments, **_kwargs):
                if arguments[:2] == ["docker", "cp"]:
                    candidate = Path(arguments[2]).resolve()
                    while not candidate.name.startswith("mjobs-restore-snapshot-"):
                        candidate = candidate.parent
                    self._assert_private_artifact_tree(candidate)
                    checked.append(candidate)
                return b""

            with patch.object(local_backup, "_config", return_value={}), \
                 patch.object(local_backup, "_compose", side_effect=fake_compose), \
                 patch.object(local_backup, "_run", side_effect=fake_run), \
                 patch.object(local_backup, "_sql",
                              side_effect=("0", "synthetic-revision", "PERSONAL")), \
                 patch.object(local_backup, "_volumes", return_value=[]), \
                 patch.object(local_backup, "_container",
                              return_value="synthetic-api-container"), \
                 patch.object(local_backup, "_wait_ready"):
                restored = local_backup.restore_backup(
                    archive, "synthetic-restored", 18712, start_application=False)
            self.assertEqual(restored, manifest)
            self.assertTrue(checked)
            self.assertTrue(all(not path.exists() for path in checked))


if __name__ == "__main__":
    unittest.main()
