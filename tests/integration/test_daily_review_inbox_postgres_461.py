"""Real PostgreSQL 17 tests for daily review inbox scoping, locking, and schedule (#461)."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from apps.api.daily_review_inbox import read_review_decisions, record_review_decision
from apps.api.daily_review_inbox_routes import create_daily_review_inbox_router
from fixtures.postgres_ci_template import OwnedDatabaseTemplate
from packages.persistence import models as m
from packages.persistence.store import ProfileVersionConflict, Store, identity


ZONE = "America/Chicago"
DAY = "2026-12-14"
BASE_NOW = datetime(2026, 12, 14, 20, 0, tzinfo=timezone.utc)


@unittest.skipUnless(
    os.environ.get("MJOBS_TEST_POSTGRES_URL"),
    "Set MJOBS_TEST_POSTGRES_URL to an isolated disposable PostgreSQL database",
)
class DailyReviewInboxPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pool = OwnedDatabaseTemplate(os.environ["MJOBS_TEST_POSTGRES_URL"])
        cls.addClassCleanup(cls.pool.close)

    def _fresh_store(self):
        _, url = self.pool.fresh()
        store = Store(url)
        self.addCleanup(store.engine.dispose)
        store.bind_workspace_mode("FIXTURE")
        return store, url

    def _seed_profiles_and_job(self, store, *, suffix, match_time="2026-12-14T15:00:00+00:00"):
        profile_a = f"pg-a-{suffix}"
        profile_b = f"pg-b-{suffix}"
        profile_empty = f"pg-empty-{suffix}"
        company_id = f"pg-co-{suffix}"
        job_id = f"pg-job-{suffix}"
        route_id = f"pg-route-{suffix}"
        for profile_id, name in (
            (profile_a, "PG Profile A"),
            (profile_b, "PG Profile B"),
            (profile_empty, "PG Profile Empty"),
        ):
            store.save_profile({
                "id": profile_id,
                "name": name,
                "email": f"{profile_id}@example.invalid",
                "facts": [],
                "answers": [],
            })
        versions = {pid: store.profile(pid)["version"] for pid in (profile_a, profile_b, profile_empty)}
        with store.engine.begin() as connection:
            connection.execute(m.companies.insert(), {
                "id": company_id, "name": "PG Synthetic Employer",
                "domain": "example.invalid", "parent_company_id": None,
                "relationship_type": None,
            })
            connection.execute(m.jobs.insert(), {
                "id": job_id, "company_id": company_id, "requisition": f"req-{suffix}",
                "title": "PostgreSQL Platform Engineer",
                "description": "Synthetic PG role description",
                "skills": ["Python"], "location": "Remote", "remote_type": "REMOTE",
                "attributes": {},
            })
            connection.execute(m.routes.insert(), {
                "id": route_id, "job_id": job_id, "company_id": company_id,
                "provider": "fixture", "tenant": "fixture", "requisition": f"req-{suffix}",
                "url": f"https://jobs.example.invalid/{job_id}",
            })
            connection.execute(m.postings.insert(), [
                {
                    "id": f"pg-post-1-{suffix}", "job_id": job_id,
                    "source": "PG Fixture Board", "source_job_id": f"src-1-{suffix}",
                    "source_url": f"https://jobs.example.invalid/{job_id}",
                    "application_url": f"https://jobs.example.invalid/{job_id}",
                    "raw": {"posted_at": DAY}, "fetched_at": "2026-12-14T14:00:00+00:00",
                },
                {
                    "id": f"pg-post-2-{suffix}", "job_id": job_id,
                    "source": "PG Fixture Mirror", "source_job_id": f"src-2-{suffix}",
                    "source_url": f"https://jobs.example.invalid/{job_id}/mirror",
                    "application_url": f"https://jobs.example.invalid/{job_id}",
                    "raw": {"posted_at": DAY}, "fetched_at": "2026-12-14T14:05:00+00:00",
                },
            ])
            for profile_id in (profile_a, profile_b):
                version = versions[profile_id]
                connection.execute(m.matches.insert(), {
                    "id": f"pg-match-{profile_id}", "job_id": job_id,
                    "profile_id": profile_id, "profile_version": version,
                    "score": 82, "missing": ["salary not provided"],
                    "components": {"matched": ["Python matches approved evidence"]},
                })
                connection.execute(m.audit.insert(), {
                    "id": identity("profile-audit", "MATCH_SCORED", profile_id, job_id, version),
                    "entity_id": profile_id, "action": "MATCH_SCORED",
                    "payload": {"job_id": job_id, "profile_version": version},
                    "timestamp": match_time,
                })
        return {
            "profile_a": profile_a,
            "profile_b": profile_b,
            "profile_empty": profile_empty,
            "company_id": company_id,
            "job_id": job_id,
            "route_id": route_id,
            "versions": versions,
        }

    def _mount(self, store, clock):
        app = FastAPI()
        app.include_router(create_daily_review_inbox_router(store, clock=clock))
        return TestClient(app)

    def _app_and_op_state(self, store):
        with store.engine.connect() as connection:
            apps = [tuple(row) for row in connection.execute(
                select(m.applications.c.id, m.applications.c.state).order_by(m.applications.c.id)
            )]
            ops = [tuple(row) for row in connection.execute(
                select(m.operations.c.id, m.operations.c.kind).order_by(m.operations.c.id)
            )]
        return apps, ops

    def _decision_events(self, store):
        with store.engine.connect() as connection:
            return [tuple(row) for row in connection.execute(
                select(m.audit.c.id, m.audit.c.entity_id, m.audit.c.payload)
                .where(m.audit.c.action == "DAILY_REVIEW_DECISION")
                .order_by(m.audit.c.id)
            )]

    def test_postgres_profile_scoping_same_job_same_request_id_and_reopen(self):
        store, url = self._fresh_store()
        ids = self._seed_profiles_and_job(store, suffix=uuid4().hex[:10])
        job_id = ids["job_id"]
        shared_request_id = "shared-profile-scoped-req"
        baseline = self._app_and_op_state(store)
        self.assertEqual(baseline, ([], []))

        with patch("smtplib.SMTP_SSL", side_effect=AssertionError("SMTP must not run")), \
                patch("services.notifications.runner.run_once",
                      side_effect=AssertionError("notification runner must not run")):
            client = self._mount(store, lambda: BASE_NOW)
            try:
                batch_a = client.get(f"/profiles/{ids['profile_a']}/daily-review-inbox",
                                     params={"day": DAY, "timezone": ZONE, "limit": 25})
                batch_b = client.get(f"/profiles/{ids['profile_b']}/daily-review-inbox",
                                     params={"day": DAY, "timezone": ZONE, "limit": 25})
                batch_empty = client.get(f"/profiles/{ids['profile_empty']}/daily-review-inbox",
                                         params={"day": DAY, "timezone": ZONE, "limit": 25})
                self.assertEqual(batch_a.status_code, 200, batch_a.text)
                self.assertEqual(batch_b.status_code, 200, batch_b.text)
                self.assertEqual(batch_empty.status_code, 200, batch_empty.text)
                self.assertEqual([i["job_id"] for i in batch_a.json()["items"]], [job_id])
                self.assertEqual([i["job_id"] for i in batch_b.json()["items"]], [job_id])
                self.assertEqual(batch_empty.json()["items"], [])
                self.assertEqual(len(batch_a.json()["items"][0]["source_evidence"]), 2)

                # Foreign/empty profile cannot decide another profile's job.
                foreign = client.put(
                    f"/profiles/{ids['profile_empty']}/daily-review-inbox/{job_id}/decision",
                    json={
                        "status": "REVIEWED",
                        "request_id": shared_request_id,
                        "expected_profile_version": ids["versions"][ids["profile_empty"]],
                        "day": DAY,
                        "timezone": ZONE,
                    },
                )
                self.assertEqual(foreign.status_code, 404, foreign.text)

                missing_profile = client.get("/profiles/does-not-exist/daily-review-inbox",
                                             params={"day": DAY, "timezone": ZONE, "limit": 25})
                self.assertEqual(missing_profile.status_code, 404, missing_profile.text)

                # Profile A reviews with shared_request_id.
                dec_a = client.put(
                    f"/profiles/{ids['profile_a']}/daily-review-inbox/{job_id}/decision",
                    json={
                        "status": "REVIEWED",
                        "request_id": shared_request_id,
                        "expected_profile_version": ids["versions"][ids["profile_a"]],
                        "day": DAY,
                        "timezone": ZONE,
                    },
                )
                self.assertEqual(dec_a.status_code, 200, dec_a.text)
                self.assertEqual(dec_a.json()["status"], "REVIEWED")

                # Profile B is unaffected and can reuse the exact same request_id.
                self.assertEqual(
                    client.get(f"/profiles/{ids['profile_a']}/daily-review-inbox",
                               params={"day": DAY, "timezone": ZONE, "limit": 25}).json()["items"],
                    [],
                )
                self.assertEqual(
                    [i["job_id"] for i in client.get(
                        f"/profiles/{ids['profile_b']}/daily-review-inbox",
                        params={"day": DAY, "timezone": ZONE, "limit": 25},
                    ).json()["items"]],
                    [job_id],
                )
                dec_b = client.put(
                    f"/profiles/{ids['profile_b']}/daily-review-inbox/{job_id}/decision",
                    json={
                        "status": "SNOOZED",
                        "request_id": shared_request_id,
                        "expected_profile_version": ids["versions"][ids["profile_b"]],
                        "day": DAY,
                        "timezone": ZONE,
                        "snooze_until": "2026-12-15T06:00:00+00:00",
                    },
                )
                self.assertEqual(dec_b.status_code, 200, dec_b.text)
                self.assertEqual(dec_b.json()["status"], "SNOOZED")

                # Same-profile conflicting replay fails with 409.
                conflict = client.put(
                    f"/profiles/{ids['profile_a']}/daily-review-inbox/{job_id}/decision",
                    json={
                        "status": "SNOOZED",
                        "request_id": shared_request_id,
                        "expected_profile_version": ids["versions"][ids["profile_a"]],
                        "day": DAY,
                        "timezone": ZONE,
                        "snooze_until": "2026-12-15T06:00:00+00:00",
                    },
                )
                self.assertEqual(conflict.status_code, 409, conflict.text)
                self.assertEqual(conflict.json()["detail"]["code"], "DAILY_REVIEW_REQUEST_CONFLICT")
                self.assertEqual(len(self._decision_events(store)), 2)
            finally:
                client.close()

            store.engine.dispose()
            reopened = Store(url)
            self.addCleanup(reopened.engine.dispose)
            reopened_client = self._mount(reopened, lambda: BASE_NOW)
            try:
                self.assertEqual(
                    reopened_client.get(f"/profiles/{ids['profile_a']}/daily-review-inbox",
                                        params={"day": DAY, "timezone": ZONE, "limit": 25}).json()["items"],
                    [],
                )
                self.assertEqual(
                    reopened_client.get(f"/profiles/{ids['profile_b']}/daily-review-inbox",
                                        params={"day": DAY, "timezone": ZONE, "limit": 25}).json()["items"],
                    [],
                )
                replay_a = reopened_client.put(
                    f"/profiles/{ids['profile_a']}/daily-review-inbox/{job_id}/decision",
                    json={
                        "status": "REVIEWED",
                        "request_id": shared_request_id,
                        "expected_profile_version": ids["versions"][ids["profile_a"]],
                        "day": DAY,
                        "timezone": ZONE,
                    },
                )
                self.assertEqual(replay_a.status_code, 200, replay_a.text)
                self.assertEqual(replay_a.json(), dec_a.json())
                self.assertEqual(len(self._decision_events(reopened)), 2)
                self.assertEqual(self._app_and_op_state(reopened), baseline)
            finally:
                reopened_client.close()

    def test_postgres_window_functions_material_change_and_typed_attention(self):
        store, _ = self._fresh_store()
        suffix = uuid4().hex[:10]
        ids = self._seed_profiles_and_job(store, suffix=suffix, match_time="2026-12-13T12:00:00+00:00")
        job_id = ids["job_id"]
        with store.engine.begin() as connection:
            # Valid material revision sequence 1 -> 2 after MATCH_SCORED.
            connection.execute(m.job_description_revisions.insert(), [
                {
                    "id": identity("job-description", job_id, 1),
                    "job_id": job_id, "sequence": 1, "candidate_id": None,
                    "description_hash": "1" * 64, "material_hash": "1" * 64,
                    "description": "PG initial revision", "salary": {},
                    "location": "Remote", "remote_policy": {},
                    "observed_at": None, "recorded_at": "2026-12-13T11:00:00+00:00",
                },
                {
                    "id": identity("job-description", job_id, 2),
                    "job_id": job_id, "sequence": 2, "candidate_id": None,
                    "description_hash": "2" * 64, "material_hash": "2" * 64,
                    "description": "PG material update", "salary": {},
                    "location": "Remote", "remote_policy": {},
                    "observed_at": None, "recorded_at": "2026-12-14T18:00:00+00:00",
                },
            ])
            # Profile B has a later typed attention blocker on the same job.
            connection.execute(m.applications.insert(), {
                "id": f"pg-app-b-{suffix}", "job_id": job_id, "route_id": ids["route_id"],
                "profile_id": ids["profile_b"], "profile_version": ids["versions"][ids["profile_b"]],
                "state": "DRAFT", "target": "MOCK", "fact_ids": [], "trace": [],
                "document_version": 1, "confirmation": None,
                "created_at": "2026-12-14T17:00:00+00:00", "submitted_at": None,
            })
        start = datetime(2026, 12, 14, 19, 0, tzinfo=timezone.utc)
        for offset, (next_state, step) in enumerate((
            ("PREPARED", "PREPARE"),
            ("QUEUED", "QUEUE"),
            ("STARTED", "START"),
            ("FILLING", "NAVIGATE"),
            ("USER_INTERVENTION_REQUIRED", "CAPTCHA_REQUIRED"),
        )):
            current = store.application(f"pg-app-b-{suffix}")
            with patch("packages.persistence.store.now",
                       return_value=(start + timedelta(seconds=offset)).isoformat()):
                store.transition(f"pg-app-b-{suffix}", [current["state"]], next_state, step)

        client = self._mount(store, lambda: BASE_NOW)
        try:
            res_a = client.get(f"/profiles/{ids['profile_a']}/daily-review-inbox",
                               params={"day": DAY, "timezone": ZONE, "limit": 25})
            res_b = client.get(f"/profiles/{ids['profile_b']}/daily-review-inbox",
                               params={"day": DAY, "timezone": ZONE, "limit": 25})
            self.assertEqual(res_a.status_code, 200, res_a.text)
            self.assertEqual(res_b.status_code, 200, res_b.text)
            items_a = res_a.json()["items"]
            items_b = res_b.json()["items"]
            self.assertEqual([(i["job_id"], i["kind"]) for i in items_a], [(job_id, "MATERIAL_CHANGE")])
            self.assertEqual(items_a[0]["event_at"], "2026-12-14T18:00:00+00:00")
            self.assertEqual([(i["job_id"], i["kind"]) for i in items_b], [(job_id, "ATTENTION")])
            self.assertEqual(items_b[0]["event_at"], "2026-12-14T19:00:04+00:00")
            self.assertNotIn("CAPTCHA_REQUIRED", res_b.text)
            self.assertEqual(self._decision_events(store), [])
        finally:
            client.close()

    def test_postgres_for_update_stale_version_race_and_concurrent_conflict(self):
        store, url = self._fresh_store()
        ids = self._seed_profiles_and_job(store, suffix=uuid4().hex[:10])
        profile_a = ids["profile_a"]
        job_id = ids["job_id"]
        v1 = ids["versions"][profile_a]
        original_profile = store.profile(profile_a)
        v2 = store.save_profile({**original_profile, "name": "PG Bumped Profile A"}, expected_version=v1)
        self.assertNotEqual(v1, v2)
        # Seed a real second version, then restore the first for the lock race.
        with store.engine.begin() as connection:
            connection.execute(m.profiles.update().where(m.profiles.c.id == profile_a).values(
                version=v1, name=original_profile["name"],
            ))

        lock_held = Event()
        release = Event()
        holder_store = Store(url)
        racer_store = Store(url)
        self.addCleanup(holder_store.engine.dispose)
        self.addCleanup(racer_store.engine.dispose)

        def hold_and_bump_version():
            with holder_store.engine.begin() as connection:
                connection.execute(
                    select(m.profiles.c.version).where(m.profiles.c.id == profile_a).with_for_update()
                ).scalar_one()
                connection.execute(
                    m.profiles.update().where(m.profiles.c.id == profile_a).values(
                        version=v2, name="PG Bumped Profile A",
                    )
                )
                lock_held.set()
                if not release.wait(timeout=10):
                    raise RuntimeError("release timed out")

        def stale_decision():
            if not lock_held.wait(timeout=10):
                raise RuntimeError("lock_held timed out")
            return record_review_decision(
                racer_store, profile_a, job_id, "REVIEWED", "pg-stale-race",
                expected_profile_version=v1,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            holder_future = pool.submit(hold_and_bump_version)
            racer_future = pool.submit(stale_decision)
            # Wait briefly so racer blocks on the PostgreSQL FOR UPDATE row lock.
            deadline = time.monotonic() + 5
            saw_waiting = False
            while time.monotonic() < deadline:
                with store.engine.connect() as conn:
                    waiting = conn.execute(text(
                        "SELECT count(*) FROM pg_locks l "
                        "JOIN pg_stat_activity a ON a.pid = l.pid "
                        "WHERE NOT l.granted AND a.datname = current_database()"
                    )).scalar_one()
                if waiting >= 1:
                    saw_waiting = True
                    break
                time.sleep(0.02)
            release.set()
            holder_future.result(timeout=10)
            with self.assertRaises(ProfileVersionConflict):
                racer_future.result(timeout=10)

        self.assertTrue(saw_waiting, "Expected racer to block on PostgreSQL FOR UPDATE row lock")
        self.assertEqual(read_review_decisions(store, profile_a, [job_id]), {})
        self.assertEqual(self._decision_events(store), [])

        # Concurrent conflicting writes reusing the same request_id serialize cleanly.
        self.assertEqual(store.profile(profile_a)["version"], v2)
        barrier = Barrier(2)

        def write_conflict(status, snooze_until):
            s = Store(url)
            try:
                barrier.wait(timeout=5)
                return record_review_decision(
                    s, profile_a, job_id, status, "pg-concurrent-req",
                    snooze_until=snooze_until, expected_profile_version=v2,
                )
            finally:
                s.engine.dispose()

        outcomes = []
        errors = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(write_conflict, "REVIEWED", None),
                pool.submit(write_conflict, "SNOOZED", "2026-12-15T06:00:00+00:00"),
            ]
            for future in futures:
                try:
                    outcomes.append(future.result(timeout=10))
                except ValueError as error:
                    errors.append(str(error))

        self.assertEqual(len(outcomes), 1)
        self.assertEqual(len(errors), 1)
        self.assertIn("already used", errors[0])
        self.assertEqual(len(self._decision_events(store)), 1)

    def test_postgres_bounded_synthetic_schedule_dst_and_snooze_expiration(self):
        store, _ = self._fresh_store()
        suffix = uuid4().hex[:10]
        ids = self._seed_profiles_and_job(store, suffix=suffix)
        profile_a = ids["profile_a"]
        job_id = ids["job_id"]
        version_a = ids["versions"][profile_a]

        # Add 25 more matched jobs in-window (total 26) to verify bounded limit/has_more.
        with store.engine.begin() as connection:
            extra_jobs = []
            extra_routes = []
            extra_matches = []
            extra_audits = []
            for idx in range(25):
                eid = f"pg-sched-{suffix}-{idx:02d}"
                extra_jobs.append({
                    "id": eid, "company_id": ids["company_id"], "requisition": eid,
                    "title": f"PG Schedule Role {idx:02d}", "description": "Synthetic schedule role",
                    "skills": [], "location": "Remote", "remote_type": "REMOTE", "attributes": {},
                })
                extra_routes.append({
                    "id": f"route-{eid}", "job_id": eid, "company_id": ids["company_id"],
                    "provider": "fixture", "tenant": "fixture", "requisition": eid,
                    "url": f"https://jobs.example.invalid/{eid}",
                })
                extra_matches.append({
                    "id": f"match-{eid}", "job_id": eid, "profile_id": profile_a,
                    "profile_version": version_a, "score": 70, "missing": [],
                    "components": {"matched": ["Python"]},
                })
                extra_audits.append({
                    "id": identity("profile-audit", "MATCH_SCORED", profile_a, eid, version_a),
                    "entity_id": profile_a, "action": "MATCH_SCORED",
                    "payload": {"job_id": eid, "profile_version": version_a},
                    "timestamp": f"2026-12-14T16:{idx:02d}:00+00:00",
                })
            connection.execute(m.jobs.insert(), extra_jobs)
            connection.execute(m.routes.insert(), extra_routes)
            connection.execute(m.matches.insert(), extra_matches)
            connection.execute(m.audit.insert(), extra_audits)

        current_now = [BASE_NOW]
        with patch("smtplib.SMTP_SSL", side_effect=AssertionError("SMTP must not run")), \
                patch("services.notifications.runner.run_once",
                      side_effect=AssertionError("notification runner must not run")):
            client = self._mount(store, lambda: current_now[0])
            try:
                # Bounded limit=25 vs 26.
                b25 = client.get(f"/profiles/{profile_a}/daily-review-inbox",
                                 params={"day": DAY, "timezone": ZONE, "limit": 25}).json()
                self.assertEqual(len(b25["items"]), 25)
                self.assertTrue(b25["has_more"])
                b26 = client.get(f"/profiles/{profile_a}/daily-review-inbox",
                                 params={"day": DAY, "timezone": ZONE, "limit": 26}).json()
                self.assertEqual(len(b26["items"]), 26)
                self.assertFalse(b26["has_more"])

                # Snooze job_id until exact next local midnight in America/Chicago (2026-12-15T06:00:00Z).
                snooze_until = "2026-12-15T06:00:00+00:00"
                put = client.put(
                    f"/profiles/{profile_a}/daily-review-inbox/{job_id}/decision",
                    json={
                        "status": "SNOOZED",
                        "request_id": "pg-snooze-boundary",
                        "expected_profile_version": version_a,
                        "day": DAY,
                        "timezone": ZONE,
                        "snooze_until": snooze_until,
                    },
                )
                self.assertEqual(put.status_code, 200, put.text)

                # One second before expiration: still suppressed.
                current_now[0] = datetime(2026, 12, 15, 5, 59, 59, tzinfo=timezone.utc)
                before_exp = client.get(f"/profiles/{profile_a}/daily-review-inbox",
                                        params={"day": DAY, "timezone": ZONE, "limit": 100}).json()
                self.assertNotIn(job_id, [i["job_id"] for i in before_exp["items"]])

                # At exact expiration instant: re-appears deterministically.
                current_now[0] = datetime(2026, 12, 15, 6, 0, 0, tzinfo=timezone.utc)
                at_exp = client.get(f"/profiles/{profile_a}/daily-review-inbox",
                                    params={"day": DAY, "timezone": ZONE, "limit": 100}).json()
                self.assertIn(job_id, [i["job_id"] for i in at_exp["items"]])

                # Repeated next-day ticks with no new events stay empty and write nothing.
                for tick in range(2):
                    current_now[0] = datetime(2026, 12, 15, 12 + tick, 0, 0, tzinfo=timezone.utc)
                    next_day = client.get(f"/profiles/{profile_a}/daily-review-inbox",
                                          params={"day": "2026-12-15", "timezone": ZONE, "limit": 25}).json()
                    self.assertEqual(next_day["items"], [])
                    self.assertFalse(next_day["has_more"])
                    self.assertEqual(next_day["cutoff_start"], "2026-12-15T06:00:00+00:00")

                # DST spring-forward (23h) and fall-back (25h) windows on PostgreSQL.
                current_now[0] = datetime(2026, 3, 9, 12, 0, tzinfo=timezone.utc)
                spring = client.get(f"/profiles/{profile_a}/daily-review-inbox",
                                    params={"day": "2026-03-08", "timezone": ZONE, "limit": 25}).json()
                self.assertEqual(spring["cutoff_start"], "2026-03-08T06:00:00+00:00")
                self.assertEqual(spring["cutoff_end"], "2026-03-09T05:00:00+00:00")
                self.assertEqual(spring["items"], [])

                current_now[0] = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
                fall = client.get(f"/profiles/{profile_a}/daily-review-inbox",
                                  params={"day": "2026-11-01", "timezone": ZONE, "limit": 25}).json()
                self.assertEqual(fall["cutoff_start"], "2026-11-01T05:00:00+00:00")
                self.assertEqual(fall["cutoff_end"], "2026-11-02T06:00:00+00:00")
                self.assertEqual(fall["items"], [])

                self.assertEqual(len(self._decision_events(store)), 1)
                self.assertEqual(self._app_and_op_state(store), ([], []))
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
