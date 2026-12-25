"""Application kit manifest schema stays additive and refuses lossy rollback."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint, create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError

from packages.persistence import models as m


MIGRATION = "20261223ak01"
PARENT = "20261222au01"


class ApplicationKitManifestMigrationTests(unittest.TestCase):
    def _config(self, url):
        root = Path(__file__).resolve().parents[2]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        return config

    def _upgrade(self, config, url):
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
            command.upgrade(config, "head")

    def _engine(self, url):
        engine = create_engine(url)
        event.listen(engine, "connect",
                     lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
        return engine

    def _seed(self, engine):
        with engine.begin() as connection:
            connection.execute(m.profiles.insert().values(
                id="profile-1", name="Synthetic", email="synthetic@example.test",
                version="profile-v1"))
            connection.execute(m.companies.insert().values(
                id="company-1", name="Synthetic Co", domain="example.test"))
            connection.execute(m.jobs.insert().values(
                id="job-1", company_id="company-1", requisition="req-1",
                title="Synthetic role", description="Synthetic description",
                skills=[], location="Remote", remote_type="REMOTE", attributes={}))
            connection.execute(m.routes.insert().values(
                id="route-1", job_id="job-1", company_id="company-1",
                provider="workday", tenant="t", requisition="req-1",
                url="https://example.test/r"))
            connection.execute(m.applications.insert().values(
                id="app-1", job_id="job-1", route_id="route-1", profile_id="profile-1",
                profile_version="profile-v1", state="PREPARED", target="REAL",
                fact_ids=[], trace=[], created_at="2026-12-23T00:00:00Z"))
            connection.execute(m.application_kit_manifests.insert().values(
                id="kit-1", application_id="app-1", profile_id="profile-1",
                manifest_version=1, manifest_id="a" * 64,
                profile_version="profile-v1", job_id="job-1",
                job_fingerprint="b" * 64,
                manifest={"mode": "PREPARATION_ONLY", "manifest_id": "a" * 64},
                created_at="2026-12-23T00:00:00Z"))

    def test_single_head_adds_versioned_schema_and_empty_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{(Path(directory) / 'kit-migration.db').as_posix()}"
            config = self._config(url)
            script = ScriptDirectory.from_config(config)
            heads = script.get_heads()
            self.assertEqual(len(heads), 1, f"expected one migration head, found {heads}")
            head = heads[0]
            self.assertEqual(script.get_revision(MIGRATION).down_revision, PARENT)
            self.assertIn(MIGRATION, {
                revision.revision
                for revision in script.walk_revisions(base="base", head=head)
            })
            engine = self._engine(url)
            try:
                self._upgrade(config, url)
                inspector = inspect(engine)
                self.assertTrue(inspector.has_table("application_kit_manifests"))
                columns = {
                    column["name"]: column
                    for column in inspector.get_columns("application_kit_manifests")
                }
                expected = set(m.application_kit_manifests.c.keys())
                self.assertEqual(set(columns), expected)
                self.assertTrue(all(columns[name]["nullable"] is False for name in expected))
                self.assertEqual(columns["manifest_version"]["type"].__class__.__name__,
                                 "INTEGER")
                self.assertEqual(columns["manifest"]["type"].__class__.__name__, "JSON")
                self.assertEqual(columns["manifest_id"]["type"].__class__.__name__,
                                 "VARCHAR")
                foreign_keys = {
                    fk["referred_table"]: fk
                    for fk in inspector.get_foreign_keys("application_kit_manifests")
                }
                self.assertEqual(set(foreign_keys),
                                 {"applications", "career_profiles", "canonical_jobs"})
                self.assertEqual(
                    foreign_keys["applications"]["options"].get("ondelete"), "CASCADE")
                self.assertEqual(
                    foreign_keys["career_profiles"]["options"].get("ondelete"), "CASCADE")
                self.assertNotIn("ondelete", foreign_keys["canonical_jobs"]["options"])
                self.assertTrue(any(
                    constraint["column_names"] == ["application_id", "manifest_version"]
                    and constraint["name"] == "uq_application_kit_manifest_version"
                    for constraint in inspector.get_unique_constraints(
                        "application_kit_manifests")
                ))
                check_names = {
                    item["name"] for item in inspector.get_check_constraints(
                        "application_kit_manifests")
                }
                model_checks = {
                    constraint.name for constraint in m.application_kit_manifests.constraints
                    if isinstance(constraint, CheckConstraint)
                }
                self.assertEqual(check_names, model_checks)
                self.assertIn("ck_application_kit_manifest_version_positive", check_names)
                self.assertIn("ck_application_kit_manifest_identity_length", check_names)
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.downgrade(config, PARENT)
                self.assertFalse(inspect(engine).has_table("application_kit_manifests"))
            finally:
                engine.dispose()

    def test_populated_downgrade_refuses_loss_and_keeps_version(self):
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{(Path(directory) / 'kit-preserve.db').as_posix()}"
            config = self._config(url)
            script = ScriptDirectory.from_config(config)
            heads = script.get_heads()
            self.assertEqual(len(heads), 1, f"expected one migration head, found {heads}")
            head = heads[0]
            self.assertIn(MIGRATION, {
                revision.revision
                for revision in script.walk_revisions(base="base", head=head)
            })
            engine = self._engine(url)
            try:
                head = ScriptDirectory.from_config(config).get_heads()[0]
                self._upgrade(config, url)
                self._seed(engine)
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}), \
                        self.assertRaisesRegex(
                            RuntimeError, "Refusing to discard application kit manifests"):
                    command.downgrade(config, PARENT)
                with engine.connect() as connection:
                    row = connection.execute(text(
                        "SELECT manifest_version, manifest_id, manifest "
                        "FROM application_kit_manifests WHERE id = 'kit-1'"
                    )).one()
                    self.assertEqual(tuple(row), (
                        1, "a" * 64, '{"mode": "PREPARATION_ONLY", "manifest_id": "' + "a" * 64 + '"}',
                    ))
                    self.assertEqual(connection.execute(text(
                        "SELECT version_num FROM alembic_version")).scalar_one(),
                        head)
            finally:
                engine.dispose()

    def test_version_identity_constraints_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{(Path(directory) / 'kit-constraints.db').as_posix()}"
            config = self._config(url)
            engine = self._engine(url)
            try:
                self._upgrade(config, url)
                self._seed(engine)
                with self.assertRaises(IntegrityError):
                    with engine.begin() as connection:
                        connection.execute(text(
                            "INSERT INTO application_kit_manifests "
                            "(id, application_id, profile_id, manifest_version, manifest_id, "
                            "profile_version, job_id, job_fingerprint, manifest, created_at) "
                            "SELECT 'dup', application_id, profile_id, manifest_version, "
                            "manifest_id, profile_version, job_id, job_fingerprint, manifest, "
                            "created_at FROM application_kit_manifests WHERE id = 'kit-1'"
                        ))
                with self.assertRaises(IntegrityError):
                    with engine.begin() as connection:
                        connection.execute(text(
                            "INSERT INTO application_kit_manifests "
                            "(id, application_id, profile_id, manifest_version, manifest_id, "
                            "profile_version, job_id, job_fingerprint, manifest, created_at) "
                            "VALUES ('bad-version', 'app-1', 'profile-1', 0, '" + "c" * 64 + "', "
                            "'profile-v1', 'job-1', '" + "b" * 64 + "', '{}', "
                            "'2026-12-23T00:00:00Z')"
                        ))
                with self.assertRaises(IntegrityError):
                    with engine.begin() as connection:
                        connection.execute(text(
                            "INSERT INTO application_kit_manifests "
                            "(id, application_id, profile_id, manifest_version, manifest_id, "
                            "profile_version, job_id, job_fingerprint, manifest, created_at) "
                            "VALUES ('bad-id', 'app-1', 'profile-1', 2, 'short', "
                            "'profile-v1', 'job-1', '" + "b" * 64 + "', '{}', "
                            "'2026-12-23T00:00:00Z')"
                        ))
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
