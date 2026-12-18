"""The registered source-candidate API keeps review profile-bound and passive."""
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, Table, create_engine, inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool
from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.sources import upsert_company_job_source
from services.company_discovery.quality import record_observation
from services.discovery.company_feed import import_company_feed_jobs
from services.discovery.sources.collect import configure_source
from services.source_candidates.catalogue import record_capture
from tests.integration.test_spine import PROFILE


def _create_fixture_schema(admin, schema):
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    return True


def _drop_fixture_schema_if_created(admin, schema, created):
    if not created:
        return
    with admin.begin() as connection:
        connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


class SourceCandidateReviewApiContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-source-review-contract-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'review.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.store.save_profile({
            **PROFILE, "id": "other", "name": "Other Profile",
            "email": "other@example.invalid",
        })
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))

    def tearDown(self):
        self.client.close()
        self.store.engine.dispose()
        self.temp.cleanup()

    def test_registered_review_route_is_profile_bound_idempotent_and_passive(self):
        captured = self.client.post("/source-candidates", json={
            "profile_id": "fixture",
            "request_id": "review-contract-capture-1",
            "source_url": "https://www.linkedin.com/jobs/view/123?session=private-value",
            "application_url": "https://jobs.example.invalid/apply/123",
            "discovery_origin": "LinkedIn",
            "observed_hops": [],
        })
        self.assertEqual(captured.status_code, 201, captured.text)
        candidate = captured.json()["candidate"]
        candidate_id = candidate["id"]
        self.assertEqual(candidate["state"], "NEEDS_REVIEW")
        self.assertFalse(candidate["collection_enabled"])
        observation = candidate["observations"][0]
        self.assertEqual(observation["discovery_origin"], "LinkedIn")
        self.assertEqual(observation["origin_attribution"], "USER_REPORTED")
        self.assertEqual(observation["observed_hops"], [{"state": "UNKNOWN"}])

        review_url = f"/profiles/fixture/source-candidates/{candidate_id}/review"
        review_payload = {
            "state": "BLOCKED",
            "site_type": "ATS",
            "reason": "Only an application destination is evidenced.",
            "api_feed_evidence_status": "BLOCKED",
            "api_feed_evidence_reference": None,
            "api_feed_evidence_note": "No public listing feed was inspected or found.",
            "access_terms_note": "Automated read access terms are unknown.",
            "capabilities_limits_note": "The destination supports applications; collection is not enabled.",
            "expected_value_maintenance_note": "Potential value and maintenance cost remain unknown.",
            "request_id": "review-contract-review-1",
        }

        def passive_counts():
            return {
                "candidate": self.store.count("source_candidates"),
                "observation": self.store.count("source_candidate_observations"),
                "review": self.store.count("source_candidate_reviews"),
                "job": self.store.count("canonical_jobs"),
                "application": self.store.count("applications"),
                "collector_source": self.store.count("job_sources"),
            }

        before_review = passive_counts()
        self.assertEqual(before_review["candidate"], 1)
        self.assertEqual(before_review["observation"], 1)
        self.assertEqual(before_review["job"], 0)
        self.assertEqual(before_review["application"], 0)
        self.assertEqual(before_review["collector_source"], 0)

        reviewed = self.client.put(review_url, json=review_payload)
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        reviewed_candidate = reviewed.json()
        self.assertEqual(reviewed_candidate["state"], "BLOCKED")
        self.assertEqual(reviewed_candidate["review_history"][0]["reason"], review_payload["reason"])
        self.assertFalse(reviewed_candidate["collection_enabled"])
        after_first_review = passive_counts()
        self.assertEqual(after_first_review["review"], before_review["review"] + 1)

        replay = self.client.put(review_url, json=review_payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), reviewed_candidate)
        self.assertEqual(passive_counts()["review"], after_first_review["review"])

        readback = self.client.get("/source-candidates", params={"profile_id": "fixture"})
        self.assertEqual(readback.status_code, 200, readback.text)
        readback_candidate = readback.json()["candidates"][0]
        self.assertEqual(readback_candidate["id"], candidate_id)
        self.assertEqual(readback_candidate["state"], "BLOCKED")
        self.assertEqual(len(readback_candidate["review_history"]), 1)
        self.assertFalse(readback_candidate["collection_enabled"])

        later_capture = self.client.post("/source-candidates", json={
            "profile_id": "fixture",
            "request_id": "review-contract-later-capture",
            "source_url": "https://referrer.example.invalid/jobs/1",
            "application_url": "https://jobs.example.invalid/apply/1",
            "discovery_origin": "A later passive report",
            "observed_hops": [],
        })
        self.assertEqual(later_capture.status_code, 201, later_capture.text)
        self.assertEqual(later_capture.json()["candidate"]["state"], "BLOCKED")
        self.assertEqual(len(later_capture.json()["candidate"]["review_history"]), 1)
        self.assertFalse(later_capture.json()["candidate"]["collection_enabled"])

        foreign_review = self.client.put(
            f"/profiles/other/source-candidates/{candidate_id}/review",
            json={**review_payload, "request_id": "foreign-profile-review"},
        )
        self.assertEqual(foreign_review.status_code, 404, foreign_review.text)
        other_profile_candidates = self.client.get(
            "/source-candidates", params={"profile_id": "other"},
        )
        self.assertEqual(other_profile_candidates.status_code, 200, other_profile_candidates.text)
        self.assertEqual(other_profile_candidates.json()["candidates"], [])

        final_counts = passive_counts()
        self.assertEqual(final_counts["review"], after_first_review["review"])
        self.assertEqual(final_counts["candidate"], 1)
        self.assertEqual(final_counts["observation"], 2)
        self.assertEqual(final_counts["job"], 0)
        self.assertEqual(final_counts["application"], 0)
        self.assertEqual(final_counts["collector_source"], 0)

    def _source_candidate_from_feed(self, *, tenant, candidate_url):
        company_id = f"integration-evidence-{tenant}"
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": company_id, "name": f"Evidence {tenant}",
                "domain": "feeds.example.invalid",
            })
        endpoint = f"https://feeds.example.invalid/{tenant}/jobs.json"
        source = upsert_company_job_source(
            self.store, company_id=company_id, provider="rss",
            tenant_identifier=tenant, public_api_url=endpoint,
            collection_strategy="PUBLIC_JSON",
        )
        import_company_feed_jobs(
            self.store, company_id=company_id, source_id=source["id"],
            provider="rss", tenant=tenant, endpoint=endpoint,
            strategy="PUBLIC_JSON", profile_id="fixture", fetch_available=True, items=[{
                "id": "role-1", "title": "Synthetic role",
                "description": "Synthetic collection evidence only.",
                "url": candidate_url,
            }],
        )
        candidate = next(row for row in self.client.get(
            "/source-candidates", params={"profile_id": "fixture"},
        ).json()["candidates"] if row["domain"] == candidate_url.split("/")[2])
        with self.store.engine.connect() as connection:
            observation = connection.execute(select(
                m.source_quality_observations,
            ).where(
                m.source_quality_observations.c.company_source_id == source["id"],
            )).mappings().one()
        return candidate, dict(observation)

    @staticmethod
    def _review_payload(state, request_id, **extra):
        return {
            "state": state,
            "site_type": "ATS",
            "reason": "Synthetic durable source evidence was reviewed.",
            "api_feed_evidence_status": "UNKNOWN",
            "api_feed_evidence_reference": None,
            "api_feed_evidence_note": "No live feed inspection was performed.",
            "access_terms_note": "Terms are unknown.",
            "capabilities_limits_note": "Collection remains separately controlled.",
            "expected_value_maintenance_note": "Synthetic fixture has no production value.",
            "request_id": request_id,
            **extra,
        }

    def test_integrated_requires_queued_exact_tenant_capture_and_successful_observation(self):
        candidate, correct_evidence = self._source_candidate_from_feed(
            tenant="board-one", candidate_url="https://jobs.example.invalid/apply/1",
        )
        other_candidate, wrong_tenant_evidence = self._source_candidate_from_feed(
            tenant="board-two", candidate_url="https://other-jobs.example.invalid/apply/2",
        )
        self.assertNotEqual(candidate["id"], other_candidate["id"])
        url = f"/profiles/fixture/source-candidates/{candidate['id']}/evaluation"

        direct = self.client.put(url, json=self._review_payload(
            "INTEGRATED", "integrated-before-queue",
            integration_observation_id=correct_evidence["id"],
        ))
        self.assertEqual(direct.status_code, 422, direct.text)
        self.assertEqual(direct.json()["detail"]["code"], "SOURCE_CANDIDATE_EVALUATION_INVALID")

        queued = self.client.put(url, json=self._review_payload(
            "INTEGRATION_QUEUED", "queue-before-integration",
        ))
        self.assertEqual(queued.status_code, 200, queued.text)
        wrong = self.client.put(url, json=self._review_payload(
            "INTEGRATED", "wrong-tenant-evidence",
            integration_observation_id=wrong_tenant_evidence["id"],
        ))
        self.assertEqual(wrong.status_code, 422, wrong.text)
        self.assertEqual(wrong.json()["detail"]["code"], "SOURCE_CANDIDATE_EVALUATION_INVALID")

        integrated = self.client.put(url, json=self._review_payload(
            "INTEGRATED", "integrated-with-evidence",
            integration_observation_id=correct_evidence["id"],
        ))
        self.assertEqual(integrated.status_code, 200, integrated.text)
        self.assertEqual(integrated.json()["candidate"]["state"], "INTEGRATED")
        self.assertEqual(integrated.json()["candidate"]["integration_observation_id"],
                         correct_evidence["id"])
        self.assertEqual(integrated.json()["evaluation"]["integration_observation_id"],
                         correct_evidence["id"])
        self.assertFalse(integrated.json()["candidate"]["collection_enabled"])
        replay = self.client.put(url, json=self._review_payload(
            "INTEGRATED", "integrated-with-evidence",
            integration_observation_id=correct_evidence["id"],
        ))
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), integrated.json())

    def test_failed_observation_cannot_integrate_candidate(self):
        candidate, evidence = self._source_candidate_from_feed(
            tenant="board-failed", candidate_url="https://jobs.failed.example.invalid/apply/1",
        )
        url = f"/profiles/fixture/source-candidates/{candidate['id']}/evaluation"
        queued = self.client.put(url, json=self._review_payload(
            "INTEGRATION_QUEUED", "queue-failed-evidence",
        ))
        self.assertEqual(queued.status_code, 200, queued.text)
        with self.store.engine.begin() as connection:
            connection.execute(m.source_quality_observations.update().where(
                m.source_quality_observations.c.id == evidence["id"],
            ).values(succeeded=False, available=False, error_code="FIXTURE_FAILURE"))
        rejected = self.client.put(url, json=self._review_payload(
            "INTEGRATED", "failed-evidence",
            integration_observation_id=evidence["id"],
        ))
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(rejected.json()["detail"]["code"], "SOURCE_CANDIDATE_EVALUATION_INVALID")
        readback = self.client.get(url)
        self.assertEqual(readback.json()["candidate"]["state"], "INTEGRATION_QUEUED")
        self.assertFalse(readback.json()["candidate"]["collection_enabled"])

    def test_configured_source_quality_observation_integrates_exact_tenant_capture(self):
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "configured-source-company", "name": "Configured source fixture",
                "domain": "source.example.invalid",
            })
        source_id = configure_source(
            self.store, "fixture-board", provider="remotive",
        )
        endpoint = "https://source.example.invalid/fixture-board/jobs.json"
        job_id = "configured-source-evidence-job"
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.insert().values(
                id=job_id, company_id="configured-source-company",
                requisition="fixture-role", title="Synthetic role",
                description="Synthetic fixture data.", skills=[], location="Remote",
                remote_type="REMOTE",
                attributes={"source_id": source_id, "provider": "remotive",
                            "tenant": "fixture-board"},
            ))
            evidence_id = record_observation(
                connection, configured_source_id=source_id, source_endpoint=endpoint,
                observed_at="2026-12-12T12:00:00+00:00", succeeded=True,
                available=True, enumerated=1, accepted=1, completeness_sum=1.0,
                salary_known=0,
            )
            candidate_id = record_capture(
                connection, profile_id="fixture", request_id="configured-source-capture",
                job_id=job_id, application_id=None, discovery_origin=None,
                source_url=endpoint,
                application_url="https://jobs.configured.example.invalid/apply/1",
                capture_method="SUPPORTED_COLLECTION",
            )
        with self.store.engine.connect() as connection:
            evidence = connection.execute(select(m.source_quality_observations).where(
                m.source_quality_observations.c.id == evidence_id,
            )).mappings().one()
            self.assertEqual(evidence["configured_source_id"], source_id)
            self.assertIsNone(evidence["company_source_id"])

        candidate_before = next(row for row in self.client.get(
            "/source-candidates", params={"profile_id": "fixture"},
        ).json()["candidates"] if row["id"] == candidate_id)
        self.assertFalse(candidate_before["collection_enabled"])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == source_id,
            ).values(enabled=False))
        with self.store.engine.connect() as connection:
            self.assertFalse(connection.execute(select(m.job_sources.c.enabled).where(
                m.job_sources.c.id == source_id,
            )).scalar_one())

        url = f"/profiles/fixture/source-candidates/{candidate_id}/evaluation"
        queued = self.client.put(url, json=self._review_payload(
            "INTEGRATION_QUEUED", "configured-source-queue",
        ))
        self.assertEqual(queued.status_code, 200, queued.text)
        integrated = self.client.put(url, json=self._review_payload(
            "INTEGRATED", "configured-source-integrate",
            integration_observation_id=evidence_id,
        ))
        self.assertEqual(integrated.status_code, 200, integrated.text)
        self.assertEqual(integrated.json()["candidate"]["state"], "INTEGRATED")
        self.assertEqual(integrated.json()["candidate"]["integration_observation_id"], evidence_id)
        self.assertEqual(integrated.json()["evaluation"]["integration_observation_id"], evidence_id)
        self.assertEqual(integrated.json()["candidate"]["collection_enabled"],
                         candidate_before["collection_enabled"])
        with self.store.engine.connect() as connection:
            self.assertFalse(connection.execute(select(m.job_sources.c.enabled).where(
                m.job_sources.c.id == source_id,
            )).scalar_one())


