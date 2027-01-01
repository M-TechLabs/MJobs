"""Durable normalization/dedupe -> matching handoff contracts (Refs #156)."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store, identity, now, upsert
from services.discovery import matching
from services.discovery.match_handoff import (
    MATCH_HANDOFF_CONSUMED_ACTION,
    MATCH_HANDOFF_STAGED_ACTION,
    consume_match_handoff,
    find_operation_match_handoff,
    read_match_handoff,
    stage_match_handoff,
)
from services.discovery.search_profiles import save_search_profile, get_search_profile
from tests.integration.test_spine import PROFILE
from workers.operations import OperationCancelled


def _summary(**overrides):
    value = {
        "jobs_seen": 3,
        "duplicates": 1,
        "posting_activity": {"new": 2, "unchanged": 1, "updated": 0},
        "collection_result": None,
        "baseline_match_counts": {"fixture": 0},
    }
    value.update(overrides)
    return value


class MatchHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-handoff-")
        self.url = f"sqlite:///{(Path(self.temp.name) / 'handoff.db').as_posix()}"
        self.store = Store(self.url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.version = self.store.profile("fixture")["version"]
        self.criteria = {"include_titles": ["Engineer"], "remote": "ANY"}
        with self.store.engine.begin() as connection:
            upsert(connection, m.companies, {
                "id": "handoff-company",
                "name": "Handoff Example",
                "domain": "handoff.example",
            })
            for job_id, title in (
                ("job-a", "Data Engineer"),
                ("job-b", "Systems Engineer"),
                ("job-c", "Sales Representative"),
                ("job-d", "Account Executive"),
                ("job-e", "Network Engineer"),
            ):
                upsert(connection, m.jobs, {
                    "id": job_id,
                    "company_id": "handoff-company",
                    "requisition": job_id,
                    "title": title,
                    "description": "Handle synthetic local systems and Python.",
                    "skills": ["Python", "SQL"],
                    "location": "Remote",
                    "remote_type": "REMOTE",
                    "attributes": {},
                })

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _stage(self, *, connection=None, operation_id="op-1",
               job_ids=("job-b", "job-a", "job-a"), summary=None,
               criteria=None, source_id="source-1",
               search_profile_id="search-1"):
        def stage(target):
            return stage_match_handoff(
                target,
                operation_id=operation_id,
                profile_id="fixture",
                profile_version=self.version,
                source_id=source_id,
                search_profile_id=search_profile_id,
                scoring_criteria=(
                    self.criteria if criteria is None else criteria
                ),
                job_ids=list(job_ids),
                collection_summary=_summary() if summary is None else summary,
            )

        if connection is not None:
            return stage(connection)
        with self.store.engine.begin() as owned:
            return stage(owned)

    def _events(self, action, entity_id="op-1"):
        with self.store.engine.connect() as connection:
            return list(connection.execute(select(m.audit).where(
                m.audit.c.action == action,
                m.audit.c.entity_id == entity_id,
            )).mappings())

    def _matches(self):
        with self.store.engine.connect() as connection:
            return {
                row["job_id"]: dict(row)
                for row in connection.execute(select(m.matches)).mappings()
            }

    def test_consumption_scores_older_active_job_from_same_source(self):
        save_search_profile(self.store, {
            "id": "search-1", "profile_id": "fixture",
            "name": "Handoff regression search", "enabled": True,
            "include_titles": ["Engineer"],
        })
        self.assertEqual(get_search_profile(self.store, "search-1")["profile_id"], "fixture")
        with self.store.engine.begin() as connection:
            for job_id in ("job-e", "job-d"):
                attrs = {"source_id": "source-1", "source_endpoint": "https://source-1.example/jobs", "status": "ACTIVE"}
                connection.execute(m.jobs.update().where(m.jobs.c.id == job_id).values(attributes=attrs))
                connection.execute(m.postings.insert().values(
                    id=f"posting-{job_id}", job_id=job_id,
                    source="https://source-1.example/jobs",
                    source_url="https://source-1.example/jobs", source_job_id=job_id,
                    raw={}, fetched_at=now(), application_url=f"https://source-1.example/apply/{job_id}",
                ))
        staged = self._stage(job_ids=("job-a", "job-b"))
        consumed = consume_match_handoff(
            self.store, staged["handoff_id"],
            allow_source_less_discovery=False,
        )
        self.assertEqual(consumed["state"], "CONSUMED")
        matches = self._matches()
        self.assertEqual(set(matches), {"job-a", "job-b", "job-e"})
        self.assertNotIn("job-d", matches)
        self.assertIsInstance(matches["job-e"]["score"], (int, float))
        self.assertEqual(matches["job-e"]["profile_version"], self.version)

    def test_stage_is_atomic_idempotent_and_consumes_exact_deduped_candidates(self):
        staged = self._stage()
        handoff_id = identity(
            "pipeline-match-handoff-staged-v1", "op-1", "fixture",
            "source-1", "search-1",
        )
        self.assertEqual(staged["handoff_id"], handoff_id)
        self.assertEqual(staged["state"], "PENDING")
        self.assertEqual(staged["job_ids"], ["job-a", "job-b"])
        self.assertFalse(staged["external_submission_enabled"])
        self.assertEqual(len(self._events(MATCH_HANDOFF_STAGED_ACTION)), 1)

        repeated = self._stage()
        self.assertEqual(repeated["handoff_id"], handoff_id)
        self.assertEqual(repeated["job_ids"], ["job-a", "job-b"])
        self.assertEqual(len(self._events(MATCH_HANDOFF_STAGED_ACTION)), 1)

        with self.assertRaises(ValueError) as conflict:
            self._stage(job_ids=("job-a",))
        self.assertEqual(str(conflict.exception), "MATCH_HANDOFF_CONFLICT")
        self.assertEqual(self._matches(), {})

        self.store.engine.dispose()
        reopened = Store(self.url)
        try:
            pending = read_match_handoff(reopened, handoff_id)
            self.assertEqual(pending["state"], "PENDING")
            self.assertIsNone(pending["consumed_at"])
            found = find_operation_match_handoff(reopened, "op-1")
            self.assertEqual(found["handoff_id"], handoff_id)

            with patch.object(
                    matching, "recalculate", wraps=matching.recalculate) as recalc:
                consumed = consume_match_handoff(
                    reopened, handoff_id, allow_source_less_discovery=False,
                )
            self.assertFalse(consumed["replayed"])
            self.assertEqual(consumed["state"], "CONSUMED")
            self.assertEqual(consumed["matched_job_ids"], ["job-a", "job-b"])
            self.assertTrue(consumed["consumed_at"])
            kwargs = recalc.call_args.kwargs
            self.assertEqual(kwargs["candidate_job_ids"], ["job-a", "job-b"])
            self.assertEqual(kwargs["scoring_criteria"], self.criteria)
            self.assertIs(kwargs["allow_source_less_discovery"], False)
            self.assertEqual(kwargs["profile_version"], self.version)

            matches = self._matches()
            self.assertEqual(set(matches), {"job-a", "job-b"})
            self.assertNotIn("job-c", matches)
            for row in matches.values():
                self.assertIsInstance(row["score"], (int, float))
                self.assertTrue(0 <= row["score"] <= 100)
            self.assertEqual(
                len(self._events(MATCH_HANDOFF_CONSUMED_ACTION)), 1,
            )
            with patch.object(matching, "recalculate") as ignored:
                replay = consume_match_handoff(reopened, handoff_id)
            ignored.assert_not_called()
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["matched_job_ids"], ["job-a", "job-b"])
            self.assertEqual(
                len(self._events(MATCH_HANDOFF_CONSUMED_ACTION)), 1,
            )
            self.assertEqual(self._matches(), matches)
            completed = find_operation_match_handoff(reopened, "op-1")
            self.assertEqual(completed["state"], "CONSUMED")
            self.assertEqual(
                completed["consumed_at"], consumed["consumed_at"],
            )
        finally:
            reopened.engine.dispose()

    def test_consumption_pins_staged_profile_version_across_profile_edit(self):
        staged = self._stage(operation_id="op-profile-version")
        self.assertEqual(staged["profile_version"], self.version)
        changed = deepcopy(PROFILE)
        changed["name"] = "Changed Handoff Profile"
        self.store.save_profile(changed)
        current_version = self.store.profile("fixture")["version"]
        self.assertNotEqual(current_version, self.version)

        with patch.object(
                matching, "recalculate", wraps=matching.recalculate) as recalc:
            consumed = consume_match_handoff(self.store, staged["handoff_id"])
        self.assertEqual(consumed["profile_version"], self.version)
        self.assertEqual(consumed["state"], "CONSUMED")
        kwargs = recalc.call_args.kwargs
        self.assertEqual(kwargs["profile_version"], self.version)
        matches = self._matches()
        self.assertEqual(set(matches), {"job-a", "job-b"})
        for job_id, row in matches.items():
            self.assertEqual(row["profile_version"], self.version)
            self.assertEqual(row["id"], identity(job_id, "fixture", self.version))

        with patch.object(matching, "recalculate") as ignored, \
                self.assertRaises(ValueError) as conflict:
            consume_match_handoff(
                self.store, staged["handoff_id"],
                profile_version="0" * 64,
            )
        self.assertEqual(str(conflict.exception), "MATCH_HANDOFF_CONFLICT")
        ignored.assert_not_called()

    def test_cancelled_consumption_retries_across_reopen_without_wrong_profile_or_duplicate(self):
        staged = self._stage(operation_id="op-cancelled")
        changed = deepcopy(PROFILE)
        changed["name"] = "Edited Before Cancelled Retry"
        self.store.save_profile(changed)
        edited_version = self.store.profile("fixture")["version"]
        self.assertNotEqual(edited_version, self.version)
        original = matching.recalculate
        armed = {"cancelled": False}

        def recalculate_then_cancel(store, profile_id, **kwargs):
            result = original(store, profile_id, **kwargs)
            armed["cancelled"] = True
            return result

        def check():
            if armed["cancelled"]:
                raise OperationCancelled(
                    "Operation no longer authorized to continue",
                )

        with self.assertRaises(OperationCancelled):
            consume_match_handoff(
                self.store, staged["handoff_id"], check=check,
                recalculate_fn=recalculate_then_cancel,
            )
        self.assertEqual(
            read_match_handoff(self.store, staged["handoff_id"])["state"],
            "PENDING",
        )
        self.assertEqual(
            self._events(MATCH_HANDOFF_CONSUMED_ACTION, "op-cancelled"), [],
        )
        with self.store.engine.connect() as connection:
            rows = list(connection.execute(select(m.matches)).mappings())
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["profile_version"], self.version)
            self.assertEqual(
                row["id"], identity(row["job_id"], "fixture", self.version),
            )
            self.assertNotEqual(row["profile_version"], edited_version)

        self.store.engine.dispose()
        self.store = Store(self.url)
        consumed = consume_match_handoff(self.store, staged["handoff_id"])
        self.assertFalse(consumed["replayed"])
        self.assertEqual(consumed["profile_version"], self.version)
        with self.store.engine.connect() as connection:
            retried = list(connection.execute(select(m.matches)).mappings())
        self.assertEqual(
            sorted(row["id"] for row in retried),
            sorted(row["id"] for row in rows),
        )
        for row in retried:
            self.assertEqual(row["profile_version"], self.version)
            self.assertNotEqual(row["profile_version"], edited_version)
        self.assertEqual(
            len(self._events(MATCH_HANDOFF_CONSUMED_ACTION, "op-cancelled")), 1,
        )
        with patch.object(matching, "recalculate") as ignored:
            replay = consume_match_handoff(self.store, staged["handoff_id"])
        ignored.assert_not_called()
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(self._matches()), 2)
        self.assertEqual(
            len(self._events(MATCH_HANDOFF_CONSUMED_ACTION, "op-cancelled")), 1,
        )

    def test_consumed_replay_observes_authority_cutoff(self):
        staged = self._stage(operation_id="op-replay-cutoff")
        consumed = consume_match_handoff(self.store, staged["handoff_id"])
        self.assertEqual(consumed["state"], "CONSUMED")

        def cancelled():
            raise OperationCancelled(
                "Operation no longer authorized to continue",
            )

        with patch.object(matching, "recalculate") as ignored, \
                self.assertRaises(OperationCancelled):
            consume_match_handoff(
                self.store, staged["handoff_id"], check=cancelled,
            )
        ignored.assert_not_called()
        self.assertEqual(
            len(self._events(MATCH_HANDOFF_CONSUMED_ACTION, "op-replay-cutoff")),
            1,
        )

    def test_validation_and_unknown_handoffs_fail_closed_without_echo(self):
        with self.assertRaises(ValueError) as bad_jobs:
            self._stage(job_ids=("job-a", ""))
        self.assertEqual(str(bad_jobs.exception), "MATCH_HANDOFF_JOB_IDS_INVALID")
        too_many = tuple(f"job-{index}" for index in range(10_001))
        with self.assertRaises(ValueError) as many_jobs:
            self._stage(job_ids=too_many)
        self.assertEqual(str(many_jobs.exception), "MATCH_HANDOFF_JOB_IDS_INVALID")
        with self.assertRaises(ValueError) as bad_criteria:
            self._stage(criteria=["not", "an", "object"])
        self.assertEqual(
            str(bad_criteria.exception), "MATCH_HANDOFF_CRITERIA_INVALID",
        )
        invalid_summary = _summary()
        invalid_summary.pop("duplicates")
        with self.assertRaises(ValueError) as bad_summary:
            self._stage(summary=invalid_summary)
        self.assertEqual(
            str(bad_summary.exception), "MATCH_HANDOFF_SUMMARY_INVALID",
        )
        with self.assertRaises(ValueError) as bad_count:
            self._stage(summary=_summary(jobs_seen=-1))
        self.assertEqual(
            str(bad_count.exception), "MATCH_HANDOFF_SUMMARY_INVALID",
        )
        self.assertEqual(self._events(MATCH_HANDOFF_STAGED_ACTION), [])
        self.assertIsNone(read_match_handoff(self.store, "missing-handoff"))
        self.assertIsNone(
            find_operation_match_handoff(self.store, "missing-operation"),
        )
        with self.assertRaises(ValueError) as missing:
            consume_match_handoff(self.store, "missing-handoff")
        self.assertEqual(str(missing.exception), "MATCH_HANDOFF_NOT_FOUND")

    def test_malformed_or_ambiguous_persisted_handoff_fails_closed(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id=identity("corrupt-handoff"),
                entity_id="op-corrupt",
                action=MATCH_HANDOFF_STAGED_ACTION,
                payload={"unexpected": True},
                timestamp=now(),
            ))
        with self.assertRaises(ValueError) as invalid:
            find_operation_match_handoff(self.store, "op-corrupt")
        self.assertEqual(str(invalid.exception), "MATCH_HANDOFF_INVALID")
        self.assertEqual(
            len(self._events(MATCH_HANDOFF_STAGED_ACTION, "op-corrupt")), 1,
        )

        first = self._stage(operation_id="op-ambiguous")
        with self.store.engine.begin() as connection:
            second_id = identity("second-handoff")
            second_payload = {
                "schema_version": 1,
                "handoff_id": second_id,
                "operation_id": "op-ambiguous",
                "profile_id": "fixture",
                "profile_version": self.version,
                "source_id": "source-2",
                "search_profile_id": "search-1",
                "job_ids": ["job-a"],
                "scoring_criteria": self.criteria,
                "collection_summary": _summary(),
                "external_submission_enabled": False,
            }
            connection.execute(m.audit.insert().values(
                id=second_id,
                entity_id="op-ambiguous",
                action=MATCH_HANDOFF_STAGED_ACTION,
                payload=second_payload,
                timestamp=now(),
            ))
        with self.assertRaises(ValueError) as ambiguous:
            find_operation_match_handoff(self.store, "op-ambiguous")
        self.assertEqual(
            str(ambiguous.exception), "MATCH_HANDOFF_SCOPE_MISMATCH",
        )


if __name__ == "__main__":
    unittest.main()
