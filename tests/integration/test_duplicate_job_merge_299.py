"""User-approved canonical merge preserves source priority and application routes."""
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.company_discovery.domains import record_company_domain
from services.company_discovery.sources import upsert_company_job_source
from services.dedupe.reviews import (
    list_duplicate_reviews,
    record_review_decision,
    save_review_candidate,
)
from services.dedupe.merge import _resolution_route
from services.dedupe.source_values import require_route_review
from services.dedupe.route_trust import set_preferred_application_route
from services.dedupe.routes import (
    canonical_destination_key,
    load_job_routes,
    persist_route_choices,
    plan_application_routes,
)
from services.discovery.company_feed import import_company_feed_jobs
from services.documents.errors import PreparationError
from services.documents.generate import prepare
from services.tracking.jobs import add_job_note, read_job_tracking, set_job_disposition
from services.tracking.professional_contacts import (
    add_professional_contact_link,
    create_professional_contact,
)
from services.tracking.recently_viewed import list_recent_job_views, record_job_view
from tests.integration.test_spine import PROFILE


class _DuplicateMergeFixture(unittest.TestCase):
    def _new_store(self):
        self.database_url = f"sqlite:///{(self.root / 'merge.db').as_posix()}"
        store = Store(self.database_url)
        store.migrate()
        return store

    def _reopen_store(self):
        return Store(self.database_url)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-duplicate-merge-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = self._new_store()
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile.update({
            "id": "fixture",
            "name": "Alex Merge",
            "email": "merge@example.test",
        })
        self.store.save_profile(profile)
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "company", "name": "Synthetic Employer", "domain": "employer.example",
            })
        record_company_domain(
            self.store, "company", "employer.example", "FIRST_PARTY_JOB_LINK",
            ["Synthetic independent first-party evidence"],
        )
        self.employer = upsert_company_job_source(
            self.store, company_id="company", provider="rss",
            tenant_identifier="employer", career_url="https://employer.example/careers",
            feed_url="https://employer.example/jobs.xml", collection_strategy="RSS",
            discovered_automatically=True,
        )
        self.aggregator = upsert_company_job_source(
            self.store, company_id="company", provider="rss",
            tenant_identifier="aggregator", career_url="https://indeed.com/company",
            feed_url="https://indeed.com/jobs.xml", collection_strategy="RSS",
            discovered_automatically=True,
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.company_sources.update().where(
                m.company_sources.c.id == self.aggregator["id"],
            ).values(priority="USER_PINNED"))

    def tearDown(self):
        self.store.engine.dispose()

    def _collect_duplicates(self):
        import_company_feed_jobs(
            self.store, company_id="company", source_id=self.employer["id"],
            provider="rss", tenant="employer", endpoint=self.employer["endpoint"],
            strategy="RSS",
            items=[{
                "guid": "req-123",
                "title": "Python Developer",
                "description": "Build Python services. Salary $120,000 - $140,000 per year.",
                "location": "Hybrid - Dallas, TX",
                "link": "https://employer.example/jobs/123",
            }],
            profile_id="fixture", fetch_available=True,
        )
        import_company_feed_jobs(
            self.store, company_id="company", source_id=self.aggregator["id"],
            provider="rss", tenant="aggregator", endpoint=self.aggregator["endpoint"],
            strategy="RSS",
            items=[{
                "guid": "listing-999",
                "title": "Python Developer (Remote)",
                "description": "Aggregator copy with extra details about Python systems.",
                "location": "Remote - United States",
                "link": "https://indeed.com/redirect/listing-999",
            }],
            profile_id="fixture", fetch_available=True,
        )
        employer_job = identity("company", "rss", "employer", "req-123")
        aggregator_job = identity("company", "rss", "aggregator", "listing-999")
        self.assertEqual(self.store.count("canonical_jobs"), 2)
        return employer_job, aggregator_job

    def _reopen(self):
        self.store.engine.dispose()
        self.store = self._reopen_store()
        self.store.bind_workspace_mode("FIXTURE")

    def _api(self):
        return create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )

    def _contact_proposal(self, job_id, suffix):
        with self.store.engine.begin() as connection:
            connection.execute(m.contact_proposals.insert().values(
                id=f"proposal-{suffix}",
                profile_id="fixture",
                company_id="company",
                company_purpose="Synthetic outreach purpose",
                job_id=job_id,
                job_role="Python Developer",
                request_id=f"proposal-request-{suffix}",
                evidence_json="{}",
                proposal_json="{}",
                disposition="AWAITING_USER_REVIEW",
                expires_at="2030-01-01T00:00:00+00:00",
                created_at="2026-12-28T00:00:00+00:00",
                updated_at="2026-12-28T00:00:00+00:00",
            ))

    def _merge_preservation_proof(self):
        employer_job, aggregator_job = self._collect_duplicates()
        set_job_disposition(
            self.store, "fixture", employer_job, "SAVED", "merge-disposition-1",
        )
        add_job_note(
            self.store, "fixture", employer_job, "Keep the employer note",
            "merge-note-1",
        )
        application_id = prepare(self.store, aggregator_job, "fixture", self.root)
        application_before = self.store.application(application_id)
        application_url_before = next(
            row["application_url"] for row in self.store.applications("fixture")
            if row["id"] == application_id
        )
        aggregator_route_before = next(
            row for row in self.store.job(aggregator_job, "fixture")["routes"]
            if row["job_id"] == aggregator_job
        )
        first_view = record_job_view(self.store, "fixture", employer_job)
        second_view = record_job_view(self.store, "fixture", aggregator_job)
        expected_viewed_at = max(first_view["viewed_at"], second_view["viewed_at"])
        with self.store.engine.connect() as connection:
            posting_count_before = connection.execute(select(func.count()).select_from(
                m.postings)).scalar_one()
            candidate_count_before = connection.execute(select(func.count()).select_from(
                m.posting_value_candidates)).scalar_one()
            snapshot_count_before = connection.execute(select(func.count()).select_from(
                m.posting_snapshots)).scalar_one()
        review = save_review_candidate(
            self.store, aggregator_job, employer_job, 0.87,
            {"reason": "SAME_COMPANY_TITLE_LOCATION_HIGH_DESCRIPTION"},
        )
        with TestClient(self._api()) as client:
            response = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["state"], "MERGE_APPROVED")
        self.assertEqual(body["decision"], "MERGE")
        self.assertEqual(body["merged_into_job_id"], employer_job)
        self.assertEqual(body["merged_job_ids"], [employer_job, aggregator_job])
        self.assertEqual(body["merge"]["postings_moved"], 1)
        self.assertEqual(body["merge"]["routes_moved"], 1)
        self.assertEqual(body["merge"]["applications_moved"], 1)
        self.assertEqual(body["merge"]["authority"], "VERIFIED_EMPLOYER")
        self.assertEqual(list_duplicate_reviews(self.store), [])

        self._reopen()
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        self.assertEqual(self.store.jobs("fixture")[0]["id"], employer_job)
        job = self.store.job(employer_job, "fixture")
        self.assertEqual(job["title"], "Python Developer")
        self.assertEqual(job["location"], "Hybrid - Dallas, TX")
        self.assertEqual({
            posting["raw"]["guid"] for posting in job["postings"]
        }, {"req-123", "listing-999"})
        self.assertEqual({route["id"] for route in job["routes"]},
                         {employer_job, aggregator_job})
        resolution = job["attributes"]["source_resolution"]
        self.assertEqual(resolution["authority"], "VERIFIED_EMPLOYER")
        self.assertEqual(resolution["candidate_count"], candidate_count_before)
        self.assertEqual(
            resolution["field_provenance"]["title"]["source"], "employer.example",
        )
        self.assertEqual(job["application_url"], "https://employer.example/jobs/123")
        self.assertEqual(job["match"]["profile_version"], self.store.profile("fixture")["version"])
        self.assertIsNotNone(job["match"]["score"])
        self.assertGreaterEqual(len(job["description_revisions"]), 2)
        self.assertEqual({row["job_id"] for row in job["description_revisions"]},
                         {employer_job, aggregator_job})

        applications = self.store.applications("fixture")
        self.assertEqual(len(applications), 1)
        application = applications[0]
        self.assertEqual(application["id"], application_id)
        self.assertEqual(application["job_id"], employer_job)
        self.assertEqual(application["route_id"], application_before["route_id"])
        self.assertEqual(application["application_url"], application_url_before)
        self.assertEqual(application["state"], application_before["state"])
        self.assertEqual(aggregator_route_before["url"], application["application_url"])

        tracking = read_job_tracking(self.store, "fixture", employer_job)
        self.assertEqual(tracking["disposition"], "SAVED")
        self.assertEqual([note["text"] for note in tracking["notes"]],
                         ["Keep the employer note"])
        views = list_recent_job_views(self.store, "fixture")
        fixture_views = [row for row in views["items"] if row["job_id"] in {
            employer_job, aggregator_job}]
        self.assertEqual(len(fixture_views), 1)
        self.assertEqual(fixture_views[0]["job_id"], employer_job)
        self.assertEqual(fixture_views[0]["viewed_at"], expected_viewed_at)
        with self.store.engine.connect() as connection:
            priorities = dict(connection.execute(select(
                m.company_sources.c.id, m.company_sources.c.priority,
            )).all())
            self.assertEqual(connection.execute(select(func.count()).select_from(
                m.postings)).scalar_one(), posting_count_before)
            self.assertEqual(connection.execute(select(func.count()).select_from(
                m.posting_value_candidates)).scalar_one(), candidate_count_before)
            self.assertEqual(connection.execute(select(func.count()).select_from(
                m.posting_snapshots)).scalar_one(), snapshot_count_before)
            review_audit = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == review["id"],
                m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
            )).mappings().all()
        self.assertEqual(priorities[self.aggregator["id"]], "USER_PINNED")
        self.assertEqual(priorities[self.employer["id"]], "NORMAL")
        self.assertEqual(len(review_audit), 1)

        with TestClient(self._api()) as client:
            replay = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["state"], "MERGE_APPROVED")
        self.assertEqual(replay.json()["merged_into_job_id"], employer_job)
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        self.assertEqual(self.store.count("job_postings"), 2)

    def _opaque_route_merge_proof(self):
        employer_job, aggregator_job = self._collect_duplicates()
        with self.store.engine.begin() as connection:
            connection.execute(m.routes.update().where(
                m.routes.c.job_id == employer_job).values(id="route-employer"))
            connection.execute(m.routes.update().where(
                m.routes.c.job_id == aggregator_job).values(id="route-aggregator"))
        review = save_review_candidate(
            self.store, aggregator_job, employer_job, 0.87, {"reason": "POSSIBLE"},
        )
        approved = record_review_decision(self.store, review["id"], "MERGE")
        self.assertEqual(approved["merged_into_job_id"], employer_job)
        self.assertEqual(approved["merge"]["routes_moved"], 1)
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        job = self.store.job(employer_job, "fixture")
        self.assertEqual({route["id"] for route in job["routes"]},
                         {"route-employer", "route-aggregator"})
        self.assertEqual(job["application_url"], "https://employer.example/jobs/123")
        resolution = job["attributes"]["source_resolution"]
        self.assertEqual(resolution["authority"], "VERIFIED_EMPLOYER")
        self.assertFalse(resolution["route_review_required"])

        reopened = self._reopen_store()
        self.addCleanup(reopened.engine.dispose)
        import_company_feed_jobs(
            reopened, company_id="company", source_id=self.aggregator["id"],
            provider="rss", tenant="aggregator", endpoint=self.aggregator["endpoint"],
            strategy="RSS", profile_id="fixture", fetch_available=True,
            items=[{"guid": "listing-999", "title": "Python Developer (Remote)",
                    "description": "Updated aggregator description.",
                    "location": "Remote - United States",
                    "link": "https://indeed.com/redirect/updated-listing-999"}],
        )
        refreshed = reopened.job(employer_job)
        self.assertEqual(refreshed["routes"], job["routes"])
        self.assertEqual(refreshed["attributes"]["source_resolution"]["candidate_count"], 2)

    def _captured_revisions_survive_merge(self):
        employer_job, aggregator_job = self._collect_duplicates()
        jobs = (employer_job, aggregator_job)
        revisions = {row["id"]: row for job_id in jobs
                     for row in self.store.job(job_id)["description_revisions"]}
        self.assertEqual({row["job_id"] for row in revisions.values()}, set(jobs))
        review = save_review_candidate(self.store, *jobs, 0.87, {"reason": "POSSIBLE"})
        merged = record_review_decision(self.store, review["id"], "MERGE")
        reopened = self._reopen_store()
        self.addCleanup(reopened.engine.dispose)
        readback = {row["id"]: row for row in reopened.job(
            merged["merged_into_job_id"])["description_revisions"]}
        self.assertEqual({key: readback.get(key) for key in revisions}, revisions)

    def _captured_ai_history_survives_merge(self):
        from services.ai.input_freshness import current_fingerprints

        jobs = self._collect_duplicates()
        profile = self.store.profile("fixture")
        with self.store.engine.connect() as connection:
            fingerprints = current_fingerprints(connection, jobs)
        run = self.store.save_ai_evaluation_run(
            "fixture", profile["version"],
            {"minimum_score": 0, "max_input_candidates": 2, "max_ai_candidates": 2,
             "max_document_candidates": 2}, "fixture", "fixture",
            [{"job_id": job_id, "title": job_id, "company": "Synthetic Employer",
              "deterministic_score": 90, "category": "STRONG", "rationale": "Fixture match"}
             for job_id in jobs], job_fingerprints=fingerprints,
        )
        self.store.review_ai_document_candidates("fixture", run["run_id"], list(jobs))
        review = save_review_candidate(self.store, *jobs, 0.87, {"reason": "POSSIBLE"})
        merged = record_review_decision(self.store, review["id"], "MERGE")
        survivor = merged["merged_into_job_id"]
        reopened = self._reopen_store()
        self.addCleanup(reopened.engine.dispose)
        history, = reopened.ai_evaluation_history("fixture", run_id=run["run_id"])
        self.assertEqual(history["evaluated_candidate_count"], 2)
        evaluations = {row["job_id"]: row for row in history["evaluations"]}
        self.assertEqual(set(evaluations), set(jobs))
        for job_id, row in evaluations.items():
            self.assertTrue(row["document_reviewed"])
            self.assertEqual(row.get("canonical_job_id", job_id), survivor)

    def _queued_discovery_survives_merge(self):
        from services.company_discovery.requests import authorize_source_less_discovery
        from services.matching.company_preferences import set_company_preference

        employer_job, aggregator_job = self._collect_duplicates()
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.company_id == "company").values(enabled=False))
            attrs = connection.execute(select(m.jobs.c.attributes).where(
                m.jobs.c.id == aggregator_job)).scalar_one()
            connection.execute(update(m.jobs).where(m.jobs.c.id == aggregator_job).values(
                attributes={**attrs, "source_resolution": {}},
            ))
        preference = set_company_preference(
            self.store, "fixture", "company", "PREFERRED", "merge-discovery", aggregator_job,
        )
        self.assertEqual(preference["discovery"]["status"], "QUEUED", preference)
        operation_id = preference["discovery"]["operation_id"]
        with self.store.engine.connect() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        self.assertEqual(operation["params"]["trigger_job_id"], aggregator_job)
        before = authorize_source_less_discovery(self.store, operation)
        review = save_review_candidate(
            self.store, employer_job, aggregator_job, 0.87, {"reason": "POSSIBLE"},
        )
        merged = record_review_decision(self.store, review["id"], "MERGE")
        self.assertEqual(merged["merged_into_job_id"], employer_job)
        reopened = self._reopen_store()
        self.addCleanup(reopened.engine.dispose)
        with reopened.engine.connect() as connection:
            durable = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        self.assertEqual(durable, operation)
        self.assertEqual(authorize_source_less_discovery(reopened, durable), before)

    def _preferred_route_merge_proof(self):
        employer_job, aggregator_job = self._collect_duplicates()
        with self.store.engine.begin() as connection:
            connection.execute(m.routes.update().where(
                m.routes.c.job_id == employer_job).values(id="route-employer"))
            connection.execute(m.routes.insert().values(
                id="route-extra",
                job_id=employer_job,
                company_id="company",
                provider="rss",
                tenant="extra",
                requisition="req-123",
                url="https://extra.example/apply",
            ))
            posting_ids = sorted(row["id"] for row in connection.execute(
                select(m.postings.c.id)).mappings())
        set_preferred_application_route(
            self.store, "fixture", "company", "route-employer", True,
            "preferred-route-retained",
        )
        application_id = prepare(
            self.store, employer_job, "fixture", self.root,
            route_mode="THIS_ROUTE", route_id="route-employer",
        )
        legacy_route_key = "employer:company:req-123"
        with self.store.engine.begin() as connection:
            choice = dict(connection.execute(select(
                m.application_route_choices,
            ).where(m.application_route_choices.c.application_id == application_id)
             ).mappings().one())
            connection.execute(m.application_route_choices.delete().where(
                m.application_route_choices.c.application_id == application_id,
            ))
            choice["id"] = identity(
                "application-route-choice", application_id, legacy_route_key,
            )
            choice["underlying_key"] = legacy_route_key
            connection.execute(m.application_route_choices.insert().values(**choice))
        review = save_review_candidate(
            self.store, aggregator_job, employer_job, 0.87, {"reason": "POSSIBLE"},
        )
        with TestClient(self._api()) as client:
            response = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["merged_into_job_id"], employer_job)
            self.assertEqual(body["merge"]["routes_moved"], 1)
            self.assertEqual(body["merge"]["postings_moved"], 1)
            routes_response = client.get(
                f"/jobs/{employer_job}/routes", params={"profile_id": "fixture"},
            )
            self.assertEqual(routes_response.status_code, 200, routes_response.text)
            route_payload = routes_response.json()
        aliases = {
            route["id"]: route
            for option in route_payload["all_options"]
            for route in option["aliases"]
        }
        self.assertEqual(set(aliases),
                         {"route-employer", "route-extra", aggregator_job})
        self.assertTrue(aliases["route-employer"]["preferred_by_profile"])
        self.assertFalse(aliases["route-extra"]["preferred_by_profile"])
        self.assertEqual(route_payload["distinct_count"], 2)
        selected = {
            option["underlying_key"]: option["preferred_route"]["id"]
            for option in route_payload["selected"]
        }
        employer_key = canonical_destination_key(aliases["route-employer"])
        self.assertEqual(selected[employer_key], "route-employer")
        self.assertEqual(selected["employer:company:listing-999"], aggregator_job)
        self.assertEqual(len(route_payload["source_records"]), 2)
        self.assertEqual(
            {row["posting_id"] for row in route_payload["source_records"]},
            set(posting_ids),
        )
        self._reopen()
        with TestClient(self._api()) as client:
            replay = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json()["merged_into_job_id"], employer_job)
            replay_routes = client.get(
                f"/jobs/{employer_job}/routes", params={"profile_id": "fixture"},
            )
            self.assertEqual(replay_routes.status_code, 200, replay_routes.text)
            replay_aliases = {
                route["id"]: route
                for option in replay_routes.json()["all_options"]
                for route in option["aliases"]
            }
        self.assertTrue(replay_aliases["route-employer"]["preferred_by_profile"])
        routes = load_job_routes(self.store, employer_job, "fixture")
        route_plan = plan_application_routes(
            routes, mode="THIS_ROUTE", route_id="route-employer",
        )
        with self.store.engine.begin() as connection:
            before_migration = dict(connection.execute(select(
                m.application_route_choices,
            ).where(m.application_route_choices.c.application_id == application_id)
             ).mappings().one())
            self.assertEqual(before_migration["underlying_key"], legacy_route_key)
            persist_route_choices(connection, application_id, route_plan)
            after_migration = dict(connection.execute(select(
                m.application_route_choices,
            ).where(m.application_route_choices.c.application_id == application_id)
             ).mappings().one())
        self.assertEqual(after_migration["underlying_key"], legacy_route_key)
        self.assertEqual(after_migration["route_id"], "route-employer")
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        self.assertEqual(self.store.count("job_postings"), 2)
        self.assertEqual(self.store.count("application_routes"), 3)
        self.assertEqual(self.store.count("applications"), 1)
        job = self.store.job(employer_job, "fixture")
        self.assertEqual(job["title"], "Python Developer")
        self.assertEqual({posting["raw"]["guid"] for posting in job["postings"]},
                         {"req-123", "listing-999"})
        self.assertEqual({route["id"] for route in job["routes"]},
                         {"route-employer", "route-extra", aggregator_job})
        resolution = job["attributes"]["source_resolution"]
        self.assertEqual(resolution["authority"], "VERIFIED_EMPLOYER")
        self.assertFalse(resolution["route_review_required"])
        application = self.store.application(application_id)
        self.assertEqual(application["job_id"], employer_job)
        self.assertEqual(application["route_id"], "route-employer")
        self.assertEqual(
            prepare(self.store, employer_job, "fixture", self.root,
                    route_mode="THIS_ROUTE", route_id="route-employer"),
            application_id,
        )
        self.assertEqual(self.store.count("applications"), 1)

    def _conflicting_route_committed_merge_proof(self):
        employer_job, aggregator_job = self._collect_duplicates()
        with self.store.engine.begin() as connection:
            connection.execute(m.routes.update().where(
                m.routes.c.job_id == employer_job).values(
                    id="route-employer",
                    url="https://employer.example/apply/preferred",
                ))
            connection.execute(m.routes.update().where(
                m.routes.c.job_id == aggregator_job).values(
                    id="route-donor",
                    provider="greenhouse",
                    tenant="other",
                    requisition="req-123",
                    url="https://employer.example/jobs/123",
                ))
        set_preferred_application_route(
            self.store, "fixture", "company", "route-employer", True,
            "preferred-route-conflict-retained",
        )
        donor_application = prepare(
            self.store, aggregator_job, "fixture", self.root,
            route_mode="THIS_ROUTE", route_id="route-donor",
        )
        for expected, state, step in (
            (["PREPARED"], "FILLING", "NAVIGATE"),
            (["FILLING"], "READY_TO_SUBMIT", "VALIDATE"),
            (["READY_TO_SUBMIT"], "SUBMITTING", None),
            (["SUBMITTING"], "CONFIRMED", None),
        ):
            options = {}
            if state == "CONFIRMED":
                options["confirmation"] = {
                    "application_id": donor_application,
                    "reference_number": "MOCK-conflict-retained",
                    "receipt": "MOCK-conflict-retained",
                }
            self.store.transition(
                donor_application, expected, state, step, **options,
            )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == donor_application,
            ).values(submitted_at="2026-12-28T13:00:00Z"))
            posting_ids = sorted(row["id"] for row in connection.execute(
                select(m.postings)).mappings())
            posting_metadata = {
                row["id"]: {key: value for key, value in dict(row).items()
                            if key != "job_id"}
                for row in connection.execute(select(m.postings)).mappings()
            }
            route_metadata = {
                row["id"]: {key: value for key, value in dict(row).items()
                            if key != "job_id"}
                for row in connection.execute(select(m.routes)).mappings()
            }
            choice_rows = [dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()]
        application_before = self.store.application(donor_application)
        review = save_review_candidate(
            self.store, aggregator_job, employer_job, 0.87, {"reason": "POSSIBLE"},
        )
        with TestClient(self._api()) as client:
            response = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["state"], "MERGE_APPROVED")
            self.assertEqual(body["merged_into_job_id"], employer_job)
            self.assertEqual(body["merge"]["postings_moved"], 1)
            self.assertEqual(body["merge"]["routes_moved"], 1)
            self.assertEqual(body["merge"]["applications_moved"], 1)
            self.assertEqual(body["merge"]["authority"], "VERIFIED_EMPLOYER")
        self._reopen()

        job = self.store.job(employer_job, "fixture")
        resolution = job["attributes"]["source_resolution"]
        self.assertEqual(resolution["authority"], "VERIFIED_EMPLOYER")
        self.assertTrue(resolution["route_review_required"])
        self.assertEqual(resolution["preserved_route_id"], "route-employer")
        self.assertEqual(
            resolution["preserved_route_url"],
            "https://employer.example/apply/preferred",
        )
        self.assertEqual(
            resolution["selected_application_url"],
            "https://employer.example/jobs/123",
        )
        self.assertIn(resolution["selected_posting_id"], posting_ids)
        self.assertEqual({posting["id"] for posting in job["postings"]},
                         set(posting_ids))
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(func.count()).select_from(
                m.postings)).scalar_one(), len(posting_ids))
            self.assertEqual(
                {row["id"]: {key: value for key, value in dict(row).items()
                             if key != "job_id"}
                 for row in connection.execute(select(m.postings)).mappings()},
                posting_metadata,
            )
            self.assertEqual(
                {row["id"]: {key: value for key, value in dict(row).items()
                             if key != "job_id"}
                 for row in connection.execute(select(m.routes)).mappings()},
                route_metadata,
            )
            self.assertEqual(
                {row["job_id"] for row in connection.execute(
                    select(m.postings)).mappings()},
                {employer_job},
            )
            self.assertEqual(
                {row["job_id"] for row in connection.execute(
                    select(m.routes)).mappings()},
                {employer_job},
            )
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()], choice_rows)

        with TestClient(self._api()) as client:
            routes_response = client.get(
                f"/jobs/{employer_job}/routes", params={"profile_id": "fixture"},
            )
            self.assertEqual(routes_response.status_code, 200, routes_response.text)
            route_payload = routes_response.json()
            refused = client.post("/applications", json={
                "job_id": employer_job,
                "profile_id": "fixture",
                "request_id": "conflicting-route-default",
                "expected_profile_version": self.store.profile("fixture")["version"],
            })
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(refused.json()["detail"],
                             "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED")
            self.assertEqual(self.store.count("worker_operations"), 0)
        self.assertEqual(route_payload["distinct_count"], 1)
        self.assertEqual(
            route_payload["selected"][0]["preferred_route"]["id"],
            "route-employer",
        )
        aliases = {
            route["id"]: route
            for option in route_payload["all_options"]
            for route in option["aliases"]
        }
        self.assertEqual(set(aliases), {"route-employer", "route-donor"})
        self.assertTrue(aliases["route-employer"]["preferred_by_profile"])
        self.assertFalse(aliases["route-donor"]["preferred_by_profile"])
        self.assertEqual(
            aliases["route-employer"]["url"],
            "https://employer.example/apply/preferred",
        )
        self.assertEqual(
            aliases["route-donor"]["url"],
            "https://employer.example/jobs/123",
        )
        self.assertEqual(
            {row["posting_id"] for row in route_payload["source_records"]},
            set(posting_ids),
        )

        application = self.store.application(donor_application)
        self.assertEqual(application["id"], donor_application)
        self.assertEqual(application["job_id"], employer_job)
        self.assertEqual(application["route_id"], "route-donor")
        self.assertEqual(application["state"], application_before["state"])
        self.assertEqual(application["target"], application_before["target"])
        self.assertEqual(
            application["confirmation"], application_before["confirmation"],
        )
        self.assertEqual(
            application["submitted_at"], application_before["submitted_at"],
        )
        self.assertEqual(self.store.count("applications"), 1)
        with self.assertRaises(PreparationError) as locked:
            prepare(
                self.store, employer_job, "fixture", self.root,
                route_mode="THIS_ROUTE", route_id="route-employer",
            )
        self.assertEqual(locked.exception.code, "DOCUMENT_HISTORY_LOCKED")

        with TestClient(self._api()) as client:
            replay = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json()["state"], "MERGE_APPROVED")
            self.assertEqual(replay.json()["merged_into_job_id"], employer_job)
            replay_routes = client.get(
                f"/jobs/{employer_job}/routes", params={"profile_id": "fixture"},
            )
            self.assertEqual(replay_routes.status_code, 200, replay_routes.text)
            replay_payload = replay_routes.json()
        self.assertEqual(replay_payload["distinct_count"], 1)
        self.assertEqual(
            replay_payload["selected"][0]["preferred_route"]["id"],
            "route-employer",
        )
        self.assertEqual(
            {row["posting_id"] for row in replay_payload["source_records"]},
            set(posting_ids),
        )
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        self.assertEqual(self.store.count("job_postings"), 2)
        self.assertEqual(self.store.count("application_routes"), 2)
        self.assertEqual(self.store.count("applications"), 1)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(func.count()).select_from(
                m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                )).scalar_one(), 1)

    def _same_url_preferred_route_preserves_active_review_proof(self):
        employer_job, aggregator_job = self._collect_duplicates()
        historical_url = "https://careers.other.example/listing-999"
        same_url_route_id = "route-shared"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == aggregator_job,
            ).values(url=historical_url))
            connection.execute(m.routes.insert().values(
                id=same_url_route_id,
                job_id=employer_job,
                company_id="company",
                provider="rss",
                tenant="shared",
                requisition="aaa",
                url=historical_url,
            ))
        other_profile = deepcopy(PROFILE)
        other_profile.update({
            "id": "other-merge-profile",
            "name": "Jordan Merge",
            "email": "other-merge@example.test",
        })
        self.store.save_profile(other_profile)
        confirmed_application = prepare(
            self.store, aggregator_job, "fixture", self.root,
            route_mode="THIS_ROUTE", route_id=aggregator_job,
        )
        for expected, state, step in (
            (["PREPARED"], "FILLING", "NAVIGATE"),
            (["FILLING"], "READY_TO_SUBMIT", "VALIDATE"),
            (["READY_TO_SUBMIT"], "SUBMITTING", None),
            (["SUBMITTING"], "CONFIRMED", None),
        ):
            options = {}
            if state == "CONFIRMED":
                options["confirmation"] = {
                    "application_id": confirmed_application,
                    "reference_number": "MOCK-same-url-review",
                    "receipt": "MOCK-same-url-review",
                }
            self.store.transition(
                confirmed_application, expected, state, step, **options,
            )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == confirmed_application,
            ).values(submitted_at="2026-12-28T13:00:00Z"))
        prepared_application = prepare(
            self.store, aggregator_job, other_profile["id"], self.root,
            route_mode="THIS_ROUTE", route_id=aggregator_job,
        )
        confirmed_before = self.store.application(confirmed_application)
        prepared_before = self.store.application(prepared_application)
        with self.store.engine.connect() as connection:
            choice_rows = [dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()]
            document_rows = [dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()]
        for status, link in (
            ("CLOSED", historical_url),
            ("ACTIVE", "https://indeed.com/redirect/listing-999-v2"),
        ):
            import_company_feed_jobs(
                self.store, company_id="company", source_id=self.aggregator["id"],
                provider="rss", tenant="aggregator",
                endpoint=self.aggregator["endpoint"], strategy="RSS",
                items=[{
                    "guid": "listing-999",
                    "title": "Python Developer (Remote)",
                    "description": "Aggregator copy with extra details about Python systems.",
                    "location": "Remote - United States",
                    "link": link,
                    "status": status,
                }],
                profile_id="fixture", fetch_available=True,
            )
        review = save_review_candidate(
            self.store, aggregator_job, employer_job, 0.87, {"reason": "POSSIBLE"},
        )
        with TestClient(self._api()) as client:
            response = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            merge_reply = response.json()
            self.assertEqual(merge_reply["merged_into_job_id"], aggregator_job)
            self.assertEqual(
                merge_reply["merge"]["route_review"]["preserved_route_url"],
                historical_url,
            )
        self._reopen()
        import_company_feed_jobs(
            self.store, company_id="company", source_id=self.employer["id"],
            provider="rss", tenant="employer",
            endpoint=self.employer["endpoint"], strategy="RSS",
            items=[{
                "guid": "req-123",
                "title": "Python Developer",
                "description": "Build Python services. Salary $120,000 - $140,000 per year.",
                "location": "Hybrid - Dallas, TX",
                "link": historical_url,
                "status": "ACTIVE",
            }],
            profile_id="fixture", fetch_available=True,
        )
        record_company_domain(
            self.store, "company", "other.example", "FIRST_PARTY_JOB_LINK",
            ["Synthetic verified historical route origin"],
        )
        withdrawn = self.store.job(aggregator_job, "fixture")[
            "attributes"
        ]["source_resolution"]
        self.assertFalse(withdrawn["route_review_required"])
        self.assertEqual(withdrawn["selected_application_url"], historical_url)
        with TestClient(self._api()) as client:
            restored_reply = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(restored_reply.status_code, 200, restored_reply.text)
            self.assertEqual(restored_reply.json(), merge_reply)
        restored = self.store.job(aggregator_job, "fixture")["attributes"][
            "source_resolution"
        ]
        self.assertTrue(restored["route_review_required"])
        self.assertEqual(restored["preserved_route_id"], aggregator_job)
        self.assertEqual(restored["preserved_route_url"], historical_url)
        self.assertEqual(restored["selected_application_url"], historical_url)
        with self.store.engine.connect() as connection:
            review_audit_before = [dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()]
        for profile_id, request_id in (
            ("fixture", "same-url-pref-fixture"),
            (other_profile["id"], "same-url-pref-other"),
        ):
            preference = set_preferred_application_route(
                self.store, profile_id, "company", same_url_route_id, True,
                request_id,
            )
            self.assertEqual(preference["route_id"], same_url_route_id)
            self.assertTrue(preference["preferred"])
        self._reopen()
        with TestClient(self._api()) as client:
            replay = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json(), merge_reply)
            for profile_id in ("fixture", other_profile["id"]):
                routes_response = client.get(
                    f"/jobs/{aggregator_job}/routes",
                    params={"profile_id": profile_id},
                )
                self.assertEqual(routes_response.status_code, 200,
                                 routes_response.text)
                aliases = {
                    route["id"]: route
                    for option in routes_response.json()["all_options"]
                    for route in option["aliases"]
                }
                self.assertTrue(
                    aliases[same_url_route_id]["preferred_by_profile"],
                )
                self.assertFalse(
                    aliases[aggregator_job]["preferred_by_profile"],
                )
            refused = client.post("/applications", json={
                "job_id": aggregator_job,
                "profile_id": other_profile["id"],
                "request_id": "same-url-default",
                "expected_profile_version": self.store.profile(
                    other_profile["id"])["version"],
            })
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(
                refused.json()["detail"],
                "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED",
            )
            self.assertEqual(self.store.count("worker_operations"), 0)
        self.assertEqual(
            self.store.job(aggregator_job, "fixture")["attributes"][
                "source_resolution"
            ],
            restored,
        )
        self.assertEqual(self.store.application(confirmed_application), confirmed_before)
        self.assertEqual(self.store.application(prepared_application), prepared_before)
        self.assertEqual(self.store.count("applications"), 2)
        with self.store.engine.connect() as connection:
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()], choice_rows)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()], document_rows)
            self.assertEqual([dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()], review_audit_before)
        with self.assertRaises(PreparationError) as refused_prepare:
            prepare(
                self.store, aggregator_job, other_profile["id"], self.root,
            )
        self.assertEqual(
            refused_prepare.exception.code,
            "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED",
        )
        self.assertEqual(
            prepare(
                self.store, aggregator_job, other_profile["id"], self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            prepared_application,
        )
        self.assertEqual(self.store.application(prepared_application), prepared_before)
        self.assertEqual(
            prepare(
                self.store, aggregator_job, "fixture", self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            confirmed_application,
        )
        self.assertEqual(self.store.application(confirmed_application), confirmed_before)
        self.assertEqual(self.store.count("applications"), 2)

    def _newer_preference_preserves_active_source_review_proof(self):
        employer_job, aggregator_job = self._collect_duplicates()
        historical_url = "https://careers.other.example/listing-999"
        newer_route_id = "route-newer"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == aggregator_job,
            ).values(url=historical_url))
            connection.execute(m.routes.insert().values(
                id=newer_route_id,
                job_id=employer_job,
                company_id="company",
                provider="rss",
                tenant="newer",
                requisition="aaa",
                url="https://employer.example/apply/newer",
            ))
        other_profile = deepcopy(PROFILE)
        other_profile.update({
            "id": "other-merge-profile",
            "name": "Jordan Merge",
            "email": "other-merge@example.test",
        })
        self.store.save_profile(other_profile)
        confirmed_application = prepare(
            self.store, aggregator_job, "fixture", self.root,
            route_mode="THIS_ROUTE", route_id=aggregator_job,
        )
        for expected, state, step in (
            (["PREPARED"], "FILLING", "NAVIGATE"),
            (["FILLING"], "READY_TO_SUBMIT", "VALIDATE"),
            (["READY_TO_SUBMIT"], "SUBMITTING", None),
            (["SUBMITTING"], "CONFIRMED", None),
        ):
            options = {}
            if state == "CONFIRMED":
                options["confirmation"] = {
                    "application_id": confirmed_application,
                    "reference_number": "MOCK-active-review",
                    "receipt": "MOCK-active-review",
                }
            self.store.transition(
                confirmed_application, expected, state, step, **options,
            )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == confirmed_application,
            ).values(submitted_at="2026-12-28T13:00:00Z"))
        prepared_application = prepare(
            self.store, aggregator_job, other_profile["id"], self.root,
            route_mode="THIS_ROUTE", route_id=aggregator_job,
        )
        confirmed_before = self.store.application(confirmed_application)
        prepared_before = self.store.application(prepared_application)
        with self.store.engine.connect() as connection:
            choice_rows = [dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()]
            document_rows = [dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()]
        for status, link in (
            ("CLOSED", historical_url),
            ("ACTIVE", "https://indeed.com/redirect/listing-999-v2"),
        ):
            import_company_feed_jobs(
                self.store, company_id="company", source_id=self.aggregator["id"],
                provider="rss", tenant="aggregator",
                endpoint=self.aggregator["endpoint"], strategy="RSS",
                items=[{
                    "guid": "listing-999",
                    "title": "Python Developer (Remote)",
                    "description": "Aggregator copy with extra details about Python systems.",
                    "location": "Remote - United States",
                    "link": link,
                    "status": status,
                }],
                profile_id="fixture", fetch_available=True,
            )
        review = save_review_candidate(
            self.store, aggregator_job, employer_job, 0.87, {"reason": "POSSIBLE"},
        )
        with TestClient(self._api()) as client:
            response = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            merge_reply = response.json()
            self.assertEqual(merge_reply["merged_into_job_id"], aggregator_job)
        self._reopen()
        active_review = self.store.job(aggregator_job, "fixture")[
            "attributes"
        ]["source_resolution"]
        self.assertTrue(active_review["route_review_required"])
        self.assertEqual(active_review["preserved_route_id"], aggregator_job)
        self.assertEqual(active_review["preserved_route_url"], historical_url)
        self.assertNotEqual(
            active_review["selected_application_url"], historical_url,
        )
        with self.store.engine.connect() as connection:
            review_audit_before = [dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()]
        for profile_id, request_id in (
            ("fixture", "active-review-pref-fixture"),
            (other_profile["id"], "active-review-pref-other"),
        ):
            preference = set_preferred_application_route(
                self.store, profile_id, "company", newer_route_id, True,
                request_id,
            )
            self.assertTrue(preference["preferred"])
        self._reopen()
        with TestClient(self._api()) as client:
            replay = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json(), merge_reply)
            refused = client.post("/applications", json={
                "job_id": aggregator_job,
                "profile_id": other_profile["id"],
                "request_id": "active-review-default",
                "expected_profile_version": self.store.profile(
                    other_profile["id"])["version"],
            })
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(
                refused.json()["detail"],
                "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED",
            )
            self.assertEqual(self.store.count("worker_operations"), 0)
        self.assertEqual(
            self.store.job(aggregator_job, "fixture")["attributes"][
                "source_resolution"
            ],
            active_review,
        )
        self.assertEqual(self.store.application(confirmed_application), confirmed_before)
        self.assertEqual(self.store.application(prepared_application), prepared_before)
        self.assertEqual(self.store.count("applications"), 2)
        with self.store.engine.connect() as connection:
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()], choice_rows)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()], document_rows)
            self.assertEqual([dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()], review_audit_before)
        with self.assertRaises(PreparationError) as refused_prepare:
            prepare(
                self.store, aggregator_job, other_profile["id"], self.root,
            )
        self.assertEqual(
            refused_prepare.exception.code,
            "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED",
        )
        self.assertEqual(
            prepare(
                self.store, aggregator_job, other_profile["id"], self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            prepared_application,
        )
        self.assertEqual(self.store.application(prepared_application), prepared_before)
        self.assertEqual(
            prepare(
                self.store, aggregator_job, "fixture", self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            confirmed_application,
        )
        self.assertEqual(self.store.application(confirmed_application), confirmed_before)

    def _newer_reviewed_route_choice_replay_proof(self):
        employer_job, aggregator_job = self._collect_duplicates()
        historical_url = "https://careers.other.example/listing-999"
        newer_route_id = "route-newer"
        newer_route_url = "https://employer.example/apply/newer"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == aggregator_job,
            ).values(url=historical_url))
            connection.execute(m.routes.insert().values(
                id=newer_route_id,
                job_id=employer_job,
                company_id="company",
                provider="rss",
                tenant="newer",
                requisition="aaa",
                url=newer_route_url,
            ))
        confirmed_application = prepare(
            self.store, aggregator_job, "fixture", self.root,
            route_mode="THIS_ROUTE", route_id=aggregator_job,
        )
        for expected, state, step in (
            (["PREPARED"], "FILLING", "NAVIGATE"),
            (["FILLING"], "READY_TO_SUBMIT", "VALIDATE"),
            (["READY_TO_SUBMIT"], "SUBMITTING", None),
            (["SUBMITTING"], "CONFIRMED", None),
        ):
            options = {}
            if state == "CONFIRMED":
                options["confirmation"] = {
                    "application_id": confirmed_application,
                    "reference_number": "MOCK-reviewed-choice",
                    "receipt": "MOCK-reviewed-choice",
                }
            self.store.transition(
                confirmed_application, expected, state, step, **options,
            )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == confirmed_application,
            ).values(submitted_at="2026-12-28T13:00:00Z"))
        confirmed_before = self.store.application(confirmed_application)
        with self.store.engine.connect() as connection:
            choice_rows = [dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()]
            document_rows = [dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()]
        for status, link in (
            ("CLOSED", historical_url),
            ("ACTIVE", "https://indeed.com/redirect/listing-999-v2"),
        ):
            import_company_feed_jobs(
                self.store, company_id="company", source_id=self.aggregator["id"],
                provider="rss", tenant="aggregator",
                endpoint=self.aggregator["endpoint"], strategy="RSS",
                items=[{
                    "guid": "listing-999",
                    "title": "Python Developer (Remote)",
                    "description": "Aggregator copy with extra details about Python systems.",
                    "location": "Remote - United States",
                    "link": link,
                    "status": status,
                }],
                profile_id="fixture", fetch_available=True,
            )
        review = save_review_candidate(
            self.store, aggregator_job, employer_job, 0.87, {"reason": "POSSIBLE"},
        )
        with TestClient(self._api()) as client:
            response = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            merge_reply = response.json()
            self.assertEqual(merge_reply["merged_into_job_id"], aggregator_job)
        self._reopen()
        import_company_feed_jobs(
            self.store, company_id="company", source_id=self.employer["id"],
            provider="rss", tenant="employer",
            endpoint=self.employer["endpoint"], strategy="RSS",
            items=[{
                "guid": "req-123",
                "title": "Python Developer",
                "description": "Build Python services. Salary $120,000 - $140,000 per year.",
                "location": "Hybrid - Dallas, TX",
                "link": historical_url,
                "status": "ACTIVE",
            }],
            profile_id="fixture", fetch_available=True,
        )
        record_company_domain(
            self.store, "company", "other.example", "FIRST_PARTY_JOB_LINK",
            ["Synthetic verified historical route origin"],
        )
        withdrawn = self.store.job(aggregator_job, "fixture")[
            "attributes"
        ]["source_resolution"]
        self.assertFalse(withdrawn["route_review_required"])
        self.assertIsNone(withdrawn["preserved_route_id"])
        self.assertIsNone(withdrawn["preserved_route_url"])
        self.assertEqual(withdrawn["selected_application_url"], historical_url)
        self.assertEqual(withdrawn["authority"], "VERIFIED_EMPLOYER")
        with self.store.engine.connect() as connection:
            review_audit_before = [dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()]
        other_profile = deepcopy(PROFILE)
        other_profile.update({
            "id": "other-merge-profile",
            "name": "Jordan Merge",
            "email": "other-merge@example.test",
        })
        self.store.save_profile(other_profile)
        fixture_preference = set_preferred_application_route(
            self.store, "fixture", "company", newer_route_id, True,
            "newer-reviewed-route-choice-fixture",
        )
        self.assertEqual(fixture_preference["route_id"], newer_route_id)
        self.assertTrue(fixture_preference["preferred"])
        self.assertEqual(
            fixture_preference["authority_at_review"], "VERIFIED_EMPLOYER",
        )
        reopened = self._reopen_store()
        self.addCleanup(reopened.engine.dispose)
        with reopened.engine.begin() as connection:
            from services.dedupe.merge import restore_merge_route_review
            restore_merge_route_review(connection, review_audit_before[0]["payload"])
            require_route_review(connection, aggregator_job, "THIS_ROUTE", newer_route_id,
                                 profile_id="fixture")
            with self.assertRaisesRegex(ValueError, "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED"):
                require_route_review(connection, aggregator_job, "THIS_ROUTE", newer_route_id,
                                     profile_id=other_profile["id"])
        other_preference = set_preferred_application_route(
            self.store, other_profile["id"], "company", newer_route_id, True,
            "newer-reviewed-route-choice-other",
        )
        self.assertEqual(other_preference["route_id"], newer_route_id)
        self.assertTrue(other_preference["preferred"])
        with TestClient(self._api()) as client:
            replay = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json(), merge_reply)
            for profile_id in ("fixture", other_profile["id"]):
                routes_response = client.get(
                    f"/jobs/{aggregator_job}/routes",
                    params={"profile_id": profile_id},
                )
                self.assertEqual(routes_response.status_code, 200,
                                 routes_response.text)
                aliases = {
                    route["id"]: route
                    for option in routes_response.json()["all_options"]
                    for route in option["aliases"]
                }
                self.assertTrue(
                    aliases[newer_route_id]["preferred_by_profile"],
                )
                self.assertFalse(
                    aliases[employer_job]["preferred_by_profile"],
                )
                self.assertFalse(
                    aliases[aggregator_job]["preferred_by_profile"],
                )
        self.assertEqual(
            self.store.job(aggregator_job, "fixture")["attributes"][
                "source_resolution"
            ],
            {**withdrawn, "route_review_required": True, "preserved_route_id": aggregator_job,
             "preserved_route_url": historical_url,
             "replayed_route_review_at": review_audit_before[0]["payload"]["review"]["updated_at"]},
        )
        self.assertEqual(self.store.application(confirmed_application), confirmed_before)
        self.assertEqual(self.store.count("applications"), 1)
        with self.store.engine.connect() as connection:
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()], choice_rows)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()], document_rows)
            self.assertEqual([dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()], review_audit_before)

        # Clear the newer route choice on both profiles and reopen again. With
        # the current selection gone, replay must restore the historical
        # pinned-receipt route review rather than leaving the withdrawn state.
        for profile_id, request_id in (
            ("fixture", "cleared-route-choice-fixture"),
            (other_profile["id"], "cleared-route-choice-other"),
        ):
            cleared = set_preferred_application_route(
                self.store, profile_id, "company", newer_route_id, False,
                request_id,
            )
            self.assertEqual(cleared["route_id"], newer_route_id)
            self.assertFalse(cleared["preferred"])
        self._reopen()
        with TestClient(self._api()) as client:
            restored_reply = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(restored_reply.status_code, 200,
                             restored_reply.text)
            self.assertEqual(restored_reply.json(), merge_reply)
            for profile_id in ("fixture", other_profile["id"]):
                routes_response = client.get(
                    f"/jobs/{aggregator_job}/routes",
                    params={"profile_id": profile_id},
                )
                self.assertEqual(routes_response.status_code, 200,
                                 routes_response.text)
                aliases = {
                    route["id"]: route
                    for option in routes_response.json()["all_options"]
                    for route in option["aliases"]
                }
                self.assertFalse(aliases[newer_route_id]["preferred_by_profile"])
                self.assertFalse(aliases[employer_job]["preferred_by_profile"])
                self.assertFalse(aliases[aggregator_job]["preferred_by_profile"])
        restored = self.store.job(aggregator_job, "fixture")["attributes"][
            "source_resolution"
        ]
        self.assertTrue(restored["route_review_required"])
        self.assertEqual(restored["preserved_route_id"], aggregator_job)
        self.assertEqual(restored["preserved_route_url"], historical_url)
        self.assertEqual(restored["selected_application_url"], historical_url)
        self.assertEqual(self.store.application(confirmed_application), confirmed_before)
        self.assertEqual(self.store.count("applications"), 1)
        with self.assertRaises(PreparationError) as refused_cleared:
            prepare(
                self.store, aggregator_job, other_profile["id"], self.root,
                route_mode="THIS_ROUTE", route_id=newer_route_id,
            )
        self.assertEqual(
            refused_cleared.exception.code,
            "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED",
        )
        self.assertEqual(self.store.count("applications"), 1)

        # Change the current route selection again to another route on the
        # retained job after repeated reopens. The latest explicit authority
        # must supersede the restored historical instruction without touching
        # the immutable prior receipt or historical audit.
        for profile_id, request_id in (
            ("fixture", "changed-route-choice-fixture"),
            (other_profile["id"], "changed-route-choice-other"),
        ):
            changed = set_preferred_application_route(
                self.store, profile_id, "company", employer_job, True,
                request_id,
            )
            self.assertEqual(changed["route_id"], employer_job)
            self.assertTrue(changed["preferred"])
        self._reopen()
        self._reopen()
        with TestClient(self._api()) as client:
            changed_replay = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(changed_replay.status_code, 200,
                             changed_replay.text)
            self.assertEqual(changed_replay.json(), merge_reply)
            for profile_id in ("fixture", other_profile["id"]):
                routes_response = client.get(
                    f"/jobs/{aggregator_job}/routes",
                    params={"profile_id": profile_id},
                )
                self.assertEqual(routes_response.status_code, 200,
                                 routes_response.text)
                aliases = {
                    route["id"]: route
                    for option in routes_response.json()["all_options"]
                    for route in option["aliases"]
                }
                self.assertTrue(
                    aliases[employer_job]["preferred_by_profile"],
                )
                self.assertFalse(aliases[newer_route_id]["preferred_by_profile"])
                self.assertFalse(aliases[aggregator_job]["preferred_by_profile"])
        self.assertEqual(
            self.store.job(aggregator_job, "fixture")["attributes"][
                "source_resolution"
            ],
            restored,
        )
        self.assertEqual(self.store.application(confirmed_application), confirmed_before)
        self.assertEqual(self.store.count("applications"), 1)
        with self.store.engine.connect() as connection:
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()], choice_rows)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()], document_rows)
            self.assertEqual([dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()], review_audit_before)

        # The prior immutable receipt must not be silently redirected to the
        # latest selection; the latest explicit authority must drive a fresh
        # retry rather than the historical preserved route.
        with self.assertRaises(PreparationError) as locked:
            prepare(
                self.store, aggregator_job, "fixture", self.root,
                route_mode="THIS_ROUTE", route_id=employer_job,
            )
        self.assertEqual(locked.exception.code, "DOCUMENT_HISTORY_LOCKED")
        self.assertEqual(self.store.application(confirmed_application), confirmed_before)
        self.assertEqual(self.store.count("applications"), 1)
        retry_application = prepare(
            self.store, aggregator_job, other_profile["id"], self.root,
            route_mode="THIS_ROUTE", route_id=employer_job,
        )
        self.assertNotEqual(retry_application, confirmed_application)
        retry = self.store.application(retry_application)
        self.assertEqual(retry["job_id"], aggregator_job)
        self.assertEqual(retry["route_id"], employer_job)
        self.assertEqual(retry["state"], "PREPARED")
        self.assertEqual(self.store.application(confirmed_application), confirmed_before)
        self.assertEqual(self.store.count("applications"), 2)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.routes.c.url).where(
                m.routes.c.id == retry["route_id"],
            )).scalar_one(), "https://employer.example/jobs/123")

    def _pinned_historical_route_review_merge_proof(self):
        employer_job, aggregator_job = self._collect_duplicates()
        historical_url = "https://careers.other.example/listing-999"
        with self.store.engine.begin() as connection:
            connection.execute(m.routes.update().where(
                m.routes.c.id == aggregator_job,
            ).values(url=historical_url))
        other_profile = deepcopy(PROFILE)
        other_profile.update({
            "id": "other-merge-profile",
            "name": "Jordan Merge",
            "email": "other-merge@example.test",
        })
        self.store.save_profile(other_profile)
        confirmed_application = prepare(
            self.store, aggregator_job, "fixture", self.root,
            route_mode="THIS_ROUTE", route_id=aggregator_job,
        )
        for expected, state, step in (
            (["PREPARED"], "FILLING", "NAVIGATE"),
            (["FILLING"], "READY_TO_SUBMIT", "VALIDATE"),
            (["READY_TO_SUBMIT"], "SUBMITTING", None),
            (["SUBMITTING"], "CONFIRMED", None),
        ):
            options = {}
            if state == "CONFIRMED":
                options["confirmation"] = {
                    "application_id": confirmed_application,
                    "reference_number": "MOCK-historical-route",
                    "receipt": "MOCK-historical-route",
                    "requisition": "listing-999",
                    "submission_count": 1,
                }
            self.store.transition(
                confirmed_application, expected, state, step, **options,
            )
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == confirmed_application,
            ).values(submitted_at="2026-12-28T13:00:00Z"))
        prepared_application = prepare(
            self.store, aggregator_job, other_profile["id"], self.root,
            route_mode="THIS_ROUTE", route_id=aggregator_job,
        )
        confirmed_before = self.store.application(confirmed_application)
        prepared_before = self.store.application(prepared_application)
        with self.store.engine.connect() as connection:
            route_before = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == aggregator_job,
            )).mappings().one())
            choice_rows = [dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()]
            document_rows = [dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()]
            preparation_receipts = sorted(
                (row["id"], row["payload"]) for row in connection.execute(
                    select(m.audit).where(
                        m.audit.c.action == "DOCUMENTS_PREPARED",
                    )
                ).mappings()
            )
        # Source metadata changes through a close/cancellation and resume
        # cycle; the existing application-pinned route goes into review.
        for status, link in (
            ("CLOSED", historical_url),
            ("ACTIVE", "https://indeed.com/redirect/listing-999-v2"),
        ):
            import_company_feed_jobs(
                self.store, company_id="company", source_id=self.aggregator["id"],
                provider="rss", tenant="aggregator",
                endpoint=self.aggregator["endpoint"], strategy="RSS",
                items=[{
                    "guid": "listing-999",
                    "title": "Python Developer (Remote)",
                    "description": "Aggregator copy with extra details about Python systems.",
                    "location": "Remote - United States",
                    "link": link,
                    "status": status,
                }],
                profile_id="fixture", fetch_available=True,
            )
        donor_resolution = self.store.job(aggregator_job, "fixture")[
            "attributes"
        ]["source_resolution"]
        self.assertTrue(donor_resolution["route_review_required"])
        self.assertEqual(donor_resolution["preserved_route_id"], aggregator_job)
        self.assertEqual(donor_resolution["preserved_route_url"], historical_url)
        self.assertEqual(
            donor_resolution["selected_application_url"],
            "https://indeed.com/redirect/listing-999-v2",
        )
        review = save_review_candidate(
            self.store, aggregator_job, employer_job, 0.87, {"reason": "POSSIBLE"},
        )
        with TestClient(self._api()) as client:
            response = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["merged_into_job_id"], aggregator_job)
            self.assertEqual(body["merge"]["applications_moved"], 0)
            self.assertEqual(body["merge"]["routes_moved"], 1)
            self.assertEqual(body["merge"]["postings_moved"], 1)
        self._reopen()

        job = self.store.job(aggregator_job, "fixture")
        resolution = job["attributes"]["source_resolution"]
        self.assertEqual(resolution["authority"], "VERIFIED_EMPLOYER")
        self.assertTrue(resolution["route_review_required"])
        self.assertEqual(resolution["preserved_route_id"], aggregator_job)
        self.assertEqual(resolution["preserved_route_url"], historical_url)
        self.assertEqual(
            resolution["selected_application_url"],
            "https://employer.example/jobs/123",
        )
        self.assertEqual(
            {route["id"] for route in job["routes"]},
            {aggregator_job, employer_job},
        )
        with self.store.engine.connect() as connection:
            route_after = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == aggregator_job,
            )).mappings().one())
            self.assertEqual(route_after["url"], historical_url)
            self.assertEqual(route_after["job_id"], aggregator_job)
            employer_route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == employer_job,
            )).mappings().one())
            self.assertEqual(employer_route["job_id"], aggregator_job)
            self.assertEqual(route_after["provider"], route_before["provider"])
            self.assertEqual(route_after["tenant"], route_before["tenant"])
            self.assertEqual(route_after["requisition"], route_before["requisition"])
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()], choice_rows)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()], document_rows)
            self.assertEqual(sorted(
                (row["id"], row["payload"]) for row in connection.execute(
                    select(m.audit).where(
                        m.audit.c.action == "DOCUMENTS_PREPARED",
                    )
                ).mappings()
            ), preparation_receipts)

        confirmed = self.store.application(confirmed_application)
        self.assertEqual(confirmed["id"], confirmed_application)
        self.assertEqual(confirmed["job_id"], aggregator_job)
        self.assertEqual(confirmed["route_id"], aggregator_job)
        self.assertEqual(confirmed["state"], "CONFIRMED")
        self.assertEqual(confirmed["target"], confirmed_before["target"])
        self.assertEqual(
            confirmed["confirmation"], confirmed_before["confirmation"],
        )
        self.assertEqual(
            confirmed["submitted_at"], confirmed_before["submitted_at"],
        )
        self.assertEqual(
            confirmed["document_version"], confirmed_before["document_version"],
        )
        prepared = self.store.application(prepared_application)
        self.assertEqual(prepared["id"], prepared_application)
        self.assertEqual(prepared["job_id"], aggregator_job)
        self.assertEqual(prepared["route_id"], aggregator_job)
        self.assertEqual(prepared["state"], "PREPARED")
        self.assertEqual(prepared["target"], prepared_before["target"])
        self.assertEqual(
            prepared["document_version"], prepared_before["document_version"],
        )
        self.assertEqual(self.store.count("applications"), 2)

        with TestClient(self._api()) as client:
            refused = client.post("/applications", json={
                "job_id": aggregator_job,
                "profile_id": other_profile["id"],
                "request_id": "historical-route-default",
                "expected_profile_version": self.store.profile(
                    other_profile["id"])["version"],
            })
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(refused.json()["detail"],
                             "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED")
            self.assertEqual(self.store.count("worker_operations"), 0)
        with self.assertRaises(PreparationError) as refused_prepare:
            prepare(self.store, aggregator_job, other_profile["id"], self.root)
        self.assertEqual(refused_prepare.exception.code,
                         "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED")
        self.assertEqual(
            prepare(
                self.store, aggregator_job, other_profile["id"], self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            prepared_application,
        )
        self.assertEqual(
            prepare(
                self.store, aggregator_job, "fixture", self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            confirmed_application,
        )
        self.assertEqual(
            self.store.application(confirmed_application), confirmed,
        )
        self.assertEqual(self.store.count("applications"), 2)
        with self.store.engine.connect() as connection:
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()], choice_rows)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()], document_rows)

        prior_resolution = {
            key: resolution[key]
            for key in (
                "route_review_required", "preserved_route_id",
                "preserved_route_url", "selected_application_url",
                "authority", "selected_posting_id",
            )
        }
        with self.store.engine.connect() as connection:
            review_audit_before = [dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()]
        # A later source-owner metadata edit retargets the edited source, then
        # applying the posting again must retain the exact prior review
        # instruction and receipt-bearing application idempotently.
        edited_source = upsert_company_job_source(
            self.store, company_id="company", provider="rss",
            tenant_identifier="aggregator", career_url="https://indeed.com/company",
            feed_url="https://indeed.com/jobs-v2.xml",
            collection_strategy="RSS", discovered_automatically=True,
        )
        self.assertEqual(edited_source["id"], self.aggregator["id"])
        reapplication_item = {
            "guid": "listing-999",
            "title": "Python Developer (Remote)",
            "description": "Aggregator copy with extra details about Python systems.",
            "location": "Remote - United States",
            "link": "https://indeed.com/redirect/listing-999-v2",
            "status": "ACTIVE",
        }
        for _ in range(2):
            import_company_feed_jobs(
                self.store, company_id="company",
                source_id=edited_source["id"], provider="rss",
                tenant="aggregator", endpoint=edited_source["endpoint"],
                strategy="RSS", items=[reapplication_item],
                profile_id="fixture", fetch_available=True,
            )
            reapplied = self.store.job(aggregator_job, "fixture")
            reapplied_resolution = reapplied["attributes"]["source_resolution"]
            self.assertEqual({
                key: reapplied_resolution[key] for key in prior_resolution
            }, prior_resolution)
            self.assertEqual(
                {route["id"] for route in reapplied["routes"]},
                {aggregator_job, employer_job},
            )
        with TestClient(self._api()) as client:
            refused_after_edit = client.post("/applications", json={
                "job_id": aggregator_job,
                "profile_id": other_profile["id"],
                "request_id": "historical-route-after-owner-edit",
                "expected_profile_version": self.store.profile(
                    other_profile["id"])["version"],
            })
            self.assertEqual(refused_after_edit.status_code, 409,
                             refused_after_edit.text)
            self.assertEqual(
                refused_after_edit.json()["detail"],
                "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED",
            )
            self.assertEqual(self.store.count("worker_operations"), 0)
        self.assertEqual(
            prepare(
                self.store, aggregator_job, other_profile["id"], self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            prepared_application,
        )
        self.assertEqual(
            prepare(
                self.store, aggregator_job, "fixture", self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            confirmed_application,
        )
        self.assertEqual(
            self.store.application(confirmed_application), confirmed,
        )
        self.assertEqual(self.store.count("applications"), 2)
        with self.store.engine.connect() as connection:
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()], choice_rows)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()], document_rows)

        with TestClient(self._api()) as client:
            replay = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(replay.status_code, 200, replay.text)
            first_replay_reply = replay.json()
            self.assertEqual(first_replay_reply["merged_into_job_id"], aggregator_job)
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        self.assertEqual(self.store.count("job_postings"), 2)
        self.assertEqual(self.store.count("application_routes"), 2)
        self.assertEqual(self.store.count("applications"), 2)
        with self.store.engine.connect() as connection:
            self.assertEqual([dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()], review_audit_before)
            self.assertEqual(connection.execute(select(func.count()).select_from(
                m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                )).scalar_one(), 1)

        # A later source update withdraws the preserved route review (winner
        # now targets the historical route URL); verifying the historical
        # route host reclassifies that route authority as well. Replaying the
        # approved merge must restore the exact source route-review
        # instruction while leaving application identities and outcome stable.
        import_company_feed_jobs(
            self.store, company_id="company", source_id=self.employer["id"],
            provider="rss", tenant="employer",
            endpoint=self.employer["endpoint"], strategy="RSS",
            items=[{
                "guid": "req-123",
                "title": "Python Developer",
                "description": "Build Python services. Salary $120,000 - $140,000 per year.",
                "location": "Hybrid - Dallas, TX",
                "link": historical_url,
                "status": "ACTIVE",
            }],
            profile_id="fixture", fetch_available=True,
        )
        withdrawn = self.store.job(aggregator_job, "fixture")[
            "attributes"
        ]["source_resolution"]
        self.assertFalse(withdrawn["route_review_required"])
        self.assertIsNone(withdrawn["preserved_route_id"])
        self.assertEqual(withdrawn["selected_application_url"], historical_url)
        record_company_domain(
            self.store, "company", "other.example", "FIRST_PARTY_JOB_LINK",
            ["Synthetic verified historical route origin"],
        )
        routes = {
            route["id"]: route
            for route in load_job_routes(self.store, aggregator_job, "fixture")
        }
        self.assertEqual(routes[aggregator_job]["authority"], "VERIFIED_EMPLOYER")
        self.assertEqual(routes[aggregator_job]["url"], historical_url)
        with TestClient(self._api()) as client:
            restored_reply = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(restored_reply.status_code, 200, restored_reply.text)
            self.assertEqual(restored_reply.json(), first_replay_reply)
            refused_after_replay = client.post("/applications", json={
                "job_id": aggregator_job,
                "profile_id": other_profile["id"],
                "request_id": "historical-route-after-replay",
                "expected_profile_version": self.store.profile(
                    other_profile["id"])["version"],
            })
            self.assertEqual(refused_after_replay.status_code, 409,
                             refused_after_replay.text)
            self.assertEqual(
                refused_after_replay.json()["detail"],
                "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED",
            )
            self.assertEqual(self.store.count("worker_operations"), 0)
        restored = self.store.job(aggregator_job, "fixture")[
            "attributes"
        ]["source_resolution"]
        self.assertTrue(restored["route_review_required"])
        self.assertEqual(restored["preserved_route_id"], aggregator_job)
        self.assertEqual(restored["preserved_route_url"], historical_url)
        self.assertEqual(restored["selected_application_url"], historical_url)
        self.assertEqual(
            prepare(
                self.store, aggregator_job, other_profile["id"], self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            prepared_application,
        )
        self.assertEqual(
            self.store.application(prepared_application), prepared,
        )
        self.assertEqual(
            prepare(
                self.store, aggregator_job, "fixture", self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            confirmed_application,
        )
        self.assertEqual(
            self.store.application(confirmed_application), confirmed,
        )
        self.assertEqual(self.store.count("applications"), 2)
        with self.store.engine.connect() as connection:
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()], choice_rows)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()], document_rows)
            self.assertEqual([dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()], review_audit_before)
        with TestClient(self._api()) as client:
            second_replay = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(second_replay.status_code, 200, second_replay.text)
            self.assertEqual(second_replay.json(), first_replay_reply)
        self.assertEqual(self.store.count("applications"), 2)
        self.assertEqual(
            self.store.job(aggregator_job, "fixture")["attributes"][
                "source_resolution"
            ],
            restored,
        )

        # A later route retarget changes the pinned route URL. Reapplying the
        # employer posting against that newer destination legitimately withdraws
        # the historical review; replay must preserve that newer authority,
        # keep both applications pinned to the same route target, and retain
        # the single historical merge audit.
        new_route_url = "https://careers.other.example/listing-999-v2"
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == aggregator_job,
            ).values(url=new_route_url))
        import_company_feed_jobs(
            self.store, company_id="company", source_id=self.employer["id"],
            provider="rss", tenant="employer",
            endpoint=self.employer["endpoint"], strategy="RSS",
            items=[{
                "guid": "req-123",
                "title": "Python Developer",
                "description": "Build Python services. Salary $120,000 - $140,000 per year.",
                "location": "Hybrid - Dallas, TX",
                "link": new_route_url,
                "status": "ACTIVE",
            }],
            profile_id="fixture", fetch_available=True,
        )
        retargeted = self.store.job(aggregator_job, "fixture")[
            "attributes"
        ]["source_resolution"]
        self.assertFalse(retargeted["route_review_required"])
        self.assertIsNone(retargeted["preserved_route_id"])
        self.assertIsNone(retargeted["preserved_route_url"])
        self.assertEqual(retargeted["selected_application_url"], new_route_url)
        with TestClient(self._api()) as client:
            retargeted_replay = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(retargeted_replay.status_code, 200,
                             retargeted_replay.text)
            self.assertEqual(retargeted_replay.json(), first_replay_reply)
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        self.assertEqual(self.store.count("applications"), 2)
        self.assertEqual(self.store.application(confirmed_application), confirmed)
        self.assertEqual(self.store.application(prepared_application), prepared)
        self.assertEqual(
            self.store.application(prepared_application)["route_id"],
            aggregator_job,
        )
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.routes.c.url).where(
                m.routes.c.id == aggregator_job,
            )).scalar_one(), new_route_url)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()], choice_rows)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()], document_rows)
            self.assertEqual([dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()], review_audit_before)
        self.assertEqual(
            self.store.job(aggregator_job, "fixture")["attributes"][
                "source_resolution"
            ],
            retargeted,
        )

        # A newer route review for the retargeted route is legitimate newer
        # authority: replay must retain its preserved route URL and selected
        # source URL instead of reviving the historical merge instruction.
        newer_source_url = "https://employer.example/jobs/123-v4"
        import_company_feed_jobs(
            self.store, company_id="company", source_id=self.employer["id"],
            provider="rss", tenant="employer",
            endpoint=self.employer["endpoint"], strategy="RSS",
            items=[{
                "guid": "req-123",
                "title": "Python Developer",
                "description": "Build Python services. Salary $120,000 - $140,000 per year.",
                "location": "Hybrid - Dallas, TX",
                "link": newer_source_url,
                "status": "ACTIVE",
            }],
            profile_id="fixture", fetch_available=True,
        )
        newer_review = self.store.job(aggregator_job, "fixture")[
            "attributes"
        ]["source_resolution"]
        self.assertTrue(newer_review["route_review_required"])
        self.assertEqual(newer_review["preserved_route_id"], aggregator_job)
        self.assertEqual(newer_review["preserved_route_url"], new_route_url)
        self.assertEqual(newer_review["selected_application_url"], newer_source_url)
        with TestClient(self._api()) as client:
            newer_replay = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
            self.assertEqual(newer_replay.status_code, 200, newer_replay.text)
            self.assertEqual(newer_replay.json(), first_replay_reply)
            refused_after_newer = client.post("/applications", json={
                "job_id": aggregator_job,
                "profile_id": other_profile["id"],
                "request_id": "historical-route-after-newer-review",
                "expected_profile_version": self.store.profile(
                    other_profile["id"])["version"],
            })
            self.assertEqual(refused_after_newer.status_code, 409,
                             refused_after_newer.text)
            self.assertEqual(
                refused_after_newer.json()["detail"],
                "APPLICATION_SOURCE_ROUTE_REVIEW_REQUIRED",
            )
            self.assertEqual(self.store.count("worker_operations"), 0)
        self.assertEqual(
            self.store.job(aggregator_job, "fixture")["attributes"][
                "source_resolution"
            ],
            newer_review,
        )
        self.assertEqual(
            prepare(
                self.store, aggregator_job, other_profile["id"], self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            prepared_application,
        )
        self.assertEqual(self.store.application(prepared_application), prepared)
        self.assertEqual(
            self.store.application(prepared_application)["route_id"],
            aggregator_job,
        )
        self.assertEqual(
            prepare(
                self.store, aggregator_job, "fixture", self.root,
                route_mode="THIS_ROUTE", route_id=aggregator_job,
            ),
            confirmed_application,
        )
        self.assertEqual(self.store.application(confirmed_application), confirmed)
        self.assertEqual(self.store.count("applications"), 2)
        with self.store.engine.connect() as connection:
            self.assertEqual(connection.execute(select(m.routes.c.url).where(
                m.routes.c.id == aggregator_job,
            )).scalar_one(), new_route_url)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.application_route_choices,
            ).order_by(m.application_route_choices.c.id)).mappings()], choice_rows)
            self.assertEqual([dict(row) for row in connection.execute(select(
                m.documents,
            ).order_by(m.documents.c.id)).mappings()], document_rows)
            self.assertEqual([dict(row) for row in connection.execute(
                select(m.audit).where(
                    m.audit.c.entity_id == review["id"],
                    m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                ).order_by(m.audit.c.id)
            ).mappings()], review_audit_before)
        self.assertEqual(self.store.count("canonical_jobs"), 1)


