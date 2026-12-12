"""Map terminal fixture discovery operations to durable history records."""
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.search_history import list_search_history, record_search_history
from services.discovery.search_history_events import build_search_history_record


PROFILE = {
    "id": "fixture",
    "name": "Synthetic Profile",
    "email": "synthetic@example.test",
    "answers": [],
    "facts": [],
}


class SearchHistoryEventTests(unittest.TestCase):

    def test_legacy_profile_terminal_receipt_preserves_identity_and_rejects_invalid_owners(self):
        profile_id = "legacy\x7fowner"
        self.store.save_profile({**PROFILE, "id": profile_id})
        record = build_search_history_record(
            self._operation(entity_id=profile_id), self._metadata(),
        )
        self.assertIsNotNone(record)
        self.assertEqual(record["profile_id"], profile_id)
        stored = record_search_history(self.store, record)
        self.assertEqual(list_search_history(self.store, profile_id)["runs"], [stored])
        for invalid in ("owner\x00id", "owner\ud800id", " "):
            with self.subTest(profile_id=invalid):
                self.assertIsNone(build_search_history_record(
                    self._operation(entity_id=invalid), self._metadata(),
                ))
        self.assertEqual(self._history_event_count(), 1)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-search-history-events-")
        self.database = Path(self.directory.name) / "events.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.save_profile(dict(PROFILE))

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def _operation(self, **overrides):
        return {
            "id": "fixture-operation-1",
            "kind": "DISCOVER",
            "entity_id": "fixture",
            "params": {
                "source_id": "fixture-source",
                "query": "systems administrator",
                "filters": {"remote": "REQUIRED"},
            },
            "state": "COMPLETED",
            "error": None,
            "attempt_count": 1,
            "last_attempt_at": "2026-10-09T10:00:00Z",
            "updated_at": "2026-10-09T10:01:00Z",
            **overrides,
        }

    def _metadata(self, **overrides):
        return {
            "source": "fixture-source",
            "query": "systems administrator",
            "filters": {"remote": "REQUIRED"},
            "results": 4,
            "new_jobs": 2,
            "duplicates": 2,
            "errors": [],
            **overrides,
        }

    def _history_event_count(self):
        with self.store.engine.connect() as connection:
            return len(connection.execute(select(m.audit.c.id).where(
                m.audit.c.action.in_(("SEARCH_RUN_COMPLETED", "SEARCH_RUN_FAILED")),
            )).all())

    def test_mismatched_campaign_and_saved_search_identity_is_rejected_before_persist(self):
        record = build_search_history_record(self._operation(params={
            "source_id": "fixture-source", "search_profile_id": "search-a",
        }), self._metadata())
        record["campaign_id"] = "search-b"
        record["campaign_snapshot"] = {
            "id": "search-b", "name": "Another campaign", "criteria": {},
            "source_ids": ["fixture-source"], "updated_at": "2026-10-09T09:00:00Z",
        }
        with self.assertRaisesRegex(ValueError, "SEARCH_HISTORY_CAMPAIGN_SNAPSHOT_INVALID"):
            record_search_history(self.store, record)
        self.assertEqual(self._history_event_count(), 0)

    def _campaign_operation(self, search_id="remote-it-ok", **overrides):
        return self._operation(params={
            "source_id": "fixture-source", "search_profile_id": search_id,
            "campaign_snapshot": {
                "id": search_id, "name": "Synthetic campaign",
                "criteria": {"remote": "REQUIRED"},
                "source_ids": ["fixture-source"],
                "updated_at": "2026-10-09T09:00:00Z",
            },
        }, **overrides)

    def test_campaign_and_posting_receipts_survive_reopen_and_idempotent_replay(self):
        self.store.save_profile({**PROFILE, "id": "other-profile"})
        for index, search_id in enumerate(("remote-it-ok", " infra ")):
            with self.subTest(search_id=search_id):
                record = build_search_history_record(
                    self._campaign_operation(search_id, id=f"campaign-run-{index}"),
                    self._metadata(posting_activity={"new": 2, "unchanged": 1, "updated": 1}),
                )
                self.assertEqual(record["search_profile_id"], search_id)
                self.assertEqual(record["campaign_id"], search_id)
                record_search_history(self.store, record)
                record_search_history(self.store, record)
                reopened = Store(f"sqlite:///{self.database.as_posix()}")
                try:
                    runs = list_search_history(reopened, "fixture", search_profile_id=search_id)["runs"]
                    self.assertEqual(len(runs), 1)
                    self.assertEqual(runs[0]["campaign_id"], search_id)
                    self.assertEqual(runs[0]["campaign_snapshot"]["id"], search_id)
                    self.assertEqual(runs[0]["campaign_snapshot"]["criteria"], {"remote": "REQUIRED"})
                    self.assertEqual(runs[0]["posting_activity"], {"new": 2, "unchanged": 1, "updated": 1})
                    self.assertEqual(runs[0]["duplicates"], 2)
                    self.assertEqual(list_search_history(reopened, "other-profile")["runs"], [])
                finally:
                    reopened.engine.dispose()
        self.assertEqual(self._history_event_count(), 2)

    def test_incomplete_campaign_pair_is_rejected_before_persist(self):
        for missing in ("campaign_id", "campaign_snapshot"):
            with self.subTest(missing=missing):
                record = build_search_history_record(self._campaign_operation(), self._metadata())
                del record[missing]
                with self.assertRaisesRegex(ValueError, "SEARCH_HISTORY_RECORD_INVALID"):
                    record_search_history(self.store, record)
        self.assertEqual(self._history_event_count(), 0)

    def test_bad_optional_posting_metrics_do_not_discard_valid_campaign_receipt(self):
        record = build_search_history_record(
            self._campaign_operation(),
            self._metadata(posting_activity={"new": 99, "unchanged": 1, "updated": 1}),
        )
        self.assertNotIn("posting_activity", record)
        self.assertEqual(record["campaign_id"], "remote-it-ok")
        record_search_history(self.store, record)
        self.assertEqual(list_search_history(self.store, "fixture")["runs"][0]["campaign_id"], "remote-it-ok")

    def test_completed_operation_maps_actual_source_query_filters_and_counts(self):
        record = build_search_history_record(
            self._operation(), self._metadata(source="actual-source"),
        )

        self.assertEqual(record, {
            "run_id": "fixture-operation-1:1",
            "profile_id": "fixture",
            "source": "actual-source",
            "query": "systems administrator",
            "filters": {"remote": "REQUIRED"},
            "started_at": "2026-10-09T10:00:00.000000+00:00",
            "finished_at": "2026-10-09T10:01:00.000000+00:00",
            "status": "COMPLETED",
            "results": 4,
            "new_jobs": 2,
            "duplicates": 2,
            "errors": [],
        })

    def test_saved_search_identity_is_retained_in_its_terminal_history_receipt(self):
        operation = self._operation(params={
            "source_id": "fixture-source",
            "search_profile_id": "remote-it-ok",
        })
        record = build_search_history_record(operation, self._metadata())

        self.assertEqual(record["search_profile_id"], "remote-it-ok")
        record_search_history(self.store, record)
        persisted = list_search_history(self.store, "fixture")["runs"]
        self.assertEqual(persisted[0]["search_profile_id"], "remote-it-ok")

    def test_invalid_saved_search_identity_is_omitted_from_history_receipt(self):
        operation = self._operation(params={
            "source_id": "fixture-source",
            "search_profile_id": "s" * 129,
        })
        record = build_search_history_record(operation, self._metadata())

        self.assertNotIn("search_profile_id", record)

    def test_terminal_saved_search_identity_is_preserved_verbatim(self):
        for index, search_id in enumerate((" infra ", "infra", " " + "\U0001f680" * 126 + " ")):
            with self.subTest(search_id=search_id):
                operation = self._operation(id=f"id-{index}", params={"search_profile_id": search_id})
                record = build_search_history_record(operation, self._metadata())
                self.assertEqual(record["search_profile_id"], search_id)
                record_search_history(self.store, record)
                scoped = list_search_history(self.store, "fixture", search_profile_id=search_id)
                self.assertEqual([run["run_id"] for run in scoped["runs"]], [record["run_id"]])

    def test_dead_lettered_operation_maps_to_failed_and_preserves_error(self):
        operation = self._operation(
            state="DEAD_LETTERED", error="SOURCE_UNAVAILABLE",
            dead_lettered_at="2026-10-09T10:01:30Z",
            updated_at="2026-10-09T10:01:30Z",
        )
        metadata = self._metadata(results=1, new_jobs=0, duplicates=0)
        metadata.pop("errors")
        record = build_search_history_record(operation, metadata)

        self.assertEqual(record["status"], "FAILED")
        self.assertEqual(
            record["finished_at"], "2026-10-09T10:01:30.000000+00:00",
        )
        self.assertEqual(record["errors"], ["SOURCE_UNAVAILABLE"])

    def test_cancelled_operation_remains_cancelled_in_history(self):
        operation = self._operation(state="CANCELLED", error="CANCEL_REQUESTED")
        record = build_search_history_record(operation, self._metadata())
        self.assertEqual(record["status"], "CANCELLED")
        self.assertEqual(record["errors"], ["CANCEL_REQUESTED"])

    def test_unknown_descriptors_and_counts_remain_unknown(self):
        operation = self._operation(params={})
        record = build_search_history_record(operation, self._metadata(
            source=None, query=None, filters=None, results=None,
            new_jobs=None, duplicates=None,
        ))
        self.assertEqual(record["source"], "UNKNOWN")
        self.assertEqual(record["query"], "")
        self.assertEqual(record["filters"], {})
        self.assertIsNone(record["results"])
        self.assertIsNone(record["new_jobs"])
        self.assertIsNone(record["duplicates"])
        self.assertEqual(build_search_history_record(
            operation, self._metadata(results=0, new_jobs=0, duplicates=0),
        )["results"], 0)
        self.assertIsNone(build_search_history_record(
            self._operation(state="RUNNING"), self._metadata(),
        ))
        self.assertIsNone(build_search_history_record(
            self._operation(params={"rescore_only": True}), self._metadata(),
        ))
        self.assertEqual(self._history_event_count(), 0)

    def test_repeated_event_for_one_operation_attempt_does_not_duplicate_history(self):
        operation = self._operation()
        metadata = self._metadata()
        first = build_search_history_record(operation, metadata)
        retry = build_search_history_record(operation, metadata)
        self.assertEqual(first, retry)

        record_search_history(self.store, first)
        record_search_history(self.store, retry)

        history = list_search_history(self.store, "fixture")
        self.assertEqual(len(history["runs"]), 1)
        self.assertEqual(history["runs"][0]["run_id"], "fixture-operation-1:1")
        self.assertEqual(self._history_event_count(), 1)

    def test_search_campaign_configuration_is_snapshotted_and_replay_safe(self):
        snapshot = {
            "id": "systems-search",
            "name": "Systems roles",
            "criteria": {"include_titles": ["Systems Administrator"]},
            "source_ids": ["fixture-source"],
            "updated_at": "2026-10-08T09:00:00Z",
        }
        operation = self._operation(params={
            **self._operation()["params"],
            "search_profile_id": "systems-search",
            "campaign_snapshot": snapshot,
        })

        record = build_search_history_record(operation, self._metadata())
        self.assertEqual(record["campaign_id"], "systems-search")
        self.assertEqual(record["campaign_snapshot"], snapshot)
        persisted = record_search_history(self.store, record)
        self.assertEqual(persisted["campaign_snapshot"]["updated_at"],
                         "2026-10-08T09:00:00.000000+00:00")
        self.assertEqual(record_search_history(self.store, persisted), persisted)

        snapshot["name"] = "Changed after the run"
        history = list_search_history(self.store, "fixture")
        self.assertEqual(len(history["runs"]), 1)
        self.assertEqual(history["runs"][0]["campaign_snapshot"]["name"], "Systems roles")
        self.assertEqual(self._history_event_count(), 1)

    def test_campaign_snapshot_rejects_mismatched_ids_and_sensitive_settings(self):
        snapshot = {
            "id": "systems-search",
            "name": "Systems roles",
            "criteria": {"include_titles": ["Systems Administrator"]},
            "source_ids": ["fixture-source"],
            "updated_at": "2026-10-08T09:00:00Z",
        }
        base = build_search_history_record(self._operation(params={
            **self._operation()["params"],
            "search_profile_id": "systems-search",
            "campaign_snapshot": snapshot,
        }), self._metadata())

        mismatch = {**base, "campaign_id": "different-search"}
        sensitive = {
            **base,
            "campaign_snapshot": {
                **snapshot, "criteria": {"api_token": "private-value"},
            },
        }
        for invalid in (mismatch, sensitive):
            with self.subTest(invalid=invalid["campaign_id"]):
                with self.assertRaises(ValueError):
                    record_search_history(self.store, invalid)
        self.assertEqual(self._history_event_count(), 0)

    def test_unknown_counts_persist_and_replay_without_becoming_zero(self):
        record = build_search_history_record(self._operation(), self._metadata(
            results=None, new_jobs=None, duplicates=None,
        ))

        self.assertEqual(record_search_history(self.store, record), record)
        self.assertEqual(record_search_history(self.store, record), record)
        persisted = list_search_history(self.store, "fixture")["runs"][0]
        self.assertIsNone(persisted["results"])
        self.assertIsNone(persisted["new_jobs"])
        self.assertIsNone(persisted["duplicates"])
        self.assertEqual(self._history_event_count(), 1)


if __name__ == "__main__":
    unittest.main()
