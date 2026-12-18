"""Explicit private retention snapshots never change ordinary backup or runtime policy."""
import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cli import local_backup

SAFE_SETTINGS = {
    "MJOBS_OPERATION_MODE": "PERSONAL",
    "MJOBS_COMPOSE_MOCK": "0",
    "MJOBS_SOURCE_COLLECTION_CONCURRENCY": "2",
    "MJOBS_COMPANY_DISCOVERY_CONCURRENCY": "1",
    "MJOBS_AI_CONCURRENCY": "1",
    "MJOBS_DOCUMENT_GENERATION_CONCURRENCY": "1",
    "MJOBS_APPLICATION_AUTOMATION_CONCURRENCY": "1",
    "MJOBS_TRANSIENT_RETENTION_INTERVAL_SECONDS": "86400",
}


PRIVATE_SENTINEL = "synthetic-never-archive-secret"


def retention_config():
    return {
        "configured_root": "/data/private-transient",
        "allowed_roots": ["/data/private-transient"],
        "rules": [{"id": "debug", "category": "DEBUG_SCREENSHOT",
                   "relative_root": "debug", "pattern": "debug-*.png", "max_age_days": 7}],
        "summary_path": "/data/private-transient/retention-summary.json",
        "dry_run": True, "prune_enabled": False,
    }