class DuplicateJobMerge299Tests(_DuplicateMergeFixture):
    def test_captured_revision_ids_and_content_survive_reopen(self):
        self._captured_revisions_survive_merge()

    def test_captured_ai_evaluations_and_receipts_survive_reopen(self):
        self._captured_ai_history_survives_merge()

    def test_queued_discovery_revalidates_original_proof_after_reopen(self):
        self._queued_discovery_survives_merge()

    def test_merge_preserves_source_priority_routes_applications_and_durable_readback(self):
        self._merge_preservation_proof()

    def test_merge_refuses_never_merge_override_without_mutation(self):
        employer_job, aggregator_job = self._collect_duplicates()
        review = save_review_candidate(
            self.store, employer_job, aggregator_job, 0.87, {"reason": "POSSIBLE"},
        )
        decided = record_review_decision(self.store, review["id"], "NEVER_MERGE")
        self.assertEqual(decided["state"], "NEVER_MERGE")
        with self.assertRaisesRegex(
                ValueError, "^DUPLICATE_MERGE_NEVER_MERGE_FORBIDDEN$"):
            record_review_decision(self.store, review["id"], "MERGE")
        self.assertEqual(self.store.count("canonical_jobs"), 2)
        self.assertEqual(self.store.count("job_postings"), 2)
        self.assertEqual(
            list_duplicate_reviews(self.store, "NEVER_MERGE")[0]["id"], review["id"],
        )
        with TestClient(self._api()) as client:
            rejected = client.put(
                f"/duplicate-reviews/{review['id']}", json={"action": "MERGE"},
            )
        self.assertEqual(rejected.status_code, 409)
        self.assertIn("DUPLICATE_MERGE_NEVER_MERGE_FORBIDDEN", rejected.text)
        self.assertEqual(self.store.count("canonical_jobs"), 2)
        self.assertEqual(
            list_duplicate_reviews(self.store, "NEVER_MERGE")[0]["decision"],
            "NEVER_MERGE",
        )

    def test_merge_preserves_routes_with_opaque_ids_and_source_resolution(self):
        self._opaque_route_merge_proof()

    def test_merge_resolution_honors_preferred_route_from_donor_job(self):
        employer_job, aggregator_job = self._collect_duplicates()
        set_preferred_application_route(
            self.store, "fixture", "company", aggregator_job, True,
            "preferred-donor-route",
        )
        with self.store.engine.connect() as connection:
            keep_routes = [dict(row) for row in connection.execute(select(
                m.routes,
            ).where(m.routes.c.job_id == employer_job)).mappings()]
            drop_routes = [dict(row) for row in connection.execute(select(
                m.routes,
            ).where(m.routes.c.job_id == aggregator_job)).mappings()]
            selected = _resolution_route(
                connection, "company", keep_routes, drop_routes,
            )
        self.assertEqual(selected["id"], aggregator_job)

    def test_merge_preserves_preferred_route_and_posting_identity_after_replay(self):
        self._preferred_route_merge_proof()

    def test_merge_replay_preserves_newer_reviewed_route_choice_and_immutable_receipt(self):
        self._newer_reviewed_route_choice_replay_proof()

    def test_merge_replay_preserves_active_source_review_over_newer_preference(self):
        self._newer_preference_preserves_active_source_review_proof()

    def test_merge_replay_preserves_active_review_for_same_url_preferred_route(self):
        self._same_url_preferred_route_preserves_active_review_proof()

    def test_merge_preserves_pinned_target_and_postings_with_donor_committed_conflicting_route(self):
        self._conflicting_route_committed_merge_proof()

    def test_merge_preserves_historical_route_review_and_pinned_application_receipt(self):
        self._pinned_historical_route_review_merge_proof()

    def test_merge_remaps_and_combines_related_review_pairs(self):
        employer_job, aggregator_job = self._collect_duplicates()
        self._contact_proposal(employer_job, "keep")
        with self.store.engine.begin() as connection:
            upsert(connection, m.jobs, {
                "id": "third-job", "company_id": "company", "requisition": "THIRD",
                "title": "Third Role", "description": "Third duplicate fixture.",
                "skills": [], "location": "Dallas, TX", "remote_type": "ONSITE",
                "attributes": {},
            })
        moved = save_review_candidate(
            self.store, aggregator_job, "third-job", 0.7, {"reason": "MOVED"},
        )
        kept = save_review_candidate(
            self.store, employer_job, "third-job", 0.8, {"reason": "KEPT"},
        )
        record_review_decision(self.store, moved["id"], "NEVER_MERGE")
        record_review_decision(self.store, kept["id"], "KEEP_SEPARATE")
        review = save_review_candidate(
            self.store, employer_job, aggregator_job, 0.87, {"reason": "POSSIBLE"},
        )
        approved = record_review_decision(self.store, review["id"], "MERGE")
        self.assertEqual(approved["merged_into_job_id"], employer_job)
        self.assertEqual(self.store.count("canonical_jobs"), 2)
        rows = list_duplicate_reviews(self.store)
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0]["left_job_id"], rows[0]["right_job_id"]),
            tuple(sorted((employer_job, "third-job"))),
        )
        self.assertEqual(rows[0]["decision"], "NEVER_MERGE")
        self.assertEqual(rows[0]["state"], "NEVER_MERGE")
        self.assertEqual(rows[0]["id"],
                         identity("duplicate-review", *sorted((employer_job, "third-job"))))

    def test_merge_refuses_cross_company_and_conflicting_user_state_without_mutation(self):
        employer_job, aggregator_job = self._collect_duplicates()
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "other-company", "name": "Other Synthetic Employer", "domain": "",
            })
            upsert(connection, m.jobs, {
                "id": "other-job", "company_id": "other-company", "requisition": "OTHER",
                "title": "Other Role", "description": "Other description", "skills": [],
                "location": "Dallas, TX", "remote_type": "ONSITE", "attributes": {},
            })
        cross_company = save_review_candidate(
            self.store, employer_job, "other-job", 0.87, {"reason": "POSSIBLE"},
        )
        with self.assertRaisesRegex(ValueError, "^DUPLICATE_MERGE_COMPANY_MISMATCH$"):
            record_review_decision(self.store, cross_company["id"], "MERGE")
        self.assertEqual(self.store.count("canonical_jobs"), 3)
        self.assertEqual(
            list_duplicate_reviews(self.store, "DUPLICATE_REVIEW_REQUIRED")[0]["id"],
            cross_company["id"],
        )
        with TestClient(self._api()) as client:
            rejected = client.put(
                f"/duplicate-reviews/{cross_company['id']}", json={"action": "MERGE"},
            )
        self.assertEqual(rejected.status_code, 409)
        self.assertIn("DUPLICATE_MERGE_COMPANY_MISMATCH", rejected.text)
        self.assertEqual(self.store.count("canonical_jobs"), 3)

        # Both duplicate jobs now own user tracking state: fail closed, keep both.
        set_job_disposition(
            self.store, "fixture", employer_job, "SAVED", "conflict-employer-1",
        )
        set_job_disposition(
            self.store, "fixture", aggregator_job, "SAVED", "conflict-aggregator-1",
        )
        same_company = save_review_candidate(
            self.store, employer_job, aggregator_job, 0.87, {"reason": "POSSIBLE"},
        )
        with self.assertRaisesRegex(ValueError, "^DUPLICATE_MERGE_USER_DATA_CONFLICT$"):
            record_review_decision(self.store, same_company["id"], "MERGE")
        self.assertEqual(self.store.count("canonical_jobs"), 3)
        self.assertEqual(self.store.count("job_postings"), 2)
        self.assertEqual(
            read_job_tracking(self.store, "fixture", employer_job)["disposition"], "SAVED",
        )
        self.assertEqual(
            read_job_tracking(self.store, "fixture", aggregator_job)["disposition"], "SAVED",
        )

    def test_merge_keeps_pinned_artifact_owner_as_survivor(self):
        employer_job, aggregator_job = self._collect_duplicates()
        self._contact_proposal(aggregator_job, "one")
        review = save_review_candidate(
            self.store, employer_job, aggregator_job, 0.87, {"reason": "POSSIBLE"},
        )
        approved = record_review_decision(self.store, review["id"], "MERGE")
        self.assertEqual(approved["merged_into_job_id"], aggregator_job)
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        self.assertEqual(self.store.count("job_postings"), 2)
        with self.store.engine.connect() as connection:
            proposal = connection.execute(select(m.contact_proposals).where(
                m.contact_proposals.c.id == "proposal-one")).mappings().one()
        self.assertEqual(proposal["job_id"], aggregator_job)

    def test_merge_keeps_job_with_professional_contact_link_as_survivor(self):
        employer_job, aggregator_job = self._collect_duplicates()
        contact = create_professional_contact(
            self.store, "fixture", {
                "name": "Jordan Recruiter",
                "role": "Recruiter",
                "organization": "Synthetic Employer",
                "email": "jordan@example.test",
            }, "contact-create-1",
        )
        add_professional_contact_link(
            self.store, "fixture", contact["id"], {
                "type": "job",
                "entity_id": aggregator_job,
                "label": "Python Developer",
            }, "contact-link-1",
        )
        review = save_review_candidate(
            self.store, employer_job, aggregator_job, 0.87, {"reason": "POSSIBLE"},
        )
        approved = record_review_decision(self.store, review["id"], "MERGE")
        self.assertEqual(approved["merged_into_job_id"], aggregator_job)
        self.assertEqual(self.store.count("canonical_jobs"), 1)
        self.assertEqual(self.store.count("job_postings"), 2)
        with self.store.engine.connect() as connection:
            link = connection.execute(select(m.professional_contact_links).where(
                m.professional_contact_links.c.id == identity(
                    "professional-contact-link", "fixture", contact["id"],
                    "job", aggregator_job,
                ),
            )).mappings().one()
        self.assertEqual(link["entity_type"], "job")
        self.assertEqual(link["entity_id"], aggregator_job)
        self.assertEqual(link["label"], "Python Developer")

    def test_merge_refuses_when_both_jobs_own_immutable_artifacts(self):
        employer_job, aggregator_job = self._collect_duplicates()
        self._contact_proposal(employer_job, "one")
        self._contact_proposal(aggregator_job, "two")
        review = save_review_candidate(
            self.store, employer_job, aggregator_job, 0.87, {"reason": "POSSIBLE"},
        )
        with self.assertRaisesRegex(ValueError, "^DUPLICATE_MERGE_USER_DATA_CONFLICT$"):
            record_review_decision(self.store, review["id"], "MERGE")
        self.assertEqual(self.store.count("canonical_jobs"), 2)
        self.assertEqual(self.store.count("contact_proposals"), 2)
        self.assertEqual(
            list_duplicate_reviews(self.store, "DUPLICATE_REVIEW_REQUIRED")[0]["id"],
            review["id"],
        )


