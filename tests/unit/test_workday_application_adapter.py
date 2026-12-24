"""Contract tests for Workday's local, review-first adapter boundary."""
import json
import unittest
from unittest.mock import patch

from services.applications.adapters.workday import WorkdayApplicationAdapter
from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)


class WorkdayApplicationAdapterTests(unittest.TestCase):
    route_url = (
        "https://Acme.wd5.myworkdayjobs.com/en-US/AcmeCareers/job/"
        "San-Francisco/Software_Engineer_R12345?source=fixture"
    )

    def setUp(self):
        self.adapter = WorkdayApplicationAdapter()

    def test_normalizes_supported_tenant_locale_and_requisition_route(self):
        self.assertEqual(self.adapter.normalize_route({
            "provider": "workday", "url": self.route_url,
        }), {
            "provider": "workday",
            "tenant": "acme",
            "requisition": "R12345",
            "url": (
                "https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers/job/"
                "San-Francisco/Software_Engineer_R12345"
            ),
        })

    def test_normalizes_common_workday_requisition_id_forms(self):
        for raw_id, normalized_id in (
                ("JR1997186", "JR1997186"), ("R-277676", "R-277676"),
                ("R026344-1", "R026344-1"), ("2015207", "2015207")):
            with self.subTest(requisition=raw_id):
                route = self.adapter.normalize_route({
                    "provider": "workday",
                    "url": (
                        "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/"
                        f"Title_{raw_id.lower()}"
                    ),
                })
                self.assertEqual(route["requisition"], normalized_id)

    def test_rejects_malformed_foreign_credentialed_and_port_confused_routes(self):
        invalid_urls = (
            "http://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Title_R12",
            "https://acme.wd5.myworkdayjobs.com.attacker.test/en-US/Acme/job/Title_R12",
            "https://attacker.test/acme.wd5.myworkdayjobs.com/en-US/Acme/job/Title_R12",
            "https://user@acme.wd5.myworkdayjobs.com/en-US/Acme/job/Title_R12",
            "https://user:pass@acme.wd5.myworkdayjobs.com/en-US/Acme/job/Title_R12",
            "https://acme.wd5.myworkdayjobs.com:443/en-US/Acme/job/Title_R12",
            "https://acme.wd5.myworkdayjobs.com:8443/en-US/Acme/job/Title_R12",
            "https://wd5.myworkdayjobs.com/en-US/Acme/job/Title_R12",
            "https://acme.wd5.otherworkdayjobs.com/en-US/Acme/job/Title_R12",
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Title",
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Title_R12/extra",
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Title%2FR12",
            "https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Title_R12#section",
            "https://\u017fcme.wd5.myworkdayjobs.com/en-US/Acme/job/Title_R12",
            "https://acme.wd5.myworkdayjob\u017f.com/en-US/Acme/job/Title_R12",
        )
        for url in invalid_urls:
            with self.subTest(url=url):
                self.assertIsNone(self.adapter.normalize_route({
                    "provider": "workday", "url": url,
                }))
                self.assertIsNone(normalize_application_route("workday", url))

    def test_rejects_conflicting_provider_tenant_or_requisition_metadata(self):
        base = {"provider": "workday", "url": self.route_url}
        self.assertIsNone(self.adapter.normalize_route(dict(base, provider="lever")))
        self.assertIsNone(self.adapter.normalize_route(dict(base, tenant="other")))
        self.assertIsNone(self.adapter.normalize_route(dict(base, requisition="R999")))

    def test_capabilities_declare_only_local_review_and_keep_public_actions_disabled(self):
        self.assertEqual(self.adapter.capabilities(), {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_upload": False,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        })

    def test_registry_dispatches_workday_to_value_free_form_review(self):
        html = (
            '<form><label for="email">Email address</label>'
            '<input id="email" name="email" type="email" required value="PRIVATE_VALUE">'
            '</form>'
        )
        report = analyze_application_form("WORKDAY", html, route_url=self.route_url)
        self.assertEqual(set(report), {"status", "reason", "fields", "dynamic_review"})
        self.assertEqual({key: report[key] for key in ("status", "reason", "fields")}, {
            "status": "REVIEW_REQUIRED", "reason": "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED",
            "fields": [{"id": "email", "name": "email", "type": "email",
                        "required": True, "review_reason": "UNKNOWN_QUESTION"}],
        })
        from services.applications.workday_dynamic_review import validate_workday_dynamic_review
        envelope = validate_workday_dynamic_review(report["dynamic_review"])
        self.assertIsNotNone(envelope)
        self.assertEqual(envelope, report["dynamic_review"])
        self.assertNotIn("PRIVATE_VALUE", json.dumps(report))
        self.assertNotIn("Email address", json.dumps(report))
        self.assertEqual(normalize_application_route("workday", self.route_url)["provider"],
                         "workday")

    def test_unknown_sensitive_and_challenge_forms_require_human_review(self):
        unknown = analyze_application_form(
            "workday",
            '<form><label for="question">What do you enjoy learning?</label>'
            '<textarea id="question" name="question">PRIVATE_ANSWER</textarea></form>',
            route_url=self.route_url,
        )
        sensitive = analyze_application_form(
            "workday", '<form><input id="ssn" name="ssn"></form>',
            route_url=self.route_url,
        )
        challenge = analyze_application_form(
            "workday", '<form><div class="cf-turnstile">PRIVATE_CHALLENGE</div>'
            '<input id="email" name="email" type="email"></form>',
            route_url=self.route_url,
        )
        for report in (unknown, sensitive, challenge):
            self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(unknown["fields"][0]["review_reason"], "UNKNOWN_QUESTION")
        self.assertEqual(sensitive["fields"][0]["review_reason"], "SENSITIVE_FIELD")
        self.assertEqual(challenge["reason"], "CHALLENGE_PROTECTED")
        for secret in ("PRIVATE_ANSWER", "PRIVATE_CHALLENGE", "What do you enjoy learning?"):
            self.assertNotIn(secret, json.dumps((unknown, challenge)))


    def test_unknown_provider_and_invalid_workday_route_fail_closed(self):
        unsupported = analyze_application_form("unknown", "<form></form>", route_url=self.route_url)
        invalid_route = analyze_application_form(
            "workday", "<form></form>", route_url="https://attacker.test/job/Title_R12",
        )
        self.assertEqual(unsupported["reason"], "PROVIDER_UNSUPPORTED")
        self.assertEqual(invalid_route["reason"], "ROUTE_UNSUPPORTED")


if __name__ == "__main__":
    unittest.main()


class WorkdayAdapterGateWiringTests(unittest.TestCase):
    """The adapter exposes the fail-closed gate classifier without new capability."""

    def setUp(self):
        self.adapter = WorkdayApplicationAdapter()

    def test_default_state_is_unknown_answer_human_review(self):
        self.assertEqual(self.adapter.classify_gate(), {
            "status": "HUMAN_REVIEW_REQUIRED", "reason": "UNKNOWN_ANSWER"})

    def test_authentication_gate_wins_and_does_not_authorize_actions(self):
        self.assertEqual(
            self.adapter.classify_gate(authentication_required=True, answer_known=True),
            {"status": "AUTHENTICATION_REQUIRED", "reason": "USER_AUTHENTICATION_REQUIRED"})
        caps = self.adapter.capabilities()
        self.assertIs(caps["live_form_interaction"], False)
        self.assertIs(caps["submission"], False)

    def test_ready_for_review_never_enables_submission(self):
        self.assertEqual(self.adapter.classify_gate(answer_known=True),
                         {"status": "READY_FOR_REVIEW", "reason": "SUPPORTED_KNOWN_ANSWER"})
        self.assertIs(self.adapter.capabilities()["submission"], False)

    def test_malformed_and_unknown_inputs_fail_closed(self):
        self.assertEqual(self.adapter.classify_gate(answer_known="yes"),
                         {"status": "HUMAN_REVIEW_REQUIRED", "reason": "INVALID_GATE_STATE"})
        with self.assertRaises(TypeError):
            self.adapter.classify_gate(password="x")

    def test_capabilities_unchanged_by_gate_wiring(self):
        self.assertNotIn("classify_gate", self.adapter.capabilities())


class WorkdayAdapterGateCheckTests(unittest.TestCase):
    """Existing navigation/auth signals map to gate flags; unclear means blocked."""

    URL = "https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers/job/X_R1/apply"
    CLEAR = {"authentication_required": False, "answer_known": True, "sensitive": False}

    def setUp(self):
        self.adapter = WorkdayApplicationAdapter()
        self.obs = {"url": self.URL, "headings": ["Review"], "field_labels": [],
                    "actions": []}

    def _known(self):
        from services.applications.adapters.workday_navigation import classify_step
        if classify_step(self.obs)["status"] != "KNOWN":
            from services.applications.adapters import workday_navigation as nav
            self.obs["headings"] = [next(iter(nav._HEADING_STEPS))]
        self.assertEqual(
            __import__("services.applications.adapters.workday_navigation",
                       fromlist=["x"]).classify_step(self.obs)["status"], "KNOWN")

    def test_all_signals_clear_is_cleared_but_capabilities_stay_off(self):
        self._known()
        gate = self.adapter.check_gate(self.obs, self.CLEAR)
        self.assertEqual(gate, {"status": "READY_FOR_REVIEW",
                                "reason": "SUPPORTED_KNOWN_ANSWER", "cleared": True})
        caps = self.adapter.capabilities()
        self.assertIs(caps["live_form_interaction"], False)
        self.assertIs(caps["submission"], False)

    def test_auth_required_blocks(self):
        self._known()
        gate = self.adapter.check_gate(self.obs, dict(self.CLEAR, authentication_required=True))
        self.assertEqual((gate["status"], gate["cleared"]), ("AUTHENTICATION_REQUIRED", False))

    def test_missing_or_malformed_auth_signal_requires_authentication(self):
        self._known()
        for signals in ({"answer_known": True, "sensitive": False}, None, "x"):
            with self.subTest(signals=signals):
                gate = self.adapter.check_gate(self.obs, signals)
                self.assertEqual((gate["status"], gate["cleared"]),
                                 ("AUTHENTICATION_REQUIRED", False))
        gate = self.adapter.check_gate(self.obs, dict(self.CLEAR, authentication_required="no"))
        self.assertEqual((gate["status"], gate["reason"], gate["cleared"]),
                         ("HUMAN_REVIEW_REQUIRED", "INVALID_GATE_STATE", False))

    def test_unknown_or_unsupported_page_blocks(self):
        for obs in ({}, None, {"url": self.URL, "headings": ["Mystery"]}):
            with self.subTest(obs=obs):
                gate = self.adapter.check_gate(obs, self.CLEAR)
                self.assertEqual((gate["reason"], gate["cleared"]),
                                 ("QUESTION_UNSUPPORTED", False))

    def test_stale_observation_blocks_as_changed_question(self):
        self._known()
        gate = self.adapter.check_gate(dict(self.obs, stale=True), self.CLEAR)
        self.assertEqual((gate["reason"], gate["cleared"]), ("QUESTION_CHANGED", False))

    def test_sensitive_and_unknown_answer_block_including_when_unreported(self):
        self._known()
        cases = {
            "SENSITIVE_ANSWER": [dict(self.CLEAR, sensitive=True), {
                "authentication_required": False, "answer_known": True}],
            "UNKNOWN_ANSWER": [dict(self.CLEAR, answer_known=False), {
                "authentication_required": False, "sensitive": False}],
        }
        for reason, variants in cases.items():
            for signals in variants:
                with self.subTest(reason=reason, signals=signals):
                    gate = self.adapter.check_gate(self.obs, signals)
                    self.assertEqual((gate["reason"], gate["cleared"]), (reason, False))

    def test_resume_requires_explicit_user_completion(self):
        self._known()
        resumed = dict(self.CLEAR, authentication_was_required=True)
        gate = self.adapter.check_gate(self.obs, resumed)
        self.assertEqual((gate["reason"], gate["cleared"]), ("USER_RESUME_UNCONFIRMED", False))
        gate = self.adapter.check_gate(self.obs, dict(resumed, user_completed_authentication=True))
        self.assertEqual((gate["status"], gate["cleared"]), ("SESSION_RESUMED", True))

    def test_malformed_resume_attestations_fail_closed(self):
        self._known()
        for signals in (
            dict(self.CLEAR, authentication_was_required=1),
            dict(self.CLEAR, authentication_was_required="yes"),
            dict(self.CLEAR, authentication_was_required="true"),
            dict(self.CLEAR, authentication_was_required=True,
                 user_completed_authentication=1),
            dict(self.CLEAR, authentication_was_required=True,
                 user_completed_authentication="yes"),
            dict(self.CLEAR, authentication_was_required=True,
                 user_completed_authentication="true"),
            dict(self.CLEAR, answer_known="yes"),
            dict(self.CLEAR, sensitive=1),
        ):
            with self.subTest(signals=signals):
                gate = self.adapter.check_gate(self.obs, signals)
                self.assertEqual(
                    gate,
                    {"status": "HUMAN_REVIEW_REQUIRED",
                     "reason": "INVALID_GATE_STATE", "cleared": False},
                )
                self.assertNotEqual(gate["status"], "READY_FOR_REVIEW")