class SourceCandidateIntegrationEvidenceMigrationTests(unittest.TestCase):
    def test_sqlite_upgrade_preserves_legacy_rows_and_downgrade_refuses_link_loss(self):
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{(Path(directory) / 'candidate-evidence.db').as_posix()}"
            config = Config(str(root / "alembic.ini"))
            config.set_main_option("script_location", str(root / "migrations"))
            config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
            engine = create_engine(url)
            try:
                with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
                    command.upgrade(config, "20261210ss01")
                    with engine.begin() as connection:
                        legacy = MetaData()
                        profiles = Table("career_profiles", legacy, autoload_with=connection)
                        candidates = Table("source_candidates", legacy, autoload_with=connection)
                        reviews = Table("source_candidate_reviews", legacy, autoload_with=connection)
                        connection.execute(profiles.insert().values(
                            id="legacy", name="Legacy", email="legacy@example.invalid", version="v1"))
                        connection.execute(candidates.insert().values(
                            id="legacy-candidate", profile_id="legacy", domain="legacy.example",
                            display_name="legacy.example", state="INTEGRATION_QUEUED",
                            first_seen_at="2026-12-01T00:00:00Z",
                            last_seen_at="2026-12-01T00:00:00Z", collection_enabled=False,
                            integration_issue=77))
                        connection.execute(reviews.insert().values(
                            id="legacy-review", candidate_id="legacy-candidate", profile_id="legacy",
                            state="INTEGRATION_QUEUED", site_type="UNKNOWN", reason="Legacy review",
                            api_feed_evidence_status="UNKNOWN", api_feed_evidence_reference=None,
                            api_feed_evidence_note="Unknown", access_terms_note="Unknown",
                            capabilities_limits_note="Unknown", expected_value_maintenance_note="Unknown",
                            integration_issue=77, reviewed_at="2026-12-01T00:00:00Z"))
                    command.upgrade(config, "head")
                    index_columns = {
                        table: {index["name"]: index["column_names"]
                                for index in inspect(engine).get_indexes(table)}
                        for table in ("source_candidates", "source_candidate_reviews")
                    }
                    self.assertEqual(
                        index_columns["source_candidates"].get(
                            "ix_source_candidates_integration_observation_id"),
                        ["integration_observation_id"],
                    )
                    self.assertEqual(
                        index_columns["source_candidate_reviews"].get(
                            "ix_source_candidate_reviews_integration_observation_id"),
                        ["integration_observation_id"],
                    )
                    with engine.connect() as connection:
                        legacy_candidate = connection.execute(select(m.source_candidates).where(
                            m.source_candidates.c.id == "legacy-candidate",
                        )).mappings().one()
                        legacy_review = connection.execute(select(m.source_candidate_reviews).where(
                            m.source_candidate_reviews.c.id == "legacy-review",
                        )).mappings().one()
                        self.assertEqual(legacy_candidate["integration_issue"], 77)
                        self.assertEqual(legacy_review["integration_issue"], 77)
                        self.assertIsNone(legacy_candidate["integration_observation_id"])
                        self.assertIsNone(legacy_review["integration_observation_id"])
                    with engine.begin() as connection:
                        connection.execute(m.companies.insert().values(
                            id="evidence-company", name="Evidence company",
                            domain="feeds.example.invalid"))
                        connection.execute(m.company_sources.insert().values(
                            id="evidence-source", company_id="evidence-company", provider="rss",
                            tenant="board-one", endpoint="https://feeds.example.invalid/board-one/jobs.json",
                            discovered_automatically=False, collection_strategy="PUBLIC_JSON"))
                        connection.execute(m.source_quality_observations.insert().values(
                            id="durable-evidence", company_source_id="evidence-source",
                            source_endpoint="https://feeds.example.invalid/board-one/jobs.json",
                            observed_at="2026-12-02T00:00:00+00:00", succeeded=True, available=True))
                        connection.execute(m.source_candidates.update().where(
                            m.source_candidates.c.id == "legacy-candidate",
                        ).values(integration_observation_id="durable-evidence"))
                        connection.execute(m.source_candidate_reviews.update().where(
                            m.source_candidate_reviews.c.id == "legacy-review",
                        ).values(integration_observation_id="durable-evidence"))
                    with engine.connect() as connection:
                        candidate = connection.execute(select(m.source_candidates)).mappings().one()
                        review = connection.execute(select(m.source_candidate_reviews)).mappings().one()
                        self.assertEqual(candidate["integration_issue"], 77)
                        self.assertEqual(review["integration_issue"], 77)
                        self.assertEqual(candidate["integration_observation_id"], "durable-evidence")
                        self.assertEqual(review["integration_observation_id"], "durable-evidence")
                        self.assertFalse(candidate["collection_enabled"])
                    with self.assertRaisesRegex(
                            RuntimeError, "Refusing to discard source-candidate integration evidence links"):
                        command.downgrade(config, "20261210ss01")
                    with engine.connect() as connection:
                        self.assertEqual(connection.execute(select(
                            m.source_candidate_reviews.c.integration_observation_id,
                        )).scalar_one(), "durable-evidence")
                    with engine.begin() as connection:
                        connection.execute(m.source_candidates.update().values(
                            integration_observation_id=None))
                        connection.execute(m.source_candidate_reviews.update().values(
                            integration_observation_id=None))
                    command.downgrade(config, "20261210ss01")
                    remaining_indexes = {
                        table: {index["name"] for index in inspect(engine).get_indexes(table)}
                        for table in ("source_candidates", "source_candidate_reviews")
                    }
                    self.assertNotIn(
                        "ix_source_candidates_integration_observation_id",
                        remaining_indexes["source_candidates"],
                    )
                    self.assertNotIn(
                        "ix_source_candidate_reviews_integration_observation_id",
                        remaining_indexes["source_candidate_reviews"],
                    )
            finally:
                engine.dispose()


