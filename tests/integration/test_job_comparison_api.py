"""Read-only, saved-match scoped API contract for multi-job comparison."""

import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from apps.api.job_comparison import create_job_comparison_router
from packages.persistence import models as m
from packages.persistence import resume_outcomes  # noqa: F401 - register snapshot tables before fixture migration
from packages.persistence.store import Store
from services.matching.job_comparison import compare_scored_jobs
from tests.integration.test_spine import PROFILE


class JobComparisonApiTests(unittest.TestCase):
    def test_last_hour_comparison_uses_server_clock_and_requests_jobs_refresh(self):
        from apps.api.main import create_app

        ids = ["job-one", "job-two"]
        now = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
        with self.store.engine.begin() as connection:
            for job_id in ids:
                attributes = connection.scalar(select(m.jobs.c.attributes).where(m.jobs.c.id == job_id))
                connection.execute(m.jobs.update().where(m.jobs.c.id == job_id).values(attributes={
                    **attributes, "reported_posted_at": (now - timedelta(minutes=30)).isoformat(),
                }))

        with TestClient(create_app(self.store, "http://127.0.0.1:1", Path(self.directory.name),
                                   operation_mode="FIXTURE")) as client:
            params = {"profile_id": "fixture", "search_profile_id": "selected-search", "date_window": "LAST_HOUR"}
            with patch("apps.api.main.datetime", wraps=datetime) as clock:
                clock.now.return_value = now
                listed = client.get("/jobs", params=params)
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual({row["id"] for row in listed.json()["jobs"]}, set(ids))
            context = listed.json()["membership_context"]
            self.assertNotIn("evaluated_at", context)
            self.assertNotIn("criteria_sha256", context)
            body = {"job_ids": ids, "membership_context": context}

            with patch("services.discovery.jobs_query_policy.datetime", wraps=datetime) as clock:
                clock.now.return_value = now
                fresh = client.post(self._url(), json=body)
                self.assertEqual(fresh.status_code, 200, fresh.text)
                self.assertEqual(fresh.json()["job_ids"], ids)
                for untrusted in ({"evaluated_at": now.isoformat()}, {"criteria_sha256": "0" * 64}):
                    invalid = client.post(self._url(), json={**body, "membership_context": {**context, **untrusted}})
                    self.assertEqual(invalid.status_code, 422, invalid.text)
                clock.now.return_value = now + timedelta(minutes=31)
                expired = client.post(self._url(), json=body)
                self.assertEqual(expired.status_code, 409, expired.text)
                self.assertEqual(expired.json()["detail"]["code"], "JOB_COMPARISON_STALE_VIEW")
                unrelated = client.post(self._url(), json={**body, "membership_context": {
                    **context, "query": {**context["query"], "title": "Unmatched title filter"},
                }})
                self.assertEqual(unrelated.status_code, 409, unrelated.text)
                self.assertEqual(unrelated.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")

            with patch("apps.api.main.datetime", wraps=datetime) as clock:
                clock.now.return_value = now + timedelta(minutes=31)
                refreshed = client.get("/jobs", params=params)
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertEqual(refreshed.json()["jobs"], [])
            self.assertEqual(client.post(self._url(), json={"job_ids": ids}).status_code, 200)

    def test_comparison_applies_jobs_preferences_and_rechecks_current_criteria(self):
        from apps.api.main import create_app
        from services.matching.company_preferences import set_company_preference
        from services.tracking.jobs import set_job_disposition

        ids = ["job-one", "job-two"]
        saved = {"id": "selected-search", "profile_id": "fixture", "name": "Live view", "enabled": False,
                 "job_filters": {"q": "", "title": "Systems Administrator", "remote_type": "",
                                 "provider": "", "sort": "score", "min_match_score": "1"}}
        set_job_disposition(self.store, "fixture", "job-two", "HIDDEN", "comparison-live-hide")
        with TestClient(create_app(self.store, "http://127.0.0.1:1", Path(self.directory.name),
                                   operation_mode="FIXTURE")) as client:
            self.assertEqual(client.put("/search-profiles", json=saved).status_code, 200)
            params = {"profile_id": "fixture", "search_profile_id": "selected-search", "title": "",
                      "include_dismissed": True, "include_blacklisted": False, "limit": 1}
            listed = client.get("/jobs", params=params)
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual([row["id"] for row in listed.json()["jobs"]], ["job-two"])
            self.assertEqual(client.post(self._url(), json={"job_ids": ids}).status_code, 409)
            self.assertIn("membership_context", listed.json())
            context = listed.json()["membership_context"]
            self.assertEqual(context["query"]["title"], "")
            self.assertNotIn("limit", context["query"])
            ambiguous = client.post(self._url(), json={
                "job_ids": ids, "membership_context": context, "include_dismissed": False,
            })
            self.assertEqual(ambiguous.status_code, 422, ambiguous.text)
            self.assertEqual(ambiguous.json()["detail"]["code"], "JOB_COMPARISON_AMBIGUOUS_VISIBILITY")
            self.assertIs(context["query"]["include_blacklisted"], False)
            body = {"job_ids": ids, "membership_context": context}
            before = self._snapshot()
            compared = client.post(self._url(), json=body)
            self.assertEqual(compared.status_code, 200, compared.text)
            self.assertEqual(compared.json()["job_ids"], ids)
            self.assertEqual(self._snapshot(), before)

            hidden = client.get("/jobs", params={**params, "include_dismissed": False}).json()
            self.assertEqual([row["id"] for row in hidden["jobs"]], ["job-one"])
            rejected = client.post(self._url(), json={**body, "membership_context": hidden["membership_context"]})
            self.assertEqual(rejected.status_code, 409, rejected.text)
            self.assertEqual(rejected.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")

            for query in ({"limit": 1}, {"include_dismissed": "true"}, {"salary_period": "WEEK"},
                          {"date_window": "CUSTOM"}, {"job_source_id": "unknown-source"}):
                with self.subTest(query=query):
                    invalid = client.post(self._url(), json={**body, "membership_context": {
                        **context, "query": {**context["query"], **query},
                    }})
                    self.assertEqual(invalid.status_code, 422, invalid.text)
            for override in ({"version": True}, {"evaluated_at": "2026-11-24T12:00:00-06:00"}):
                invalid = client.post(self._url(), json={**body, "membership_context": {**context, **override}})
                self.assertEqual(invalid.status_code, 422, invalid.text)
            wrong_owner = client.post(self._url("other", "foreign-search"), json=body)
            self.assertEqual(wrong_owner.status_code, 409, wrong_owner.text)
            self.assertEqual(wrong_owner.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")

            no_floor = client.get("/jobs", params={**params, "override_saved_match_score": True}).json()
            with self.store.engine.begin() as connection:
                connection.execute(m.matches.update().where(m.matches.c.id == "match-job-two").values(
                    profile_version="older-profile",
                ))
            stale_score = client.post(self._url(), json={**body, "membership_context": no_floor["membership_context"]})
            self.assertEqual(stale_score.status_code, 409, stale_score.text)
            self.assertEqual(stale_score.json()["detail"]["code"], "JOB_COMPARISON_STALE_CONTEXT")
            with self.store.engine.begin() as connection:
                connection.execute(m.matches.update().where(m.matches.c.id == "match-job-two").values(
                    profile_version=self.profile["version"],
                ))

            set_company_preference(self.store, "fixture", "company", "BLACKLISTED", "comparison-live-blacklist")
            opted_in = client.get("/jobs", params={**params, "include_blacklisted": True, "limit": 2}).json()
            self.assertEqual({row["id"] for row in opted_in["jobs"]}, set(ids))
            shown = client.post(self._url(), json={**body, "membership_context": opted_in["membership_context"]})
            self.assertEqual(shown.status_code, 200, shown.text)
            self.assertEqual(shown.json()["job_ids"], ids)
            self.assertEqual(client.post(self._url(), json=body).status_code, 409)

            self.assertEqual(client.put("/search-profiles", json={
                **saved, "job_filters": {**saved["job_filters"], "title": "",
                                         "include_dismissed": True, "include_blacklisted": True},
            }).status_code, 200)
            still_hidden = client.post(self._url(), json=body)
            self.assertEqual(still_hidden.status_code, 409, still_hidden.text)
            self.assertEqual(still_hidden.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")
            self.assertEqual(client.post(self._url(), json={"job_ids": ids}).status_code, 200)
            for flag, expected in (("include_dismissed", ["job-one"]), ("include_blacklisted", [])):
                with self.subTest(flag=flag):
                    off = client.get("/jobs", params={"profile_id": "fixture", "search_profile_id": "selected-search",
                                                     flag: False}).json()
                    self.assertEqual([row["id"] for row in off["jobs"]], expected)
                    denied = client.post(self._url(), json={**body, "membership_context": off["membership_context"]})
                    self.assertEqual(denied.status_code, 409, denied.text)
                    self.assertEqual(denied.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")

            self.assertEqual(client.put("/search-profiles", json={**saved, "include_titles": ["Missing title"]}).status_code, 200)
            changed = client.post(self._url(), json={**body, "membership_context": opted_in["membership_context"]})
            self.assertEqual(changed.status_code, 409, changed.text)
            self.assertEqual(changed.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")

    def test_comparison_membership_excludes_closed_jobs_before_result_limit(self):
        from apps.api.main import create_app

        ids = ["job-one", "job-two"]
        with TestClient(create_app(self.store, "http://127.0.0.1:1", Path(self.directory.name),
                                   operation_mode="FIXTURE")) as client:
            params = {"profile_id": "fixture", "search_profile_id": "selected-search", "limit": 1}
            self.assertEqual(len(client.get("/jobs", params=params).json()["jobs"]), 1)
            checkouts = []

            def record_checkout(*_):
                checkouts.append(True)

            event.listen(self.store.engine, "checkout", record_checkout)
            try:
                result = client.post(self._url(), json={"job_ids": ids})
            finally:
                event.remove(self.store.engine, "checkout", record_checkout)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(len(checkouts), 1, "Membership and scoring provenance share one checkout")
            with self.store.engine.begin() as connection:
                connection.execute(m.jobs.update().where(m.jobs.c.id == "job-two").values(
                    attributes={"status": "CLOSED"},
                ))
            self.assertEqual([row["id"] for row in client.get("/jobs", params=params).json()["jobs"]], ["job-one"])
            before = self._snapshot()
            result = client.post(self._url(), json={"job_ids": ids})
            self.assertEqual(result.status_code, 409, result.text)
            self.assertEqual(result.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")
            self.assertEqual(self._snapshot(), before)

    def test_current_scored_job_without_display_route_is_not_a_comparison_member(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.routes.delete().where(m.routes.c.job_id == "job-two"))
        before = self._snapshot()
        response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")
        self.assertEqual(self.service_calls, [])
        self.assertEqual(self._snapshot(), before)

    def test_duplicate_current_scores_remain_stale_context(self):
        with self.store.engine.begin() as connection:
            duplicate = dict(connection.execute(select(m.matches).where(
                m.matches.c.id == "match-job-two",
            )).mappings().one())
            connection.execute(m.matches.insert().values(**{**duplicate, "id": "duplicate-match"}))
        response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "JOB_COMPARISON_STALE_CONTEXT")
        self.assertEqual(self.service_calls, [])

    def test_confirmed_zero_denominator_match_flows_to_comparison_as_unknown(self):
        from services.discovery.matching import build_explanation

        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == "job-two",
            ).values(skills=[], attributes={}))
            current_job = dict(connection.execute(select(m.jobs).where(
                m.jobs.c.id == "job-two",
            )).mappings().one())
        current_evidence = build_explanation(current_job, self.profile)
        self.assertIsNone(current_evidence["score"])
        self.assertEqual(current_evidence["missing"], [])
        self.assertEqual(current_evidence["components"]["matched"], [])
        self.assertEqual(current_evidence["components"]["skill_evidence_coverage"]["possible_weight"], 0)
        unavailable = current_evidence["components"]
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.update().where(
                m.matches.c.id == "match-job-two",
            ).values(score=None, missing=current_evidence["missing"], components=unavailable))
        before = self._snapshot()

        response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        missing = next(row for row in result["unknowns"]
                       if row["category"] == "match_score" and row["job_ids"] == ["job-two"])
        self.assertEqual(missing["reason"], "MATCH_SCORE_MISSING")
        self.assertIsNone(next(row for row in result["jobs"]
                               if row["job_id"] == "job-two")["match_score"])
        self.assertEqual(next(row for row in self.service_calls[-1]["snapshots"]
                              if row["job_id"] == "job-two")["scoring_contributions"], [])
        self.assertEqual(self._snapshot(), before)

        inconsistent = {**unavailable, "matched": ["PYTHON"]}
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.update().where(
                m.matches.c.id == "match-job-two",
            ).values(components=inconsistent, missing=["PYTHON"]))
        before_inconsistent = self._snapshot()
        inconsistent_response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(inconsistent_response.status_code, 409, inconsistent_response.text)
        self.assertEqual(inconsistent_response.json()["detail"]["code"], "JOB_COMPARISON_STALE_CONTEXT")
        self.assertEqual(self._snapshot(), before_inconsistent)

        with self.store.engine.begin() as connection:
            connection.execute(m.matches.update().where(
                m.matches.c.id == "match-job-two",
            ).values(components=unavailable, missing=[]))

        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(
                m.jobs.c.id == "job-two",
            ).values(skills=["PYTHON"]))
        before_changed_evidence = self._snapshot()
        changed_evidence = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(changed_evidence.status_code, 409, changed_evidence.text)
        self.assertEqual(changed_evidence.json()["detail"]["code"], "JOB_COMPARISON_STALE_CONTEXT")
        self.assertEqual(self._snapshot(), before_changed_evidence)

        malformed = {**unavailable, "skill_evidence_coverage": {
            "covered_weight": 0, "possible_weight": 1, "percentage": None,
        }}
        with self.store.engine.begin() as connection:
            connection.execute(m.matches.update().where(
                m.matches.c.id == "match-job-two",
            ).values(components=malformed))
        before_rejected = self._snapshot()
        service_count = len(self.service_calls)
        rejected = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(rejected.json()["detail"]["code"], "JOB_COMPARISON_STALE_CONTEXT")
        self.assertEqual(len(self.service_calls), service_count)
        self.assertEqual(self._snapshot(), before_rejected)

    def test_comparison_uses_persisted_visibility_opt_in(self):
        from apps.api.main import create_app
        from services.matching.company_preferences import set_company_preference
        from services.tracking.jobs import set_job_disposition

        ids = ["job-one", "job-two", "job-unmatched"]
        excluded = ["job-one", "job-unmatched"]
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="visibility-company", name="Another Example Employer", domain="visibility.example.test",
            ))
            for table in (m.jobs, m.routes):
                job_key = table.c.id if table is m.jobs else table.c.job_id
                connection.execute(table.update().where(job_key == "job-two").values(company_id="visibility-company"))
            match = dict(connection.execute(select(m.matches).where(
                m.matches.c.id == "match-job-one",
            )).mappings().one())
            connection.execute(m.matches.insert().values(**{**match, "id": "visibility-match", "job_id": "job-unmatched"}))
        with TestClient(create_app(self.store, "http://127.0.0.1:1", Path(self.directory.name),
                                   operation_mode="FIXTURE")) as client:
            def jobs(**params):
                result = client.get("/jobs", params={"profile_id": "fixture", "min_match_score": 1, **params})
                self.assertEqual(result.status_code, 200, result.text)
                return sorted(row["id"] for row in result.json()["jobs"])

            set_job_disposition(self.store, "fixture", "job-two", "HIDDEN", "comparison-hide")
            for flag, other_flag in (
                ("include_dismissed", "include_blacklisted"),
                ("include_blacklisted", "include_dismissed"),
            ):
                if flag == "include_blacklisted":
                    set_job_disposition(self.store, "fixture", "job-two", "ACTIVE", "comparison-restore")
                    set_company_preference(self.store, "fixture", "visibility-company", "BLACKLISTED",
                                           "comparison-blacklist")
                self.assertEqual(jobs(), excluded)
                for saved in (None, False, True):
                    with self.subTest(flag=flag, saved=saved):
                        filters = {"q": "", "remote_type": "", "provider": "", "sort": "score"}
                        if saved is not None:
                            filters[flag] = saved
                        response = client.put("/search-profiles", json={
                            "id": "selected-search", "profile_id": "fixture", "name": "Visibility",
                            "enabled": False, "job_filters": filters,
                        })
                        self.assertEqual(response.status_code, 200, response.text)
                        scope = {"search_profile_id": "selected-search"}
                        expected = ids if saved else excluded
                        self.assertEqual(jobs(**scope), expected)
                        self.assertEqual(jobs(**scope, **{flag: True}), ids)
                        self.assertEqual(jobs(**scope, **{flag: False}), excluded)
                        self.assertEqual(jobs(**scope, **{other_flag: True}), expected)
                        self.assertEqual(jobs(**scope, override_saved_job_filters=True), expected)
                        before_comparison = self._snapshot()
                        temporary = client.post(self._url(), json={
                            "job_ids": ids, flag: True, other_flag: False,
                        })
                        self.assertEqual(temporary.status_code, 200, temporary.text)
                        self.assertEqual(temporary.json()["job_ids"], ids)
                        disabled = client.post(self._url(), json={
                            "job_ids": ids, flag: False, other_flag: True,
                        })
                        self.assertEqual(disabled.status_code, 409, disabled.text)
                        self.assertEqual(disabled.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")
                        self.assertEqual(self._snapshot(), before_comparison)
                        compared = client.post(self._url(), json={"job_ids": expected})
                        self.assertEqual(compared.status_code, 200, compared.text)
                        self.assertEqual(compared.json()["job_ids"], expected)
                        if not saved:
                            rejected = client.post(self._url(), json={"job_ids": ids})
                            self.assertEqual(rejected.status_code, 409, rejected.text)
                            self.assertEqual(rejected.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")
                            temporarily_visible = client.post(self._url(), json={
                                "job_ids": ids, flag: True,
                            })
                            self.assertEqual(temporarily_visible.status_code, 200, temporarily_visible.text)

    def test_temporary_comparison_visibility_requires_actual_booleans(self):
        before = self._snapshot()
        for flag in ("include_dismissed", "include_blacklisted"):
            for value in ("true", "false", 0, 1, [], {}):
                with self.subTest(flag=flag, value=value):
                    response = self.client.post(self._url(), json={
                        "job_ids": ["job-one", "job-two"], flag: value,
                    })
                    self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.service_calls, [])
        self.assertEqual(self._snapshot(), before)


    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-job-comparison-")
        self.addCleanup(self.directory.cleanup)
        self.store = Store(f"sqlite:///{(Path(self.directory.name) / 'comparison.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({**deepcopy(PROFILE), "id": "other", "email": "other@example.test"})
        self.profile = self.store.profile("fixture")
        self._save_search("selected-search", "fixture")
        self._save_search("other-search", "fixture")
        self._save_search("foreign-search", "other")
        self._seed_jobs_and_matches()

        self.service_calls = []
        app = FastAPI()
        app.include_router(create_job_comparison_router(
            self.store, compare_scored_jobs=self._compare_scored_jobs,
        ))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _save_search(self, search_id, profile_id):
        with self.store.engine.begin() as connection:
            connection.execute(m.search_profiles.insert().values(
                id=search_id, profile_id=profile_id, name=search_id, enabled=False,
                criteria={}, source_ids=[], created_at="fixture", updated_at="fixture",
            ))

    def _seed_jobs_and_matches(self):
        other_profile_version = self.store.profile("other")["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="company", name="Example Employer", domain="example.test",
            ))
            for job_id, title, required in (
                ("job-one", "Systems Administrator", ["ACTIVE_DIRECTORY", "POWERSHELL"]),
                ("job-two", "Infrastructure Engineer", ["ACTIVE_DIRECTORY", "LINUX"]),
                ("job-unmatched", "Unmatched Engineer", ["LINUX"]),
                ("job-foreign", "Foreign Engineer", ["LINUX"]),
                ("job-stale", "Stale Engineer", ["LINUX"]),
            ):
                connection.execute(m.jobs.insert().values(
                    id=job_id, company_id="company", requisition=job_id, title=title,
                    description="Synthetic fixture only.", skills=[], location="Unknown",
                    remote_type="UNKNOWN",
                    attributes={
                        "skill_evidence": "structured_requirements",
                        "required_skills": required,
                        "source_type": "fixture_source",
                        "requirement_source_ref": f"fixture:{job_id}:requirements",
                    },
                ))
                connection.execute(m.routes.insert().values(
                    id=f"route-{job_id}", job_id=job_id, company_id="company", provider="fixture",
                    tenant="comparison-fixture", requisition=job_id, url=f"https://jobs.example.test/{job_id}",
                ))
            for ordinal, job_id in enumerate(("job-one", "job-two", "job-stale"), start=1):
                connection.execute(m.matches.insert().values(
                    id=f"match-{job_id}", job_id=job_id, profile_id="fixture",
                    profile_version=("old-profile-version" if job_id == "job-stale"
                                     else self.profile["version"]),
                    score=70.0 + ordinal, missing=[],
                    components={"scoring_contributions": [{
                        "dimension": "skills", "weight": 100.0, "raw_score": 70.0 + ordinal,
                        "weighted_contribution": 70.0 + ordinal,
                        "explanation": "Saved synthetic match score.",
                        "provenance": {"source": "fixture_match"},
                    }]},
                ))
            connection.execute(m.matches.insert().values(
                id="match-job-foreign", job_id="job-foreign", profile_id="other",
                profile_version=other_profile_version, score=80.0,
                missing=[], components={"scoring_contributions": []},
            ))

    def _compare_scored_jobs(self, *, profile_id, search_profile_id, job_ids, snapshots):
        self.service_calls.append({
            "profile_id": profile_id,
            "search_profile_id": search_profile_id,
            "job_ids": list(job_ids),
            "snapshots": deepcopy(snapshots),
        })
        return compare_scored_jobs(
            profile_id=profile_id,
            search_profile_id=search_profile_id,
            job_ids=job_ids,
            snapshots=snapshots,
        )

    def _url(self, profile="fixture", search="selected-search"):
        return f"/profiles/{profile}/search-profiles/{search}/jobs/compare"

    def _snapshot(self):
        with self.store.engine.connect() as connection:
            return {
                table.name: [dict(row) for row in connection.execute(select(table)).mappings()]
                for table in m.metadata.sorted_tables
            }

    def test_projects_only_current_scoped_saved_matches_and_returns_service_contract(self):
        before = self._snapshot()
        response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["profile_id"], "fixture")
        self.assertEqual(body["search_profile_id"], "selected-search")
        self.assertEqual([row["job_id"] for row in body["jobs"]], ["job-one", "job-two"])
        self.assertEqual(body["shared_requirements"][0]["term"], "active directory")
        self.assertEqual(body["unknowns"], [])
        self.assertEqual(len(self.service_calls), 1)
        call = self.service_calls[0]
        self.assertEqual(call["profile_id"], "fixture")
        self.assertEqual(call["search_profile_id"], "selected-search")
        self.assertEqual(call["job_ids"], ["job-one", "job-two"])
        self.assertEqual(call["snapshots"], [
            {
                "job_id": "job-one", "title": "Systems Administrator",
                "company": "Example Employer", "match_score": 71.0,
                "scoring_contributions": [{
                    "dimension": "skills", "weight": 100.0, "raw_score": 71.0,
                    "weighted_contribution": 71.0,
                    "explanation": "Saved synthetic match score.",
                    "provenance": {"source": "fixture_match"},
                }],
                "required_requirements": [
                    {"normalized_term": "active directory", "provenance": {
                        "source": "fixture_source", "evidence_ref": "fixture:job-one:requirements"}},
                    {"normalized_term": "powershell", "provenance": {
                        "source": "fixture_source", "evidence_ref": "fixture:job-one:requirements"}},
                ],
            },
            {
                "job_id": "job-two", "title": "Infrastructure Engineer",
                "company": "Example Employer", "match_score": 72.0,
                "scoring_contributions": [{
                    "dimension": "skills", "weight": 100.0, "raw_score": 72.0,
                    "weighted_contribution": 72.0,
                    "explanation": "Saved synthetic match score.",
                    "provenance": {"source": "fixture_match"},
                }],
                "required_requirements": [
                    {"normalized_term": "active directory", "provenance": {
                        "source": "fixture_source", "evidence_ref": "fixture:job-two:requirements"}},
                    {"normalized_term": "linux", "provenance": {
                        "source": "fixture_source", "evidence_ref": "fixture:job-two:requirements"}},
                ],
            },
        ])
        self.assertEqual(self._snapshot(), before)

    def test_unstructured_mentions_are_not_promoted_to_comparison_requirements(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(m.jobs.c.id == "job-two").values(
                attributes={"skill_evidence": "description_mentions",
                            "required_skills": ["LINUX"], "source_type": "fixture_source"},
            ))
        response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(response.status_code, 200, response.text)
        second = self.service_calls[-1]["snapshots"][1]
        self.assertNotIn("required_requirements", second)
        self.assertEqual(response.json()["unknowns"], [{
            "category": "required_terms", "job_ids": ["job-two"],
            "reason": "REQUIREMENTS_MISSING",
        }])

    def test_structured_terms_without_source_provenance_remain_unknown(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(m.jobs.c.id == "job-two").values(
                attributes={"skill_evidence": "structured_required_skills",
                            "required_skills": ["LINUX"]},
            ))
        response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(response.status_code, 200, response.text)
        second = self.service_calls[-1]["snapshots"][1]
        self.assertNotIn("required_requirements", second)
        self.assertEqual(response.json()["unknowns"], [{
            "category": "required_terms", "job_ids": ["job-two"],
            "reason": "REQUIREMENTS_MISSING",
        }])

    def test_current_scored_job_excluded_by_saved_search_fails_without_writes(self):
        for criteria in (
            {"include_titles": ["Systems Administrator"]},
            {"exclude_titles": ["Infrastructure"]},
            {"required_keywords": ["missing synthetic keyword"]},
        ):
            with self.subTest(criteria=criteria):
                with self.store.engine.begin() as connection:
                    connection.execute(m.search_profiles.update().where(
                        m.search_profiles.c.id == "selected-search",
                    ).values(criteria=criteria))
                before = self._snapshot()
                response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")
                self.assertEqual(self.service_calls, [])
                self.assertEqual(self._snapshot(), before)

    def test_saved_jobs_filters_bound_comparison_without_writes(self):
        with self.store.engine.begin() as connection:
            # Higher-ranked, unselected rows must not consume a comparison page.
            for ordinal in range(3):
                job_id = f"unselected-{ordinal}"
                connection.execute(m.jobs.insert().values(
                    id=job_id, company_id="company", requisition=job_id,
                    title="Unselected Engineer", description="Synthetic fixture",
                    skills=[], location="Unknown", remote_type="UNKNOWN", attributes={},
                ))
                connection.execute(m.routes.insert().values(
                    id=f"route-{job_id}", job_id=job_id, company_id="company",
                    provider="fixture", tenant="comparison-fixture", requisition=job_id,
                    url=f"https://jobs.example.test/{job_id}",
                ))
                connection.execute(m.matches.insert().values(
                    id=f"match-{job_id}", job_id=job_id, profile_id="fixture",
                    profile_version=self.profile["version"], score=99.0, missing=[], components={},
                ))
        for minimum, expected in (("72", 409), ("70", 200)):
            with self.subTest(minimum=minimum):
                with self.store.engine.begin() as connection:
                    connection.execute(m.search_profiles.update().where(
                        m.search_profiles.c.id == "selected-search",
                    ).values(criteria={"job_filters": {
                        "q": "", "remote_type": "", "provider": "", "sort": "score",
                        "min_match_score": minimum,
                    }}))
                before = self._snapshot()
                response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
                self.assertEqual(response.status_code, expected, response.text)
                if expected == 409:
                    self.assertEqual(response.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")
                    self.assertEqual(self.service_calls, [])
                self.assertEqual(self._snapshot(), before)

    def test_comparison_uses_evaluated_work_location_for_saved_jobs_view(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.jobs.update().where(m.jobs.c.id == "job-one").values(
                location="Remote, United States", description="Maintain hybrid cloud infrastructure.",
                remote_type="HYBRID", attributes={"provider": "greenhouse", "remote_indicated": True},
            ))
            connection.execute(m.jobs.update().where(m.jobs.c.id == "job-two").values(
                location="Remote, United States", description="This role is fully remote.",
                remote_type="REMOTE_US", attributes={"provider": "greenhouse", "remote_indicated": True},
            ))
            connection.execute(m.search_profiles.update().where(
                m.search_profiles.c.id == "selected-search",
            ).values(criteria={"job_filters": {
                "arrangement_basis": "EVALUATED", "q": "", "remote_type": "REMOTE",
                "provider": "", "sort": "score",
            }}))

        response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["job_ids"], ["job-one", "job-two"])

    def _prepare_salary_comparison(self, first_salary, second_salary, filters):
        with self.store.engine.begin() as connection:
            for job_id, salary in (("job-one", first_salary), ("job-two", second_salary)):
                original = connection.execute(select(m.jobs.c.attributes).where(
                    m.jobs.c.id == job_id,
                )).scalar_one()
                attributes = {key: value for key, value in original.items()
                              if not key.startswith("salary_")}
                attributes.update(salary)
                connection.execute(m.jobs.update().where(m.jobs.c.id == job_id).values(
                    attributes=attributes,
                ))
            connection.execute(m.search_profiles.update().where(
                m.search_profiles.c.id == "selected-search",
            ).values(criteria={"job_filters": {
                "q": "", "remote_type": "", "provider": "", "sort": "score", **filters,
            }}))

    def test_saved_hourly_salary_bounds_allow_matching_jobs_without_writes(self):
        salary = {"salary_min": 25, "salary_max": 45, "salary_currency": "USD",
                  "salary_period": "HOUR", "salary_source": "EMPLOYER_PROVIDED"}
        self._prepare_salary_comparison(salary, salary, {
            "salary_min": "20", "salary_max": "50", "salary_period": "HOUR",
        })
        before = self._snapshot()
        response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["job_ids"], ["job-one", "job-two"])
        self.assertEqual(len(self.service_calls), 1)
        self.assertEqual(self._snapshot(), before)

    def test_saved_known_salary_policy_rejects_missing_pay_without_writes(self):
        salary = {"salary_min": 80000, "salary_max": 100000, "salary_currency": "USD",
                  "salary_period": "YEAR", "salary_source": "EMPLOYER_PROVIDED"}
        self._prepare_salary_comparison(salary, {}, {"salary_policy": "KNOWN_ONLY"})
        before = self._snapshot()
        response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")
        self.assertEqual(self.service_calls, [])
        self.assertEqual(self._snapshot(), before)

    def test_saved_unknown_salary_policy_allows_missing_pay_without_writes(self):
        salary = {"salary_min": 80000, "salary_max": 100000, "salary_currency": "USD",
                  "salary_period": "YEAR", "salary_source": "EMPLOYER_PROVIDED"}
        self._prepare_salary_comparison(salary, {}, {
            "salary_min": "70000", "salary_max": "110000", "salary_policy": "ALLOW_UNKNOWN",
        })
        before = self._snapshot()
        response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["job_ids"], ["job-one", "job-two"])
        self.assertEqual(len(self.service_calls), 1)
        self.assertEqual(self._snapshot(), before)

    def test_saved_salary_policies_preserve_legacy_defaults_and_exclusions(self):
        salary = {"salary_min": 80000, "salary_max": 100000, "salary_currency": "USD",
                  "salary_period": "YEAR", "salary_source": "EMPLOYER_PROVIDED"}
        bounds = {"salary_min": "70000", "salary_max": "110000"}
        allow_unknown = {**bounds, "salary_policy": "ALLOW_UNKNOWN"}
        cases = (
            ("legacy no salary filter", {}, {}, 200),
            ("legacy annual bounds", salary, bounds, 200),
            ("legacy bounded missing pay", {}, bounds, 409),
            ("other currency", {**salary, "salary_currency": "EUR"}, allow_unknown, 409),
            ("other period", {**salary, "salary_period": "HOUR"}, allow_unknown, 409),
            ("estimated pay", {**salary, "salary_source": "ESTIMATED"}, allow_unknown, 409),
            ("outside bounds", {**salary, "salary_min": 50000, "salary_max": 60000},
             allow_unknown, 409),
        )
        for label, second_salary, filters, expected in cases:
            with self.subTest(case=label):
                self._prepare_salary_comparison(salary, second_salary, filters)
                self.service_calls.clear()
                before = self._snapshot()
                response = self.client.post(
                    self._url(), json={"job_ids": ["job-one", "job-two"]},
                )
                self.assertEqual(response.status_code, expected, response.text)
                if expected == 409:
                    self.assertEqual(response.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")
                    self.assertEqual(self.service_calls, [])
                self.assertEqual(self._snapshot(), before)

    def test_foreign_search_unmatched_foreign_and_stale_jobs_fail_without_writes(self):
        before = self._snapshot()
        foreign_search = self.client.post(
            self._url(profile="fixture", search="foreign-search"),
            json={"job_ids": ["job-one", "job-two"]},
        )
        self.assertEqual(foreign_search.status_code, 409, foreign_search.text)
        self.assertEqual(foreign_search.json()["detail"]["code"], "JOB_COMPARISON_SCOPE_MISMATCH")
        for job_id, code in (
            ("job-unmatched", "JOB_COMPARISON_SCOPE_MISMATCH"),
            ("job-foreign", "JOB_COMPARISON_SCOPE_MISMATCH"),
            ("job-stale", "JOB_COMPARISON_STALE_CONTEXT"),
        ):
            response = self.client.post(self._url(), json={"job_ids": ["job-one", job_id]})
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json()["detail"]["code"], code)
        self.assertEqual(self.service_calls, [])
        self.assertEqual(self._snapshot(), before)

    def test_job_count_and_uniqueness_bounds_fail_before_read_service(self):
        for ids in ([], ["job-one"], ["job-one", "job-one"],
                    [f"job-{index}" for index in range(11)], ["x" * 129, "job-two"]):
            with self.subTest(job_ids=ids):
                response = self.client.post(self._url(), json={"job_ids": ids})
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.service_calls, [])

    def test_scoring_configuration_drift_is_stale_and_read_only(self):
        with self.store.engine.begin() as connection:
            search = connection.execute(select(m.search_profiles).where(
                m.search_profiles.c.id == "selected-search",
            )).mappings().one()
            criteria = dict(search["criteria"])
            criteria["role_scoring_profile"] = {
                "id": "systems-profile", "version": "new-version", "schema_version": 1,
                "role_family": "Systems", "weights": {"skills": 100}, "thresholds": {},
            }
            connection.execute(m.search_profiles.update().where(
                m.search_profiles.c.id == "selected-search",
            ).values(criteria=criteria))
        before = self._snapshot()
        response = self.client.post(self._url(), json={"job_ids": ["job-one", "job-two"]})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "JOB_COMPARISON_STALE_CONTEXT")
        self.assertEqual(self.service_calls, [])
        self.assertEqual(self._snapshot(), before)


if __name__ == "__main__":
    unittest.main()
