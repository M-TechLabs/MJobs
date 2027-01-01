"""Issue #136: stable REVIEW_REQUIRED readback and malformed persisted types.

This witness covers the locally verifiable preflight readback behaviors still
unclaimed after the malformed result/sensitivity guard:

- the ordinary mock adapter's policy-change stop persists REVIEW_REQUIRED
  without a browser or attempt, and application/dynamic-field readback stays
  stable across repeated reads and a store reopen;
- non-blocked FAIL/UNKNOWN preflights keep safe fields with a stable
  REVIEW_REQUIRED fingerprint and expected-fingerprint readback;
- malformed persisted result, sensitivity, mapping, section and legacy
  non-object audit payloads fail closed to the exact scoped REVIEW_REQUIRED
  empty response on repeated reads without answer echo or server errors.

Only synthetic offline fixtures and a local loopback mock ATS are used.
"""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import update

from apps.api.dynamic_application_fields import _BLOCKED_PREFLIGHT_REASONS
from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter
from services.discovery.pipeline import discover
from services.documents.answers import DEFAULT_ANSWER_CONFIDENCE_POLICY
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs


SENTINEL = "SYNTHETIC_ANSWER_VALUE_MUST_NOT_BE_ECHOED"
EMPTY_REVIEW_REQUIRED = {
    "profile_id": "fixture",
    "status": "REVIEW_REQUIRED",
    "fingerprint": None,
    "fields": [],
}


def _mapping(**overrides):
    row = {
        "field_id": "country",
        "question": "Country",
        "type": "select",
        "required": True,
        "visible": True,
        "depends_on": None,
        "options": ["United States", "Canada"],
        "repeatable": False,
        "type_explicit": True,
        "sensitivity": "STANDARD",
        "ambiguous": False,
        "supported": True,
        "manual_review_required": False,
        "current_value": SENTINEL,
    }
    row.update(overrides)
    return row


