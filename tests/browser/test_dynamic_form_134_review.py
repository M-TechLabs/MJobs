"""Light fixture and normal-workflow proof for #134 optional/repeatable shapes.

The browser suite already covers the protected dynamic-field API and the mounted
review UI. This file deliberately stays at the fixture and normal mock-preflight
boundary so it can run without Chromium; no employer POST, review POST or submit
POST is made.
"""
import hashlib
import os
import copy
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
import uuid

import httpx
from sqlalchemy import select

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_dynamic_review
from services.applications.form_analysis import analyze_questionnaire
from services.applications.mock_adapter import _include_question_shape, apply_mock
from services.applications.preflight import (
    build_dynamic_form_snapshot,
    build_preflight_result,
    latest_preflight,
)
from services.applications.rehearsal_store import RehearsalStoreError
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


# Captured from the pre-change baseline at 57d9e215. These are exact response
# bytes for the default fictional fixture, including the encrypted-session
# workflow's default route.
BASELINE_SHA256 = {
    "/ats/questions/B": "4ec18a80bf0b4c357833a0e4dc0810bc0f370b1d9c48fecb44840542cd3b5eeb",
    "/ats/apply/B": "f78e3211729b0d414ed87b437d66a34b0f5e8999fcc86e455f9f618ce3cc8699",
    "/ats/apply/B?flow=onepage": "ba13b892a945a249369ab3a21a85edeb6ed45e0abb681e4f40bb13a4a7ab8f43",
    "/ats/questions/A": "0aae7688b86dbc810e2934f3d2b24f95846e896d8900bb39eac17951f605a185",
}


class DynamicForm134FixtureTests(unittest.TestCase):
    def test_default_fixture_bytes_stay_compatible(self):
        with fixture_server() as origin:
            for path, expected in BASELINE_SHA256.items():
                response = httpx.get(origin + path)
                self.assertEqual(response.status_code, 200, path)
                self.assertEqual(hashlib.sha256(response.content).hexdigest(),
                                 expected, path)
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_dynamic_134_shapes_are_opt_in_bounded_and_value_free(self):
        with fixture_server() as baseline, fixture_server(scenario="dynamic-134") as dynamic:
            default_questions = httpx.get(baseline + "/ats/questions/B").json()
            self.assertEqual(len(default_questions["questions"]), 10)
            default_html = httpx.get(baseline + "/ats/apply/B").text
            self.assertNotIn("data-mjobs-optional-section", default_html)
            self.assertNotIn("data-mjobs-repeatable", default_html)

            questions = httpx.get(dynamic + "/ats/questions/B").json()
            self.assertEqual(len(questions["questions"]), 12)
            by_id = {question["id"]: question for question in questions["questions"]}
            self.assertEqual(by_id["country"]["tag"], "select")
            self.assertEqual(by_id["country"]["options"], ["United States", "Canada"])
            self.assertEqual(by_id["optional-details"]["optional_section_id"],
                             "optional-details")
            self.assertEqual(by_id["optional-details"]["optional_sections"],
                             ["optional-details"])
            self.assertIs(by_id["optional-details"]["required"], True)
            self.assertEqual(by_id["experience-role"]["repeatable_group"], "experience")
            self.assertIs(by_id["experience-role"]["repeatable"], True)
            self.assertEqual(by_id["experience-role"]["repeatable_min_rows"], 1)
            self.assertEqual(by_id["experience-role"]["repeatable_max_rows"], 3)
            self.assertEqual(by_id["experience-role"]["options"], ["Engineer", "Analyst"])

            combined = httpx.get(dynamic + "/ats/apply/B").text
            self.assertIn('data-mjobs-optional-section="optional-details"', combined)
            self.assertIn('data-mjobs-repeatable="experience"', combined)
            self.assertIn('name="optional-details"', combined)
            self.assertIn('name="experience-role-1"', combined)

            optional_only = httpx.get(dynamic + "/ats/apply/B?dynamic=optional").text
            self.assertIn("data-mjobs-optional-section", optional_only)
            self.assertNotIn("data-mjobs-repeatable", optional_only)
            repeatable_only = httpx.get(dynamic + "/ats/apply/B?dynamic=repeatable").text
            self.assertNotIn("data-mjobs-optional-section", repeatable_only)
            self.assertIn("data-mjobs-repeatable", repeatable_only)

            self.assertEqual(httpx.get(dynamic + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_normal_mock_preflight_marks_optional_and_repeatable_for_review(self):
        with fixture_server(scenario="dynamic-134") as origin:
            questions = httpx.get(origin + "/ats/questions/B").json()
            route = {"provider": "mock-ats", "tenant": "example",
                     "requisition": "B", "url": origin + "/ats/apply/B"}
            result = build_preflight_result(
                PROFILE, route, questions, {"resume", "cover-letter"},
                application_id="synthetic-134",
            )
            self.assertEqual(result["result"], "UNKNOWN")
            self.assertEqual(result["reason"], "UNMAPPED_REQUIRED_QUESTION")
            _include_question_shape(result, questions, analyze_questionnaire(questions))
            snapshot = build_dynamic_form_snapshot(result)
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot["optional_sections"],
                             [{"section_id": "optional-details",
                               "field_ids": ["optional-details"]}])
            self.assertEqual(snapshot["repeatable_groups"][0]["group_id"],
                             "experience")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_late_shapes_follow_supported_country_preflight(self):
        with fixture_server(scenario="dynamic-134-late") as origin:
            questions = httpx.get(origin + "/ats/questions/B").json()
            self.assertEqual(len(questions["questions"]), 10)
            country = next(row for row in questions["questions"] if row["id"] == "country")
            self.assertEqual(country["tag"], "select")
            self.assertEqual(country["options"], ["United States", "Canada"])
            result = build_preflight_result(
                PROFILE, {"provider": "mock-ats", "tenant": "example", "requisition": "B",
                          "url": origin + "/ats/apply/B"}, questions,
                {"resume", "cover-letter"}, application_id="synthetic-134-late",
            )
            self.assertEqual(result["result"], "PASS")
            html = httpx.get(origin + "/ats/apply/B?dynamic=late").text
            self.assertIn('id="country-dependent" hidden', html)
            self.assertIn('data-mjobs-optional-section="optional-details"', html)
            self.assertIn('data-mjobs-repeatable="experience"', html)
            self.assertIn("event.target.value !== 'United States'", html)
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})


