"""Conditional-field admission rejects unsupported or changed control identity."""
import copy
import unittest

from services.applications.mock_dynamic_review import _fields, _shape_observations
from tests.integration.test_spine import PROFILE


class MockDynamicFieldContractTests(unittest.TestCase):
    def setUp(self):
        self.row = {"question_id": "region", "question": "State or province", "supported": True,
            "sensitivity": "STANDARD", "ambiguous": False, "type": "select", "manual_review_required": False,
            "condition": {"question_id": "country", "equals": "United States"}, "answer_ids": ["state"],
            "options": ["Oklahoma", "Texas"]}
        self.control = {"question_id": "region", "id": "region", "name": "region", "tag": "select",
            "input_type": "select-one", "required": True, "repeatable": False,
            "label": "State or province", "options": [{"label": "Oklahoma", "value": "OK"}, {"label": "Texas", "value": "TX"}]}

    def test_exact_known_dropdown_keeps_value_mapping_not_guessed_answer(self):
        fields = _fields(PROFILE, {"mappings": [self.row]}, [self.control])
        self.assertEqual(fields[0]["options"][0], {"label": "Oklahoma", "value": "OK"})
        self.assertNotIn("value", fields[0])

    def test_changed_or_ambiguous_metadata_requires_review(self):
        changes = [{"question_id": "unknown"}, {"tag": "input"}, {"input_type": "select-multiple"},
            {"required": False}, {"repeatable": True}, {"label": "Account password"},
            {"name": 'x"]'}, {"options": [{"label": "Oklahoma", "value": "OK"}]},
            {"options": [{"label": "Oklahoma", "value": "same"}, {"label": "Texas", "value": "same"}]}]
        for change in changes:
            with self.subTest(change=change):
                self.assertIsNone(_fields(PROFILE, {"mappings": [self.row]}, [{**self.control, **change}]))
        for change in [{"sensitivity": "SENSITIVE"}, {"ambiguous": True}, {"supported": False},
                       {"answer_ids": ["a", "b"]}, {"profile_paths": ["password"]},
                       {"condition": {"question_id": "country", "equals": "Canada"}}]:
            with self.subTest(change=change):
                self.assertIsNone(_fields(PROFILE, {"mappings": [{**self.row, **change}]}, [self.control]))
        self.assertIsNone(_fields(PROFILE, {"mappings": [self.row]}, [self.control, self.control]))
        self.assertIsNone(_fields(PROFILE, {"mappings": [self.row, self.row]}, [self.control]))

    def test_unapproved_dependency_cannot_select_conditional_branch(self):
        profile = copy.deepcopy(PROFILE)
        profile["answers"][0]["user_approved"] = False
        self.assertIsNone(_fields(profile, {"mappings": [self.row]}, [self.control]))

    def test_optional_and_repeatable_selects_never_enter_refill_fields(self):
        for shape in ({"optional": True}, {"repeatable": True}):
            with self.subTest(shape=shape):
                self.assertIsNone(_fields(PROFILE, {"mappings": [self.row]},
                                          [{**self.control, **shape}]))

    def test_conditional_select_inside_optional_section_is_review_only(self):
        control = {**self.control, "optional": True,
                   "optional_section_id": "optional-details"}
        self.assertIsNone(_fields(PROFILE, {"mappings": [self.row]}, [control]))

    def test_legacy_descriptor_without_optional_key_remains_supported(self):
        self.assertEqual(len(_fields(PROFILE, {"mappings": [self.row]}, [self.control])), 1)

    def test_shape_observations_are_typed_bounded_and_value_free(self):
        controls = [
            {"question_id": "optional", "optional": True,
             "optional_section_id": "details", "label": "Private user text"},
            {"question_id": "experience", "repeatable": True,
             "repeatable_group": "work", "value": "Private user value"},
        ]
        self.assertEqual(_shape_observations(controls), [
            {"question_id": "optional", "kind": "OPTIONAL", "group": "details"},
            {"question_id": "experience", "kind": "REPEAT", "group": "work"},
        ])
        self.assertNotIn("Private", repr(_shape_observations(controls)))
        for bad in ([{**controls[0], "optional_section_id": "x" * 81}],
                    [{**controls[1], "repeatable_group": "bad group"}],
                    [{**controls[0], "optional": "yes"}],
                    [{**controls[0], "optional_section_id": None}]):
            with self.subTest(bad=bad):
                self.assertIsNone(_shape_observations(bad))
