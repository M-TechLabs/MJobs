"""Opt-in PostgreSQL lock witnesses for typed route authorization.

These tests require an explicitly supplied loopback disposable mjobs_test
database. They are collected and skipped by default; they never provision a
database or infer a target from the application's normal database settings.
"""
from __future__ import annotations

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, select, text, update

from fixtures.postgres_ci_template import disposable_url
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.company_discovery.source_host_locks import lock_company_source_hosts
from services.dedupe.ingestion_identity import lock_company_ingestion
from services.dedupe.source_values import resolve_job_values
from services.discovery.company_feed import import_company_feed_jobs
from services.company_discovery.sources import upsert_company_job_source
from tests.integration import test_reviewed_employer_route_save as route_contract


# A distinct opt-in prevents a generic integration URL from silently enabling
# this concurrency witness. The value is validated before any engine connects.
POSTGRES_URL = os.environ.get("MJOBS_57_DISPOSABLE_POSTGRES_URL")


@unittest.skipUnless(POSTGRES_URL,
                     "Set MJOBS_57_DISPOSABLE_POSTGRES_URL to an explicit loopback disposable mjobs_test database")
class ReviewedEmployerRouteSavePostgresTests(unittest.TestCase):
    def setUp(self):
        safe_url = disposable_url(POSTGRES_URL)
        self.schema = "mjobs_route_witness_" + uuid4().hex
        self.admin = create_engine(safe_url, connect_args={"connect_timeout": 5}, hide_parameters=True)
        with self.admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.addCleanup(self._drop_schema)
        database_url = safe_url.update_query_dict({
            "options": f"-csearch_path={self.schema} -clock_timeout=5000 -cstatement_timeout=30000"
        }).render_as_string(hide_password=False)

        class PostgresFixtureStore(Store):
            def __init__(self, _ignored):
                super().__init__(database_url)

            def migrate(self):
                from packages.persistence import (profile_section_recommendations,
                    resume_impact, resume_outcomes, resume_workspace)  # noqa: F401
                m.metadata.create_all(self.engine)

        store_patch = patch.object(route_contract, "Store", PostgresFixtureStore)
        store_patch.start()
        self.addCleanup(store_patch.stop)
        self.case = route_contract.ReviewedEmployerRouteSaveTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.addCleanup(self.case.tearDown)
        self.case.store.url = database_url
        self.database_url = database_url

    def _drop_schema(self):
        if getattr(self, "case", None) is not None:
            self.case.store.engine.dispose()
        with self.admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
        self.admin.dispose()

    def _operation_for_authorization(self, request_id):
        operation_id, intent = self.case.create_approved_route_intent_operation(request_id)
        lease = "2099-01-01T00:00:00+00:00"
        with self.case.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
            ).values(state="RUNNING", attempt_count=1, lease_expires_at=lease))
            row = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        return row, intent

    def _ordinary_candidate(self):
        store = self.case.store
        company_id = "ordinary-host-candidate-company"
        with store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id=company_id, name="Synthetic Ordinary Employer", domain="ordinary.example"))
        endpoint = "https://jobs.greenhouse.io/ordinary/feed.json"
        source = upsert_company_job_source(
            store, company_id=company_id, provider="rss",
            tenant_identifier="ordinary-feed", public_api_url=endpoint,
            collection_strategy="PUBLIC_JSON")
        imported = import_company_feed_jobs(
            store, company_id=company_id, source_id=source["id"], provider="rss",
            tenant="ordinary-feed", endpoint=endpoint, strategy="PUBLIC_JSON",
            items=[{"id": "ordinary-1", "title": "Systems Engineer",
                    "description": "Python systems engineering", "location": "Remote",
                    "url": "https://jobs.greenhouse.io/ordinary/jobs/1"}],
            profile_id=None, fetch_available=True)
        self.assertEqual(imported, 1)
        with store.engine.connect() as connection:
            job_id = connection.execute(select(m.jobs.c.id).where(
                m.jobs.c.company_id == company_id)).scalar_one()
        return company_id, source, job_id

    @staticmethod
    def _wait_until(predicate, *, message, timeout=10):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if predicate():
                return
            sleep(0.025)
        raise AssertionError(message)

    def test_typed_profile_share_allows_ordinary_same_host_match_insert(self):
        """Old profile FOR UPDATE would cycle with this insert and host fence."""
        from services.company_discovery.requests import authorize_discovery_request

        operation, intent = self._operation_for_authorization("pg-host-order")
        ordinary_company, ordinary_source, ordinary_job = self._ordinary_candidate()
        self.assertNotEqual(operation["entity_id"], ordinary_company)
        self.assertEqual(intent["provider"], "greenhouse")
        self.assertEqual(intent["tenant"], "routesave")
        with self.case.store.engine.connect() as connection:
            self.assertIsNone(connection.execute(select(m.matches.c.id).where(
                m.matches.c.job_id == ordinary_job,
                m.matches.c.profile_id == self.case.profile["id"],
            )).scalar_one_or_none())
        t2_locked = Event()
        allow_match = Event()
        t1_waiting = Event()
        t1_result = {}
        pids = {}
        import hashlib
        host_key = int.from_bytes(hashlib.sha256(
            b"mjobs-company-source-host-v1\0greenhouse.io").digest()[:8], "big", signed=True)
        t2_store = Store(self.database_url)
        self.addCleanup(t2_store.engine.dispose)

        def ordinary_transaction():
            with t2_store.engine.connect() as connection:
                trans = connection.begin()
                try:
                    pids["ordinary"] = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
                    lock_company_ingestion(connection, [ordinary_company])
                    lock_company_source_hosts(connection, [ordinary_source["endpoint"]])
                    t2_locked.set()
                    if not allow_match.wait(10):
                        raise AssertionError("Typed authorization did not reach the shared host lock")
                    profile = self.case.store.profile(self.case.profile["id"], self.case.profile_version)
                    resolve_job_values(connection, ordinary_job, at=now(), profile=profile)
                    trans.commit()
                except BaseException:
                    trans.rollback()
                    raise

        def typed_authorization():
            with self.case.store.engine.connect() as connection:
                trans = connection.begin()
                try:
                    pids["typed"] = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
                    t1_waiting.set()
                    t1_result["authorization"] = authorize_discovery_request(
                        self.case.store, operation, connection=connection)
                    trans.commit()
                except BaseException:
                    trans.rollback()
                    raise

        def blocked_by_ordinary():
            with self.admin.connect() as connection:
                return pids.get("typed") and pids.get("ordinary") and connection.execute(
                    text("SELECT :ordinary = ANY(pg_blocking_pids(:typed))"),
                    {"ordinary": pids["ordinary"], "typed": pids["typed"]}).scalar_one()

        def exact_host_lock_pair():
            with self.admin.connect() as connection:
                rows = connection.execute(text("""
                    SELECT pid, granted FROM pg_locks
                    WHERE locktype='advisory' AND classid=CAST(:hi AS oid)
                      AND objid=CAST(:lo AS oid) AND objsubid=1
                      AND pid IN (:typed, :ordinary)
                """), {"hi": (host_key >> 32) & 0xFFFFFFFF,
                      "lo": host_key & 0xFFFFFFFF,
                      "typed": pids.get("typed", -1),
                      "ordinary": pids.get("ordinary", -1)}).all()
                return {(row.pid, row.granted) for row in rows}

        with ThreadPoolExecutor(max_workers=2) as pool:
            ordinary_future = pool.submit(ordinary_transaction)
            self.assertTrue(t2_locked.wait(10), "Ordinary transaction did not take its host fence")
            typed_future = pool.submit(typed_authorization)
            try:
                self.assertTrue(t1_waiting.wait(10), "Typed authorization did not start")
                self._wait_until(blocked_by_ordinary,
                    message="PostgreSQL did not show typed authorization blocked by ordinary host fence")
                pair = exact_host_lock_pair()
                self.assertIn((pids["ordinary"], True), pair)
                self.assertIn((pids["typed"], False), pair)
                allow_match.set()
                ordinary_future.result(timeout=10)
                typed_future.result(timeout=10)
            finally:
                allow_match.set()
        authorization = t1_result["authorization"]
        self.assertEqual(authorization["authorization"], "VERIFIED_ROUTE_TENANT")
        self.assertEqual(authorization["route_intent_id"], intent["id"])
        reopened_store = Store(self.database_url)
        self.addCleanup(reopened_store.engine.dispose)
        with reopened_store.engine.connect() as connection:
            match = connection.execute(select(m.matches.c.profile_id).where(
                m.matches.c.job_id == ordinary_job,
                m.matches.c.profile_id == self.case.profile["id"],
                m.matches.c.profile_version == self.case.profile_version,
            )).scalar_one()
            reopened = connection.execute(select(m.verified_route_discovery_intents.c.state).where(
                m.verified_route_discovery_intents.c.id == intent["id"],
            )).scalar_one()
        self.assertEqual(match, self.case.profile["id"])
        self.assertEqual(reopened, "QUEUED")

    def test_profile_version_update_waits_for_typed_authorization_then_old_version_refuses(self):
        from services.company_discovery.requests import authorize_discovery_request

        operation, intent = self._operation_for_authorization("pg-profile-version-fence")
        authorized = Event()
        release_typed = Event()
        pids = {}
        update_result = {}
        t2_store = Store(self.database_url)
        self.addCleanup(t2_store.engine.dispose)

        def typed_transaction():
            with self.case.store.engine.connect() as connection:
                trans = connection.begin()
                try:
                    pids["typed"] = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
                    result = authorize_discovery_request(self.case.store, operation, connection=connection)
                    authorized.set()
                    if not release_typed.wait(10):
                        raise AssertionError("Test did not release typed authorization transaction")
                    trans.commit()
                    return result
                except BaseException:
                    trans.rollback()
                    raise

        current_profile = self.case.store.profile(self.case.profile["id"])
        new_version = identity(self.case.profile_version, "postgres-lock-witness-version-2")

        def update_profile():
            with t2_store.engine.connect() as connection:
                trans = connection.begin()
                try:
                    pids["update"] = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
                    update_result["rowcount"] = connection.execute(update(m.profiles).where(
                        m.profiles.c.id == self.case.profile["id"],
                        m.profiles.c.version == self.case.profile_version,
                    ).values(version=new_version)).rowcount
                    connection.execute(m.profile_versions.insert().values(
                        id=identity(self.case.profile["id"], new_version),
                        profile_id=self.case.profile["id"], version=new_version,
                        contact={"name": current_profile["name"],
                                 "email": current_profile["email"],
                                 "contact": current_profile["contact"],
                                 "preferences": current_profile["preferences"]},
                        answers=current_profile["answers"],
                    ))
                    trans.commit()
                except BaseException:
                    trans.rollback()
                    raise

        with ThreadPoolExecutor(max_workers=2) as pool:
            typed_future = pool.submit(typed_transaction)
            self.assertTrue(authorized.wait(10), "Typed authorization did not finish its snapshot checks")
            update_future = pool.submit(update_profile)
            try:
                def update_blocked():
                    with self.admin.connect() as connection:
                        if not pids.get("update"):
                            return False
                        row = connection.execute(text("""
                            SELECT wait_event_type, query, pg_blocking_pids(pid)
                            FROM pg_stat_activity WHERE pid=:pid
                        """), {"pid": pids["update"]}).one_or_none()
                        return (row is not None and row.wait_event_type == "Lock"
                                and row.query.lstrip().upper().startswith("UPDATE CAREER_PROFILES")
                                and pids["typed"] in row.pg_blocking_pids)
                self._wait_until(update_blocked,
                    message="Profile version UPDATE did not wait for typed SHARE authorization")
                release_typed.set()
                typed_future.result(timeout=10)
                update_future.result(timeout=10)
            finally:
                release_typed.set()
        self.assertEqual(update_result.get("rowcount"), 1)
        from services.company_discovery.public_client import PublicFetchError
        with self.case.store.engine.begin() as connection:
            stale = dict(operation)
            with self.assertRaises(PublicFetchError) as raised:
                authorize_discovery_request(self.case.store, stale, connection=connection)
        self.assertIn("PROFILE_STALE", str(raised.exception))
        reopened_store = Store(self.database_url)
        self.addCleanup(reopened_store.engine.dispose)
        with reopened_store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == self.case.profile["id"])).scalar_one(), new_version)
            self.assertEqual(connection.execute(select(m.verified_route_discovery_intents.c.state).where(
                m.verified_route_discovery_intents.c.id == intent["id"])).scalar_one(), "QUEUED")
