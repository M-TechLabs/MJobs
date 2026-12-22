"""Normal create_app proofs and single-head migration checks for MJ-REF-051."""
from pathlib import Path
import hashlib
import tempfile
import unittest

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.documents.ats_compatibility_registry import (
    BUILTIN_PROFILE_ID,
    register_ats_compatibility_profile,
)
from services.documents.uploads import save_resume
from tests.integration.test_ats_resume_compatibility_462_api import (
    SYNTHETIC_RESUME,
    compatibility_profile,
)
from tests.integration.test_spine import PROFILE


REPO_ROOT = Path(__file__).resolve().parents[2]


class AtsCompatibilityAppMountTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-ats-compat-mount-")
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'mount.sqlite').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)
        self.resume = save_resume(
            self.store, self.root, "fixture", "resume.txt", "text/plain", SYNTHETIC_RESUME
        )
        profile, content = compatibility_profile(provider="greenhouse")
        register_ats_compatibility_profile(
            self.store, profile_id="greenhouse-mount-v1",
            profile=profile, evidence_content=content,
        )
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.directory.cleanup()

    def test_app_mounts_read_only_compatibility_routes_without_mutating_document(self):
        before = self.store.workspace_status()
        profiles = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/profiles",
            params={"as_of": "2026-12-18"},
        )
        self.assertEqual(profiles.status_code, 200, profiles.text)
        self.assertEqual(profiles.json()["owner_profile_id"], "fixture")
        self.assertEqual(
            profiles.json()["profiles"][0]["ats_profile_id"],
            "greenhouse-mount-v1",
        )

        evaluation = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.resume["revision_id"],
                "ats_provider": "greenhouse",
                "as_of": "2026-12-18",
            },
        )
        self.assertEqual(evaluation.status_code, 200, evaluation.text)
        body = evaluation.json()
        self.assertEqual(body["status"], "AVAILABLE")
        self.assertEqual(body["owner_profile_id"], "fixture")
        self.assertEqual(body["ats_profile_id"], "greenhouse-mount-v1")
        self.assertEqual(body["document_sha256"], self.resume["sha256"])
        self.assertEqual(body["input_sha256_after"], self.resume["sha256"])
        self.assertTrue(body["document_unchanged"])
        self.assertEqual([item["status"] for item in body["signals"]],
                         ["OBSERVED", "OBSERVED", "UNKNOWN"])
        self.assertEqual(body["score"], 100)
        self.assertEqual(body["score_kind"], "LOCAL_FORMAT_PARSE_COMPATIBILITY")
        self.assertEqual(self.store.workspace_status(), before)
        upload_path = self.root / "uploads" / f"{self.resume['id']}.txt"
        self.assertEqual(
            hashlib.sha256(upload_path.read_bytes()).hexdigest(),
            self.resume["sha256"],
        )

        builtin = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.resume["revision_id"],
                "ats_profile_id": BUILTIN_PROFILE_ID,
                "as_of": "2026-12-23",
            },
        )
        self.assertEqual(builtin.status_code, 200, builtin.text)
        self.assertEqual(builtin.json()["score"], 100)
        self.assertIsNone(builtin.json()["provider"])
        self.assertEqual(self.store.workspace_status(), before)

        missing = self.client.get(
            "/profiles/fixture/ats-resume-compatibility/evaluation",
            params={
                "revision_id": self.resume["revision_id"],
                "ats_provider": "unknown-provider",
                "as_of": "2026-12-18",
            },
        )
        self.assertEqual(missing.status_code, 200, missing.text)
        self.assertEqual(missing.json()["status"], "UNKNOWN")
        self.assertEqual(missing.json()["reason"], "UNSUPPORTED_OR_UNKNOWN_ATS_PROVIDER")
        self.assertEqual(missing.json()["document_sha256"], self.resume["sha256"])

    def test_migration_chain_has_single_head_and_creates_compatibility_tables(self):
        config = Config(str(REPO_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
        scripts = ScriptDirectory.from_config(config)
        heads = scripts.get_heads()
        self.assertEqual(len(heads), 1, f"expected one Alembic head, found {heads}")
        feature_revision = scripts.get_revision("20261218ac01")
        self.assertEqual(feature_revision.down_revision, "20261216fs01")
        ancestors = set()
        pending = [heads[0]]
        while pending:
            revision_id = pending.pop()
            if revision_id is None or revision_id in ancestors:
                continue
            ancestors.add(revision_id)
            parents = scripts.get_revision(revision_id).down_revision
            pending.extend((parents,) if isinstance(parents, str) else parents or ())
        self.assertIn("20261218ac01", ancestors)
        self.assertIn("ats_compatibility_profiles", m.metadata.tables)
        self.assertIn("ats_compatibility_profile_evidence", m.metadata.tables)

        migration_url = f"sqlite:///{(self.root / 'migration.sqlite').as_posix()}"
        config.set_main_option("sqlalchemy.url", migration_url)
        command.upgrade(config, "head")
        engine = create_engine(migration_url)
        try:
            inspector = inspect(engine)
            self.assertTrue(inspector.has_table("ats_compatibility_profiles"))
            self.assertTrue(inspector.has_table("ats_compatibility_profile_evidence"))
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