@unittest.skipUnless(os.environ.get("MJOBS_TEST_POSTGRES_URL"),
                     "Requires guarded disposable loopback MJOBS_TEST_POSTGRES_URL fixture")
class SourceCandidateIntegrationEvidencePostgreSQLMigrationTests(unittest.TestCase):
    def test_upgrade_preserves_legacy_rows_with_null_integration_links(self):
        url = make_url(os.environ["MJOBS_TEST_POSTGRES_URL"])
        if (not url.drivername.startswith("postgresql")
                or url.host not in ("localhost", "127.0.0.1", "::1")
                or url.query or not url.database
                or not (url.database == "mjobs_test" or url.database.startswith("mjobs_test_"))):
            raise ValueError("Requires a loopback disposable mjobs_test PostgreSQL URL")

        root = Path(__file__).resolve().parents[2]
        schema = "source_candidate_evidence_" + uuid4().hex
        admin = create_engine(url, poolclass=NullPool)
        schema_created = False
        try:
            schema_created = _create_fixture_schema(admin, schema)
            scoped_url = url.update_query_dict({
                "options": "-csearch_path=" + schema + " -clock_timeout=5000 -cstatement_timeout=30000",
            }).render_as_string(hide_password=False)
            config = Config(str(root / "alembic.ini"))
            config.set_main_option("script_location", str(root / "migrations"))
            config.set_main_option("sqlalchemy.url", scoped_url.replace("%", "%%"))
            with patch.dict(os.environ, {"MJOBS_DATABASE_URL": scoped_url}):
                command.upgrade(config, "20261210ss01")
                engine = create_engine(scoped_url, poolclass=NullPool)
                try:
                    with engine.begin() as connection:
                        legacy = MetaData()
                        profiles = Table("career_profiles", legacy, autoload_with=connection)
                        candidates = Table("source_candidates", legacy, autoload_with=connection)
                        reviews = Table("source_candidate_reviews", legacy, autoload_with=connection)
                        connection.execute(profiles.insert().values(
                            id="legacy", name="Legacy", email="legacy@example.invalid", version="v1"))
                        connection.execute(candidates.insert().values(
                            id="legacy-candidate", profile_id="legacy", domain="legacy.example",
                            display_name="legacy.example", state="INTEGRATION_QUEUED",
                            first_seen_at="2026-12-01T00:00:00Z",
                            last_seen_at="2026-12-01T00:00:00Z", collection_enabled=False,
                            integration_issue=77))
                        connection.execute(reviews.insert().values(
                            id="legacy-review", candidate_id="legacy-candidate", profile_id="legacy",
                            state="INTEGRATION_QUEUED", site_type="UNKNOWN", reason="Legacy review",
                            api_feed_evidence_status="UNKNOWN", api_feed_evidence_reference=None,
                            api_feed_evidence_note="Unknown", access_terms_note="Unknown",
                            capabilities_limits_note="Unknown", expected_value_maintenance_note="Unknown",
                            integration_issue=77, reviewed_at="2026-12-01T00:00:00Z"))
                    command.upgrade(config, "head")
                    expected_indexes = {
                        "source_candidates": "ix_source_candidates_integration_observation_id",
                        "source_candidate_reviews": "ix_source_candidate_reviews_integration_observation_id",
                    }
                    expected_constraints = {
                        "source_candidates": "fk_source_candidate_integration_observation",
                        "source_candidate_reviews": "fk_source_candidate_review_integration_observation",
                    }
                    for table, index_name in expected_indexes.items():
                        indexes = {index["name"]: index["column_names"]
                                   for index in inspect(engine).get_indexes(table)}
                        self.assertEqual(indexes.get(index_name), ["integration_observation_id"])
                    for table, constraint_name in expected_constraints.items():
                        foreign_keys = {foreign_key["name"]: foreign_key
                                        for foreign_key in inspect(engine).get_foreign_keys(table)}
                        foreign_key = foreign_keys.get(constraint_name)
                        self.assertIsNotNone(foreign_key)
                        self.assertEqual(foreign_key["constrained_columns"],
                                         ["integration_observation_id"])
                        self.assertEqual(foreign_key["referred_table"],
                                         "source_quality_observations")
                        self.assertEqual(foreign_key["referred_columns"], ["id"])
                    with engine.connect() as connection:
                        candidate = connection.execute(select(m.source_candidates).where(
                            m.source_candidates.c.id == "legacy-candidate",
                        )).mappings().one()
                        review = connection.execute(select(m.source_candidate_reviews).where(
                            m.source_candidate_reviews.c.id == "legacy-review",
                        )).mappings().one()
                        self.assertEqual(candidate["integration_issue"], 77)
                        self.assertEqual(review["integration_issue"], 77)
                        self.assertIsNone(candidate["integration_observation_id"])
                        self.assertIsNone(review["integration_observation_id"])
                        self.assertFalse(candidate["collection_enabled"])

                    with engine.begin() as connection:
                        connection.execute(m.companies.insert().values(
                            id="evidence-company", name="Evidence company",
                            domain="feeds.example.invalid"))
                        connection.execute(m.company_sources.insert().values(
                            id="evidence-source", company_id="evidence-company", provider="rss",
                            tenant="board-one", endpoint="https://feeds.example.invalid/board-one/jobs.json",
                            discovered_automatically=False, collection_strategy="PUBLIC_JSON"))
                        connection.execute(m.source_quality_observations.insert().values(
                            id="durable-evidence", company_source_id="evidence-source",
                            source_endpoint="https://feeds.example.invalid/board-one/jobs.json",
                            observed_at="2026-12-02T00:00:00+00:00", succeeded=True, available=True))
                        connection.execute(m.source_candidates.update().where(
                            m.source_candidates.c.id == "legacy-candidate",
                        ).values(integration_observation_id="durable-evidence"))
                        connection.execute(m.source_candidate_reviews.update().where(
                            m.source_candidate_reviews.c.id == "legacy-review",
                        ).values(integration_observation_id="durable-evidence"))

                    with self.assertRaisesRegex(
                            RuntimeError, "Refusing to discard source-candidate integration evidence links"):
                        command.downgrade(config, "20261210ss01")
                    with engine.connect() as connection:
                        self.assertEqual(connection.execute(text(
                            "SELECT version_num FROM alembic_version",
                        )).scalar_one(), ScriptDirectory.from_config(config).get_current_head())
                        candidate = connection.execute(text(
                            "SELECT integration_issue, integration_observation_id, collection_enabled "
                            "FROM source_candidates WHERE id = 'legacy-candidate'",
                        )).mappings().one()
                        review = connection.execute(text(
                            "SELECT integration_issue, integration_observation_id "
                            "FROM source_candidate_reviews WHERE id = 'legacy-review'",
                        )).mappings().one()
                        self.assertEqual(candidate["integration_issue"], 77)
                        self.assertEqual(candidate["integration_observation_id"], "durable-evidence")
                        self.assertFalse(candidate["collection_enabled"])
                        self.assertEqual(review["integration_issue"], 77)
                        self.assertEqual(review["integration_observation_id"], "durable-evidence")
                        self.assertEqual(connection.execute(select(
                            m.source_quality_observations.c.id,
                        ).where(
                            m.source_quality_observations.c.id == "durable-evidence",
                        )).scalar_one(), "durable-evidence")

                    with engine.begin() as connection:
                        connection.execute(m.source_candidates.update().where(
                            m.source_candidates.c.id == "legacy-candidate",
                        ).values(integration_observation_id=None))
                        connection.execute(m.source_candidate_reviews.update().where(
                            m.source_candidate_reviews.c.id == "legacy-review",
                        ).values(integration_observation_id=None))
                    command.downgrade(config, "20261210ss01")
                    with engine.connect() as connection:
                        self.assertEqual(connection.execute(text(
                            "SELECT version_num FROM alembic_version",
                        )).scalar_one(), "20261210ss01")
                        candidate = connection.execute(text(
                            "SELECT integration_issue, collection_enabled "
                            "FROM source_candidates WHERE id = 'legacy-candidate'",
                        )).mappings().one()
                        review = connection.execute(text(
                            "SELECT integration_issue FROM source_candidate_reviews "
                            "WHERE id = 'legacy-review'",
                        )).mappings().one()
                        self.assertEqual(candidate["integration_issue"], 77)
                        self.assertFalse(candidate["collection_enabled"])
                        self.assertEqual(review["integration_issue"], 77)
                    for table in ("source_candidates", "source_candidate_reviews"):
                        columns = {column["name"] for column in inspect(engine).get_columns(table)}
                        self.assertNotIn("integration_observation_id", columns)
                        index_names = {index["name"] for index in inspect(engine).get_indexes(table)}
                        self.assertNotIn(expected_indexes[table], index_names)
                        foreign_key_names = {foreign_key["name"]
                                              for foreign_key in inspect(engine).get_foreign_keys(table)}
                        self.assertNotIn(expected_constraints[table], foreign_key_names)
                finally:
                    engine.dispose()
        finally:
            try:
                _drop_fixture_schema_if_created(admin, schema, schema_created)
            finally:
                admin.dispose()


class PostgreSQLSchemaOwnershipGuardTests(unittest.TestCase):
    def test_failed_create_commit_does_not_attempt_schema_drop(self):
        admin = Mock()
        transaction = MagicMock()
        admin.begin.return_value = transaction
        transaction.__enter__.return_value = Mock()
        transaction.__exit__.side_effect = RuntimeError("CREATE commit failed")
        schema_created = False

        with self.assertRaisesRegex(RuntimeError, "CREATE commit failed"):
            schema_created = _create_fixture_schema(admin, "scripted-create-failure")
        self.assertFalse(schema_created)

        _drop_fixture_schema_if_created(admin, "scripted-create-failure", schema_created)
        self.assertEqual(admin.begin.call_count, 1)


if __name__ == "__main__":
    unittest.main()
