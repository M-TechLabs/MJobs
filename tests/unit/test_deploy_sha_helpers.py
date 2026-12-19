from __future__ import annotations

import io
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock

from cli.database_fingerprint import fingerprint
from cli.target_migration_head import _heads, head_from_source


class TargetMigrationHeadTests(unittest.TestCase):
    def test_resolves_one_head_and_rejects_unknown_parent_or_multiple_heads(self):
        self.assertEqual(_heads([
            ("a.py", b"revision = 'root'\ndown_revision = None\n"),
            ("b.py", b"revision = 'head'\ndown_revision = 'root'\n"),
        ]), "head")
        with self.assertRaises(ValueError):
            _heads([("a.py", b"revision = 'head'\ndown_revision = 'missing'\n")])
        with self.assertRaises(ValueError):
            _heads([("a.py", b"revision = 'one'\ndown_revision = None\n"),
                    ("b.py", b"revision = 'two'\ndown_revision = None\n")])

    def test_reads_repository_migrations(self):
        root = Path(__file__).resolve().parents[2]
        head = head_from_source(root)
        self.assertRegex(head, r"^[A-Za-z0-9_-]{1,64}$")


class DatabaseFingerprintTests(unittest.TestCase):
    def test_hashes_dump_stream_without_returning_database_content(self):
        fake = Mock()
        fake.stdout = io.BytesIO(b"synthetic database rows")
        fake.wait.return_value = 0
        captured = {}

        def popen(args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return fake

        result = fingerprint("mjobs-copy", popen=popen)
        self.assertRegex(result, r"^[0-9a-f]{64}$")
        self.assertEqual(captured["args"][2], "mjobs-copy-postgres-1")
        self.assertIs(captured["kwargs"]["stderr"], subprocess.DEVNULL)
        self.assertNotIn("synthetic database rows", result)

    def test_rejects_invalid_project_before_running_docker(self):
        popen = Mock(side_effect=AssertionError("must not invoke Docker"))
        with self.assertRaises(ValueError):
            fingerprint("mjobs-micro; rm -rf", popen=popen)
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
