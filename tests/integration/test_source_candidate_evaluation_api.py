"""Profile-scoped source evaluation review/readback API acceptance."""
from __future__ import annotations

import http.client
import socket
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.source_candidates.catalogue import report_source_candidate
from tests.integration.test_spine import PROFILE


class SourceCandidateEvaluationApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-source-candidate-evaluation-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'candidates.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({**PROFILE, "id": "other", "email": "other@example.test"})
        created = report_source_candidate(
            self.store, profile_id="fixture", request_id="evaluation-candidate-1",
            discovery_origin="Reported job found on a professional network",
            source_url="https://jobs.example.invalid/roles/123?token=secret-value",
            application_url="https://apply.example.invalid/123",
            observed_hops=["https://apply.example.invalid/123"],
        )
        self.candidate_id = created["candidate"]["id"]
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def _url(self, profile_id="fixture", candidate_id=None):
        return (f"/profiles/{profile_id}/source-candidates/"
                f"{candidate_id or self.candidate_id}/evaluation")

    @staticmethod
    def _review(request_id="evaluation-review-1"):
        return {
            "state": "BLOCKED",
            "site_type": "ATS",
            "reason": "The listing endpoint returned an access denial during prior inspection.",
            "api_feed_evidence_status": "BLOCKED",
            "api_feed_evidence_reference": "https://docs.example.invalid/source/access-policy",
            "api_feed_evidence_note": "A prior read-only request received HTTP 403.",
            "access_terms_note": "Automated collection authorization is not established.",
            "capabilities_limits_note": "Application destination observed; listing feed unsupported by current evidence.",
            "expected_value_maintenance_note": "Potential value and maintenance cost remain unknown.",
            "integration_issue": None,
            "request_id": request_id,
        }

    def _snapshot(self, store=None):
        tables = (
            m.source_candidates, m.source_candidate_observations,
            m.source_candidate_reviews, m.jobs, m.applications, m.documents,
        )
        with (store or self.store).engine.connect() as connection:
            return {
                table.name: [dict(row) for row in connection.execute(
                    select(table).order_by(*table.primary_key.columns),
                ).mappings()]
                for table in tables
            }

    def _without_network(self, method, path, client=None, **kwargs):
        with patch.object(socket, "create_connection",
                          side_effect=AssertionError("network access attempted")), \
                patch("urllib.request.urlopen",
                      side_effect=AssertionError("network access attempted")), \
                patch.object(http.client.HTTPConnection, "connect",
                             side_effect=AssertionError("network access attempted")):
            return getattr(client or self.client, method)(path, **kwargs)

    def test_evaluation_read_and_review_roundtrip_are_profile_scoped_and_passive(self):
        before_read = self._snapshot()

        initial = self._without_network("get", self._url())

        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()["profile_id"], "fixture")
        self.assertEqual(initial.json()["candidate_id"], self.candidate_id)
        self.assertEqual(initial.json()["candidate"]["site_type"], "UNKNOWN")
        self.assertEqual(initial.json()["candidate"]["state"], "NEEDS_REVIEW")
        self.assertFalse(initial.json()["candidate"]["collection_enabled"])
        self.assertIsNone(initial.json()["evaluation"])
        self.assertEqual(initial.json()["blockers"], [])
        observation = initial.json()["candidate"]["observations"][0]
        self.assertEqual(observation["source_url"], "https://jobs.example.invalid/roles/123")
        self.assertNotIn("secret-value", initial.text)
        self.assertEqual(self._snapshot(), before_read)

        review = self._review()
        written = self._without_network("put", self._url(), json=review)

        self.assertEqual(written.status_code, 200, written.text)
        evaluated = written.json()
        self.assertEqual(evaluated["candidate"]["site_type"], "ATS")
        self.assertEqual(evaluated["candidate"]["state"], "BLOCKED")
        self.assertFalse(evaluated["candidate"]["collection_enabled"])
        self.assertIsNone(evaluated["candidate"]["integration_issue"])
        self.assertEqual(evaluated["candidate"]["integration_issue_status"], "NOT_LINKED")
        self.assertEqual(evaluated["evaluation"]["api_feed_evidence_status"], "BLOCKED")
        self.assertEqual(evaluated["evaluation"]["api_feed_evidence_reference"],
                         "https://docs.example.invalid/source/access-policy")
        self.assertEqual(evaluated["evaluation"]["access_terms_note"],
                         review["access_terms_note"])
        self.assertEqual(evaluated["evaluation"]["capabilities_limits_note"],
                         review["capabilities_limits_note"])
        self.assertEqual(evaluated["evaluation"]["expected_value_maintenance_note"],
                         review["expected_value_maintenance_note"])
        self.assertEqual(evaluated["blockers"], [{
            "code": "CANDIDATE_REVIEW_BLOCKED",
            "reason": review["reason"],
        }])
        self.assertFalse(any(row["collection_enabled"]
                             for row in self._snapshot()[m.source_candidates.name]))

        readback = self._without_network("get", self._url())
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json(), evaluated)

    def test_legacy_observation_and_review_urls_are_redacted_on_read_without_rewrite(self):
        written = self._without_network("put", self._url(), json=self._review())
        self.assertEqual(written.status_code, 200, written.text)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.source_candidate_observations).where(
                m.source_candidate_observations.c.candidate_id == self.candidate_id,
            ).values(source_url="https://jobs.example.invalid/roles/123?token=legacy-secret",
                     application_url="https://user:legacy-secret@apply.example.invalid/123",
                     observed_hops=["https://apply.example.invalid/123?token=legacy-secret",
                                    "file:///private/legacy-secret", None]))
            connection.execute(update(m.source_candidate_reviews).where(
                m.source_candidate_reviews.c.candidate_id == self.candidate_id,
            ).values(api_feed_evidence_reference="https://docs.example.invalid/public?token=legacy-secret"))
        before = self._snapshot()
        response = self._without_network("get", self._url())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("legacy-secret", response.text)
        observation = response.json()["candidate"]["observations"][0]
        self.assertEqual(observation["source_url"], "https://jobs.example.invalid/roles/123")
        self.assertIsNone(observation["application_url"])
        self.assertEqual(observation["observed_hops"], ["https://apply.example.invalid/123"])
        self.assertEqual(response.json()["evaluation"]["api_feed_evidence_reference"],
                         "https://docs.example.invalid/public")
        self.assertEqual(self._snapshot(), before)

    def test_foreign_and_missing_candidate_ids_are_hidden_without_writes(self):
        before = self._snapshot()

        foreign = self._without_network("get", self._url("other"))
        missing = self._without_network("get", self._url("fixture", "missing-candidate"))
        missing_profile = self._without_network("get", self._url("missing-profile"))

        for response in (foreign, missing):
            self.assertEqual(response.status_code, 404, response.text)
            self.assertEqual(response.json(), {
                "detail": {"code": "SOURCE_CANDIDATE_EVALUATION_NOT_FOUND"},
            })
        self.assertEqual(missing_profile.status_code, 404, missing_profile.text)
        self.assertEqual(missing_profile.json(), {
            "detail": {"code": "SOURCE_CANDIDATE_EVALUATION_PROFILE_NOT_FOUND"},
        })
        self.assertEqual(self._snapshot(), before)

    def test_duplicate_review_replays_and_invalid_evaluation_is_stable_and_read_only(self):
        payload = self._review("evaluation-idempotent-review")
        first = self._without_network("put", self._url(), json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        after_first = self._snapshot()

        replay = self._without_network("put", self._url(), json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(self._snapshot(), after_first)

        conflict = self._without_network("put", self._url(), json={
            **payload, "reason": "Different conclusion under the same review request.",
        })
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(conflict.json(), {
            "detail": {"code": "SOURCE_CANDIDATE_EVALUATION_CONFLICT"},
        })
        self.assertEqual(self._snapshot(), after_first)

        invalid = self._without_network("put", self._url(), json={
            **payload, "api_feed_evidence_status": "UNVERIFIED_SUPPORT",
            "request_id": "invalid-evaluation-status",
        })
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertEqual(invalid.json(), {
            "detail": {"code": "SOURCE_CANDIDATE_EVALUATION_INVALID"},
        })
        self.assertEqual(self._snapshot(), after_first)

    def test_queued_issue_reference_remains_unverified_and_never_enables_collection(self):
        payload = self._review("evaluation-queue-review")
        payload.update({
            "state": "INTEGRATION_QUEUED",
            "api_feed_evidence_status": "PUBLIC_DOCUMENTED",
            "api_feed_evidence_note": "The user supplied official public feed documentation.",
            "api_feed_evidence_reference": "https://docs.example.invalid/public/jobs-feed",
            "integration_issue": 401,
        })

        response = self._without_network("put", self._url(), json=payload)

        self.assertEqual(response.status_code, 200, response.text)
        candidate = response.json()["candidate"]
        self.assertEqual(candidate["integration_issue"], 401)
        self.assertEqual(candidate["integration_issue_status"], "USER_SUPPLIED_UNVERIFIED")
        self.assertEqual(response.json()["evaluation"]["integration_issue"], 401)
        self.assertEqual(response.json()["evaluation"]["integration_issue_status"],
                         "USER_SUPPLIED_UNVERIFIED")
        self.assertEqual(response.json()["blockers"], [])
        self.assertFalse(candidate["collection_enabled"])
        self.assertEqual(self.store.count("source_candidate_reviews"), 1)
        self.assertEqual(self.store.count("applications"), 0)

    def test_unknown_hop_envelope_survives_readback_review_replay_reload_and_scope(self):
        created = report_source_candidate(
            self.store, profile_id="fixture", request_id="evaluation-unknown-hop",
            discovery_origin="Reported job found on a professional network",
            source_url="https://unknown.example.invalid/roles/517",
            application_url=None,
            observed_hops=["file:///private/synthetic-private-hop"],
        )
        candidate_id = created["candidate"]["id"]
        self.assertNotEqual(candidate_id, self.candidate_id)
        url = self._url(candidate_id=candidate_id)
        observations_table = m.source_candidate_observations

        def stored_hops(store):
            with store.engine.connect() as connection:
                return connection.execute(select(observations_table.c.observed_hops).where(
                    observations_table.c.candidate_id == candidate_id,
                )).scalar_one()

        self.assertEqual(stored_hops(self.store), [{"state": "UNKNOWN"}])

        initial = self._without_network("get", url)
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()["candidate"]["observations"][0]["observed_hops"],
                         [{"state": "UNKNOWN"}])

        payload = self._review("evaluation-unknown-hop-review")
        written = self._without_network("put", url, json=payload)
        self.assertEqual(written.status_code, 200, written.text)
        self.assertEqual(written.json()["candidate"]["observations"][0]["observed_hops"],
                         [{"state": "UNKNOWN"}])
        after_written = self._snapshot()

        replay = self._without_network("put", url, json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), written.json())
        self.assertEqual(self._snapshot(), after_written)
        self.assertEqual(stored_hops(self.store), [{"state": "UNKNOWN"}])

        mixed = [
            "https://apply.unknown.example.invalid/517?token=synthetic-private-token",
            {"state": "UNKNOWN"},
            {
                "state": "UNKNOWN",
                "source_url": "https://private.example.invalid/?token=synthetic-private-token",
            },
            {"state": "UNKNOWN", "note": "synthetic-private-note"},
            {"state": "SUPPORTED"},
            {"private": "synthetic-private-field"},
            "file:///private/synthetic-private-path",
            None,
            ["https://apply.unknown.example.invalid/517"],
        ]
        with self.store.engine.begin() as connection:
            connection.execute(update(observations_table).where(
                observations_table.c.candidate_id == candidate_id,
            ).values(observed_hops=mixed))
        before_read = self._snapshot()
        expected_hops = ["https://apply.unknown.example.invalid/517", {"state": "UNKNOWN"}]

        mixed_read = self._without_network("get", url)
        self.assertEqual(mixed_read.status_code, 200, mixed_read.text)
        self.assertEqual(mixed_read.json()["candidate"]["observations"][0]["observed_hops"],
                         expected_hops)
        self.assertNotIn("synthetic-private", mixed_read.text)
        self.assertEqual(stored_hops(self.store), mixed)
        self.assertEqual(self._snapshot(), before_read)

        mixed_payload = self._review("evaluation-unknown-hop-mixed-review")
        mixed_written = self._without_network("put", url, json=mixed_payload)
        self.assertEqual(mixed_written.status_code, 200, mixed_written.text)
        self.assertEqual(mixed_written.json()["candidate"]["observations"][0]["observed_hops"],
                         expected_hops)
        self.assertNotIn("synthetic-private", mixed_written.text)
        after_mixed_written = self._snapshot()

        mixed_replay = self._without_network("put", url, json=mixed_payload)
        self.assertEqual(mixed_replay.status_code, 200, mixed_replay.text)
        self.assertEqual(mixed_replay.json(), mixed_written.json())
        self.assertEqual(self._snapshot(), after_mixed_written)
        self.assertEqual(stored_hops(self.store), mixed)

        self.store.engine.dispose()
        reloaded_store = Store(f"sqlite:///{(self.root / 'candidates.db').as_posix()}")
        self.addCleanup(reloaded_store.engine.dispose)
        reloaded_client = TestClient(create_app(
            reloaded_store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(reloaded_client.close)
        reloaded = self._without_network("get", url, client=reloaded_client)
        self.assertEqual(reloaded.status_code, 200, reloaded.text)
        self.assertEqual(reloaded.json(), mixed_replay.json())
        self.assertEqual(reloaded.json()["candidate"]["observations"][0]["observed_hops"],
                         expected_hops)
        self.assertNotIn("synthetic-private", reloaded.text)
        self.assertEqual(stored_hops(reloaded_store), mixed)


if __name__ == "__main__":
    unittest.main()
