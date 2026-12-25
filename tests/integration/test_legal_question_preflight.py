"""Legally significant profile values remain explicit and fail closed."""
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest
from fastapi.testclient import TestClient

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.applications.preflight import (
    build_preflight_result,
    latest_preflight,
    persist_preflight,
)
from services.discovery.pipeline import MockClient, discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import build_preflight_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


ROUTE = {"provider": "mock-ats", "tenant": "example", "requisition": "B"}


def question(label, path, question_id="legal-question"):
    return {
        "id": question_id,
        "label": label,
        "required": True,
        "requirements": {"profile_paths": [path]},
    }


def questionnaire(*questions):
    return {
        "provider": "mock-ats", "tenant": "example", "requisition": "B",
        "revision": 1, "questions": list(questions),
    }


class LegalQuestionPreflightTests(unittest.TestCase):
    def profile(self, work_authorization="Authorized to work in the United States",
                sponsorship_needs="NOT_REQUIRED"):
        return {
            **PROFILE,
            "preferences": {
                "work_authorization": work_authorization,
                "sponsorship_needs": sponsorship_needs,
            },
        }

    def evaluate(self, profile, item):
        metadata = questionnaire(item)
        return build_preflight_result(
            profile, ROUTE, metadata, {"resume", "cover-letter"}, application_id="app-legal",
            reviewed_answers=build_preflight_reviews(profile, "app-legal", ROUTE, metadata))

    def test_explicit_work_authorization_and_sponsorship_mappings_are_supported_without_echo(self):
        authorization = "Authorized to work in the United States"
        sponsorship = "NOT_REQUIRED"
        profile = self.profile(authorization, sponsorship)

        authorization_result = self.evaluate(
            profile, question("Are you legally authorized for employment in the United States?",
                              "preferences.work_authorization", "work-authorization"))
        sponsorship_result = self.evaluate(
            profile, question("Will you require sponsorship?",
                              "preferences.sponsorship_needs", "sponsorship"))

        self.assertEqual(authorization_result["result"], "PASS")
        self.assertEqual(sponsorship_result["result"], "PASS")
        self.assertEqual(authorization_result["mappings"][0]["profile_paths"],
                         ["preferences.work_authorization"])
        self.assertEqual(sponsorship_result["mappings"][0]["profile_paths"],
                         ["preferences.sponsorship_needs"])
        self.assertNotIn(authorization, str(authorization_result))
        self.assertNotIn(sponsorship, str(sponsorship_result))

    def test_exact_salary_expectations_mapping_is_supported_without_echo(self):
        salary = "USD 90000-110000 annually"
        profile = self.profile()
        profile["preferences"]["salary_expectations"] = salary

        result = self.evaluate(profile, question(
            "What are your salary expectations?", "preferences.salary_expectations",
            "salary-expectations"))

        self.assertEqual(result["result"], "PASS")
        self.assertEqual(result["mappings"][0]["profile_paths"],
                         ["preferences.salary_expectations"])
        self.assertNotIn(salary, str(result))

    def test_salary_expectations_rejects_incompatible_explicit_field_shapes(self):
        profile = self.profile()
        profile["preferences"]["salary_expectations"] = "USD 90000-110000 annually"
        for tag, input_type, options in (("input", "file", []),
                                         ("input", "checkbox", []),
                                         ("select", "select-one", ["Under 50k", "Over 200k"])):
            item = question("What are your salary expectations?",
                            "preferences.salary_expectations", "salary-shape")
            item.update(tag=tag, input_type=input_type, options=options)
            with self.subTest(tag=tag, input_type=input_type):
                result = self.evaluate(profile, item)
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertEqual(result["mappings"], [])
                self.assertNotIn(profile["preferences"]["salary_expectations"], str(result))

    def test_salary_expectations_rejects_contradictory_tag_input_type_pairs(self):
        profile = self.profile()
        profile["preferences"]["salary_expectations"] = "USD 90000-110000 annually"
        for tag, input_type in (("input", "textarea"), ("textarea", "checkbox")):
            item = question("What are your salary expectations?",
                            "preferences.salary_expectations", "salary-contradiction")
            item.update(tag=tag, input_type=input_type)
            with self.subTest(tag=tag, input_type=input_type):
                result = self.evaluate(profile, item)
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertEqual(result["mappings"], [])
                self.assertNotIn(profile["preferences"]["salary_expectations"], str(result))

    def test_salary_expectations_accepts_normal_absent_and_null_shape_metadata(self):
        profile = self.profile()
        profile["preferences"]["salary_expectations"] = "USD 90000-110000 annually"
        cases = (
            {"tag": "textarea", "input_type": None},
            {"tag": "input", "input_type": "text"},
            {"tag": "textarea"},
            {},
        )
        for index, shape in enumerate(cases):
            item = question("What are your salary expectations?",
                            "preferences.salary_expectations", f"salary-normal-{index}")
            item.update(shape)
            with self.subTest(shape=shape):
                result = self.evaluate(profile, item)
                self.assertEqual(result["result"], "PASS")
                self.assertNotIn(profile["preferences"]["salary_expectations"], str(result))

    def test_salary_expectations_accepts_explicit_text_input_shape(self):
        profile = self.profile()
        profile["preferences"]["salary_expectations"] = "USD 90000-110000 annually"
        item = question("What are your salary expectations?",
                        "preferences.salary_expectations", "salary-text")
        item.update(tag="input", input_type="text")
        result = self.evaluate(profile, item)
        self.assertEqual(result["result"], "PASS")
        self.assertNotIn(profile["preferences"]["salary_expectations"], str(result))

    def test_work_authorization_rejects_incompatible_explicit_field_shapes(self):
        authorization = "SYNTHETIC_AUTHORIZATION_VALUE_DO_NOT_ECHO"
        profile = self.profile(work_authorization=authorization)
        cases = (
            ("Are you authorized to work in the United States?",
             {"tag": "input", "input_type": "file"}),
            ("Are you permitted to work in the country of employment?",
             {"tag": "input", "input_type": "checkbox"}),
            ("Are you legally authorized for employment in the United States?",
             {"tag": "select", "input_type": "select-one", "options": ["Yes", "No"]}),
            ("Do you have legal permission to work in the United States?",
             {"type": "file"}),
            ("Are you authorized to work in the United States?",
             {"tag": "input", "input_type": "textarea"}),
            ("Are you authorized to work in the United States?",
             {"tag": "textarea", "input_type": "checkbox"}),
        )
        for index, (label, shape) in enumerate(cases):
            item = question(label, "preferences.work_authorization",
                            f"authorization-shape-{index}")
            item.update(shape)
            with self.subTest(label=label, shape=shape):
                result = self.evaluate(profile, item)
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertEqual(result["reason"], "UNMAPPED_REQUIRED_QUESTION")
                self.assertEqual(result["mappings"], [])
                self.assertNotIn(authorization, str(result))

    def test_work_authorization_accepts_matching_typed_and_untyped_controls(self):
        authorization = "SYNTHETIC_AUTHORIZATION_VALUE_DO_NOT_ECHO"
        profile = self.profile(work_authorization=authorization)
        cases = (
            {"tag": "input", "input_type": "text"},
            {"tag": "textarea", "input_type": None},
            {"tag": "textarea"},
            {},
        )
        for index, shape in enumerate(cases):
            item = question("Are you permitted to work in the country of employment?",
                            "preferences.work_authorization",
                            f"authorization-normal-{index}")
            item.update(shape)
            with self.subTest(shape=shape):
                result = self.evaluate(profile, item)
                self.assertEqual(result["result"], "PASS")
                self.assertEqual(result["mappings"][0]["profile_paths"],
                                 ["preferences.work_authorization"])
                self.assertNotIn(authorization, str(result))

    def test_sponsorship_rejects_incompatible_field_shapes_and_accepts_typed_controls(self):
        profile = self.profile(sponsorship_needs="NOT_REQUIRED")
        for tag, input_type, options in (("input", "file", []),
                                         ("input", "checkbox", []),
                                         ("select", "select-one", ["Yes", "No"])):
            item = question("Will you require sponsorship?",
                            "preferences.sponsorship_needs", "sponsorship-shape")
            item.update(tag=tag, input_type=input_type, options=options)
            with self.subTest(tag=tag, input_type=input_type):
                result = self.evaluate(profile, item)
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertEqual(result["reason"], "UNMAPPED_REQUIRED_QUESTION")
                self.assertEqual(result["mappings"], [])
                self.assertNotIn("NOT_REQUIRED", str(result))
        for index, shape in enumerate(({"tag": "input", "input_type": "text"},
                                       {"tag": "textarea", "input_type": None},
                                       {})):
            item = question("Will you require sponsorship?",
                            "preferences.sponsorship_needs",
                            f"sponsorship-normal-{index}")
            item.update(shape)
            with self.subTest(shape=shape):
                result = self.evaluate(profile, item)
                self.assertEqual(result["result"], "PASS")
                self.assertEqual(result["mappings"][0]["profile_paths"],
                                 ["preferences.sponsorship_needs"])
                self.assertNotIn("NOT_REQUIRED", str(result))

    def test_demographic_question_stays_held_even_with_select_metadata(self):
        result = self.evaluate(PROFILE, {
            "id": "country-select", "label": "Country of residence", "required": True,
            "requirements": {"answer_ids": ["country"]},
            "tag": "select", "input_type": "select-one",
            "options": ["Synthetic A", "Synthetic B"],
        })
        self.assertEqual(result["result"], "UNKNOWN")
        self.assertEqual(result["missing"][0]["question_id"], "country-select")

    def test_salary_expectations_mapping_fails_closed_for_unsupported_or_unusable_values(self):
        prompt = "What are your salary expectations?"
        cases = (
            ("What are your salary expectations and are you eligible for bonus?",
             "USD 90000-110000 annually"),
            (prompt, ""),
            (prompt, "not sure"),
        )
        for label, value in cases:
            profile = self.profile()
            profile["preferences"]["salary_expectations"] = value
            with self.subTest(label=label, value=value):
                result = self.evaluate(profile, question(
                    label, "preferences.salary_expectations", "salary-expectations"))
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertEqual(result["mappings"], [])
                if value:
                    self.assertNotIn(value, str(result))

        profile = self.profile()
        profile["preferences"]["salary_expectations"] = "USD 90000-110000 annually"
        mismapped = self.evaluate(profile, question(
            "What is your current compensation?", "preferences.salary_expectations",
            "unsupported-salary-prompt"))
        self.assertEqual(mismapped["result"], "UNKNOWN")
        self.assertEqual(mismapped["mappings"], [])
        self.assertNotIn(profile["preferences"]["salary_expectations"], str(mismapped))

    def test_missing_or_ambiguous_values_remain_unknown(self):
        item = question("Are you authorized to work in the United States?",
                        "preferences.work_authorization")
        for value in (
                "", "not sure", "unknown", "I am not sure whether I am authorized",
                "I think I am authorized to work", "probably authorized to work",
                "I expect to be authorized to work"):
            with self.subTest(value=value):
                result = self.evaluate(self.profile(work_authorization=value), item)
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertEqual(result["reason"], "LEGAL_PROFILE_VALUE_UNAVAILABLE")
                self.assertEqual(result["missing"], [{
                    "question_id": "legal-question",
                    "question": "Are you authorized to work in the United States?",
                }])

        result = self.evaluate(self.profile(sponsorship_needs="NOT_SPECIFIED"), question(
            "Will you require sponsorship?", "preferences.sponsorship_needs"))
        self.assertEqual(result["result"], "UNKNOWN")
        self.assertEqual(result["reason"], "LEGAL_PROFILE_VALUE_UNAVAILABLE")

    def test_unrelated_or_mismapped_legal_attestations_remain_unknown(self):
        profile = self.profile()
        cases = (
            question("Have you ever been convicted of a felony?",
                     "preferences.work_authorization", "criminal-history"),
            question("Are you authorized to work in the US, and have you ever been convicted of a felony?",
                     "preferences.work_authorization", "authorization-and-criminal-history"),
            question("Are you legally authorized to work in the US, and are you at least 18 years old?",
                     "preferences.work_authorization", "authorization-and-age"),
            question("Are you authorized to work in the US, and are you a US citizen?",
                     "preferences.work_authorization", "authorization-and-citizenship"),
            question("Are you authorized to work in the United States?",
                     "preferences.sponsorship_needs", "wrong-field"),
            question("Did you require sponsorship in a prior job?",
                     "preferences.sponsorship_needs", "historical-sponsorship"),
            {
                "id": "combined-fields", "label": "Are you authorized to work in the United States?",
                "required": True,
                "requirements": {"profile_paths": ["preferences.work_authorization",
                                                     "preferences.sponsorship_needs"]},
            },
            question("Are you authorized to work in the United States?", "work_authorization",
                     "unsupported-path"),
        )
        for item in cases:
            with self.subTest(question=item["id"]):
                result = self.evaluate(profile, item)
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertIn(result["reason"], {
                    "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION", "UNMAPPED_REQUIRED_QUESTION",
                })

    def test_authorization_plus_unrelated_legal_clause_stops_before_browser(self):
        authorization = "SYNTHETIC_AUTHORIZATION_VALUE_DO_NOT_ECHO"
        with tempfile.TemporaryDirectory() as directory, fixture_server() as origin:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'test.db').as_posix()}")
            store.migrate()
            store.save_profile(self.profile(work_authorization=authorization))
            discover(store, origin, "fixture")
            verify_discovered_jobs(store)
            job = next(row for row in store.jobs() if row["requisition"] == "B")
            application_id = prepare(store, job["id"], "fixture", root)

            item = question(
                "Are you authorized to work in the US, and have you ever been convicted of a felony?",
                "preferences.work_authorization", "authorization-and-criminal-history")
            metadata = questionnaire(item)

            class Response:
                status_code = 200

                @staticmethod
                def json():
                    return metadata

            original_get = MockClient.get

            def get_with_legal_question(client, url):
                if "/ats/questions/" in url:
                    return Response()
                return original_get(client, url)

            try:
                with patch.object(MockClient, "get", get_with_legal_question), \
                     patch.object(mock_adapter, "sync_playwright",
                                  side_effect=AssertionError("browser must not start")) as browser:
                    application = mock_adapter.apply_mock(
                        store, application_id, origin, root, submit=False)
                self.assertEqual(application["state"], "REVIEW_REQUIRED")
                self.assertEqual(store.count("application_attempts"), 0)
                browser.assert_not_called()
                stored = latest_preflight(store, application_id)
                self.assertEqual(stored["result"], "UNKNOWN")
                self.assertNotIn(authorization, str(stored))
            finally:
                store.engine.dispose()

    def test_combined_work_authorization_and_sponsorship_requires_both_classes(self):
        label = "Are you authorized to work in the US, and will you require sponsorship?"
        values = self.profile()
        for path in ("preferences.work_authorization", "preferences.sponsorship_needs"):
            with self.subTest(mapped_path=path):
                result = self.evaluate(values, question(label, path, "combined-legal"))
                self.assertEqual(result["result"], "UNKNOWN")
                self.assertNotIn(values["preferences"]["work_authorization"], str(result))
                self.assertNotIn(values["preferences"]["sponsorship_needs"], str(result))

    def test_combined_legal_question_stops_before_browser(self):
        authorization = "SYNTHETIC_AUTHORIZATION_VALUE_DO_NOT_ECHO"
        sponsorship = "NOT_REQUIRED"
        with tempfile.TemporaryDirectory() as directory, fixture_server() as origin:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'test.db').as_posix()}")
            store.migrate()
            store.save_profile(self.profile(work_authorization=authorization,
                                            sponsorship_needs=sponsorship))
            discover(store, origin, "fixture")
            verify_discovered_jobs(store)
            job = next(row for row in store.jobs() if row["requisition"] == "B")
            application_id = prepare(store, job["id"], "fixture", root)

            item = question(
                "Are you authorized to work in the US, and will you require sponsorship?",
                "preferences.work_authorization", "combined-legal")
            metadata = questionnaire(item)

            class Response:
                status_code = 200

                @staticmethod
                def json():
                    return metadata

            original_get = MockClient.get

            def get_with_legal_question(client, url):
                if "/ats/questions/" in url:
                    return Response()
                return original_get(client, url)

            try:
                with patch.object(MockClient, "get", get_with_legal_question), \
                     patch.object(mock_adapter, "sync_playwright",
                                  side_effect=AssertionError("browser must not start")) as browser:
                    application = mock_adapter.apply_mock(
                        store, application_id, origin, root, submit=False)
                self.assertEqual(application["state"], "REVIEW_REQUIRED")
                self.assertEqual(store.count("application_attempts"), 0)
                browser.assert_not_called()
                stored = latest_preflight(store, application_id)
                self.assertEqual(stored["result"], "UNKNOWN")
                self.assertNotIn(authorization, str(stored))
                self.assertNotIn(sponsorship, str(stored))
            finally:
                store.engine.dispose()

    def test_ordinary_question_mapping_still_works(self):
        ordinary_question = "Have you used Linux services?"
        profile = {
            **PROFILE,
            "answers": [
                {**answer, "question": ordinary_question} if answer["id"] == "remote" else answer
                for answer in PROFILE["answers"]
            ],
        }
        result = self.evaluate(profile, {
            "id": "remote", "label": ordinary_question, "required": True,
            "requirements": {"answer_ids": ["remote"]},
        })
        self.assertEqual(result["result"], "PASS")

    def test_preflight_persistence_redacts_profile_value_and_unknown_stops_before_browser(self):
        sensitive_value = "SYNTHETIC_LEGAL_PROFILE_VALUE_DO_NOT_PERSIST"
        with tempfile.TemporaryDirectory() as directory, fixture_server() as origin:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'test.db').as_posix()}")
            store.migrate()
            store.save_profile(self.profile(work_authorization=sensitive_value))
            discover(store, origin, "fixture")
            verify_discovered_jobs(store)
            job = next(row for row in store.jobs() if row["requisition"] == "B")
            application_id = prepare(store, job["id"], "fixture", root)

            item = question("Have you ever been convicted of a felony?",
                            "preferences.work_authorization", "criminal-history")
            metadata = questionnaire(item)

            class Response:
                status_code = 200

                @staticmethod
                def json():
                    return metadata

            original_get = MockClient.get

            def get_with_legal_question(client, url):
                if "/ats/questions/" in url:
                    return Response()
                return original_get(client, url)

            try:
                with patch.object(MockClient, "get", get_with_legal_question), \
                     patch.object(mock_adapter, "sync_playwright") as browser:
                    application = mock_adapter.apply_mock(
                        store, application_id, origin, root, submit=False)
                self.assertEqual(application["state"], "REVIEW_REQUIRED")
                self.assertEqual(store.count("application_attempts"), 0)
                browser.assert_not_called()
                stored = latest_preflight(store, application_id)
                self.assertEqual(stored["result"], "UNKNOWN")
                self.assertNotIn(sensitive_value, str(stored))
                with store.engine.connect() as connection:
                    rows = connection.execute(
                        m.audit.select().where(
                            m.audit.c.entity_id == application_id,
                            m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
                        )).mappings().all()
                self.assertEqual(len(rows), 1)
                self.assertNotIn(sensitive_value, str(rows[0]["payload"]))
            finally:
                store.engine.dispose()

    def test_user_approved_criminal_history_answer_stays_unknown_after_profile_put(self):
        marker = "SYNTHETIC_CRIMINAL_HISTORY_ANSWER_DO_NOT_ECHO"
        with tempfile.TemporaryDirectory() as directory, fixture_server() as origin:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'test.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("PERSONAL")
            store.save_profile(self.profile())
            client = TestClient(create_app(
                store, origin, root, operation_mode="PERSONAL",
            ))
            try:
                saved_profile = client.get("/profiles/fixture")
                self.assertEqual(saved_profile.status_code, 200, saved_profile.text)
                profile = saved_profile.json()
                answer = {
                    "id": "synthetic-criminal-history-answer",
                    "question": "Have you ever been convicted of a felony?",
                    "text": marker, "source": "Synthetic user-approved test fixture",
                    "verified": True, "user_approved": True, "confidence": 100,
                }
                payload = {
                    key: profile[key] for key in
                    ("id", "name", "email", "contact", "preferences")
                }
                payload["facts"] = [{
                    "id": row.get("fact_id", row["id"]), "kind": row["kind"],
                    "text": row["text"], "source": row["source"],
                    "confidence": row["confidence"], "verified": row["verified"],
                    "user_approved": row["user_approved"],
                } for row in profile["facts"]]
                answers = [{key: row[key] for key in
                            ("id", "question", "text", "source", "verified",
                             "user_approved", "confidence") if key in row}
                           for row in profile["answers"]]
                payload.update(expected_version=profile["version"], answers=[*answers, answer])
                put = client.put("/profiles", json=payload)
                self.assertEqual(put.status_code, 200, put.text)
                self.assertEqual(client.get("/profiles/fixture").json()["answers"][-1], answer)

                discover(store, origin, "fixture")
                verify_discovered_jobs(store)
                job = next(row for row in store.jobs() if row["requisition"] == "B")
                application_id = prepare(store, job["id"], "fixture", root)
                item = question(
                    "Have you ever been convicted of a felony?",
                    "preferences.work_authorization", "criminal-history",
                )
                metadata = questionnaire(item)

                class Response:
                    status_code = 200

                    @staticmethod
                    def json():
                        return metadata

                original_get = MockClient.get

                def get_with_legal_question(mock_client, url):
                    if "/ats/questions/" in url:
                        return Response()
                    return original_get(mock_client, url)

                with patch.object(MockClient, "get", get_with_legal_question), \
                     patch.object(mock_adapter, "sync_playwright") as browser:
                    application = mock_adapter.apply_mock(
                        store, application_id, origin, root, submit=False)
                self.assertEqual(application["state"], "REVIEW_REQUIRED")
                self.assertEqual(store.count("application_attempts"), 0)
                browser.assert_not_called()
                application_readback = client.get(
                    "/profiles/fixture/applications/" + application_id)
                self.assertEqual(application_readback.status_code, 200,
                                 application_readback.text)
                application_evidence = application_readback.json()
                evidence = application_evidence["question_preflight"]
                self.assertEqual(evidence["result"], "UNKNOWN")
                self.assertEqual(evidence["reason"], "UNEXPECTED_SENSITIVE_REQUIRED_QUESTION")
                self.assertNotIn(marker, str(application_evidence))
                other = dict(PROFILE, id="other", name="Other Fixture",
                             email="other@example.test", answers=[])
                store.save_profile(other)
                other_profile = client.get("/profiles/other")
                self.assertEqual(other_profile.status_code, 200, other_profile.text)
                self.assertEqual(other_profile.json()["answers"], [])
                wrong_profile = client.get("/profiles/other/applications/" + application_id)
                self.assertEqual(wrong_profile.status_code, 404)
                with store.engine.connect() as connection:
                    profile_events = connection.execute(m.audit.select().where(
                        m.audit.c.entity_id == "fixture",
                    )).mappings().all()
                self.assertNotIn(marker, str([row["payload"] for row in profile_events]))
                with store.engine.connect() as connection:
                    audit = connection.execute(m.audit.select().where(
                        m.audit.c.entity_id == application_id,
                        m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
                    )).mappings().one()
                self.assertNotIn(marker, str(audit["payload"]))
            finally:
                client.close()
                store.engine.dispose()

    def test_explicit_value_audit_round_trip_contains_mapping_but_not_value(self):
        sensitive_value = "SYNTHETIC_LEGAL_PROFILE_VALUE_DO_NOT_PERSIST"
        with tempfile.TemporaryDirectory() as directory:
            store = Store(f"sqlite:///{(Path(directory) / 'test.db').as_posix()}")
            store.migrate()
            store.save_profile(self.profile(work_authorization=sensitive_value))
            result = self.evaluate(self.profile(work_authorization=sensitive_value), question(
                "Are you authorized to work in the United States?",
                "preferences.work_authorization"))
            persist_preflight(store, "synthetic-application", result)
            reopened = Store(store.url)
            try:
                stored = latest_preflight(reopened, "synthetic-application")
                self.assertEqual(stored["result"], "PASS")
                self.assertEqual(stored["mappings"][0]["profile_paths"],
                                 ["preferences.work_authorization"])
                self.assertNotIn(sensitive_value, str(stored))
                with reopened.engine.connect() as connection:
                    payload = connection.execute(
                        m.audit.select().where(
                            m.audit.c.entity_id == "synthetic-application",
                            m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
                        )).mappings().one()["payload"]
                self.assertNotIn(sensitive_value, str(payload))
            finally:
                reopened.engine.dispose()
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