@unittest.skipUnless(os.environ.get("MJOBS_RUN_DYNAMIC_134_WORKFLOW") == "1",
                     "explicit normal-workflow slot required")
class DynamicForm134WorkflowTests(unittest.TestCase):
    def setUp(self):
        # Keep the SQLite/documents fixture inside the workspace so it also
        # works under the sandbox, and remove it during teardown.
        self.root = ROOT / "outputs" / ("mj134-" + uuid.uuid4().hex)
        self.root.mkdir(parents=True)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)

    def tearDown(self):
        self.store.engine.dispose()
        shutil.rmtree(self.root, ignore_errors=True)

    def _prepared(self, origin):
        discover(self.store, origin, "fixture")
        job = next(row for row in self.store.jobs() if row["requisition"] == "B")
        return prepare(self.store, job["id"], "fixture", self.root)

    def test_normal_mock_preflight_requires_review_without_browser_or_posts(self):
        with fixture_server(scenario="dynamic-134") as origin:
            application_id = self._prepared(origin)
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("browser must not launch")):
                result = apply_mock(self.store, application_id, origin, self.root)

            self.assertEqual(result["state"], "REVIEW_REQUIRED")
            self.assertIn("QUESTION_PREFLIGHT_UNKNOWN", result["trace"])
            report = latest_preflight(self.store, application_id)
            self.assertEqual(report["result"], "UNKNOWN")
            self.assertEqual(report["reason"], "UNMAPPED_REQUIRED_QUESTION")
            self.assertTrue(report["is_current"])
            self.assertEqual(report["dynamic_form_metadata"]["optional_sections"],
                             [{"section_id": "optional-details",
                               "field_ids": ["optional-details"]}])
            self.assertEqual(report["dynamic_form_metadata"]["repeatable_groups"][0]["group_id"],
                             "experience")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
            self.assertEqual(httpx.get(origin + "/ats/receipts/" + application_id).json(),
                             {"status": "not_found"})

    def test_mock_dynamic_review_cannot_bind_optional_or_repeatable_yet(self):
        with fixture_server(scenario="dynamic-134") as origin:
            application_id = self._prepared(origin)
            apply_mock(self.store, application_id, origin, self.root)
            preflight = latest_preflight(self.store, application_id)
            controls = [
                {"question_id": "optional-details", "id": "optional-details",
                 "name": "optional-details", "tag": "input", "input_type": "text",
                 "required": True, "repeatable": False,
                 "optional": True, "optional_section_id": "optional-details",
                 "label": "Optional details", "options": []},
                {"question_id": "experience-role", "id": "experience-role-1",
                 "name": "experience-role-1", "tag": "select",
                 "input_type": "select-one", "required": True, "repeatable": True,
                 "repeatable_group": "experience", "label": "Prior role",
                 "options": [{"label": "Engineer", "value": "Engineer"},
                             {"label": "Analyst", "value": "Analyst"}]},
            ]

            reviewed = mock_dynamic_review.observe(
                self.store, application_id, preflight, controls)
            self.assertIs(reviewed["ready"], False)
            self.assertEqual(reviewed["blockers"],
                             ["MOCK_DYNAMIC_FIELDS_UNSUPPORTED"])
            self.assertIsNone(reviewed["latest_review"])
            self.assertIs(reviewed["submission_enabled"], False)
            self.assertEqual(reviewed["observations"], [
                {"question_id": "optional-details", "kind": "OPTIONAL", "group": "optional-details"},
                {"question_id": "experience-role", "kind": "REPEAT", "group": "experience"},
            ])
            self.assertNotIn("value", repr(reviewed["observations"]).lower())

            preview = mock_dynamic_review.preview(
                self.store, "fixture", application_id)
            self.assertRegex(preview["fingerprint"], r"^[0-9a-f]{64}$")
            self.assertEqual(preview["blockers"],
                             ["MOCK_DYNAMIC_FIELDS_UNSUPPORTED"])
            self.assertIs(preview["ready"], False)
            self.assertEqual(preview["observations"], reviewed["observations"])
            with self.assertRaises(RehearsalStoreError) as invalid_shape:
                mock_dynamic_review.observe(self.store, application_id, preflight, [
                    {"question_id": "optional-details", "optional": True,
                     "optional_section_id": "bad group"},
                ])
            self.assertEqual(str(invalid_shape.exception), "MOCK_DYNAMIC_SHAPE_INVALID")
            self.assertEqual(mock_dynamic_review.preview(
                self.store, "fixture", application_id)["fingerprint"], preview["fingerprint"])
            with self.assertRaises(RehearsalStoreError) as raised:
                mock_dynamic_review.acknowledge(
                    self.store, "fixture", application_id, "request-134",
                    preview["fingerprint"])
            self.assertEqual(str(raised.exception),
                             "MOCK_DYNAMIC_REVIEW_UNAVAILABLE")
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})

    def test_late_country_shapes_use_ordinary_observation_without_submit(self):
        with fixture_server(scenario="dynamic-134-late") as origin:
            application_id = self._prepared(origin)
            result = apply_mock(self.store, application_id, origin, self.root)
            self.assertEqual(result["state"], "REVIEW_REQUIRED")
            preflight = latest_preflight(self.store, application_id)
            self.assertEqual(preflight["result"], "PASS")
            self.assertEqual(preflight["dynamic_form_metadata"]["optional_sections"], [
                {"section_id": "optional-details", "field_ids": ["optional-details"]},
            ])
            self.assertEqual(preflight["dynamic_form_metadata"]["repeatable_groups"][0]["group_id"],
                             "experience")
            reviewed = mock_dynamic_review.read(self.store, "fixture", application_id)
            self.assertIs(reviewed["ready"], False)
            self.assertIs(reviewed["latest_review"], None)
            self.assertIs(reviewed["submission_enabled"], False)
            self.assertEqual(reviewed["observations"], [
                {"question_id": "optional-details", "kind": "OPTIONAL", "group": "optional-details"},
                {"question_id": "experience-role", "kind": "REPEAT", "group": "experience"},
            ])
            with self.store.engine.connect() as connection:
                payload = connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == mock_dynamic_review.ACTION,
                ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one()
            self.assertIs(payload["submission_enabled"], False)
            self.assertEqual(set(payload), {"version", "context", "metadata_fingerprint",
                                            "fields", "shapes", "shape_controls",
                                            "submission_enabled"})
            self.assertNotIn("value", repr(payload).lower())
            self.assertNotIn("United States", repr(payload))
            self.assertNotIn("Engineer", repr(payload))
            changed_profile = copy.deepcopy(PROFILE)
            changed_profile["name"] += " Changed"
            self.store.save_profile(changed_profile)
            stale = mock_dynamic_review.read(self.store, "fixture", application_id)
            self.assertIs(stale["ready"], False)
            self.assertIsNone(stale["latest_review"])
            self.assertIs(stale["submission_enabled"], False)
            self.assertIn("MOCK_DYNAMIC_INPUTS_CHANGED", stale["blockers"])
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
            self.assertEqual(httpx.get(origin + "/ats/receipts/" + application_id).json(),
                             {"status": "not_found"})


if __name__ == "__main__":
    unittest.main()