class PrivateRetentionBackupTests(unittest.TestCase):
    def capture(self, archive, *, opt_in, raw=None, events=None):
        events = events if events is not None else []
        states = {service: "exited" for service in local_backup.WRITERS}
        states["postgres"] = "running"
        raw = json.dumps(retention_config()) if raw is None else raw
        entries = ["MJOBS_TRANSIENT_RETENTION_CONFIG=" + raw,
                   "MJOBS_CREDENTIAL_ENCRYPTION_KEY=" + PRIVATE_SENTINEL,
                   "PRIVATE_OVERRIDE=" + PRIVATE_SENTINEL]

        def run(command, **kwargs):
            if command[1] == "inspect":
                events.append("inspect-retention")
                return json.dumps(entries).encode()
            events.append("copy-documents")
            destination = Path(command[-1])
            for name, content in (("uploads/original.txt", b"synthetic uploaded original"),
                                  ("generated/resume.txt", b"synthetic generated resume"),
                                  ("generated/cover-letter.txt", b"synthetic generated cover letter")):
                target = destination / name; target.parent.mkdir(exist_ok=True)
                target.write_bytes(content)
            return b""

        def dump(*args, stdout=None, **kwargs):
            events.append("dump"); stdout.write(b"synthetic-database-dump"); return b""

        with patch.object(local_backup, "_config", return_value={}), \
             patch.object(local_backup, "_service_states", return_value=states), \
             patch.object(local_backup, "_container", return_value="synthetic-api"), \
             patch.object(local_backup, "_sql", side_effect=("PERSONAL", "synthetic-revision")), \
             patch.object(local_backup, "_runtime_configuration_snapshot", return_value={
                 "schema_version": 1, "operation_mode": "PERSONAL", "settings": SAFE_SETTINGS}), \
             patch.object(local_backup, "_compose", side_effect=dump), \
             patch.object(local_backup, "_run", side_effect=run), \
             patch.object(local_backup, "_require_private_configuration_archive",
                          side_effect=lambda *args, **kwargs: events.append("private-archive")):
            manifest = local_backup.create_backup("synthetic-source", archive,
                                                 include_retention_config=opt_in)
        return manifest

    def test_posix_archive_validation_preserves_values_without_host_checks_or_execution(self):
        value = retention_config()
        with patch.object(Path, "exists", side_effect=AssertionError("host lookup")):
            self.assertEqual(local_backup._validate_retention_configuration(json.dumps(value)), value)

    def test_missing_malformed_duplicate_unknown_and_invalid_rule_refuse_without_values(self):
        invalid = []
        for mutation in (
            lambda x: x.update(unknown=PRIVATE_SENTINEL),
            lambda x: x["rules"][0].update(secret=PRIVATE_SENTINEL),
            lambda x: x["rules"][0].update(relative_root="../uploads"),
            lambda x: x["rules"][0].update(pattern="*"),
            lambda x: x["rules"][0].update(max_age_days=True),
            lambda x: x.update(configured_root="relative"),
            lambda x: x.update(summary_path="/data/private-transient/debug/summary.json"),
        ):
            value = copy.deepcopy(retention_config()); mutation(value); invalid.append(json.dumps(value))
        invalid += [None, "", "{", '{"configured_root":"a","configured_root":"b"}',
                    "x" * (16 * 1024 + 1), "[" * 8100 + "]" * 8100]
        for value in invalid:
            with self.subTest(kind=type(value).__name__), self.assertRaises(local_backup.BackupError) as error:
                local_backup._validate_retention_configuration(value)
            self.assertNotIn(PRIVATE_SENTINEL, str(error.exception))
            self.assertNotIn("private-transient", str(error.exception))

    def test_capture_retains_only_named_field_and_does_not_mutate_environment(self):
        raw = json.dumps(retention_config())
        entries = ["MJOBS_TRANSIENT_RETENTION_CONFIG=" + raw,
                   "MJOBS_CREDENTIAL_ENCRYPTION_KEY=" + PRIVATE_SENTINEL,
                   "UNRELATED_PRIVATE_VALUE=" + PRIVATE_SENTINEL]
        before = dict(os.environ)
        with patch.object(local_backup, "_run", return_value=json.dumps(entries).encode()):
            self.assertEqual(local_backup._retention_configuration_snapshot("synthetic-api"), retention_config())
        self.assertEqual(dict(os.environ), before)

    def test_capture_missing_or_duplicate_named_setting_refuses(self):
        for entries in ([], ["MJOBS_TRANSIENT_RETENTION_CONFIG="],
                        ["MJOBS_TRANSIENT_RETENTION_CONFIG={}"] * 2):
            with patch.object(local_backup, "_run", return_value=json.dumps(entries).encode()), \
                 self.assertRaises(local_backup.BackupError):
                local_backup._retention_configuration_snapshot("synthetic-api")

    def test_capture_ignores_compose_unset_passthrough_but_refuses_bare_setting(self):
        raw = json.dumps(retention_config())
        entries = ["MJOBS_BROWSER_COLLECTION_QUIET_HOURS",
                   "MJOBS_TRANSIENT_RETENTION_CONFIG=" + raw]
        with patch.object(local_backup, "_run", return_value=json.dumps(entries).encode()):
            self.assertEqual(local_backup._retention_configuration_snapshot("synthetic-api"), retention_config())
        for invalid in (
            entries + ["MJOBS_TRANSIENT_RETENTION_CONFIG"],
            ["MJOBS_TRANSIENT_RETENTION_CONFIG"],
            ["MJOBS_BROWSER_COLLECTION_QUIET_HOURS", ""],
        ):
            with self.subTest(entries=invalid), patch.object(
                    local_backup, "_run", return_value=json.dumps(invalid).encode()), \
                 self.assertRaises(local_backup.BackupError):
                local_backup._retention_configuration_snapshot("synthetic-api")

    def test_opt_in_archive_checksums_distinct_categories_and_private_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"; events = []
            manifest = self.capture(archive, opt_in=True, events=events)
            self.assertLess(events.index("private-archive"), events.index("inspect-retention"))
            self.assertEqual(manifest["schema_version"], 2)
            expected = {"database.dump", "documents/uploads/original.txt",
                        "documents/generated/resume.txt", "documents/generated/cover-letter.txt",
                        *local_backup.CONFIGURATION_FILES, local_backup.PRIVATE_RETENTION_PATH}
            self.assertEqual(set(manifest["files"]), expected)
            for name, digest in manifest["files"].items():
                self.assertEqual(local_backup.checksum(archive / name), digest)
            self.assertEqual(json.loads((archive / local_backup.PRIVATE_RETENTION_PATH).read_text()), retention_config())
            self.assertEqual((archive / local_backup.PRIVATE_RETENTION_PATH).read_bytes(),
                             (json.dumps(retention_config(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            self.assertNotIn(PRIVATE_SENTINEL, "".join(p.read_text() for p in archive.rglob("*") if p.is_file()))
            with patch.object(local_backup, "_require_private_configuration_archive") as private:
                self.assertEqual(local_backup.verify_backup(archive), manifest)
                private.assert_called_once_with(archive.resolve(), complete=True)

    def test_default_archive_has_no_private_member_or_extra_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"; events = []
            manifest = self.capture(archive, opt_in=False, events=events)
            self.assertNotIn("private-archive", events)
            self.assertNotIn("inspect-retention", events)
            self.assertNotIn("configuration/retention.json", manifest["files"])
            self.assertEqual(local_backup.verify_backup(archive), manifest)

    def test_invalid_opt_in_configuration_stops_before_dump_and_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"; events = []
            with self.assertRaises(local_backup.BackupError):
                self.capture(archive, opt_in=True, raw="{", events=events)
            self.assertNotIn("dump", events)
            self.assertNotIn("copy-documents", events)
            self.assertFalse(archive.exists())

    def test_valid_compact_config_expansion_refuses_before_dump_or_copy(self):
        value = retention_config()
        value["rules"] = [dict(value["rules"][0], id=f"rule-{index}",
                               relative_root=f"debug-{index}") for index in range(100)]
        raw = json.dumps(value, separators=(",", ":"))
        self.assertLessEqual(len(raw.encode("utf-8")), 16 * 1024)
        self.assertGreater(len((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")), 16 * 1024)
        self.assertEqual(local_backup._validate_retention_configuration(raw), value)
        before = dict(os.environ)
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"; events = []
            with self.assertRaises(local_backup.BackupError) as error:
                self.capture(archive, opt_in=True, raw=raw, events=events)
            self.assertNotIn("dump", events)
            self.assertNotIn("copy-documents", events)
            self.assertFalse(archive.exists())
            self.assertFalse(any(Path(directory).iterdir()))
            self.assertNotIn("private-transient", str(error.exception))
        self.assertEqual(dict(os.environ), before)

    def test_optional_verify_revalidates_content_even_with_matching_checksum(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            manifest = self.capture(archive, opt_in=True)
            path = archive / local_backup.PRIVATE_RETENTION_PATH
            value = retention_config(); value["rules"][0]["secret"] = PRIVATE_SENTINEL
            path.write_text(json.dumps(value))
            manifest["files"][local_backup.PRIVATE_RETENTION_PATH] = local_backup.checksum(path)
            (archive / "manifest.json").write_text(json.dumps(manifest))
            with patch.object(local_backup, "_require_private_configuration_archive"), \
                 self.assertRaises(local_backup.BackupError) as error:
                local_backup.verify_backup(archive)
            self.assertNotIn(PRIVATE_SENTINEL, str(error.exception))

    def test_unsafe_private_parent_refuses_before_environment_or_docker(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(local_backup, "_require_private_configuration_archive",
                              side_effect=local_backup.BackupError("private refusal")), \
                 patch.object(local_backup, "_config") as config, \
                 patch.object(local_backup, "_run") as run, \
                 self.assertRaises(local_backup.BackupError):
                local_backup.create_backup("synthetic-source", Path(directory) / "new",
                                           include_retention_config=True)
            config.assert_not_called(); run.assert_not_called()

    def test_cli_opt_in_and_notices_never_display_values(self):
        for flag in ([], ["--include-retention-config"]):
            manifest = {"files": {local_backup.PRIVATE_RETENTION_PATH: "0" * 64}, "operation_mode": "PERSONAL"}
            with patch("sys.argv", ["backup", "backup", "--project", "synthetic-source",
                                    "--archive", "synthetic-archive", *flag]), \
                 patch.object(local_backup, "create_backup", return_value=manifest) as create:
                output = io.StringIO()
                with redirect_stdout(output): self.assertEqual(local_backup.main(), 0)
                self.assertEqual(create.call_args.kwargs, {"include_retention_config": True} if flag else {})
                self.assertNotIn("/data/private-transient", output.getvalue())
                self.assertNotIn(PRIVATE_SENTINEL, output.getvalue())


    def test_non_boolean_opt_in_refuses_before_runtime_inspection(self):
        with tempfile.TemporaryDirectory() as directory:
            for opt_in in (1, "true", None):
                with self.subTest(opt_in=opt_in), \
                     patch.object(local_backup, "_config") as config:
                    with self.assertRaises(local_backup.BackupError):
                        local_backup.create_backup("synthetic-source", Path(directory) / "new",
                                                   include_retention_config=opt_in)
                    config.assert_not_called()

    def test_private_acl_inspection_failure_does_not_expose_path_or_os_detail(self):
        from cli import migration_precondition

        for complete, helper in ((False, "require_private_parent"), (True, "require_private_archive")):
            with self.subTest(complete=complete), \
                 patch.object(migration_precondition, helper, side_effect=OSError(PRIVATE_SENTINEL)):
                with self.assertRaises(local_backup.BackupError) as failure:
                    local_backup._require_private_configuration_archive(
                        Path("synthetic-private-path"), complete=complete)
                self.assertNotIn(PRIVATE_SENTINEL, str(failure.exception))
                self.assertNotIn("synthetic-private-path", str(failure.exception))

    def test_private_member_size_is_refused_before_hashing_or_reading(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            manifest = self.capture(archive, opt_in=True)
            path = archive / local_backup.PRIVATE_RETENTION_PATH
            path.write_bytes(b"x" * (local_backup.MAX_RETENTION_CONFIGURATION_BYTES + 1))
            manifest["files"][local_backup.PRIVATE_RETENTION_PATH] = local_backup.checksum(path)
            (archive / "manifest.json").write_text(json.dumps(manifest))
            checksum = local_backup.checksum

            def checked_checksum(candidate):
                self.assertNotEqual(candidate, path, "Oversized private member was hashed")
                return checksum(candidate)

            with patch.object(local_backup, "_require_private_configuration_archive"), \
                 patch.object(local_backup, "checksum", side_effect=checked_checksum), \
                 self.assertRaises(local_backup.BackupError):
                local_backup.verify_backup(archive)
