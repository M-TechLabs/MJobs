"""MJ-REQ-107: users declare legal values themselves; MJobs never fills them in."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
import uuid

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.domain.profile import LEGAL_DECLARATION_FIELDS
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.preflight import build_preflight_result
from services.career_profile.profile_access import (
    TASK_PATHS,
    ProfileAccessDenied,
    build_profile_context,
)
from tests.integration.test_legal_question_categories_107 import CATEGORIES
from tests.integration.test_legal_question_preflight import ROUTE, question, questionnaire
from tests.integration.test_spine import PROFILE

MARKER = "SYNTHETIC_DECLARATION_DO_NOT_ECHO"


class LegalDeclarationProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mjobs-legal-declaration-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.store = Store(f"sqlite:///{(root / 'profile.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def read(self):
        response = self.client.get("/profiles/" + PROFILE["id"])
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def put(self, preferences):
        saved = self.read()
        return self.client.put("/profiles", json={
            "id": saved["id"], "name": saved["name"], "email": saved["email"],
            "expected_version": saved["version"], "preferences": preferences,
            "facts": [{
                "id": row.get("fact_id", row["id"]), "kind": row["kind"],
                "text": row["text"], "source": row["source"],
                "confidence": row["confidence"], "verified": row["verified"],
                "user_approved": row["user_approved"],
            } for row in saved["facts"]],
        })

    def declare(self, values):
        response = self.put({**self.read()["preferences"], **values})
        self.assertEqual(response.status_code, 200, response.text)

    def preflight(self, field, label):
        return build_preflight_result(
            self.read(), ROUTE,
            questionnaire(question(label, f"preferences.{field}", "declared")),
            {"resume", "cover-letter"},
        )

    def test_the_five_declarations_are_the_tested_categories(self):
        self.assertEqual(tuple(field for field, _ in CATEGORIES), LEGAL_DECLARATION_FIELDS)

    def test_nothing_is_declared_until_the_user_declares_it(self):
        preferences = self.read()["preferences"]
        for field, label in CATEGORIES:
            with self.subTest(field=field):
                self.assertEqual(preferences[field], "")
                self.assertEqual(self.preflight(field, label)["reason"],
                                 "LEGAL_PROFILE_VALUE_UNAVAILABLE")

    def test_declare_read_back_and_withdraw(self):
        for field, label in CATEGORIES:
            with self.subTest(field=field):
                before = self.read()["version"]
                self.declare({field: f"  {MARKER}\n\t{field}\u00a0 "})
                saved = self.read()
                self.assertEqual(saved["preferences"][field], f"{MARKER} {field}")
                self.assertNotEqual(saved["version"], before)
                result = self.preflight(field, label)
                self.assertEqual(result["result"], "PASS")
                self.assertEqual(result["profile_version"], saved["version"])
                self.assertNotIn(MARKER, str(result))

                self.declare({field: "   "})
                self.assertEqual(self.read()["preferences"][field], "")
                self.assertEqual(self.preflight(field, label)["result"], "UNKNOWN")

    def test_client_omitting_declarations_does_not_erase_them(self):
        values = {field: f"{MARKER} {field}" for field in LEGAL_DECLARATION_FIELDS}
        self.declare(values)
        legacy = {key: value for key, value in self.read()["preferences"].items()
                  if key not in LEGAL_DECLARATION_FIELDS}
        for preferences in ({**legacy, "travel_preference": "Occasional"}, {}):
            with self.subTest(keys=len(preferences)):
                response = self.put(preferences)
                self.assertEqual(response.status_code, 200, response.text)
                saved = self.read()["preferences"]
                self.assertEqual({field: saved[field] for field in values}, values)

        direct = self.read()
        direct["preferences"] = {"travel_preference": "None"}
        self.store.save_profile(direct)
        saved = self.read()["preferences"]
        self.assertEqual({field: saved[field] for field in values}, values)

    def test_invalid_declarations_are_rejected_without_echo(self):
        before = self.read()["version"]
        for field in LEGAL_DECLARATION_FIELDS:
            for value in (f"{MARKER}\x00", f"{MARKER}\u200b", MARKER + "x" * 300, True, None):
                with self.subTest(field=field, value_type=type(value).__name__):
                    response = self.put({field: value})
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertNotIn(MARKER, response.text)
        self.assertEqual(self.read()["version"], before)

    def test_declared_values_stay_out_of_audit_and_ai_task_context(self):
        self.declare({field: f"{MARKER} {field}" for field in LEGAL_DECLARATION_FIELDS})
        for task in TASK_PATHS:
            for field in LEGAL_DECLARATION_FIELDS:
                for path in (f"preferences.{field}", "preferences"):
                    with self.subTest(task=task, path=path):
                        with self.assertRaises(ProfileAccessDenied):
                            build_profile_context(self.store, PROFILE["id"], task,
                                                  str(uuid.uuid4()), [path])
        with self.store.engine.connect() as connection:
            payloads = [row["payload"] for row in
                        connection.execute(m.audit.select()).mappings()]
        self.assertTrue(payloads)
        self.assertNotIn(MARKER, str(payloads))

    def test_declarations_do_not_change_job_match_inputs(self):
        before = self.read()
        self.declare({field: MARKER for field in LEGAL_DECLARATION_FIELDS})
        self.assertEqual(Store._match_input_projection(before),
                         Store._match_input_projection(self.read()))


if __name__ == "__main__":
    unittest.main()