class DynamicApplicationFieldsPreflightReadback136Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-dynamic-preflight-readback-136-",
        )
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.db_url = f"sqlite:///{(self.root / 'preflight.db').as_posix()}"
        self.store = Store(self.db_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile["answers"].append({
            "id": "synthetic-answer",
            "question": "Synthetic validation question",
            "text": SENTINEL,
            "source": "Synthetic fixture",
            "verified": True,
            "user_approved": True,
            "confidence": 100,
        })
        self.store.save_profile(profile)

    def _base_report(self, application):
        return {
            "result": "UNKNOWN",
            "reason": "FORM_ANALYSIS_REQUIRES_REVIEW",
            "observed_at": "2026-12-27T00:00:00Z",
            "profile_version": application["profile_version"],
            "document_version": application["document_version"],
            "route_id": application["route_id"],
            "provider": "mock-ats",
            "tenant": "example",
            "requisition": "A",
            "metadata_fingerprint": "a" * 64,
            "optional_sections": [],
            "mappings": [_mapping()],
        }

    def _persist(self, application_id, payload):
        # Keep this synthetic record deterministic as the latest preflight even
        # when several cases are written within the same clock tick.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.audit).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
            ).values(timestamp="2000-01-01T00:00:00Z"))
            self.store._audit(
                connection, application_id,
                "APPLICATION_QUESTION_PREFLIGHT", payload,
            )

    @contextmanager
    def _client(self, origin):
        with TestClient(
            create_app(
                self.store, origin, self.root, operation_mode="FIXTURE",
            ),
            raise_server_exceptions=False,
        ) as client:
            yield client

    def _reopen_store(self):
        self.store.engine.dispose()
        self.store = Store(self.db_url)
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)

    def test_normal_mock_policy_change_review_required_readback_is_stable(self):
        with fixture_server() as origin:
            store = self.store
            root = self.root
            discover(store, origin, "fixture")
            verify_discovered_jobs(store)
            job = next(
                row for row in store.jobs("fixture")
                if row["requisition"] == "B"
            )
            application_id = prepare(store, job["id"], "fixture", root)
            record_mock_slot_reviews(store, application_id, origin)

            policies = [
                dict(DEFAULT_ANSWER_CONFIDENCE_POLICY),
                {
                    "minimum_saved_answer_confidence": 95,
                    "minimum_question_match_confidence": 0.85,
                },
            ]
            calls = []

            def policy_side_effect(*_args, **_kwargs):
                calls.append(1)
                return policies[min(len(calls) - 1, len(policies) - 1)]

            with patch(
                "services.applications.mock_adapter.get_answer_confidence_policy",
                side_effect=policy_side_effect,
            ), patch(
                "services.applications.mock_adapter.sync_playwright",
                side_effect=AssertionError("browser must not launch"),
            ) as browser:
                application = mock_adapter.apply_mock(
                    store, application_id, origin, root, submit=False,
                )
            browser.assert_not_called()
            self.assertEqual(len(calls), 2)
            self.assertEqual(application["state"], "REVIEW_REQUIRED")
            self.assertEqual(application["trace"][-1], "STALE_ANSWER_POLICY")
            self.assertEqual(store.count("application_attempts"), 0)

            application_url = (
                f"/profiles/fixture/applications/{application_id}"
            )
            fields_url = application_url + "/dynamic-fields"
            expected = {
                **EMPTY_REVIEW_REQUIRED,
                "application_id": application_id,
            }
            with self._client(origin) as client:
                detail = client.get(application_url)
                self.assertEqual(detail.status_code, 200, detail.text)
                preflight = detail.json()["question_preflight"]
                self.assertEqual(preflight["result"], "UNKNOWN")
                self.assertEqual(preflight["reason"], "STALE_ANSWER_POLICY")
                self.assertIs(preflight["is_current"], True)
                self.assertTrue(any(
                    blocker["category"] == "UNKNOWN_QUESTION"
                    and "UNKNOWN" in blocker["persisted_codes"]
                    and "STALE_ANSWER_POLICY" in blocker["persisted_codes"]
                    for blocker in detail.json()["review_blockers"]
                ))
                self.assertNotIn(SENTINEL, detail.text)
                self.assertNotIn("SYNTHETIC_PRIVATE_ERROR", detail.text)

                first = client.get(fields_url)
                self.assertEqual(first.status_code, 200, first.text)
                self.assertEqual(first.json(), expected)
                second = client.get(fields_url)
                self.assertEqual(second.status_code, 200, second.text)
                self.assertEqual(second.json(), expected)
                with_expected = client.get(
                    fields_url, params={"expected_fingerprint": "a" * 64},
                )
                self.assertEqual(with_expected.status_code, 200, with_expected.text)
                self.assertEqual(with_expected.json(), expected)
                self.assertNotIn(SENTINEL, first.text)
                self.assertNotIn("Country", first.text)

            self._reopen_store()
            with self._client(origin) as client:
                reopened_detail = client.get(application_url)
                self.assertEqual(
                    reopened_detail.status_code, 200, reopened_detail.text,
                )
                self.assertEqual(
                    reopened_detail.json()["question_preflight"]["reason"],
                    "STALE_ANSWER_POLICY",
                )
                self.assertIs(
                    reopened_detail.json()["question_preflight"]["is_current"],
                    True,
                )
                reopened_fields = client.get(fields_url)
                self.assertEqual(
                    reopened_fields.status_code, 200, reopened_fields.text,
                )
                self.assertEqual(reopened_fields.json(), expected)
                self.assertNotIn(SENTINEL, reopened_fields.text)

    def test_nonblocked_fail_and_unknown_keep_stable_safe_fields(self):
        with fixture_server() as origin:
            root = self.root
            discover(self.store, origin, "fixture")
            job_id = self.store.jobs("fixture")[0]["id"]
            application_id = prepare(self.store, job_id, "fixture", root)
            application = self.store.application(application_id)
            url = (
                f"/profiles/fixture/applications/{application_id}/dynamic-fields"
            )
            for result in ("FAIL", "UNKNOWN"):
                with self.subTest(result=result):
                    report = self._base_report(application)
                    report.update({
                        "result": result,
                        "mappings": [
                            _mapping(),
                            _mapping(
                                field_id="region",
                                question="Region",
                                depends_on="country",
                                options=["Oklahoma", "Texas"],
                                condition={
                                    "question_id": "country",
                                    "equals": "United States",
                                },
                            ),
                        ],
                    })
                    self._persist(application_id, report)
                    with self._client(origin) as client:
                        first = client.get(url)
                        self.assertEqual(first.status_code, 200, first.text)
                        body = first.json()
                        self.assertEqual(body["status"], "REVIEW_REQUIRED")
                        self.assertRegex(body["fingerprint"], r"^[0-9a-f]{64}$")
                        self.assertEqual(
                            [field["id"] for field in body["fields"]],
                            ["country", "region"],
                        )
                        self.assertNotIn(SENTINEL, first.text)
                        again = client.get(url)
                        self.assertEqual(again.status_code, 200, again.text)
                        self.assertEqual(again.json(), body)
                        current = client.get(
                            url,
                            params={"expected_fingerprint": body["fingerprint"]},
                        )
                        self.assertEqual(current.status_code, 200, current.text)
                        self.assertEqual(current.json(), body)

                    self._reopen_store()
                    with self._client(origin) as client:
                        reopened = client.get(url)
                        self.assertEqual(
                            reopened.status_code, 200, reopened.text,
                        )
                        self.assertEqual(reopened.json(), body)
                        self.assertNotIn(SENTINEL, reopened.text)

    def test_manual_review_dependency_values_are_redacted(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            job_id = self.store.jobs("fixture")[0]["id"]
            application_id = prepare(self.store, job_id, "fixture", self.root)
            application = self.store.application(application_id)
            url = f"/profiles/fixture/applications/{application_id}/dynamic-fields"
            for sensitive_field in ("country", "region"):
                for metadata in ("condition", "options_by"):
                    with self.subTest(sensitive_field=sensitive_field, metadata=metadata):
                        parent = _mapping()
                        child = _mapping(field_id="region", question="Region", depends_on="country")
                        target = parent if sensitive_field == "country" else child
                        target.update(sensitivity="SENSITIVE", manual_review_required=True)
                        if metadata == "condition":
                            child[metadata] = {"question_id": "country", "equals": SENTINEL}
                        else:
                            child[metadata] = {"question_id": "country", "choices": {SENTINEL: [SENTINEL]}}
                        report = self._base_report(application)
                        report["mappings"] = [parent, child]
                        self._persist(application_id, report)
                        with self._client(origin) as client:
                            response = client.get(url)
                            self.assertEqual(response.status_code, 200, response.text)
                            body = response.json()
                            self.assertEqual(body["status"], "REVIEW_REQUIRED")
                            dependent = next(field for field in body["fields"] if field["id"] == "region")
                            self.assertNotIn("condition", dependent)
                            self.assertNotIn("options_by", dependent)
                            self.assertEqual(dependent["options"], [])
                            self.assertFalse(dependent["supported"])
                            self.assertTrue(dependent["manual_review_required"])
                            self.assertNotIn(SENTINEL, response.text)

            parent = _mapping(sensitivity="SENSITIVE", manual_review_required=True)
            child = _mapping(field_id="region", question="Region", depends_on="country",
                             condition={"question_id": "country", "equals": "Canada"})
            grandchild = _mapping(field_id="city", question="City", depends_on="region",
                                  condition={"question_id": "region", "equals": SENTINEL})
            report = self._base_report(application)
            report["mappings"] = [grandchild, child, parent]
            self._persist(application_id, report)
            with self._client(origin) as client:
                response = client.get(url)
                self.assertEqual(response.status_code, 200, response.text)
                city = next(field for field in response.json()["fields"] if field["id"] == "city")
                self.assertTrue(city["manual_review_required"])
                self.assertFalse(city["supported"])
                self.assertNotIn("condition", city)
                self.assertNotIn(SENTINEL, response.text)

    def test_malformed_persisted_types_and_legacy_payloads_fail_closed_stably(self):
        with fixture_server() as origin:
            root = self.root
            discover(self.store, origin, "fixture")
            job_id = self.store.jobs("fixture")[0]["id"]
            application_id = prepare(self.store, job_id, "fixture", root)
            application = self.store.application(application_id)
            url = (
                f"/profiles/fixture/applications/{application_id}/dynamic-fields"
            )
            parent = _mapping()
            kind_object = _mapping(kind={"value": "select"})
            kind_object.pop("type")
            choices_nested_object = _mapping(
                choices=[{"value": "Canada"}],
            )
            choices_nested_object.pop("options")
            malformed = {
                "result_list": {"result": ["UNKNOWN"]},
                "result_object": {"result": {"value": "UNKNOWN"}},
                "result_int": {"result": 1},
                "result_bool": {"result": True},
                "result_none": {"result": None},
                "sensitivity_list": {
                    "mappings": [_mapping(sensitivity=["STANDARD"])],
                },
                "sensitivity_object": {
                    "mappings": [_mapping(sensitivity={"value": "STANDARD"})],
                },
                "sensitivity_int": {"mappings": [_mapping(sensitivity=1)]},
                "sensitivity_bool": {"mappings": [_mapping(sensitivity=True)]},
                "sensitivity_none": {"mappings": [_mapping(sensitivity=None)]},
                "dynamic_sensitivity_list": {
                    "dynamic_fields": [_mapping(sensitivity=["STANDARD"])],
                },
                "mapping_not_object": {"mappings": [["not-object"]]},
                "mapping_field_id_list": {
                    "mappings": [_mapping(field_id=["country"])],
                },
                "mapping_field_id_object": {
                    "mappings": [_mapping(field_id={"value": "country"})],
                },
                "mapping_label_object": {
                    "mappings": [_mapping(label={"value": "Country"})],
                },
                "mapping_type_list": {
                    "mappings": [_mapping(type=["select"])],
                },
                "mapping_kind_object": {"mappings": [kind_object]},
                "mapping_required_string": {
                    "mappings": [_mapping(required="true")],
                },
                "mapping_visible_list": {
                    "mappings": [_mapping(visible=["yes"])],
                },
                "mapping_depends_on_list": {
                    "mappings": [_mapping(depends_on=["country"])],
                },
                "mapping_options_dict": {
                    "mappings": [_mapping(options={"value": "Canada"})],
                },
                "mapping_options_nested": {
                    "mappings": [_mapping(options=[["Canada"]])],
                },
                "mapping_choices_nested_object": {
                    "mappings": [choices_nested_object],
                },
                "mapping_section_id_list": {
                    "mappings": [_mapping(section_id=["prior"])],
                },
                "mapping_repeatable_group_object": {
                    "mappings": [_mapping(repeatable_group={"id": "rows"})],
                },
                "mapping_repeatable_bounds_list": {
                    "mappings": [_mapping(
                        repeatable=True,
                        repeatable_group="rows",
                        repeatable_min_rows=[],
                        repeatable_max_rows=2,
                    )],
                },
                "mapping_repeatable_bounds_bool": {
                    "mappings": [_mapping(
                        repeatable=True,
                        repeatable_group="rows",
                        repeatable_min_rows=True,
                        repeatable_max_rows=2,
                    )],
                },
                "mapping_condition_list": {
                    "mappings": [_mapping(condition=[])],
                },
                "mapping_condition_equals_object": {
                    "mappings": [_mapping(
                        depends_on="country",
                        condition={
                            "question_id": "country",
                            "equals": {"value": "United States"},
                        },
                    )],
                },
                "mapping_options_by_list": {
                    "mappings": [_mapping(options_by=[])],
                },
                "mapping_options_by_nested_choices": {
                    "mappings": [
                        parent,
                        _mapping(
                            field_id="region",
                            question="Region",
                            depends_on="country",
                            options=["Oklahoma"],
                            options_by={
                                "question_id": "country",
                                "choices": {
                                    "United States": [["Canada"]],
                                },
                            },
                        ),
                    ],
                },
                "mapping_supported_list": {
                    "mappings": [_mapping(supported=["yes"])],
                },
                "mapping_manual_review_list": {
                    "mappings": [_mapping(manual_review_required=["no"])],
                },
                "mapping_ambiguous_list": {
                    "mappings": [_mapping(ambiguous=["no"])],
                },
                "optional_sections_string": {
                    "optional_sections": "not-a-list",
                },
                "optional_sections_item_not_object": {
                    "optional_sections": ["not-object"],
                },
                "optional_sections_mapping_non_mapping": {
                    "optional_sections": {"prior": []},
                },
                "optional_sections_section_id_list": {
                    "optional_sections": [{
                        "section_id": ["prior"],
                        "question_ids": ["country"],
                    }],
                },
                "optional_sections_label_object": {
                    "optional_sections": [{
                        "section_id": "prior",
                        "label": {"value": "Prior roles"},
                        "question_ids": ["country"],
                    }],
                },
                "optional_sections_field_ids_string": {
                    "optional_sections": [{
                        "section_id": "prior",
                        "question_ids": "country",
                    }],
                },
                "optional_sections_field_ids_nested": {
                    "optional_sections": [{
                        "section_id": "prior",
                        "question_ids": [["country"]],
                    }],
                },
                "optional_sections_flags_list": {
                    "optional_sections": [{
                        "section_id": "prior",
                        "question_ids": ["country"],
                        "required": [],
                    }],
                },
                "optional_sections_unknown_field": {
                    "optional_sections": [{
                        "section_id": "prior",
                        "question_ids": ["missing"],
                    }],
                },
            }
            for reason in _BLOCKED_PREFLIGHT_REASONS:
                malformed[f"blocked_{reason}_malformed"] = {
                    "reason": reason,
                    "metadata_fingerprint": None,
                    "result": ["UNKNOWN"],
                    "mappings": [
                        _mapping(sensitivity={"value": "STANDARD"}),
                    ],
                }
            legacy_payloads = {
                "legacy_list": [],
                "legacy_string": "SYNTHETIC_LEGACY_PAYLOAD",
                "legacy_int": 7,
                "legacy_bool": True,
                "legacy_none": None,
            }
            expected = {
                **EMPTY_REVIEW_REQUIRED,
                "application_id": application_id,
            }
            with self._client(origin) as client:
                for name, overrides in malformed.items():
                    with self.subTest(case=name):
                        report = self._base_report(application)
                        report.update(overrides)
                        self._persist(application_id, report)
                        first = client.get(url)
                        self.assertEqual(first.status_code, 200, first.text)
                        self.assertEqual(first.json(), expected)
                        second = client.get(url)
                        self.assertEqual(second.status_code, 200, second.text)
                        self.assertEqual(second.json(), expected)
                        self.assertNotIn("Country", first.text)
                        self.assertNotIn(SENTINEL, first.text)
                for name, payload in legacy_payloads.items():
                    with self.subTest(case=name):
                        self._persist(application_id, payload)
                        first = client.get(url)
                        self.assertEqual(first.status_code, 200, first.text)
                        self.assertEqual(first.json(), expected)
                        second = client.get(url)
                        self.assertEqual(second.status_code, 200, second.text)
                        self.assertEqual(second.json(), expected)
                        self.assertNotIn("Country", first.text)
                        self.assertNotIn(SENTINEL, first.text)


if __name__ == "__main__":
    unittest.main()
