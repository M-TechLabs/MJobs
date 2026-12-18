"""Blocker report parsing on Orca mail envelopes: legacy completion, valid reports, replay and negatives."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from tools.verification import orca_blocker_report as obr
from tools.verification.orca_blocker_report import (
    parse_retained_failure,
    BlockerReportError,
    Expected,
    SCHEMA,
    parse_message,
    read_report_file,
)

RUN = "run_396f13f7fa2b"
TASK = "task_36c6ac17a0a8"
DISPATCH = "ctx_64e66ba6f679"
SENDER = "term_worker0001"
COORD = "orca_session_id:coordinator0001"
DEPS = frozenset({"MJ-REQ-001", "MJ-REQ-002"})
EXPECTED = Expected(RUN, TASK, DISPATCH, SENDER, COORD, DEPS)


def envelope(**overrides):
    base = {
        "schema": SCHEMA,
        "version": 1,
        "run_id": RUN,
        "task_id": TASK,
        "dispatch_id": DISPATCH,
        "class": "temporary_missing_evidence",
        "missing_dependencies": ["MJ-REQ-001"],
        "evidence_refs": [{"type": "sha256", "value": "a" * 64}],
        "recommended_action": "wait",
        "summary": "waiting on upstream evidence",
    }
    base.update(overrides)
    return base


def row(payload, message_type="worker_done", **overrides):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    base = {
        "id": "msg_425e424cf6f4",
        "run_id": RUN,
        "type": message_type,
        "from_handle": SENDER,
        "to_handle": COORD,
        "sequence": 7086,
        "payload": text,
    }
    base.update(overrides)
    return base


def failed_blocker_payload(**env_overrides):
    return {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed",
            "blockerReport": envelope(**env_overrides)}


class LegacyCompletionTests(unittest.TestCase):
    def test_plain_worker_done_succeeded_is_legacy_completion(self):
        parsed = parse_message(row({"taskId": TASK, "dispatchId": DISPATCH, "outcome": "succeeded"}), EXPECTED)
        self.assertEqual(parsed.kind, "legacy_completion")
        self.assertEqual(parsed.outcome, "succeeded")
        self.assertIsNone(parsed.report)
        self.assertFalse(parsed.evidence_verified)

    def test_worker_done_with_workerSettings_and_filesModified_stays_legacy(self):
        payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "succeeded",
                   "workerSettings": {"agent": "x"}, "filesModified": ["a.py"]}
        parsed = parse_message(row(payload), EXPECTED)
        self.assertEqual(parsed.kind, "legacy_completion")

    def test_legacy_report_path_without_reader_is_unread_not_blocker(self):
        payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "succeeded", "reportPath": "reports/r.md"}
        parsed = parse_message(row(payload), EXPECTED)
        self.assertEqual(parsed.kind, "legacy_completion_unread_report")
        self.assertIsNone(parsed.report)

    def test_legacy_report_path_with_non_schema_file_stays_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "r.json").write_text('{"notes": "plain report"}', encoding="utf-8")
            payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "succeeded", "reportPath": "r.json"}
            parsed = parse_message(row(payload), EXPECTED, read_report=lambda p: read_report_file(p, Path(tmp)))
            self.assertEqual(parsed.kind, "legacy_completion")

    def test_plain_escalation_without_envelope(self):
        payload = {"taskId": TASK, "dispatchId": DISPATCH}
        parsed = parse_message(row(payload, "escalation"), EXPECTED)
        self.assertEqual(parsed.kind, "plain_escalation")
        self.assertIsNone(parsed.outcome)


class ValidBlockerTests(unittest.TestCase):
    def test_valid_inline_blocker_is_inert(self):
        parsed = parse_message(row(failed_blocker_payload()), EXPECTED)
        self.assertEqual(parsed.kind, "blocker_report")
        self.assertEqual(parsed.transport, "inline")
        self.assertEqual(parsed.outcome, "failed")
        report = parsed.report
        self.assertEqual(report.cls, "temporary_missing_evidence")
        self.assertEqual(report.missing_dependencies, ("MJ-REQ-001",))
        self.assertEqual(report.evidence_refs, (("sha256", "a" * 64),))
        self.assertEqual(report.recommended_action, "wait")
        self.assertFalse(parsed.evidence_verified)
        self.assertFalse(parsed.authorizes_remediation)

    def test_escalation_inline_blocker_without_outcome(self):
        payload = {"taskId": TASK, "dispatchId": DISPATCH, "blockerReport": envelope(
            **{"class": "external_approval_required", "missing_dependencies": [],
               "recommended_action": "request_approval"})}
        parsed = parse_message(row(payload, "escalation"), EXPECTED)
        self.assertEqual(parsed.kind, "blocker_report")
        self.assertIsNone(parsed.outcome)
        self.assertEqual(parsed.report.recommended_action, "request_approval")

    def test_valid_report_path_blocker(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "blockers").mkdir()
            Path(tmp, "blockers", "b.json").write_text(json.dumps(envelope(
                evidence_refs=[{"type": "repo_path", "value": "docs/evidence/x.md"},
                               {"type": "message_id", "value": "msg_425e424cf6f4"}])), encoding="utf-8")
            payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed", "reportPath": "blockers/b.json"}
            parsed = parse_message(row(payload), EXPECTED, read_report=lambda p: read_report_file(p, Path(tmp)))
        self.assertEqual(parsed.kind, "blocker_report")
        self.assertEqual(parsed.transport, "report_path")
        self.assertEqual(parsed.report.evidence_refs[0], ("repo_path", "docs/evidence/x.md"))
        self.assertEqual(parsed.report.evidence_refs[1], ("message_id", "msg_425e424cf6f4"))

    def test_dependency_class_may_have_empty_list_only_if_evidence_present(self):
        with self.assertRaises(BlockerReportError) as ctx:
            parse_message(row(failed_blocker_payload(missing_dependencies=[])), EXPECTED)
        self.assertEqual(ctx.exception.code, "malformed")


class ReplayIdentityTests(unittest.TestCase):
    def test_same_message_replayed_has_identical_identity(self):
        first = parse_message(row(failed_blocker_payload()), EXPECTED)
        second = parse_message(row(failed_blocker_payload()), EXPECTED)
        self.assertEqual(first.identity, second.identity)
        self.assertEqual(first.identity.key, f"orca-msg:{RUN}:msg_425e424cf6f4")
        self.assertEqual(first.identity.sequence, 7086)

    def test_new_message_with_identical_content_gets_new_identity(self):
        first = parse_message(row(failed_blocker_payload()), EXPECTED)
        second = parse_message(row(failed_blocker_payload(), id="msg_6d6c3e74202f", sequence=7087), EXPECTED)
        self.assertNotEqual(first.identity.key, second.identity.key)

    def test_worker_authored_summary_cannot_change_identity(self):
        a = parse_message(row(failed_blocker_payload(summary="one")), EXPECTED)
        b = parse_message(row(failed_blocker_payload(summary="two")), EXPECTED)
        self.assertEqual(a.identity, b.identity)


class NegativeTests(unittest.TestCase):
    def assertRejected(self, code, message_row, expected=EXPECTED, reader=None):
        with self.assertRaises(BlockerReportError) as ctx:
            parse_message(message_row, expected, read_report=reader)
        self.assertEqual(ctx.exception.code, code, ctx.exception.detail)

    # trusted delivery identity
    def test_wrong_run_is_identity_mismatch(self):
        self.assertRejected("identity_mismatch", row(failed_blocker_payload(), run_id="run_000000000000"))

    def test_wrong_sender_is_spoofed(self):
        self.assertRejected("identity_mismatch", row(failed_blocker_payload(), from_handle="term_other"))

    def test_wrong_recipient_is_rejected(self):
        self.assertRejected("identity_mismatch", row(failed_blocker_payload(), to_handle="orca_session_id:other"))

    def test_bad_message_id_shape_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(), id="../etc/passwd"))

    def test_bool_sequence_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(), sequence=True))

    def test_negative_sequence_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(), sequence=-1))

    def test_unknown_message_type_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(), "status"))

    # stale or spoofed worker-authored IDs
    def test_stale_outer_dispatch_is_rejected(self):
        payload = failed_blocker_payload()
        payload["dispatchId"] = "ctx_000000000000"
        self.assertRejected("stale_dispatch", row(payload))

    def test_outer_task_mismatch_is_rejected(self):
        payload = failed_blocker_payload()
        payload["taskId"] = "task_000000000000"
        self.assertRejected("identity_mismatch", row(payload))

    def test_envelope_task_mismatch_is_rejected(self):
        self.assertRejected("identity_mismatch", row(failed_blocker_payload(task_id="task_000000000000")))

    def test_envelope_stale_dispatch_is_rejected(self):
        self.assertRejected("stale_dispatch", row(failed_blocker_payload(dispatch_id="ctx_000000000000")))

    def test_envelope_run_mismatch_is_rejected(self):
        self.assertRejected("identity_mismatch", row(failed_blocker_payload(run_id="run_000000000000")))

    def test_missing_outer_task_is_rejected(self):
        payload = failed_blocker_payload()
        del payload["taskId"]
        self.assertRejected("identity_mismatch", row(payload))

    # versions and shapes
    def test_unknown_version_is_rejected(self):
        for bad in (2, 0, "1", True, None):
            with self.subTest(version=bad):
                self.assertRejected("unknown_version", row(failed_blocker_payload(version=bad)))

    def test_unknown_envelope_key_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(extra_authority="approve")))

    def test_missing_envelope_key_is_rejected(self):
        payload = failed_blocker_payload()
        del payload["blockerReport"]["summary"]
        self.assertRejected("malformed", row(payload))

    def test_wrong_schema_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(schema="other.schema")))

    def test_unknown_class_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(**{"class": "auto_fix"})))

    def test_unknown_recommended_action_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(recommended_action="run_shell")))

    def test_unknown_dependency_is_rejected(self):
        self.assertRejected("unknown_dependency", row(failed_blocker_payload(missing_dependencies=["MJ-REQ-999"])))

    def test_dependency_with_bad_shape_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(missing_dependencies=["../x"])))

    def test_duplicate_dependency_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(missing_dependencies=["MJ-REQ-001", "MJ-REQ-001"])))

    def test_too_many_dependencies_is_unbounded(self):
        many = [f"MJ-REQ-{i:03d}" for i in range(17)]
        self.assertRejected("unbounded_input", row(failed_blocker_payload(missing_dependencies=many)))

    def test_bad_sha256_evidence_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(evidence_refs=[{"type": "sha256", "value": "A" * 64}])))

    def test_unknown_evidence_type_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(evidence_refs=[{"type": "url", "value": "https://x"}])))

    def test_evidence_with_extra_key_is_rejected(self):
        self.assertRejected("malformed", row(failed_blocker_payload(
            evidence_refs=[{"type": "sha256", "value": "a" * 64, "verified": True}])))

    def test_repo_path_traversal_is_unsafe(self):
        self.assertRejected("unsafe_input", row(failed_blocker_payload(
            evidence_refs=[{"type": "repo_path", "value": "docs/../../secrets"}])))

    def test_absolute_repo_path_is_unsafe(self):
        self.assertRejected("unsafe_input", row(failed_blocker_payload(
            evidence_refs=[{"type": "repo_path", "value": "/etc/passwd"}])))

    def test_too_many_evidence_refs_is_unbounded(self):
        refs = [{"type": "sha256", "value": "b" * 64}] * 17
        self.assertRejected("unbounded_input", row(failed_blocker_payload(evidence_refs=refs)))

    def test_oversized_summary_is_unbounded(self):
        self.assertRejected("unbounded_input", row(failed_blocker_payload(summary="x" * 501)))

    def test_control_character_summary_is_unsafe(self):
        self.assertRejected("unsafe_input", row(failed_blocker_payload(summary="line\nbreak")))

    # worker outcome and transport rules
    def test_blocker_worker_done_must_be_failed(self):
        payload = failed_blocker_payload()
        payload["outcome"] = "succeeded"
        self.assertRejected("malformed", row(payload))

    def test_worker_done_without_valid_outcome_is_rejected(self):
        payload = failed_blocker_payload()
        payload["outcome"] = "maybe"
        self.assertRejected("malformed", row(payload))

    def test_escalation_must_not_carry_outcome(self):
        payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed", "blockerReport": envelope()}
        self.assertRejected("malformed", row(payload, "escalation"))

    def test_inline_and_path_transports_are_exclusive(self):
        payload = failed_blocker_payload()
        payload["blockerReportPath"] = "x.json"
        self.assertRejected("malformed", row(payload))

    def test_malformed_json_payload_is_rejected(self):
        self.assertRejected("malformed", row("{not json"))

    def test_non_object_payload_is_rejected(self):
        self.assertRejected("malformed", row("[1, 2]"))

    def test_non_string_payload_is_rejected(self):
        message = row("{}")
        message["payload"] = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "succeeded"}
        self.assertRejected("malformed", message)

    def test_duplicate_payload_key_is_rejected(self):
        text = ('{"taskId": "%s", "dispatchId": "%s", "outcome": "succeeded", "outcome": "failed"}' % (TASK, DISPATCH))
        self.assertRejected("malformed", row(text))

    def test_non_finite_number_is_rejected(self):
        text = ('{"taskId": "%s", "dispatchId": "%s", "outcome": "failed", "blockerReport": '
                '{"schema": "%s", "version": NaN}}' % (TASK, DISPATCH, SCHEMA))
        self.assertRejected("malformed", row(text))

    def test_oversized_payload_is_unbounded(self):
        padded = failed_blocker_payload(summary="x" * 400)
        padded["padding"] = "y" * (obr.MAX_PAYLOAD_BYTES)
        self.assertRejected("unbounded_input", row(padded))

    def test_unknown_message_type_rejected_for_non_orchestration_types(self):
        self.assertRejected("malformed", row(failed_blocker_payload(), "question"))

    def test_row_missing_required_field_is_rejected(self):
        bad = row(failed_blocker_payload())
        del bad["payload"]
        self.assertRejected("malformed", bad)

    # report file transport
    def test_report_path_escape_is_unsafe(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed", "reportPath": "../outside.json"}
            self.assertRejected("unsafe_input", row(payload), reader=lambda p: read_report_file(p, Path(tmp)))

    def test_absolute_report_path_is_unsafe(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("/etc/x.json", "C:/x.json", "a\\b.json", "a//b.json"):
                with self.subTest(path=bad):
                    with self.assertRaises(BlockerReportError) as ctx:
                        read_report_file(bad, Path(tmp))
                    self.assertEqual(ctx.exception.code, "unsafe_input")

    def test_oversized_report_file_is_unbounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "big.json").write_bytes(b"{" + b" " * obr.MAX_REPORT_BYTES + b"}")
            with self.assertRaises(BlockerReportError) as ctx:
                read_report_file("big.json", Path(tmp))
            self.assertEqual(ctx.exception.code, "unbounded_input")

    def test_report_file_with_unknown_version_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "v2.json").write_text(json.dumps(envelope(version=2)), encoding="utf-8")
            payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed", "reportPath": "v2.json"}
            self.assertRejected("unknown_version", row(payload), reader=lambda p: read_report_file(p, Path(tmp)))

    def test_report_file_that_is_not_utf8_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "bin.json").write_bytes(b"\xff\xfe\x00")
            payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed", "reportPath": "bin.json"}
            self.assertRejected("malformed", row(payload), reader=lambda p: read_report_file(p, Path(tmp)))


class ValidatorIsolationTests(unittest.TestCase):
    def test_valid_blocker_does_not_mutate_input_or_grant_authority(self):
        message = row(failed_blocker_payload())
        snapshot = copy.deepcopy(message)
        parsed = parse_message(message, EXPECTED)
        self.assertEqual(message, snapshot)
        self.assertFalse(parsed.evidence_verified)
        self.assertFalse(parsed.authorizes_remediation)


HOSTILE = ([], {}, ["worker_done"], {"a": 1}, [["x"]], None, 1, 1.5, True, "", "x" * 600)


def live_shaped_row(**overrides):
    """Full inbox row with the field names observed in read-only live inbox metadata."""
    base = {
        "id": "msg_425e424cf6f4",
        "run_id": RUN,
        "delivery_contract": "current_delivery",
        "from_handle": SENDER,
        "to_handle": COORD,
        "subject": "worker report",
        "body": "three sentence body",
        "type": "worker_done",
        "priority": "normal",
        "thread_id": None,
        "payload": json.dumps({"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed",
                               "blockerReport": envelope()}),
        "read": 0,
        "sequence": 7086,
        "created_at": "2026-12-16T06:00:00Z",
        "delivered_at": "2026-12-16T06:00:01Z",
        "sender_pane_key": "pane-test",
        "whole_offer_operation_id": "op-test",
        "pointer_enter_pending": 0,
        "pointer_pty_id": None,
        "pointer_process_incarnation": None,
    }
    base.update(overrides)
    return base


class HostileTypeTests(unittest.TestCase):
    """Untrusted values must reach controlled errors, never TypeError from hashed lookups."""

    def assertControlled(self, message_row, expected=EXPECTED, reader=None):
        try:
            parse_message(message_row, expected, read_report=reader)
        except BlockerReportError:
            return
        except Exception as exc:  # pragma: no cover - failure path
            self.fail(f"uncaught {type(exc).__name__}: {exc}")

    def test_message_type_as_list_is_controlled(self):
        self.assertControlled(live_shaped_row(type=["worker_done"]))

    def test_message_type_hostile_values_are_controlled(self):
        for value in HOSTILE:
            with self.subTest(type=value):
                self.assertControlled(live_shaped_row(type=value))

    def test_outcome_list_is_controlled(self):
        payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": []}
        self.assertControlled(live_shaped_row(payload=json.dumps(payload)))

    def test_outcome_hostile_values_are_controlled(self):
        for value in HOSTILE:
            with self.subTest(outcome=value):
                payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": value}
                self.assertControlled(live_shaped_row(payload=json.dumps(payload)))

    def test_envelope_class_and_action_hostile_values_are_controlled(self):
        for field in ("class", "recommended_action"):
            for value in HOSTILE:
                with self.subTest(field=field, value=value):
                    payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed",
                               "blockerReport": envelope(**{field: value})}
                    self.assertControlled(live_shaped_row(payload=json.dumps(payload)))

    def test_evidence_type_hostile_values_are_controlled(self):
        for value in HOSTILE:
            with self.subTest(evidence_type=value):
                refs = [{"type": value, "value": "a" * 64}]
                payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed",
                           "blockerReport": envelope(evidence_refs=refs)}
                self.assertControlled(live_shaped_row(payload=json.dumps(payload)))

    def test_evidence_value_and_dependency_hostile_values_are_controlled(self):
        for value in HOSTILE:
            with self.subTest(value=value):
                refs = [{"type": "repo_path", "value": value}]
                payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed",
                           "blockerReport": envelope(evidence_refs=refs)}
                self.assertControlled(live_shaped_row(payload=json.dumps(payload)))
                deps = [value]
                payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed",
                           "blockerReport": envelope(missing_dependencies=deps)}
                self.assertControlled(live_shaped_row(payload=json.dumps(payload)))

    def test_fields_of_full_inbox_row_hostile_values_are_controlled(self):
        for field in ("id", "run_id", "from_handle", "to_handle", "sequence"):
            for value in HOSTILE:
                with self.subTest(field=field, value=value):
                    self.assertControlled(live_shaped_row(**{field: value}))

    def test_reportpath_and_blocker_container_hostile_values_are_controlled(self):
        for value in HOSTILE:
            with self.subTest(value=value):
                self.assertControlled(live_shaped_row(payload=json.dumps(
                    {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed", "reportPath": value})),
                    reader=lambda p: b"{}")
                self.assertControlled(live_shaped_row(payload=json.dumps(
                    {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed", "blockerReport": value})))

    def test_reader_returning_non_bytes_is_controlled(self):
        payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed", "reportPath": "r.json"}
        for value in ("text", None, ["x"], {"a": 1}):
            with self.subTest(value=value):
                self.assertControlled(live_shaped_row(payload=json.dumps(payload)), reader=lambda p, v=value: v)

    def test_summary_and_version_hostile_values_are_controlled(self):
        for field, value in (("summary", []), ("summary", {}), ("version", []), ("version", {}),
                             ("schema", ["x"]), ("missing_dependencies", {}),
                             ("evidence_refs", "x"), ("evidence_refs", [[]]), ("evidence_refs", [{}])):
            with self.subTest(field=field, value=repr(value)[:20]):
                payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed",
                           "blockerReport": envelope(**{field: value})}
                self.assertControlled(live_shaped_row(payload=json.dumps(payload)))

    def test_deeply_nested_or_oversized_integer_json_is_malformed(self):
        deep = '{"taskId": "%s", "dispatchId": "%s", "outcome": "failed", "x": %s%s}' % (
            TASK, DISPATCH, "[" * 6000, "]" * 6000)
        bigint = '{"taskId": "%s", "dispatchId": "%s", "outcome": "failed", "x": %s}' % (
            TASK, DISPATCH, "1" * 5000)
        for label, text in (("deep", deep), ("bigint", bigint)):
            with self.subTest(label=label):
                with self.assertRaises(BlockerReportError) as ctx:
                    parse_message(live_shaped_row(payload=text), EXPECTED)
                self.assertEqual(ctx.exception.code, "malformed")

    def test_directory_as_report_path_is_unsafe(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "dir.json").mkdir()
            with self.assertRaises(BlockerReportError) as ctx:
                read_report_file("dir.json", Path(tmp))
            self.assertEqual(ctx.exception.code, "unsafe_input")

    def test_live_shaped_full_row_legacy_and_blocker_parse(self):
        legacy = live_shaped_row(payload=json.dumps(
            {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "succeeded",
             "workerSettings": {"a": 1}, "filesModified": ["a.py"]}))
        self.assertEqual(parse_message(legacy, EXPECTED).kind, "legacy_completion")
        blocker = parse_message(live_shaped_row(), EXPECTED)
        self.assertEqual(blocker.kind, "blocker_report")
        self.assertEqual(blocker.identity.key, f"orca-msg:{RUN}:msg_425e424cf6f4")

    def test_extra_inbox_fields_do_not_change_classification(self):
        a = parse_message(live_shaped_row(), EXPECTED)
        b = parse_message(live_shaped_row(subject="changed", body="changed", read=1, delivered_at="later"), EXPECTED)
        self.assertEqual(a.identity, b.identity)
        self.assertEqual(a.report, b.report)


class SurrogateTests(unittest.TestCase):
    """Lone surrogates, literal or JSON-escaped, must be controlled errors; valid Unicode stays accepted."""

    LONE = "\ud800"

    def assertCode(self, code, message_row, reader=None):
        with self.assertRaises(BlockerReportError) as ctx:
            parse_message(message_row, EXPECTED, read_report=reader)
        self.assertEqual(ctx.exception.code, code, ctx.exception.detail)

    def blocker_payload_text(self, **env_overrides):
        return json.dumps({"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed",
                           "blockerReport": envelope(**env_overrides)})

    def test_literal_lone_surrogate_in_payload_is_unsafe_not_codec_error(self):
        text = self.blocker_payload_text().replace("waiting", "wait" + self.LONE)
        self.assertCode("unsafe_input", live_shaped_row(payload=text))

    def test_literal_lone_surrogate_in_legacy_payload_is_unsafe(self):
        text = json.dumps({"taskId": TASK, "dispatchId": DISPATCH, "outcome": "succeeded"})
        self.assertCode("unsafe_input", live_shaped_row(payload=text + self.LONE))

    def test_escaped_lone_surrogate_in_summary_is_unsafe(self):
        payload = self.blocker_payload_text(summary="bad " + self.LONE)
        self.assertIn("\\ud800", payload)
        self.assertCode("unsafe_input", live_shaped_row(payload=payload))

    def test_escaped_lone_surrogate_in_evidence_value_is_malformed(self):
        payload = self.blocker_payload_text(evidence_refs=[{"type": "repo_path", "value": "a" + self.LONE}])
        self.assertCode("unsafe_input", live_shaped_row(payload=payload))

    def test_escaped_lone_surrogate_in_dependency_is_malformed_or_unsafe(self):
        payload = self.blocker_payload_text(missing_dependencies=["MJ-" + self.LONE])
        with self.assertRaises(BlockerReportError):
            parse_message(live_shaped_row(payload=payload), EXPECTED)

    def test_escaped_lone_surrogate_in_envelope_key_is_unsafe(self):
        payload = json.loads(self.blocker_payload_text())
        payload["blockerReport"]["x" + self.LONE] = 1
        self.assertCode("unsafe_input", live_shaped_row(payload=json.dumps(payload)))

    def test_escaped_lone_surrogate_in_nested_evidence_object_is_unsafe(self):
        payload = json.loads(self.blocker_payload_text(evidence_refs=[{"type": "sha256", "value": "a" * 64}]))
        payload["blockerReport"]["evidence_refs"][0]["type"] = "sha256" + self.LONE
        self.assertCode("unsafe_input", live_shaped_row(payload=json.dumps(payload)))

    def test_escaped_lone_surrogate_in_report_path_is_unsafe(self):
        payload = json.dumps({"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed",
                              "reportPath": "r" + self.LONE + ".json"})
        self.assertCode("unsafe_input", live_shaped_row(payload=payload), reader=lambda p: b"{}")

    def test_literal_lone_surrogate_in_report_path_argument_is_unsafe(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(BlockerReportError) as ctx:
                read_report_file("r" + self.LONE + ".json", Path(tmp))
            self.assertEqual(ctx.exception.code, "unsafe_input")

    def test_reader_returning_surrogate_utf8_bytes_is_malformed(self):
        payload = json.dumps({"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed", "reportPath": "r.json"})
        self.assertCode("malformed", live_shaped_row(payload=payload), reader=lambda p: b"\xed\xa0\x80")

    def test_reader_returning_escaped_surrogate_json_is_unsafe(self):
        payload = json.dumps({"taskId": TASK, "dispatchId": DISPATCH, "outcome": "failed", "reportPath": "r.json"})
        doc = json.dumps(envelope(summary="x" + self.LONE)).encode("utf-8")
        self.assertCode("unsafe_input", live_shaped_row(payload=payload), reader=lambda p: doc)

    def test_legacy_escaped_surrogate_in_ignored_field_keeps_legacy_classification(self):
        payload = json.dumps({"taskId": TASK, "dispatchId": DISPATCH, "outcome": "succeeded",
                              "workerSettings": {"note": self.LONE}})
        self.assertEqual(parse_message(live_shaped_row(payload=payload), EXPECTED).kind, "legacy_completion")

    def test_well_formed_unicode_is_accepted(self):
        cases = (
            ("caf\u00e9 \u2014 \u6570\u636e \U0001F600", "caf\u00e9 \u2014 \u6570\u636e \U0001F600"),
            # A surrogate pair escaped in JSON decodes to one astral character.
            ("escaped pair \ud83d\ude00 ok", "escaped pair \U0001F600 ok"),
        )
        for summary, expected in cases:
            with self.subTest(summary=expected):
                parsed = parse_message(live_shaped_row(payload=self.blocker_payload_text(summary=summary)), EXPECTED)
                self.assertEqual(parsed.kind, "blocker_report")
                self.assertEqual(parsed.report.summary, expected)

    def test_well_formed_astral_literal_in_summary_is_accepted(self):
        summary = "emoji \U0001F600 ok"
        parsed = parse_message(live_shaped_row(payload=self.blocker_payload_text(summary=summary)), EXPECTED)
        self.assertEqual(parsed.report.summary, summary)


# Synthetic real-worker shape: values copied from read-only dispatch-show and the
# committed synthetic probe report (msg_129942eb9ea2). No live calls are made here.
REAL_RUN = "run_396f13f7fa2b"
REAL_TASK = "task_7fb678e692c7"
REAL_DISPATCH = "ctx_aa000bb87937"
REAL_ASSIGNEE = "structworker_aa9dd88f-a323-41e6-b1f3-08f931ec8dcb"
REAL_MESSAGE = "msg_129942eb9ea2"
REAL_PATH = "test-tmp/mjobs-transport-probe/report.json"
REAL_EXPECTED = Expected(REAL_RUN, REAL_TASK, REAL_DISPATCH, REAL_ASSIGNEE, COORD,
                         frozenset({"mjobs.synthetic.transport-fixture"}))
REAL_ENVELOPE = {
    "schema": SCHEMA,
    "version": 1,
    "run_id": REAL_RUN,
    "task_id": REAL_TASK,
    "dispatch_id": REAL_DISPATCH,
    "class": "temporary_missing_evidence",
    "missing_dependencies": ["mjobs.synthetic.transport-fixture"],
    "evidence_refs": [],
    "recommended_action": "supply_evidence",
    "summary": "Synthetic transport probe: fixture was not found; no remediation is authorized.",
}


def real_bytes(**overrides):
    doc = dict(REAL_ENVELOPE)
    doc.update(overrides)
    return json.dumps(doc).encode("utf-8")


def retained(reader=None, expected=REAL_EXPECTED, **overrides):
    args = dict(run_id=REAL_RUN, task_id=REAL_TASK, dispatch_id=REAL_DISPATCH, message_id=REAL_MESSAGE,
                reported_by=REAL_ASSIGNEE, report_path=REAL_PATH, expected=expected,
                read_report=reader or (lambda path: real_bytes()))
    args.update(overrides)
    return parse_retained_failure(**args)


def nested_payload(depth):
    """Legacy worker_done payload whose outermost object plus its innermost array total `depth` levels."""
    inner = "[" * (depth - 1) + "]" * (depth - 1)
    return f'{{"taskId": "{TASK}", "dispatchId": "{DISPATCH}", "outcome": "succeeded", "x": {inner}}}'


class NestingDepthLimitTests(unittest.TestCase):
    """MAX_JSON_DEPTH is enforced identically on every platform, before json.loads recurses."""

    def test_limit_constant_is_well_below_recursion_limits(self):
        self.assertGreaterEqual(obr.MAX_JSON_DEPTH, 8)
        self.assertLessEqual(obr.MAX_JSON_DEPTH, 64)

    def test_depth_at_limit_is_accepted(self):
        parsed = parse_message(row(nested_payload(obr.MAX_JSON_DEPTH)), EXPECTED)
        self.assertEqual(parsed.kind, "legacy_completion")

    def test_depth_limit_plus_one_is_malformed(self):
        with self.assertRaises(BlockerReportError) as ctx:
            parse_message(row(nested_payload(obr.MAX_JSON_DEPTH + 1)), EXPECTED)
        self.assertEqual(ctx.exception.code, "malformed")

    def test_loads_strict_boundary_is_exact(self):
        at_limit = '{"x": ' + "[" * (obr.MAX_JSON_DEPTH - 1) + "]" * (obr.MAX_JSON_DEPTH - 1) + "}"
        over_limit = '{"x": ' + "[" * obr.MAX_JSON_DEPTH + "]" * obr.MAX_JSON_DEPTH + "}"
        self.assertEqual(obr._loads_strict(at_limit, obr.MAX_PAYLOAD_BYTES), {"x": _nest(obr.MAX_JSON_DEPTH - 1)})
        with self.assertRaises(BlockerReportError) as ctx:
            obr._loads_strict(over_limit, obr.MAX_PAYLOAD_BYTES)
        self.assertEqual(ctx.exception.code, "malformed")

    def test_brackets_inside_strings_do_not_count_toward_depth(self):
        text = '{"x": "' + "[" * 200 + '\\"' + "]" * 200 + '"}'
        self.assertEqual(obr._loads_strict(text, obr.MAX_PAYLOAD_BYTES), {"x": "[" * 200 + '"' + "]" * 200})

    def test_report_file_at_limit_is_accepted_and_limit_plus_one_is_malformed(self):
        def reader(text):
            return lambda _path: text.encode("utf-8")
        payload = {"taskId": TASK, "dispatchId": DISPATCH, "outcome": "succeeded", "reportPath": "r.json"}
        at_limit = '{"x": ' + "[" * (obr.MAX_JSON_DEPTH - 1) + "]" * (obr.MAX_JSON_DEPTH - 1) + "}"
        over_limit = '{"x": ' + "[" * obr.MAX_JSON_DEPTH + "]" * obr.MAX_JSON_DEPTH + "}"
        parsed = parse_message(row(payload), EXPECTED, read_report=reader(at_limit))
        self.assertEqual(parsed.kind, "legacy_completion")
        with self.assertRaises(BlockerReportError) as ctx:
            parse_message(row(payload), EXPECTED, read_report=reader(over_limit))
        self.assertEqual(ctx.exception.code, "malformed")


def _nest(depth):
    return [] if depth <= 1 else [_nest(depth - 1)]


class RetainedFailureTests(unittest.TestCase):
    def assertCode(self, code, **overrides):
        with self.assertRaises(BlockerReportError) as ctx:
            retained(**overrides)
        self.assertEqual(ctx.exception.code, code, ctx.exception.detail)

    def test_exact_synthetic_real_worker_shape_is_blocker_without_authority(self):
        parsed = retained()
        self.assertEqual(parsed.kind, "blocker_report")
        self.assertEqual(parsed.transport, "retained_report_path")
        self.assertIsNone(parsed.outcome)
        self.assertIsNone(parsed.identity.sequence)
        self.assertEqual(parsed.identity.key, f"orca-msg:{REAL_RUN}:{REAL_MESSAGE}")
        self.assertEqual(parsed.report.cls, "temporary_missing_evidence")
        self.assertEqual(parsed.report.missing_dependencies, ("mjobs.synthetic.transport-fixture",))
        self.assertEqual(parsed.report.recommended_action, "supply_evidence")
        self.assertFalse(parsed.evidence_verified)
        self.assertFalse(parsed.authorizes_remediation)

    def test_reader_from_real_root_file_matches_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "test-tmp", "mjobs-transport-probe").mkdir(parents=True)
            Path(tmp, REAL_PATH).write_bytes(real_bytes())
            parsed = retained(reader=lambda path: read_report_file(path, Path(tmp)))
        self.assertEqual(parsed.report.task_id, REAL_TASK)

    def test_run_task_and_dispatch_mismatches_are_rejected(self):
        self.assertCode("identity_mismatch", run_id="run_000000000000")
        self.assertCode("identity_mismatch", task_id="task_000000000000")
        self.assertCode("stale_dispatch", dispatch_id="ctx_000000000000")

    def test_reported_by_must_be_the_dispatch_assignee(self):
        self.assertCode("identity_mismatch", reported_by="structworker_other")
        self.assertCode("identity_mismatch", reported_by=REAL_ASSIGNEE + "x")

    def test_old_scope_is_rejected(self):
        old_expected = Expected(REAL_RUN, REAL_TASK, "ctx_64e66ba6f679", REAL_ASSIGNEE, COORD, frozenset())
        with self.assertRaises(BlockerReportError) as ctx:
            retained(expected=old_expected)
        self.assertEqual(ctx.exception.code, "stale_dispatch")
        old_run = Expected("run_000000000000", REAL_TASK, REAL_DISPATCH, REAL_ASSIGNEE, COORD, frozenset())
        with self.assertRaises(BlockerReportError) as ctx:
            retained(expected=old_run)
        self.assertEqual(ctx.exception.code, "identity_mismatch")

    def test_envelope_from_old_dispatch_is_stale(self):
        reader = lambda path: real_bytes(dispatch_id="ctx_64e66ba6f679")
        self.assertCode("stale_dispatch", reader=reader)

    def test_malformed_identifiers_are_rejected(self):
        for overrides in (
            {"message_id": "../msg"}, {"message_id": None}, {"message_id": ["msg_129942eb9ea2"]},
            {"run_id": "run"}, {"run_id": {"a": 1}}, {"task_id": "task_"}, {"dispatch_id": 7},
        ):
            with self.subTest(overrides=overrides):
                self.assertCode("malformed", **overrides)

    def test_malformed_reported_by_is_rejected(self):
        for value in ("", "x" * 201, ["a"], {"a": 1}, None, "bad" + "\ud800"):
            with self.subTest(value=repr(value)[:30]):
                try:
                    retained(reported_by=value)
                except BlockerReportError as exc:
                    self.assertIn(exc.code, {"malformed", "unsafe_input", "identity_mismatch"})
                else:
                    self.fail("accepted malformed reported_by")

    def test_unsafe_relative_paths_are_rejected(self):
        bad = ["", "/abs/report.json", "C:/x.json", "a\\b.json", "a//b.json", "../x.json", "a/../x.json",
               "./x.json", "a/./x.json", "x\x00.json", "r\ud800.json", "x" * 261, None, ["a.json"], {"p": 1}]
        for value in bad:
            with self.subTest(path=repr(value)[:30]):
                with self.assertRaises(BlockerReportError) as ctx:
                    retained(report_path=value)
                self.assertEqual(ctx.exception.code, "unsafe_input")

    def test_bad_body_shapes_are_controlled(self):
        cases = {
            "non_bytes": (lambda path: "text", "malformed"),
            "none": (lambda path: None, "malformed"),
            "oversized": (lambda path: b"{" + b" " * (65536) + b"}", "unbounded_input"),
            "not_utf8": (lambda path: b"\xff\xfe", "malformed"),
            "surrogate_utf8": (lambda path: b"\xed\xa0\x80", "malformed"),
            "array_root": (lambda path: b"[]", "malformed"),
            "not_json": (lambda path: b"{", "malformed"),
            "other_schema": (lambda path: real_bytes(schema="other"), "malformed"),
            "unknown_version": (lambda path: real_bytes(version=2), "unknown_version"),
            "bool_version": (lambda path: real_bytes(version=True), "unknown_version"),
            "extra_key": (lambda path: real_bytes(authority="approve"), "malformed"),
            "escaped_surrogate": (lambda path: real_bytes(summary="x\ud800"), "unsafe_input"),
            "reader_oserror": (lambda path: (_ for _ in ()).throw(OSError("gone")), "unsafe_input"),
            "reader_valueerror": (lambda path: (_ for _ in ()).throw(ValueError("x")), "unsafe_input"),
        }
        for label, (reader, code) in cases.items():
            with self.subTest(label=label):
                self.assertCode(code, reader=reader)

    def test_cross_carrier_idempotency_key_is_shared(self):
        live_row = {
            "id": REAL_MESSAGE, "run_id": REAL_RUN, "type": "worker_done",
            "from_handle": REAL_ASSIGNEE, "to_handle": COORD, "sequence": 7090,
            "payload": json.dumps({"taskId": REAL_TASK, "dispatchId": REAL_DISPATCH, "outcome": "failed",
                                   "blockerReport": REAL_ENVELOPE}),
        }
        live = parse_message(live_row, REAL_EXPECTED)
        retained_once = retained()
        retained_twice = retained()
        self.assertEqual(live.identity.key, retained_once.identity.key)
        self.assertEqual(retained_once.identity, retained_twice.identity)
        self.assertEqual(live.identity.sequence, 7090)
        self.assertIsNone(retained_once.identity.sequence)
        self.assertNotEqual(retained(message_id="msg_000000000000").identity.key, live.identity.key)

    def test_retained_blocker_does_not_grant_scope_or_evidence(self):
        parsed = retained()
        self.assertFalse(parsed.evidence_verified)
        self.assertFalse(parsed.authorizes_remediation)
        self.assertEqual(parsed.report.evidence_refs, ())


if __name__ == "__main__":
    unittest.main()
