"""Conditional-field admission rejects unsupported or changed control identity."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import delete, func, select, update

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_dynamic_review
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS
from services.applications.preflight import build_preflight_result, persist_preflight
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from services.applications.mock_dynamic_review import (
    _fields as fields_with_reviews, _normalize_shape_choice, _shape_authority,
    _shape_choice_details as details_with_reviews, _shape_observations,
)
from tests.answer_approval_fixtures import approvals_for, reviews_for


def _reviews(profile, preflight):
    """The user reviewed each seeded answer for every question on this form."""
    mappings = preflight.get("mappings", []) if isinstance(preflight, dict) else []
    questions = [*MOCK_ANSWER_SLOTS.items(), *(
        (row.get("question_id"), row.get("question"))
        for row in mappings if isinstance(row, dict))]
    return [review for question_id, question in questions
            for review in reviews_for(profile["answers"], question, question_id=question_id)]


def _fields(profile, preflight, controls):
    return fields_with_reviews(profile, preflight, controls, _reviews(profile, preflight))


def _shape_choice_details(profile, preflight, controls):
    return details_with_reviews(profile, preflight, controls, _reviews(profile, preflight))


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

    def test_manual_shape_choice_is_versioned_ordered_unique_and_value_free(self):
        profile = copy.deepcopy(PROFILE)
        profile["answers"].extend([
            {"id": "state", "question": "State or province", "text": "Oklahoma",
             "source": "fictional-test-profile", "verified": True, "user_approved": True, "confidence": 100},
            {"id": "role-one", "question": "Remote role", "text": "yes",
             "source": "fictional-test-profile", "verified": True, "user_approved": True, "confidence": 100},
            {"id": "role-two", "question": "Approved fixture answer", "text": "Controlled fictional test application.",
             "source": "fictional-test-profile", "verified": True, "user_approved": True, "confidence": 100},
        ])
        answers = {item["id"]: item for item in profile["answers"]}
        optional = {**self.row, "question_id": "optional-region", "optional": True,
                    "optional_sections": ["details"]}
        repeat_one = {**self.row, "question_id": "experience-one", "question": answers["role-one"]["question"],
                      "answer_ids": ["role-one"], "options": [answers["role-one"]["text"]],
                      "optional": False, "optional_sections": [], "repeatable": True,
                      "repeatable_group": "experience", "repeatable_min_rows": 1,
                      "repeatable_max_rows": 2, "repeatable_group_required": True,
                      "repeatable_group_visible": True}
        repeat_two = {**self.row, "question_id": "experience-two", "question": answers["role-two"]["question"],
                      "answer_ids": ["role-two"], "options": [answers["role-two"]["text"]],
                      "optional": False, "optional_sections": [], "repeatable": True,
                      "repeatable_group": "experience", "repeatable_min_rows": 1,
                      "repeatable_max_rows": 2, "repeatable_group_required": True,
                      "repeatable_group_visible": True}
        def control(qid, **shape):
            return {"question_id": qid, "id": qid, "name": qid, "tag": "select",
                    "input_type": "select-one", "required": True, "repeatable": False,
                    "optional": False, "visible": True, "conditional": True, **shape}
        controls = [
            control("optional-region", required=False, optional=True,
                    optional_section_id="details"),
            control("experience-one", repeatable=True, repeatable_group="experience",
                    repeatable_row_id="row-one", repeatable_row_order=0),
            control("experience-two", repeatable=True, repeatable_group="experience",
                    repeatable_row_id="row-two", repeatable_row_order=1),
        ]
        details = _shape_choice_details(profile, {"mappings": [optional, repeat_one, repeat_two]}, controls)
        self.assertEqual(details["version"], 1)
        self.assertEqual([row["id"] for row in details["repeatable_groups"][0]["rows"]],
                         ["row-one", "row-two"])
        self.assertNotIn(answers["role-one"]["text"], repr(details))
        selection = {"version": 1, "optional_sections": ["details"],
                     "repeatable_groups": [{"id": "experience", "row_ids": ["row-one", "row-two"]}]}
        self.assertEqual(_normalize_shape_choice(selection, details), selection)
        self.assertIsNone(_normalize_shape_choice({**selection, "repeatable_groups": []}, details))
        self.assertIsNone(_normalize_shape_choice({**selection,
            "repeatable_groups": [{"id": "experience", "row_ids": ["row-two", "row-one"]}]}, details))
        self.assertIsNone(_normalize_shape_choice({**selection,
            "repeatable_groups": [{"id": "experience", "row_ids": ["row-one", "row-two", "row-three"]}]}, details))
        reordered = _shape_choice_details(profile, {"mappings": [optional, repeat_one, repeat_two]}, [
            controls[0], {**controls[1], "repeatable_row_order": 1},
            {**controls[2], "repeatable_row_order": 0}])
        self.assertEqual([row["id"] for row in reordered["repeatable_groups"][0]["rows"]],
                         ["row-two", "row-one"])
        self.assertIsNone(_shape_choice_details(profile,
            {"mappings": [optional, repeat_one, repeat_two]},
            [{**controls[0], "visible": False}, *controls[1:]]))
        reused = {**repeat_two, "answer_ids": ["role-one"], "question": answers["role-one"]["question"],
                  "options": [answers["role-one"]["text"]]}
        self.assertIsNone(_shape_choice_details(profile,
            {"mappings": [optional, repeat_one, reused]}, controls))

    def test_optional_mapped_field_with_greatest_weakness_is_not_selectable(self):
        profile = copy.deepcopy(PROFILE)
        profile["answers"].append({
            "id": "weakness", "question": "What is your greatest weakness?",
            "text": "Oklahoma", "source": "fictional-test-profile",
            "verified": True, "user_approved": True, "confidence": 100,
        })
        row = {**self.row, "question_id": "region", "question": "What is your greatest weakness?",
               "answer_ids": ["weakness"], "options": ["Oklahoma"],
               "optional": True, "optional_sections": ["details"]}
        control = {**self.control, "question_id": "region", "label": "What is your greatest weakness?",
                   "required": False, "optional": True, "optional_section_id": "details",
                   "visible": True, "conditional": True,
                   "options": [{"label": "Oklahoma", "value": "OK"}]}
        # Neither the profile flags nor a profile-level approval is a review.
        self.assertIsNone(details_with_reviews(profile, {"mappings": [row]}, [control]))
        self.assertIsNone(details_with_reviews(
            profile, {"mappings": [row]}, [control],
            approvals_for(profile["answers"], row["question"])))
        self.assertIsNotNone(_shape_choice_details(profile, {"mappings": [row]}, [control]))

    def test_unreviewed_answers_never_fill_or_offer_a_choice(self):
        self.assertIsNone(fields_with_reviews(PROFILE, {"mappings": [self.row]}, [self.control]))
        self.assertIsNone(fields_with_reviews(PROFILE, {"mappings": [self.row]}, [self.control], []))

    def test_thread_error_stage_and_subclass_classifiers_are_bounded_without_messages(self):
        from tests.browser.test_mock_dynamic_review import (
            _THREAD_ERROR_STAGE_ENUMS, _THREAD_ERROR_STAGE_RANGES, _apply_mock_line,
            _thread_error_enum, _thread_error_stage_from_frames,
        )
        from playwright._impl._errors import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError, TargetClosedError
        for first, last, stage in _THREAD_ERROR_STAGE_RANGES:
            with self.subTest(stage=stage, first=first, last=last):
                self.assertEqual(_thread_error_stage_from_frames([(True, first)]), stage)
                self.assertEqual(_thread_error_stage_from_frames([(True, last)]), stage)
        self.assertEqual(_thread_error_stage_from_frames([(True, 0)]), "OTHER")
        self.assertEqual(_thread_error_stage_from_frames([(True, 70000)]), "OTHER")
        record_line = _apply_mock_line("record_execution_context_opened(")
        self.assertEqual(_thread_error_stage_from_frames([(False, record_line)]), "OTHER")
        self.assertEqual(_thread_error_stage_from_frames([]), "OTHER")
        confirm_line = _apply_mock_line('"CONFIRMED", "VERIFY_CONFIRMATION"')
        dynamic_line = _apply_mock_line("shape_choice_matches_current(")
        self.assertEqual(_thread_error_stage_from_frames(
            [(False, confirm_line), (True, dynamic_line)]), "FORM_DYNAMIC")
        cases = [
            (PlaywrightError("secret raw text"), "PLAYWRIGHT_ERROR"),
            (PlaywrightTimeoutError("secret raw text"), "PLAYWRIGHT_TIMEOUT"),
            (TargetClosedError("secret raw text"), "PLAYWRIGHT_TARGET_CLOSED"),
            (TimeoutError("secret raw text"), "TIMEOUT_ERROR"),
            (KeyError("secret raw text"), "KEY_ERROR"),
            (TypeError("secret raw text"), "TYPE_ERROR"),
            (RuntimeError("secret raw text"), "RUNTIME_ERROR"),
            (ValueError("secret raw text"), "VALUE_ERROR"),
            (OSError("secret raw text"), "OS_ERROR"),
        ]
        for error, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(_thread_error_enum(error), expected)
                self.assertNotIn("secret", _thread_error_enum(error))
        class Error(Exception):
            pass
        self.assertEqual(_thread_error_enum(Error("secret raw text")), "OTHER")
        root = __import__("pathlib").Path(__file__).resolve().parents[2]
        helper = (root / "tests/browser/test_mock_dynamic_review.py").read_text(encoding="utf-8")
        helper = helper[helper.index("_THREAD_ERROR_CLASS_ENUMS = {"):helper.index("class ConditionalControlIdentityTests")]
        self.assertNotIn("f_locals", helper)
        self.assertNotIn("co_filename", helper)
        self.assertNotIn("co_name", helper)
        self.assertEqual([stage for _, _, stage in _THREAD_ERROR_STAGE_RANGES],
                         list(_THREAD_ERROR_STAGE_ENUMS[:-1]))
        for (first, last, _), (following, _, _) in zip(
                _THREAD_ERROR_STAGE_RANGES, _THREAD_ERROR_STAGE_RANGES[1:]):
            self.assertLessEqual(first, last)
            self.assertEqual(last + 1, following)
        for anchor, stage in (
                ("def apply_mock(", "PRE_CONTEXT"),
                ('start_step("NAVIGATE")', "NAVIGATE"),
                ("page.goto(", "NAVIGATE"),
                ("shape_choice_matches_current(", "FORM_DYNAMIC"),
                ("context.close()", "TERMINAL_CLOSE"),
                ("browser.close()", "TERMINAL_CLOSE")):
            with self.subTest(anchor=anchor):
                # browser.close() also appears on the launch failure path.
                after = _apply_mock_line("finally:", confirm_line) if stage == "TERMINAL_CLOSE" else 0
                line = _apply_mock_line(anchor, after)
                self.assertEqual(_thread_error_stage_from_frames([(True, line)]), stage)

    def test_context_site_and_message_patterns_are_bounded_without_raw_text(self):
        from tests.browser.test_mock_dynamic_review import (
            _THREAD_ERROR_SITE_RANGES, _THREAD_ERROR_SITE_ENUMS,
            _THREAD_ERROR_MESSAGE_PATTERNS, _apply_mock_line, _thread_error_site_from_frames,
            _thread_error_message_pattern, _thread_error_diagnostic_message,
        )
        from playwright._impl._errors import Error as PlaywrightError
        for first, last, site in _THREAD_ERROR_SITE_RANGES:
            with self.subTest(site=site, first=first, last=last):
                self.assertEqual(_thread_error_site_from_frames([(True, first)]), site)
                self.assertEqual(_thread_error_site_from_frames([(True, last)]), site)
        for anchor, site in (
                ("profile_use = DeferredProfileUse(", "RECORD_CONTEXT"),
                ("record_execution_context_opened(", "RECORD_CONTEXT"),
                ("context.route(", "ROUTE_REGISTRATION"),
                ("context.new_page()", "NEW_PAGE")):
            with self.subTest(anchor=anchor):
                line = _apply_mock_line(anchor)
                self.assertEqual(_thread_error_site_from_frames([(True, line)]), site)
        for anchor in ("launch_persistent_context(", "if debug_capture:",
                       "subscribe_debug_events(", 'start_step("NAVIGATE")'):
            with self.subTest(anchor=anchor):
                # debug_capture is also validated at the top of apply_mock.
                after = _apply_mock_line("with sync_playwright() as playwright:")
                line = _apply_mock_line(anchor, after)
                self.assertEqual(_thread_error_site_from_frames([(True, line)]), "OTHER")
        route_line = _apply_mock_line("context.route(")
        self.assertEqual(_thread_error_site_from_frames([(False, route_line)]), "OTHER")
        self.assertEqual(_thread_error_site_from_frames([]), "OTHER")
        self.assertEqual(set(_THREAD_ERROR_SITE_ENUMS),
                         {"RECORD_CONTEXT", "ROUTE_REGISTRATION", "NEW_PAGE", "DEFAULT_TIMEOUT", "OTHER"})
        self.assertEqual(set(_THREAD_ERROR_MESSAGE_PATTERNS),
                         {"PID_THREAD_PRESSURE", "SHARED_MEMORY", "TARGET_CLOSED", "TRANSPORT_PERMISSION", "OTHER"})
        resources = {
            "pids_current_peak": 7, "pids_events_max_initial": 1, "pids_events_max_final": 2,
            "memory_events_max_initial": 3, "memory_events_max_final": 4,
            "memory_events_oom_kill_initial": 5, "memory_events_oom_kill_final": 6,
            "shm_free_mib_min": 8,
        }
        patterns = [
            (PlaywrightError("browserType.launch: Target page, context or browser has been closed"), "TARGET_CLOSED"),
            (PlaywrightError("/dev/shm/chromium: No space left on device"), "SHARED_MEMORY"),
            (PlaywrightError("pthread_create failed: Resource temporarily unavailable"), "PID_THREAD_PRESSURE"),
            (PlaywrightError("Permission denied: transport connection closed"), "TRANSPORT_PERMISSION"),
            (PlaywrightError("SECRET_RAW_PLAYWRIGHT_TEXT"), "OTHER"),
        ]
        for error, expected in patterns:
            with self.subTest(expected=expected):
                self.assertEqual(_thread_error_message_pattern(error), expected)
                message = _thread_error_diagnostic_message(error, resources)
                tokens = message.split(":")
                self.assertEqual(len(tokens), 14)
                self.assertEqual(tokens[0], "THREAD_INSPECTION_ERROR")
                self.assertEqual(tokens[1], "PLAYWRIGHT_ERROR")
                self.assertEqual(tokens[4], expected)
                self.assertEqual(tokens[5], "CG")
                self.assertEqual(tokens[6:], ["7", "1", "2", "3", "4", "5", "6", "8"])
                for secret in ("SECRET_RAW_PLAYWRIGHT_TEXT", "No space", "/dev/shm", "pthread_create", "Permission denied"):
                    self.assertNotIn(secret, message)

    def test_cgroup_snapshot_and_worker_sampler_are_guarded_scalars(self):
        from tests.browser import test_mock_dynamic_review as browser_diag
        from unittest.mock import Mock, patch
        import io
        payloads = {
            "/sys/fs/cgroup/pids.current": b"7\n",
            "/sys/fs/cgroup/pids.events": b"max 3\n",
            "/sys/fs/cgroup/memory.events": b"high 1\nmax 2\noom_kill 4\n",
        }
        class FakeFile(io.BytesIO):
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
        def fake_open(path, mode="rb"):
            if path in payloads:
                return FakeFile(payloads[path])
            raise OSError("missing")
        class Stat:
            f_bavail = 100
            f_frsize = 1048576 * 2
        with patch("builtins.open", side_effect=fake_open), patch.object(
                browser_diag, "_cgroup_shm_free_mib", lambda: 200):
            snapshot = browser_diag._cgroup_snapshot()
        self.assertEqual(snapshot, {
            "pids_current": 7, "pids_events_max": 3, "memory_events_max": 2,
            "memory_events_oom_kill": 4, "shm_free_mib": 200,
        })
        payloads.clear()
        payloads.update({
            "/sys/fs/cgroup/pids.current": b"100001\n",
            "/sys/fs/cgroup/pids.events": b"max 1048577\n",
            "/sys/fs/cgroup/memory.events": b"high 1\nmax 9999999\n",
        })
        with patch("builtins.open", side_effect=fake_open), patch.object(
                browser_diag, "_cgroup_shm_free_mib", lambda: -1):
            snapshot = browser_diag._cgroup_snapshot()
            # Inside the patch: containers expose a real pids.current, hosted VMs do not.
            self.assertEqual(browser_diag._cgroup_scalar("/sys/fs/cgroup/pids.current", maximum=100000), -1)
        self.assertEqual(snapshot, {
            "pids_current": -1, "pids_events_max": -1, "memory_events_max": -1,
            "memory_events_oom_kill": -1, "shm_free_mib": -1,
        })
        initial = {"pids_current": 5, "pids_events_max": 1, "memory_events_max": 2,
                   "memory_events_oom_kill": 0, "shm_free_mib": 90}
        middle = {"pids_current": 9, "pids_events_max": 2, "memory_events_max": 5,
                  "memory_events_oom_kill": 1, "shm_free_mib": 40}
        final = {"pids_current": 6, "pids_events_max": 3, "memory_events_max": 4,
                 "memory_events_oom_kill": 2, "shm_free_mib": 70}
        worker = Mock()
        worker.is_alive.side_effect = [True, False]
        with patch.object(browser_diag, "_cgroup_snapshot", side_effect=[initial, middle, final]), patch.object(
                browser_diag.time, "sleep", lambda seconds: None):
            sampled = browser_diag._sample_worker_resources(worker, timeout_seconds=90)
        self.assertEqual(sampled, {
            "pids_current_peak": 9, "pids_events_max_initial": 1, "pids_events_max_final": 3,
            "memory_events_max_initial": 2, "memory_events_max_final": 4,
            "memory_events_oom_kill_initial": 0, "memory_events_oom_kill_final": 2,
            "shm_free_mib_min": 40,
        })
        worker.join.assert_called_once()

    def test_shape_candidate_exact_fields_and_malformed_refusal(self):
        details = {"version": 1, "optional_sections": [], "repeatable_groups": []}
        context = {"route": "r1", "profile_version": "v1"}
        candidate = mock_dynamic_review._shape_candidate(
            "fixture", "app-1", "v1", context, "a" * 64, details)
        self.assertEqual(set(candidate), {"version", "fingerprint",
                                          "optional_sections", "repeatable_groups"})
        self.assertEqual(candidate["version"], 1)
        self.assertEqual(candidate["fingerprint"], mock_dynamic_review._shape_fingerprint(
            "fixture", "app-1", "v1", context, "a" * 64, details))
        self.assertTrue(mock_dynamic_review._valid_shape_candidate(candidate))
        bad_details = [
            None, {}, {**details, "version": 2}, {**details, "optional_sections": "bad"},
            {**details, "repeatable_groups": None},
        ]
        for bad in bad_details:
            with self.subTest(details=bad):
                self.assertIsNone(mock_dynamic_review._shape_candidate(
                    "fixture", "app-1", "v1", context, "a" * 64, bad))
        bad_candidates = [
            None, {}, {**candidate, "version": 2}, {**candidate, "fingerprint": "short"},
            {**candidate, "optional_sections": [None]},
            {**candidate, "repeatable_groups": [{"id": "experience", "rows": None,
                                                  "minimum_rows": 1, "maximum_rows": 2,
                                                  "required": True}]},
            {**candidate, "repeatable_groups": [{"id": "experience", "rows": [],
                                                  "minimum_rows": 1, "maximum_rows": 2,
                                                  "required": "yes"}]},
        ]
        for bad in bad_candidates:
            with self.subTest(candidate=bad):
                self.assertFalse(mock_dynamic_review._valid_shape_candidate(bad))

    def test_shape_authority_restores_repeatable_group_projection_fail_closed(self):
        profile = copy.deepcopy(PROFILE)
        profile["answers"].extend([
            {"id": "role-one", "question": "Remote role", "text": "yes",
             "source": "fictional-test-profile", "verified": True, "user_approved": True, "confidence": 100},
            {"id": "role-two", "question": "Approved fixture answer", "text": "Controlled fictional test application.",
             "source": "fictional-test-profile", "verified": True, "user_approved": True, "confidence": 100},
        ])
        answers = {item["id"]: item for item in profile["answers"]}
        repeat_one = {**self.row, "question_id": "experience-one", "question": answers["role-one"]["question"],
                      "answer_ids": ["role-one"], "options": [answers["role-one"]["text"]],
                      "optional": False, "optional_sections": [], "repeatable": True,
                      "repeatable_group": "experience"}
        repeat_two = {**self.row, "question_id": "experience-two", "question": answers["role-two"]["question"],
                      "answer_ids": ["role-two"], "options": [answers["role-two"]["text"]],
                      "optional": False, "optional_sections": [], "repeatable": True,
                      "repeatable_group": "experience"}
        def control(qid, row_id, order):
            return {"question_id": qid, "id": qid, "name": qid, "tag": "select",
                    "input_type": "select-one", "required": True, "repeatable": True,
                    "repeatable_group": "experience", "repeatable_row_id": row_id,
                    "repeatable_row_order": order, "optional": False, "visible": True, "conditional": True}
        controls = [control("experience-one", "row-one", 0), control("experience-two", "row-two", 1)]
        def field(qid):
            return {"field_id": qid, "question_id": qid, "question": answers[
                "role-one" if qid == "experience-one" else "role-two"]["question"],
                "condition": {"question_id": "country", "equals": "United States"},
                "options": repeat_one["options"] if qid == "experience-one" else repeat_two["options"],
                "optional": False, "optional_sections": [], "repeatable": True,
                "repeatable_group": "experience", "repeatable_min_rows": 1, "repeatable_max_rows": 2,
                "type": "select", "supported": True, "sensitivity": "STANDARD",
                "ambiguous": False, "manual_review_required": False}
        snapshot = {
            "schema_version": 1, "fingerprint": "a" * 64,
            "fields": [field("experience-one"), field("experience-two")],
            "repeatable_groups": [{"group_id": "experience",
                "field_ids": ["experience-one", "experience-two"], "minimum_rows": 1,
                "maximum_rows": 2, "required": True, "visible": True}],
        }
        # Match the producer: the digest covers the snapshot without snapshot_fingerprint.
        snapshot["snapshot_fingerprint"] = hashlib.sha256(json.dumps(
            snapshot, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
            allow_nan=False).encode("utf-8")).hexdigest()
        preflight = {"mappings": [repeat_one, repeat_two], "metadata_fingerprint": "a" * 64,
                     "dynamic_form_metadata": snapshot}
        def signed_authority(candidate):
            # Re-sign each variant so the structural checks, not a stale digest, decide the outcome.
            signed = copy.deepcopy(candidate)
            signed["metadata_fingerprint"] = "a" * 64
            snapshot = signed["dynamic_form_metadata"]
            snapshot["fingerprint"] = "a" * 64
            snapshot.pop("snapshot_fingerprint", None)
            snapshot["snapshot_fingerprint"] = hashlib.sha256(json.dumps(
                snapshot, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                allow_nan=False).encode("utf-8")).hexdigest()
            return _shape_authority(signed)

        authority = signed_authority(preflight)
        self.assertIsNotNone(authority)
        details = _shape_choice_details(profile, authority, controls)
        self.assertIsNotNone(details)
        group = details["repeatable_groups"][0]
        self.assertEqual((group["minimum_rows"], group["maximum_rows"], group["required"]), (1, 2, True))
        self.assertEqual([row["id"] for row in group["rows"]], ["row-one", "row-two"])
        missing_bindings = [
            [],
            [{"group_id": "experience", "field_ids": ["experience-one"],
              "minimum_rows": 1, "maximum_rows": 2, "required": True, "visible": True}],
        ]
        for groups in missing_bindings:
            with self.subTest(groups=groups):
                bad = {"mappings": preflight["mappings"], "dynamic_form_metadata": {
                    **preflight["dynamic_form_metadata"], "repeatable_groups": groups}}
                self.assertIsNone(signed_authority(bad))
                self.assertIsNone(_shape_choice_details(profile, signed_authority(bad), controls))
        hidden = {"mappings": preflight["mappings"], "dynamic_form_metadata": {
            **preflight["dynamic_form_metadata"], "repeatable_groups": [{
                "group_id": "experience", "field_ids": ["experience-one", "experience-two"],
                "minimum_rows": 1, "maximum_rows": 2, "required": True, "visible": False}]}}
        self.assertIsNotNone(signed_authority(hidden))
        self.assertIsNone(_shape_choice_details(profile, signed_authority(hidden), controls))
        malformed_field_id_lists = [[{}], [["experience-one"]], [None], [1]]
        valid_group = {"group_id": "experience", "field_ids": ["experience-one", "experience-two"],
                       "minimum_rows": 1, "maximum_rows": 2, "required": True, "visible": True}
        for field_ids in malformed_field_id_lists:
            with self.subTest(malformed_field_ids=field_ids):
                bad = {"mappings": preflight["mappings"], "dynamic_form_metadata": {
                    **preflight["dynamic_form_metadata"],
                    "repeatable_groups": [{**valid_group, "field_ids": field_ids}]}}
                self.assertIsNone(signed_authority(bad))
                self.assertIsNone(_shape_choice_details(profile, signed_authority(bad), controls))
        duplicate_group_ids = [
            {"group_id": "experience", "field_ids": ["experience-one"],
             "minimum_rows": 1, "maximum_rows": 2, "required": True, "visible": True},
            {"group_id": "experience", "field_ids": ["experience-two"],
             "minimum_rows": 1, "maximum_rows": 2, "required": True, "visible": True},
        ]
        bad_duplicate = {"mappings": preflight["mappings"], "dynamic_form_metadata": {
            **preflight["dynamic_form_metadata"], "repeatable_groups": duplicate_group_ids}}
        self.assertIsNone(signed_authority(bad_duplicate))
        self.assertIsNone(_shape_choice_details(profile, signed_authority(bad_duplicate), controls))
        unregistered = {"group_id": "experience",
                        "field_ids": ["experience-one", "unregistered-field"],
                        "minimum_rows": 1, "maximum_rows": 2, "required": True, "visible": True}
        bad_unregistered = {"mappings": preflight["mappings"], "dynamic_form_metadata": {
            **preflight["dynamic_form_metadata"], "repeatable_groups": [unregistered]}}
        self.assertIsNone(signed_authority(bad_unregistered))
        self.assertIsNone(_shape_choice_details(profile, signed_authority(bad_unregistered), controls))


class MockDynamicReviewMetadataScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'scope.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(copy.deepcopy(PROFILE))
        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        discover(self.store, self.origin, "fixture")
        job = next(row for row in self.store.jobs() if row["requisition"] == "B")
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        self.application = self.store.application(self.application_id)
        with self.store.engine.connect() as connection:
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == self.application["route_id"])).mappings().one()
        self.route = dict(route)
        self.questions = httpx.get(self.origin + "/ats/questions/B").json()
        self.preflight = build_preflight_result(
            PROFILE, self.route, self.questions, {"resume", "cover-letter"},
            application_id=self.application_id,
        )
        self.controls = [
            {"question_id": "optional-details", "id": "optional-details",
             "name": "optional-details", "tag": "input", "input_type": "text",
             "required": False, "repeatable": False, "optional": True,
             "optional_section_id": "optional-details"},
            {"question_id": "experience-role", "id": "experience-role-1",
             "name": "experience-role-1", "tag": "select", "input_type": "select-one",
             "required": True, "repeatable": True, "repeatable_group": "experience"},
        ]

    def tearDown(self):
        self.store.engine.dispose()
        self.fixture.__exit__(None, None, None)
        self.temp.cleanup()

    def _persist_metadata(self, fingerprint):
        preflight = {**self.preflight, "metadata_fingerprint": fingerprint,
                     "profile_version": self.application["profile_version"],
                     "document_version": self.application["document_version"],
                     "route_id": self.application["route_id"]}
        persist_preflight(self.store, self.application_id, preflight)
        return preflight

    def _observation_count(self):
        with self.store.engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == mock_dynamic_review.ACTION,
            )).scalar_one()

    def _assert_context_shift_rejects_observation(self, mutate):
        preflight = self._persist_metadata("c" * 64)
        before = self._observation_count()
        self.assertEqual(before, 0)
        original_context = mock_dynamic_review._context

        def capture_then_mutate(*args, **kwargs):
            captured = original_context(*args, **kwargs)
            mutate()
            return captured

        with patch.object(mock_dynamic_review, "_context", side_effect=capture_then_mutate):
            with self.assertRaises(mock_dynamic_review.RehearsalStoreError):
                mock_dynamic_review.observe(
                    self.store, self.application_id, preflight, self.controls)
        self.assertEqual(self._observation_count(), before)

    def test_route_change_after_capture_refuses_observation_write(self):
        def change_route():
            with self.store.engine.begin() as connection:
                connection.execute(update(m.routes).where(
                    m.routes.c.id == self.application["route_id"],
                ).values(url=self.route["url"] + "/changed"))

        self._assert_context_shift_rejects_observation(change_route)

    def test_document_revision_change_after_capture_refuses_observation_write(self):
        def change_document_revision():
            with self.store.engine.begin() as connection:
                connection.execute(update(m.applications).where(
                    m.applications.c.id == self.application_id,
                ).values(document_version=self.application["document_version"] + 1))

        self._assert_context_shift_rejects_observation(change_document_revision)

    def test_persisted_shapes_require_same_current_metadata_scope(self):
        first = self._persist_metadata("a" * 64)
        observed = mock_dynamic_review.observe(
            self.store, self.application_id, first, self.controls)
        self.assertFalse(observed["ready"])
        self.assertEqual(observed["observations"], [
            {"question_id": "optional-details", "kind": "OPTIONAL", "group": "optional-details"},
            {"question_id": "experience-role", "kind": "REPEAT", "group": "experience"},
        ])
        self.assertEqual(observed["blockers"], ["MOCK_DYNAMIC_FIELDS_UNSUPPORTED"])
        self.assertIsNone(observed["latest_review"])
        self.assertFalse(observed["submission_enabled"])
        with self.store.engine.connect() as connection:
            payload = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == mock_dynamic_review.ACTION,
            ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one()
        self.assertEqual(payload["shapes"], observed["observations"])
        self.assertIsNone(payload["fields"])
        self.assertNotIn("United States", repr(payload))
        self.assertNotIn("Engineer", repr(payload))
        with self.assertRaises(mock_dynamic_review.RehearsalStoreError):
            mock_dynamic_review.observe(self.store, self.application_id, first, [None])
        after_malformed = mock_dynamic_review.preview(self.store, "fixture", self.application_id)
        self.assertEqual(after_malformed["fingerprint"], observed["fingerprint"])
        self.assertEqual(after_malformed["observations"], observed["observations"])

        second = self._persist_metadata("b" * 64)
        stale = mock_dynamic_review.preview(self.store, "fixture", self.application_id)
        self.assertIn("MOCK_DYNAMIC_INPUTS_CHANGED", stale["blockers"])
        self.assertEqual(stale["observations"], [])
        with self.store.engine.connect() as connection:
            prior_count = connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == mock_dynamic_review.ACTION,
            )).scalar_one()
        with self.assertRaises(mock_dynamic_review.RehearsalStoreError):
            mock_dynamic_review.observe(self.store, self.application_id, first, self.controls)
        with self.store.engine.connect() as connection:
            after_count = connection.execute(select(func.count()).select_from(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == mock_dynamic_review.ACTION,
            )).scalar_one()
        self.assertEqual(after_count, prior_count)

        with self.store.engine.begin() as connection:
            connection.execute(delete(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
            ))
        missing = mock_dynamic_review.preview(self.store, "fixture", self.application_id)
        self.assertIn("MOCK_DYNAMIC_INPUTS_CHANGED", missing["blockers"])
        self.assertEqual(missing["observations"], [])