@unittest.skipUnless(
    os.environ.get("MJOBS_TEST_POSTGRES_URL"),
    "Set MJOBS_TEST_POSTGRES_URL to an isolated disposable PostgreSQL database",
)
class DuplicateJobMerge299PostgresTests(_DuplicateMergeFixture):
    """Prove merge preservation and lock serialization in one private PostgreSQL schema."""

    def _new_store(self):
        from uuid import uuid4

        from sqlalchemy import create_engine

        from tests.integration.test_lever_form_review_flow import (
            _disposable_postgres_url,
        )

        url = _disposable_postgres_url(os.environ["MJOBS_TEST_POSTGRES_URL"])
        self.schema = "duplicate_merge_" + uuid4().hex
        self.admin = create_engine(url)
        self.addCleanup(self._drop_schema)
        with self.admin.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{self.schema}"')
        self.database_url = url.update_query_dict({
            "options": "-csearch_path=" + self.schema
            + " -clock_timeout=5000 -cstatement_timeout=60000",
        }).render_as_string(hide_password=False)
        store = Store(self.database_url)
        from packages.persistence import (  # noqa: F401
            ats_compatibility,
            job_decision_briefs,
            profile_section_recommendations,
            resume_impact,
            resume_outcomes,
            resume_workspace,
        )
        m.metadata.create_all(store.engine)
        return store

    def _reopen_store(self):
        return Store(self.database_url)

    def _drop_schema(self):
        try:
            if (not self.schema.startswith("duplicate_merge_")
                    or len(self.schema) != 48
                    or any(character not in "0123456789abcdef"
                           for character in self.schema[16:])):
                raise ValueError("Unexpected disposable schema identifier")
            with self.admin.begin() as connection:
                connection.exec_driver_sql(f'DROP SCHEMA "{self.schema}" CASCADE')
        finally:
            self.admin.dispose()

    def test_postgres_merge_preserves_source_priority_routes_applications_and_durable_readback(self):
        self._merge_preservation_proof()

    def test_postgres_merge_preserves_routes_with_opaque_ids_and_source_resolution(self):
        self._opaque_route_merge_proof()

    def test_postgres_captured_revision_ids_and_content_survive_reopen(self):
        self._captured_revisions_survive_merge()

    def test_postgres_captured_ai_evaluations_and_receipts_survive_reopen(self):
        self._captured_ai_history_survives_merge()

    def test_postgres_queued_discovery_revalidates_original_proof_after_reopen(self):
        self._queued_discovery_survives_merge()

    def test_postgres_merge_preserves_preferred_route_and_posting_identity_after_replay(self):
        self._preferred_route_merge_proof()

    def test_postgres_merge_replay_preserves_newer_reviewed_route_choice_and_immutable_receipt(self):
        self._newer_reviewed_route_choice_replay_proof()

    def test_postgres_merge_replay_preserves_active_source_review_over_newer_preference(self):
        self._newer_preference_preserves_active_source_review_proof()

    def test_postgres_merge_replay_preserves_active_review_for_same_url_preferred_route(self):
        self._same_url_preferred_route_preserves_active_review_proof()

    def test_postgres_merge_preserves_pinned_target_and_postings_with_donor_committed_conflicting_route(self):
        self._conflicting_route_committed_merge_proof()

    def test_postgres_merge_preserves_historical_route_review_and_pinned_application_receipt(self):
        self._pinned_historical_route_review_merge_proof()

    def test_postgres_merge_and_preparation_use_profile_before_job(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from sqlalchemy import event

        employer_job, aggregator_job = self._collect_duplicates()
        review = save_review_candidate(
            self.store, employer_job, aggregator_job, 0.87, {"reason": "POSSIBLE"},
        )
        merge_lock_attempt = Event()

        def before_lock(connection, cursor, statement, parameters, context, executemany):
            if "career_profiles" in statement and "FOR KEY SHARE" in statement:
                merge_lock_attempt.set()

        def after_lock(connection, cursor, statement, parameters, context, executemany):
            if (not connection.info.get("preparing")
                    and "canonical_jobs" in statement and "FOR UPDATE" in statement):
                merge_lock_attempt.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            event.listen(self.store.engine, "before_cursor_execute", before_lock)
            event.listen(self.store.engine, "after_cursor_execute", after_lock)
            try:
                with self.store.engine.begin() as preparation:
                    preparation.info["preparing"] = True
                    try:
                        preparation.execute(select(m.profiles.c.id).where(
                            m.profiles.c.id == "fixture").with_for_update()).one()
                        future = pool.submit(record_review_decision, self.store, review["id"], "MERGE")
                        self.assertTrue(merge_lock_attempt.wait(5))
                        # Exercise the real preparation lock order with its
                        # first job read while the merge is trying to advance.
                        preparation.execute(select(m.jobs.c.id).where(
                            m.jobs.c.id == employer_job).with_for_update()).one()
                    finally:
                        preparation.info.pop("preparing")
                self.assertEqual(future.result(timeout=10)["merged_into_job_id"], employer_job)
            finally:
                event.remove(self.store.engine, "before_cursor_execute", before_lock)
                event.remove(self.store.engine, "after_cursor_execute", after_lock)

    def test_postgres_cross_company_review_does_not_deadlock_two_merges(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier, BrokenBarrierError, local
        from unittest.mock import patch

        from services.dedupe import merge

        employer_job, aggregator_job = self._collect_duplicates()
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "other-company", "name": "Other Company", "domain": "other.example",
            })
            for job_id in ("other-a", "other-b"):
                upsert(connection, m.jobs, {
                    "id": job_id, "company_id": "other-company", "requisition": job_id,
                    "title": "Other Role", "description": "Cross-company lock fixture.",
                    "skills": [], "location": "Dallas, TX", "remote_type": "ONSITE",
                    "attributes": {},
                })
        first = save_review_candidate(
            self.store, employer_job, aggregator_job, 0.87, {"reason": "FIRST"},
        )
        second = save_review_candidate(
            self.store, "other-a", "other-b", 0.87, {"reason": "SECOND"},
        )
        shared = save_review_candidate(
            self.store, aggregator_job, "other-b", 0.87, {"reason": "SHARED"},
        )
        barrier = Barrier(2)
        local_state = local()
        original = merge._pinned_jobs

        def overlap_after_job_locks(connection, job_ids):
            if not getattr(local_state, "checked", False):
                local_state.checked = True
                try:
                    barrier.wait(timeout=2)
                except BrokenBarrierError:
                    # With serialization only one merge can take job locks.
                    pass
            return original(connection, job_ids)

        with patch.object(merge, "_pinned_jobs", side_effect=overlap_after_job_locks), \
                ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(record_review_decision, self.store, review["id"], "MERGE")
                       for review in (first, second)]
            self.assertEqual([future.result(timeout=15)["merged_into_job_id"] for future in futures],
                             [employer_job, "other-a"])
        remaining, = list_duplicate_reviews(self.store)
        self.assertEqual({remaining["left_job_id"], remaining["right_job_id"]},
                         {employer_job, "other-a"})
        self.assertEqual(remaining["evidence"], shared["evidence"])

    def test_postgres_contact_link_cannot_commit_after_the_donor_pin_check(self):
        from concurrent.futures import ThreadPoolExecutor, TimeoutError
        from threading import Event
        from unittest.mock import patch

        from services.dedupe import merge

        employer_job, aggregator_job = self._collect_duplicates()
        contact = create_professional_contact(self.store, "fixture", {
            "name": "Jordan Recruiter", "role": "Recruiter",
        }, "race-contact")
        review = save_review_candidate(
            self.store, employer_job, aggregator_job, 0.87, {"reason": "POSSIBLE"},
        )
        pin_checked = Event()
        continue_merge = Event()
        original = merge._pinned_jobs

        def pause_at_final_pin_check(connection, job_ids):
            pinned = original(connection, job_ids)
            if tuple(job_ids) == (aggregator_job,):
                pin_checked.set()
                if not continue_merge.wait(8):
                    raise AssertionError("Timed out waiting for concurrent job link")
            return pinned

        with patch.object(merge, "_pinned_jobs", side_effect=pause_at_final_pin_check), \
                ThreadPoolExecutor(max_workers=2) as pool:
            merging = pool.submit(record_review_decision, self.store, review["id"], "MERGE")
            try:
                self.assertTrue(pin_checked.wait(5))
                linking = pool.submit(add_professional_contact_link, self.store, "fixture",
                                      contact["id"], {"type": "job", "entity_id": aggregator_job,
                                                      "label": "Python Developer"}, "race-link")
                with self.assertRaises(TimeoutError):
                    linking.result(timeout=1)
            finally:
                continue_merge.set()
            self.assertEqual(merging.result(timeout=10)["merged_into_job_id"], employer_job)
            with self.assertRaisesRegex(LookupError, "not available in this profile"):
                linking.result(timeout=10)
        self.assertEqual(self.store.count("professional_contact_links"), 0)

    def test_postgres_concurrent_merges_serialize_without_deadlock_or_duplicate_audit(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        from services.dedupe import ingestion_identity

        employer_job, aggregator_job = self._collect_duplicates()
        with self.store.engine.begin() as connection:
            for job_id, requisition in (("concurrent-c", "C"), ("concurrent-d", "D")):
                upsert(connection, m.jobs, {
                    "id": job_id, "company_id": "company", "requisition": requisition,
                    "title": "Concurrent Role", "description": "Concurrent merge fixture.",
                    "skills": [], "location": "Dallas, TX", "remote_type": "ONSITE",
                    "attributes": {},
                })
        first = save_review_candidate(
            self.store, employer_job, aggregator_job, 0.87, {"reason": "FIRST"},
        )
        second = save_review_candidate(
            self.store, "concurrent-c", "concurrent-d", 0.87, {"reason": "SECOND"},
        )
        barrier = threading.Barrier(2)
        state = threading.local()
        original = ingestion_identity.lock_company_ingestion

        def synchronized_lock(connection, company_ids):
            if not getattr(state, "entered", False):
                state.entered = True
                barrier.wait(timeout=20)
            return original(connection, company_ids)

        with patch.object(ingestion_identity, "lock_company_ingestion",
                          side_effect=synchronized_lock), \
                ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(record_review_decision, self.store, review["id"], "MERGE")
                for review in (first, second)
            ]
            results = [future.result(timeout=30) for future in futures]
        self.assertEqual({row["state"] for row in results}, {"MERGE_APPROVED"})
        self.assertEqual(self.store.count("canonical_jobs"), 2)
        self.assertEqual(self.store.count("dedupe_reviews"), 0)
        with self.store.engine.connect() as connection:
            for review, result in zip((first, second), results):
                self.assertEqual(connection.execute(select(func.count()).select_from(
                    m.audit).where(
                        m.audit.c.entity_id == review["id"],
                        m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                    )).scalar_one(), 1)
                self.assertEqual(connection.execute(select(func.count()).select_from(
                    m.audit).where(
                        m.audit.c.entity_id == review["id"],
                        m.audit.c.action == "DUPLICATE_REVIEW_DECIDED",
                    )).scalar_one(), 1)
                self.assertEqual(connection.execute(select(func.count()).select_from(
                    m.audit).where(
                        m.audit.c.entity_id == result["merged_into_job_id"],
                        m.audit.c.action == "DUPLICATE_JOBS_MERGED",
                    )).scalar_one(), 1)
        replays = [
            record_review_decision(self.store, review["id"], "MERGE")
            for review in (first, second)
        ]
        self.assertEqual(
            [row["merged_into_job_id"] for row in replays],
            [row["merged_into_job_id"] for row in results],
        )
        with self.store.engine.connect() as connection:
            for review in (first, second):
                self.assertEqual(connection.execute(select(func.count()).select_from(
                    m.audit).where(
                        m.audit.c.entity_id == review["id"],
                        m.audit.c.action == "DUPLICATE_REVIEW_MERGED",
                    )).scalar_one(), 1)
        self.assertEqual(self.store.count("canonical_jobs"), 2)


if __name__ == "__main__":
    unittest.main()
