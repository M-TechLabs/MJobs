"""MJ-REQ-109: seven historical selections and the additive eighth task.

Synthetic model IDs exercise configuration, not model availability or inference.
"""

import copy
from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.data_export import export_profile_backup
from tests.integration.test_spine import PROFILE


# Keep the acceptance inventory independent of the implementation's AI_TASKS.
TASK_LABELS = (
    ("job_parsing", "Job parsing"),
    ("job_scoring", "Job scoring"),
    ("requirement_extraction", "Requirement extraction"),
    ("resume_tailoring", "Resume tailoring"),
    ("cover_letters", "Cover letters"),
    ("free_form_answers", "Free-form answers"),
    ("company_summarization", "Company summarization"),
)
LEARNING_PLAN_TASK = ("skill_gap_learning_plan", "Skill Gap Learning Plan")
FIRST_PROFILE = "seven-task-first"
SECOND_PROFILE = "seven-task-second"


def disabled_selections():
    return {task: {"provider": "disabled", "model": None}
            for task, _ in (*TASK_LABELS, LEARNING_PLAN_TASK)}


def model_selections(profile, revision=1):
    selections = {
        task: {"provider": "ollama", "model":
               f"synthetic-{profile}/{task.replace('_', '-')}:v{revision}"}
        for task, _ in TASK_LABELS
    }
    selections[LEARNING_PLAN_TASK[0]] = {"provider": "disabled", "model": None}
    return selections


def historical_model_selections(profile, revision=1):
    """Represent a pre-learning-plan profile with only its seven old rows."""
    return {task: {"provider": "ollama", "model":
                   f"synthetic-{profile}/{task.replace('_', '-')}:v{revision}"}
            for task, _ in TASK_LABELS}


def seed_profiles(store):
    for profile_id, name in ((FIRST_PROFILE, "Seven Task Alpha"),
                             (SECOND_PROFILE, "Seven Task Beta")):
        profile = copy.deepcopy(PROFILE)
        profile.update(id=profile_id, name=name, email=f"{profile_id}@example.test")
        store.save_profile(profile)


@contextmanager
def forbid_provider_requests():
    """Keep real provider validation while rejecting generation and HTTP I/O."""
    with patch.dict("os.environ", {"MJOBS_OLLAMA_BASE_URL": "http://127.0.0.1:11434"}), \
            patch("services.ai.providers.ollama.OllamaProvider.generate",
                  side_effect=AssertionError("settings must not generate")) as generate, \
            patch("httpx.HTTPTransport.handle_request",
                  side_effect=AssertionError("settings must not perform provider HTTP I/O")) as sync_io, \
            patch("httpx.AsyncHTTPTransport.handle_async_request",
                  side_effect=AssertionError("settings must not perform provider HTTP I/O")) as async_io:
        yield (generate, sync_io, async_io)


