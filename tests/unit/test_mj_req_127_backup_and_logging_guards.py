"""Fail-closed tests for uvicorn access logging, RQ log sanitization, and backup artifact permissions."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import stat
import sys
import tempfile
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
        rq_logger = logging.getLogger("rq.worker")
        prior_rq_filters = list(rq_logger.filters)
        try:
            dummy = Mock(log=worker_logger)
            worker_main._install_rq_log_sanitizer(dummy)
            worker_main._install_rq_log_sanitizer(dummy)
            self.assertEqual(
                sum(isinstance(f, worker_main._RQLogSanitizer) for f in worker_logger.filters), 1
            )
            self.assertEqual(
                sum(isinstance(f, worker_main._RQLogSanitizer) for f in rq_logger.filters), 1
            )
        finally:
            worker_logger.filters.clear()
            rq_logger.filters[:] = prior_rq_filters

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
    def test_open_private_binary_refuses_existing_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "database.dump"
            target.write_bytes(b"existing")
            with self.assertRaises(FileExistsError):
                local_backup._open_private_binary(target)

    def test_open_private_binary_creates_owner_only_file_on_posix(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "database.dump"
            with local_backup._open_private_binary(target) as stream:
                stream.write(b"synthetic-dump")
            self.assertEqual(target.read_bytes(), b"synthetic-dump")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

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


if __name__ == "__main__":
    unittest.main()
