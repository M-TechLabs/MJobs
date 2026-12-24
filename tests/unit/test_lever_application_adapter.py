import unittest
from unittest.mock import patch

from services.applications.adapters.lever import LeverApplicationAdapter


class LeverApplicationAdapterTests(unittest.TestCase):
    def test_regional_collector_tenant_matches_only_its_own_instance(self):
        adapter=LeverApplicationAdapter()
        for region,host in [('global','jobs.lever.co'),('eu','jobs.eu.lever.co')]:
            url=f'https://{host}/example/123e4567-e89b-12d3-a456-426614174000'
            route={'provider':'lever','url':url,'tenant':region+':example'}
            normalized=adapter.normalize_route(route)
            self.assertIsNotNone(normalized)
            self.assertEqual(normalized['tenant'],region+':example')
            other='eu' if region=='global' else 'global'
            self.assertIsNone(adapter.normalize_route(dict(route,tenant=other+':example')))

    def setUp(self):
        self.adapter = LeverApplicationAdapter()

    def test_normalizes_supported_public_lever_job_routes(self):
        normalized = self.adapter.normalize_route({
            "provider": "lever",
            "url": "https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000/apply?source=fixture",
        })

        self.assertEqual(normalized, {
            "provider": "lever",
            "tenant": "example",
            "requisition": "123e4567-e89b-12d3-a456-426614174000",
            "url": "https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000",
        })

    def test_normalizes_eu_lever_routes_without_changing_the_instance(self):
        normalized = self.adapter.normalize_route({
            "provider": "lever",
            "url": "https://jobs.eu.lever.co/Example/123E4567-E89B-12D3-A456-426614174000",
        })

        self.assertEqual(normalized["tenant"], "example")
        self.assertEqual(normalized["url"],
                         "https://jobs.eu.lever.co/example/123e4567-e89b-12d3-a456-426614174000")

    def test_rejects_untrusted_or_malformed_routes(self):
        invalid_routes = (
            {"provider": "greenhouse", "url": "https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000"},
            {"provider": "lever", "url": "http://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000"},
            {"provider": "lever", "url": "https://jobs.lever.co.attacker.test/example/123e4567-e89b-12d3-a456-426614174000"},
            {"provider": "lever", "url": "https://user@jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000"},
            {"provider": "lever", "url": "https://jobs.lever.co:443/example/123e4567-e89b-12d3-a456-426614174000"},
            {"provider": "lever", "url": "https://jobs.lever.co/example/not-a-posting-id"},
            {"provider": "lever", "url": "https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000/unknown"},
            {"provider": "lever", "url": "https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000/"},
            {"provider": "lever", "url": "https://jobs.lever.co/example%2fother/123e4567-e89b-12d3-a456-426614174000"},
        )

        for route in invalid_routes:
            with self.subTest(route=route):
                self.assertIsNone(self.adapter.normalize_route(route))

    def test_rejects_supplied_tenant_or_requisition_that_conflicts_with_url(self):
        url = "https://jobs.lever.co/example/123e4567-e89b-12d3-a456-426614174000"
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "lever", "url": url, "tenant": "other",
        }))
        self.assertIsNone(self.adapter.normalize_route({
            "provider": "lever", "url": url, "requisition": "other",
        }))

    def test_capabilities_are_explicit_and_keep_live_actions_disabled(self):
        self.assertEqual(self.adapter.capabilities(), {
            "route_normalization": True,
            "form_metadata_extraction": True,
            "human_review_for_uncertainty": True,
            "mock_fixture_field_fill": True,
            "mock_fixture_confirmation": True,
            "mock_fixture_upload": True,
            "document_upload": False,
            "live_form_interaction": False,
            "submission": False,
        })

    def test_sensitive_ambiguous_and_unknown_fields_require_human_review(self):
        standard = {"status": "PASS", "fields": [
            {"sensitivity": "STANDARD", "ambiguous": False, "name": "first_name"},
        ]}
        sensitive = {"status": "PASS", "fields": [
            {"sensitivity": "SENSITIVE", "ambiguous": False},
        ]}
        ambiguous = {"status": "PASS", "fields": [
            {"sensitivity": "STANDARD", "ambiguous": True},
        ]}

        self.assertFalse(self.adapter.requires_human_review(standard))
        self.assertTrue(self.adapter.requires_human_review(sensitive))
        self.assertTrue(self.adapter.requires_human_review(ambiguous))
        self.assertTrue(self.adapter.requires_human_review({"status": "UNKNOWN", "fields": []}))

    def test_unknown_custom_question_requires_human_review(self):
        analysis = {"status": "PASS", "fields": [{
            "sensitivity": "STANDARD", "ambiguous": False, "tag": "textarea",
            "id": "custom_q_982", "name": "custom_q_982",
            "labels": ["What should we know about you?"],
        }]}

        self.assertTrue(self.adapter.requires_human_review(analysis))

    def test_custom_accessible_prompt_overrides_known_email_identity(self):
        fields = (
            {
                "tag": "input", "input_type": "email", "sensitivity": "STANDARD",
                "ambiguous": False, "id": "email", "name": "email", "labels": [],
                "aria_label": "Why do you want to work here?",
            },
            {
                "tag": "input", "input_type": "email", "sensitivity": "STANDARD",
                "ambiguous": False, "id": "email", "name": "email", "labels": [],
                "placeholder": "Why do you want to work here?",
            },
            {
                "tag": "input", "input_type": "email", "sensitivity": "STANDARD",
                "ambiguous": False, "id": "email", "name": "email", "labels": [],
                "placeholder": "Email", "aria_label": "Why do you want to work here?",
            },
            {
                "tag": "input", "input_type": "email", "sensitivity": "STANDARD",
                "ambiguous": False, "id": "email", "name": "email", "labels": [],
                "aria_label": "هذا سؤال مخصص",
            },
        )
        for field in fields:
            with self.subTest(field=field):
                self.assertTrue(self.adapter.requires_human_review({
                    "status": "PASS", "fields": [field],
                }))
        known_prompt = {
            "tag": "input", "input_type": "email", "sensitivity": "STANDARD",
            "ambiguous": False, "id": "field_42", "name": "field_42", "labels": [],
            "aria_label": "Email address",
        }
        self.assertFalse(self.adapter.requires_human_review({
            "status": "PASS", "fields": [known_prompt],
        }))

    def test_known_visible_label_cannot_override_custom_accessible_prompts(self):
        base = {
            "tag": "input", "input_type": "email", "sensitivity": "STANDARD",
            "ambiguous": False, "id": "email", "name": "email", "labels": ["Email"],
        }
        blocked = (
            {**base, "aria_label": "Why do you want to work here?"},
            {**base, "placeholder": "Why do you want to work here?"},
            {**base, "placeholder": "Why do you want to work here?",
             "aria_label": "Email address"},
            {**base, "placeholder": "Email",
             "aria_label": "Why do you want to work here?"},
            {**base, "aria_label": "هذا سؤال مخصص"},
        )
        for field in blocked:
            with self.subTest(field=field):
                self.assertTrue(self.adapter.requires_human_review({
                    "status": "PASS", "fields": [field],
                }))
        allowed = (
            {**base, "placeholder": "Email", "aria_label": "Email address"},
            {**base, "labels": [], "placeholder": "Email"},
            {**base, "labels": [], "aria_label": "Email address"},
        )
        for field in allowed:
            with self.subTest(field=field):
                self.assertFalse(self.adapter.requires_human_review({
                    "status": "PASS", "fields": [field],
                }))

    @patch("services.applications.adapters.greenhouse.analyze_form_page")
    def test_analyze_page_reuses_the_shared_value_free_analyzer(self, analyzer):
        page = object()
        expected = {"status": "UNKNOWN", "reason": "NO_FORM", "fields": []}
        analyzer.return_value = expected

        self.assertEqual(self.adapter.analyze_page(page), expected)
        analyzer.assert_called_once_with(page)


if __name__ == "__main__":
    unittest.main()