class SevenTaskSettingsAcceptanceTests(unittest.TestCase):
    def setUp(self):
        for guard in self.enterContext(forbid_provider_requests()):
            self.addCleanup(guard.assert_not_called)
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-seven-task-settings-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'settings.db').as_posix()}"
        self.store = Store(self.database_url)
        self.addCleanup(lambda: self.store.engine.dispose())
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        seed_profiles(self.store)
        self.client = self._client()
        self.addCleanup(lambda: self.client.close())

    def _client(self):
        return TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL"))

    def _reopen(self):
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.client = self._client()

    def _read(self, profile_id, expected):
        response = self.client.get(f"/profiles/{profile_id}/ai-task-settings")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["profile_id"], profile_id)
        self.assertEqual(response.json()["tasks"], expected)

    def _save(self, profile_id, selections):
        response = self.client.put(f"/profiles/{profile_id}/ai-task-settings",
                                   json={"tasks": selections})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["profile_id"], profile_id)
        self.assertEqual(response.json()["tasks"], selections)
        self.assertEqual(self.store.ai_task_settings(profile_id), selections)

    def test_seven_distinct_models_survive_save_and_reopen_for_two_profiles(self):
        first, second = model_selections("alpha"), model_selections("beta")
        self.assertEqual(sum(value["provider"] != "disabled" for value in first.values()), 7)
        self.assertEqual(sum(value["provider"] != "disabled" for value in second.values()), 7)
        with forbid_provider_requests() as guards:
            self._read(FIRST_PROFILE, disabled_selections())
            self._read(SECOND_PROFILE, disabled_selections())
            self._save(FIRST_PROFILE, first)
            self._read(SECOND_PROFILE, disabled_selections())
            self._save(SECOND_PROFILE, second)
            self._read(FIRST_PROFILE, first)

            # A fresh Store and app must read durable rows, not an in-memory map.
            self._reopen()
            self._read(FIRST_PROFILE, first)
            self._read(SECOND_PROFILE, second)
            self.assertEqual(self.store.ai_task_settings(FIRST_PROFILE), first)
            self.assertEqual(self.store.ai_task_settings(SECOND_PROFILE), second)
            for guard in guards:
                guard.assert_not_called()

    def test_each_task_can_change_and_disable_without_overwriting_other_selections(self):
        first, second = model_selections("alpha"), model_selections("beta")
        updated = model_selections("alpha", revision=2)
        with forbid_provider_requests() as guards:
            self._save(FIRST_PROFILE, first)
            self._save(SECOND_PROFILE, second)
            for task, _ in TASK_LABELS:
                with self.subTest(task=task, action="change model"):
                    first[task] = updated[task]
                    self._save(FIRST_PROFILE, first)
                    self._read(FIRST_PROFILE, first)
                    self._read(SECOND_PROFILE, second)
            self._reopen()
            self._read(FIRST_PROFILE, updated)
            self._read(SECOND_PROFILE, second)

            for task, _ in TASK_LABELS:
                with self.subTest(task=task, action="disable"):
                    first[task] = {"provider": "disabled", "model": None}
                    self._save(FIRST_PROFILE, first)
                    self._read(FIRST_PROFILE, first)
                    self._read(SECOND_PROFILE, second)
            self._reopen()
            self._read(FIRST_PROFILE, disabled_selections())
            self._read(SECOND_PROFILE, second)
            for guard in guards:
                guard.assert_not_called()

    def test_restored_settings_preserve_row_ids_and_atomic_saves(self):
        first, second = model_selections("alpha"), model_selections("beta")
        restored_models = model_selections("restored")

        def rows(profile_id):
            with self.store.engine.connect() as connection:
                return {
                    row["task"]: dict(row)
                    for row in connection.execute(select(m.ai_task_settings).where(
                        m.ai_task_settings.c.profile_id == profile_id,
                    )).mappings()
                }

        def setting_events(profile_id):
            with self.store.engine.connect() as connection:
                return [dict(row) for row in connection.execute(
                    select(m.audit.c.id, m.audit.c.payload).where(
                        m.audit.c.entity_id == profile_id,
                        m.audit.c.action == "SETTING_CHANGED",
                    ).order_by(m.audit.c.id),
                ).mappings()]

        with forbid_provider_requests() as guards:
            self._save(FIRST_PROFILE, first)
            self._save(SECOND_PROFILE, second)
            first_rows, second_rows = rows(FIRST_PROFILE), rows(SECOND_PROFILE)
            backup = export_profile_backup(self.store, FIRST_PROFILE, output_dir=self.root)
            preview = self.client.post("/profile-restores/preview", json={"backup": backup})
            self.assertEqual(preview.status_code, 200, preview.text)
            restored = self.client.post("/profile-restores", json={
                "backup": backup,
                "request_id": "seven-task-settings-restore-preservation",
                "expected_fingerprint": preview.json()["fingerprint"],
                "confirmed": True,
            })
            self.assertEqual(restored.status_code, 201, restored.text)
            restored_id = restored.json()["profile_id"]
            self.assertNotIn(restored_id, (FIRST_PROFILE, SECOND_PROFILE))
            restored_rows = rows(restored_id)
            restored_ids = {task: row["id"] for task, row in restored_rows.items()}
            self.assertEqual(set(restored_ids),
                             {task for task, _ in (*TASK_LABELS, LEARNING_PLAN_TASK)})
            self.assertTrue(all(row_id != identity(restored_id, task)
                                for task, row_id in restored_ids.items()))
            self._read(restored_id, disabled_selections())
            self.assertEqual(setting_events(restored_id), [])

            # Imported settings are disabled, but an ordinary save must still
            # update the existing logical rows without replacing opaque IDs.
            self._save(restored_id, disabled_selections())
            self.assertEqual(setting_events(restored_id), [])
            self._save(restored_id, restored_models)
            events = setting_events(restored_id)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["payload"], {})
            self._save(restored_id, restored_models)
            self.assertEqual(setting_events(restored_id), events)
            self.assertEqual(
                {task: row["id"] for task, row in rows(restored_id).items()},
                restored_ids,
            )

            before_rejection = rows(restored_id)
            invalid_api = copy.deepcopy(restored_models)
            invalid_api["job_parsing"] = {
                "provider": "ollama", "model": "synthetic-rejected-change:v2",
            }
            invalid_api["company_summarization"]["provider"] = "unsupported-provider"
            rejected = self.client.put(
                f"/profiles/{restored_id}/ai-task-settings", json={"tasks": invalid_api},
            )
            self.assertEqual(rejected.status_code, 422, rejected.text)
            self.assertEqual(rejected.json()["detail"]["code"], "AI_PROVIDER_UNSUPPORTED")
            self.assertEqual(rows(restored_id), before_rejection)
            self.assertEqual(setting_events(restored_id), events)

            # Rejecting a later Store entry must roll back a preceding valid
            # write, including its timestamp, without recording a change event.
            with self.assertRaisesRegex(ValueError, "^AI_TASK_CONFIG_INVALID$"):
                self.store.save_ai_task_settings(restored_id, {
                    "job_parsing": {
                        "provider": "ollama", "model": "synthetic-rollback:v2",
                    },
                    "company_summarization": {
                        "provider": "disabled", "model": None, "unexpected": True,
                    },
                })
            self.assertEqual(rows(restored_id), before_rejection)
            self.assertEqual(setting_events(restored_id), events)
            self.assertEqual(rows(FIRST_PROFILE), first_rows)
            self.assertEqual(rows(SECOND_PROFILE), second_rows)

            self._reopen()
            self._read(restored_id, restored_models)
            self._read(FIRST_PROFILE, first)
            self._read(SECOND_PROFILE, second)
            self.assertEqual(rows(restored_id), before_rejection)
            self.assertEqual(setting_events(restored_id), events)
            self.assertEqual(rows(FIRST_PROFILE), first_rows)
            self.assertEqual(rows(SECOND_PROFILE), second_rows)
            for guard in guards:
                guard.assert_not_called()

    def test_legacy_seven_task_profile_reads_eighth_task_as_disabled_without_mutation(self):
        legacy = historical_model_selections("legacy")
        self.store.save_ai_task_settings(FIRST_PROFILE, legacy)

        response = self.client.get(f"/profiles/{FIRST_PROFILE}/ai-task-settings")

        expected = {**legacy, LEARNING_PLAN_TASK[0]: {"provider": "disabled", "model": None}}
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["tasks"], expected)
        self.assertEqual(self.store.ai_task_settings(FIRST_PROFILE), legacy)


if __name__ == "__main__":
    unittest.main()
