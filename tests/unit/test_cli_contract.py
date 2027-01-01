"""The agent-facing CLI document contract must stay stable and fail closed (MJ-REF-040)."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re

import pytest

from cli import contract
from cli import verify_readiness as cli
from cli.verification_checks import checks_for, new_report

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT / "docs" / "reference" / "CLI_MACHINE_CONTRACT.schema.json"
REVISION = "a" * 40
DIGEST = "b" * 64
RUN_CONNECTED = "cli.verification_checks.run_connected"


def _payload(ready=True, **overrides):
    checks = {
        "configuration": True, "schema": True, "database": True, "queue": True,
        "scheduler": True, "worker": True,
        "workers": {name: True for name, _ in cli._QUEUE_LABELS},
    }
    payload = {"status": "ready" if ready else "degraded", "db_backend": "postgresql",
               "checks": checks}
    payload.update(overrides)
    return payload


def observed(ready=True):
    """One complete readiness result, shaped exactly like collect_readiness."""
    result = cli.evaluate_readiness(_payload(ready))
    result.update(observed_at="2026-12-14T00:00:00+00:00",
                  scope=contract.READINESS_SCOPE, api_origin="http://127.0.0.1:18700")
    return result


def forbidden(*_args, **_kwargs):
    pytest.fail("a refused invocation reached execution")


# --- shipped schema and document shapes -------------------------------------

def test_shipped_schema_matches_the_code_authority():
    shipped = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert shipped == contract.REPORT_SCHEMA
    assert shipped["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert shipped["oneOf"] == [
        {"$ref": "#/$defs/verification"},
        {"$ref": "#/$defs/operation"},
        {"$ref": "#/$defs/error"},
    ]
    assert set(shipped["$defs"]) == {
        "status", "stateCode", "nullableStateCode", "verification", "operation", "error",
    }


def test_verification_envelope_round_trips_through_validation():
    document = cli.readiness_document(observed(ready=True))
    assert contract.validate_document(document) == document
    assert document["document"] == "verification"
    assert document["status"] == "PASS" and document["exit_code"] == 0
    assert document["resumable"] is False
    assert document["provenance"] == {
        "source": "live_api_runtime_probe", "read_only": True, "verified_facts_only": True}
    assert json.loads(json.dumps(document)) == document


@pytest.mark.parametrize("mutate", [
    lambda d: d.pop("provenance"),
    lambda d: d.update(extra="unexpected"),
    lambda d: d.update(status="ERROR"),
    lambda d: d.update(exit_code=7),
    lambda d: d.update(evidence="MAYBE"),
    lambda d: d.update(evidence=None),
    lambda d: d.update(document="error"),
    lambda d: d.update(scope="whole-product acceptance"),
    lambda d: d.update(resumable=True),
    lambda d: d.update(resumable=0),
    lambda d: d.update(schema_version=2),
    lambda d: d.update(schema_version=True),
    lambda d: d.update(exit_code=True),
    lambda d: d.update(checks={}),
    lambda d: d.update(checks={"Configuration valid": "ready"}),
    lambda d: d.update(checks=["Configuration valid"]),
    lambda d: d["provenance"].update(read_only=False),
    lambda d: d["provenance"].update(verified_facts_only="yes"),
    lambda d: d["provenance"].update(source="synthetic"),
])
def test_verification_document_rejects_unstable_shapes(mutate):
    document = cli.readiness_document(observed())
    mutate(document)
    with pytest.raises(ValueError):
        contract.validate_document(document)


def test_error_document_accepts_every_registered_code_and_rejects_unknown():
    for code in sorted(contract.ADMISSION_CODES | contract.OPERATION_CODES):
        document = contract.error_envelope(mode="READINESS", code=code,
                                           message=contract.CANONICAL_MESSAGES[code])
        assert contract.validate_document(document) == document
        assert document["exit_code"] == 2 and document["resumable"] is False
        assert document["status"] == "ERROR"
    for code in ("CLI_NOT_REGISTERED", "", "lower_case"):
        with pytest.raises(ValueError):
            contract.error_envelope(mode="READINESS", code=code, message="x")


def test_error_message_is_single_line_bounded_and_never_empty():
    document = contract.error_envelope(
        mode="READINESS", code=contract.ERROR_CODE_USAGE,
        message="line\nbreak\x00 and\tspaces" + "x" * 500)
    message = document["error"]["message"]
    assert "\n" not in message and "\x00" not in message and "\t" not in message
    assert len(message) <= 360
    empty = contract.error_envelope(mode="READINESS", code=contract.ERROR_CODE_USAGE,
                                    message="")
    assert empty["error"]["message"] and contract.validate_document(empty) == empty


def test_canonical_messages_cover_registered_codes():
    assert set(contract.CANONICAL_MESSAGES) == set(contract.ADMISSION_CODES | contract.OPERATION_CODES)
    for code, message in contract.CANONICAL_MESSAGES.items():
        assert message and message == message.strip()
        assert "\n" not in message and len(message) <= 360
        document = contract.error_envelope(mode="READINESS", code=code, message=message)
        assert document["error"] == {"code": code, "message": message}


# --- registry completeness against the real entry points --------------------

_LITERAL = re.compile(r'"(CLI_[A-Z0-9_]+)"')


def _literals(relative):
    return set(_LITERAL.findall((ROOT / relative).read_text(encoding="utf-8")))


def test_maintenance_client_codes_are_all_registered():
    emitted = _literals("cli/__main__.py")
    assert emitted == set(contract.MAINTENANCE_CODES)
    assert emitted <= contract.ERROR_CODES


def test_verification_cli_emits_no_unregistered_literal():
    assert _literals("cli/verify_readiness.py") <= contract.ERROR_CODES


# --- readiness --json behavior ---------------------------------------------

@pytest.mark.parametrize(("ready", "status", "exit_code"), [
    (True, "PASS", 0), (False, "FAIL", 1),
])
def test_readiness_json_emits_one_versioned_document(monkeypatch, capsys, ready, status, exit_code):
    monkeypatch.setattr(cli, "collect_readiness", lambda *_a, **_k: observed(ready))
    assert cli.main(["--json"]) == exit_code
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    assert contract.validate_document(document) == document
    assert (document["status"], document["exit_code"]) == (status, exit_code)
    assert document["document"] == "verification" and document["resumable"] is False
    assert captured.err == ""


def test_readiness_json_keeps_private_response_fields_out(monkeypatch, capsys):
    monkeypatch.setattr(cli, "collect_readiness", lambda *_a, **_k: observed(True))
    assert cli.main(["--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    serialized = json.dumps(document)
    assert "private" not in serialized and "DO_NOT_PRINT" not in serialized
    assert set(document["checks"]) == set(observed(True)["checks"])


def test_readiness_text_mode_is_unchanged(monkeypatch, capsys):
    monkeypatch.setattr(cli, "collect_readiness", lambda *_a, **_k: observed(False))
    assert cli.main([]) == 1
    output = capsys.readouterr()
    assert output.out.startswith("Job Platform Verification\n")
    assert not output.out.lstrip().startswith("{")


# --- structured refusal of every admission class ---------------------------

REFUSALS = (
    (["--json", "--full"], contract.ERROR_CODE_FIXTURE_REQUIRED,
     "requires explicit --fixture admission"),
    (["--json", "--dry-run"], contract.ERROR_CODE_FIXTURE_REQUIRED,
     "requires explicit --fixture admission"),
    (["--json", "--fixture"], contract.ERROR_CODE_FLAG_REQUIRES_MODE, "--fixture"),
    (["--json", "--connected-timeout", "60"], contract.ERROR_CODE_FLAG_REQUIRES_MODE, "timeout"),
    (["--json", "--full", "--dry-run"], contract.ERROR_CODE_MODE_CONFLICT, "one execution mode"),
    (["--json", "--dry-run", "--fixture", "--api", "http://127.0.0.1:18801"],
     contract.ERROR_CODE_API_NOT_ALLOWED, "fixture target"),
    (["--json", "--api", "http://127.0.0.1:99999"], contract.ERROR_CODE_API_INVALID, "origin"),
    (["--json", "--timeout", "0"], contract.ERROR_CODE_TIMEOUT_INVALID, "timeout"),
    (["--json", "--full", "--fixture", "--connected-timeout", "0"],
     contract.ERROR_CODE_CONNECTED_TIMEOUT_INVALID, "connected timeout"),
    (["--json", "--unknown-flag"], contract.ERROR_CODE_USAGE, "invalid"),
)


@pytest.mark.parametrize(("argv", "code", "hint"), REFUSALS)
def test_json_refusal_is_structured_and_touches_no_service(monkeypatch, capsys, argv, code, hint):
    monkeypatch.setattr(cli, "collect_readiness", forbidden)
    monkeypatch.setattr(RUN_CONNECTED, forbidden)
    with pytest.raises(SystemExit) as result:
        cli.main(argv)
    assert result.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    document = json.loads(captured.err)
    assert contract.validate_document(document) == document
    assert document["document"] == "error" and document["exit_code"] == 2
    assert document["error"] == {"code": code, "message": contract.CANONICAL_MESSAGES[code]}
    assert hint in document["error"]["message"]


def test_json_refusal_never_echoes_caller_supplied_values(monkeypatch, capsys):
    monkeypatch.setattr(cli, "collect_readiness", forbidden)
    secret = "https://agent:synthetic-secret@employer.invalid"
    with pytest.raises(SystemExit) as result:
        cli.main(["--json", "--api", secret])
    assert result.value.code == 2
    stderr = capsys.readouterr().err
    assert json.loads(stderr)["error"]["code"] == contract.ERROR_CODE_API_INVALID
    for fragment in ("synthetic-secret", "agent", "employer.invalid"):
        assert fragment not in stderr


def test_refusal_without_json_keeps_the_legacy_text_surface(monkeypatch, capsys):
    monkeypatch.setattr(cli, "collect_readiness", forbidden)
    with pytest.raises(SystemExit) as result:
        cli.main(["--full"])
    assert result.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("verify_readiness.py: error: ")


def test_help_still_exits_zero(capsys):
    with pytest.raises(SystemExit) as result:
        cli.main(["--help"])
    assert result.value.code == 0
    assert "usage:" in capsys.readouterr().out


# --- execution report invariants -------------------------------------------

def _completed_report(mode="CONNECTED", *, started_at=None, finished_at=None):
    report = new_report("synthetic-invocation", REVISION, DIGEST, mode=mode)
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    if started_at is not None:
        report["started_at"] = started_at
    if finished_at is not None:
        report["finished_at"] = finished_at
    return report


@pytest.mark.parametrize("mode", ["CONNECTED", "DRY_RUN"])
def test_execution_report_invariants_accept_current_reports(mode):
    report = new_report("synthetic-invocation", REVISION, DIGEST, mode=mode)
    assert contract.validate_execution_report(report) == report


@pytest.mark.parametrize("cleanup", [
    {"status": "PASS", "reason": "synthetic"},
    {"status": "FAIL", "reason": "synthetic"},
    {"status": "BLOCKED", "reason": "synthetic"},
    {"status": "NOT_RUN", "reason": "synthetic"},
])
def test_execution_report_invariants_accept_cleanup_evidence_shape(cleanup):
    report = _completed_report()
    report["cleanup"] = cleanup
    if cleanup["status"] == "NOT_RUN":
        for row in report["checks"].values():
            row["status"] = "NOT_RUN"
    assert contract.validate_execution_report(report) == report


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(external_submission_enabled=True),
    lambda r: r.update(execution_mode="LIVE"),
    lambda r: r.update(scope=""),
    lambda r: r.update(invocation_id=""),
    lambda r: r.update(revision="short"),
    lambda r: r.update(source_sha256="n" * 40),
    lambda r: r.update(checks={}),
    lambda r: next(iter(r["checks"].values())).update(status="OK"),
    lambda r: next(iter(r["checks"].values())).update(reason=""),
    lambda r: next(iter(r["checks"].values())).update(reason="   "),
    lambda r: next(iter(r["checks"].values())).pop("reason"),
    lambda r: r["checks"].pop(checks_for(r["execution_mode"])[0]),
    lambda r: r["checks"].update(unexpected={"status": "PASS", "reason": "synthetic"}),
    lambda r: r.update(execution_mode="DRY_RUN"),
    lambda r: r.update(schema_version=3),
])
def test_execution_report_invariants_reject_unstable_reports(mutate):
    report = new_report("synthetic-invocation", REVISION, DIGEST)
    mutate(report)
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


@pytest.mark.parametrize("cleanup", [
    "PASS", None, [], {"status": "PASS"}, {"status": "PASS", "reason": ""},
    {"status": "PASS", "reason": "   "}, {"status": "PASS", "reason": ["synthetic"]},
    {"status": "UNKNOWN", "reason": "synthetic"}, {"reason": "synthetic"},
])
def test_execution_report_invariants_reject_malformed_cleanup_evidence(cleanup):
    report = _completed_report()
    report["cleanup"] = cleanup
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


def test_execution_report_invariants_reject_not_run_cleanup_with_all_pass_checks():
    report = _completed_report()
    report["cleanup"] = {"status": "NOT_RUN", "reason": "synthetic"}
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


def test_execution_report_invariants_reject_not_run_cleanup_with_executed_checks():
    report = _completed_report()
    next(iter(report["checks"].values()))["status"] = "NOT_RUN"
    report["cleanup"] = {"status": "NOT_RUN", "reason": "synthetic"}
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


@pytest.mark.parametrize("extra", [
    {1, 2}, b"bytes", float("nan"), float("inf"), {("tuple",): "value"},
])
def test_execution_report_invariants_reject_non_json_evidence(extra):
    report = _completed_report()
    report["extra"] = extra
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


@pytest.mark.parametrize("value", [
    {1: "coerced"}, {True: "coerced"}, {None: "coerced"},
    {"lifecycle": ("not", "a", "json", "array")},
    {"nested": {"dependency": {2: "9.0.3"}}},
])
def test_strict_json_evidence_rejects_coerced_keys_and_containers(value):
    assert contract.valid_json_evidence(value) is False


def test_strict_json_evidence_accepts_native_json_values():
    value = {"string": "value", "list": [1, 2.5, True, None, "ok"],
             "nested": {"dependency": "9.0.3"}}
    assert contract.valid_json_evidence(value) is True


@pytest.mark.parametrize("mutate", [
    lambda r: r["observations"].update({1: "coerced"}),
    lambda r: r["observations"].update(persisted_state=("DRY_RUN_COMPLETE",)),
    lambda r: r.update(runtime={
        "pid": 123, "python": "3.12.10", "dependencies": {1: "9.0.3"}}),
    lambda r: r["cleanup"].update({1: "coerced"}),
])
def test_execution_report_rejects_coerced_optional_observations(mutate):
    report = _completed_report()
    mutate(report)
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


@pytest.mark.parametrize("runtime", [
    {"pid": "bad"}, {"pid": True}, {"pid": -1}, {"pid": 0},
    {"parent_pid": "bad"}, {"python": 3}, {"platform": ""},
    {"database": []}, {"execution": {}}, {"dependencies": []},
    {"dependencies": {"pkg": 1}}, {"dependencies": {"": "1"}},
    {"extra": "bad"},
])
def test_execution_report_rejects_malformed_runtime_report(runtime):
    report = _completed_report()
    report["runtime"] = runtime
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


@pytest.mark.parametrize("runtime", [
    {}, {"pid": 123}, {"parent_pid": 1}, {"python": "3.12.10"},
    {"platform": "win32"}, {"database": "owned temporary SQLite"},
    {"execution": "API + inline durable operation executor"},
    {"dependencies": {"pytest": "9.0.3"}},
    {"pid": 123, "python": "3.12.10", "dependencies": {"pytest": "9.0.3"}},
])
def test_execution_report_accepts_partial_runtime_report(runtime):
    report = _completed_report()
    report["runtime"] = runtime
    assert contract.validate_execution_report(report) == report


@pytest.mark.parametrize("mode", ["CONNECTED", "DRY_RUN"])
def test_execution_report_invariants_reject_truncated_cleanup_artifact(mode):
    report = _completed_report(mode=mode)
    report.pop("cleanup")
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)
    partial = new_report("synthetic-invocation", REVISION, DIGEST, mode=mode)
    assert contract.validate_execution_report(partial) == partial


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(schema_version=2.0),
])
def test_execution_report_invariants_reject_non_integer_version_encoding(mutate):
    report = _completed_report()
    mutate(report)
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


def _full_report(**overrides):
    functional = _completed_report(
        started_at="2026-12-14T00:00:01+00:00",
        finished_at="2026-12-14T00:00:02+00:00")
    deployment = {"commit": REVISION, "version": "1.0.0", "operation_mode": "PERSONAL"}
    report = {
        "schema_version": 1, "mode": "FULL", "started_at": "2026-12-14T00:00:00+00:00",
        "finished_at": "2026-12-14T00:00:03+00:00", "status": "PASS", "exit_code": 0,
        "runtime_before": {
            "ready": True,
            "checks": {"Application worker": "PASS", "Deployment identity": "PASS"},
            "observed_at": "2026-12-14T00:00:00.500000+00:00",
            "deployment": dict(deployment),
        },
        "runtime_after": {
            "ready": True,
            "checks": {"Application worker": "PASS", "Deployment identity": "PASS"},
            "observed_at": "2026-12-14T00:00:02.500000+00:00",
            "deployment": dict(deployment),
        },
        "functional": functional,
        "revision_identity": {
            "status": "PASS", "working_tree_clean": True,
            "source_before": {"revision": REVISION, "source_sha256": DIGEST},
            "source_after": {"revision": REVISION, "source_sha256": DIGEST},
            "functional_inputs_match": True,
            "reason": "synthetic ordered sequence",
        },
    }
    report.update(overrides)
    return report


@pytest.mark.parametrize("change", [
    {"status": "FAIL", "exit_code": 0},
    {"status": "FAIL", "exit_code": True},
    {"status": "FAIL", "exit_code": 1.0},
    {"schema_version": True},
    {"schema_version": 1.0},
    {"runtime_before": []},
    {"runtime_after": "not-an-object"},
    {"revision_identity": []},
])
def test_full_execution_report_invariants_reject_inconsistent_encodings(change):
    with pytest.raises(ValueError):
        contract.validate_execution_report(_full_report(**change))


@pytest.mark.parametrize("mutate", [
    lambda r: r.pop("finished_at"),
    lambda r: r.update(started_at="not-a-time"),
    lambda r: r.update(started_at="2026-12-14T00:00:00"),
    lambda r: r.update(finished_at="2026-12-13T23:59:59+00:00"),
    lambda r: r["runtime_before"].pop("observed_at"),
    lambda r: r["runtime_after"].update(observed_at="not-a-time"),
    lambda r: r["runtime_before"].update(observed_at="2026-12-13T23:59:59+00:00"),
    lambda r: r["runtime_after"].update(observed_at="2026-12-14T00:00:01.500000+00:00"),
    lambda r: r["functional"].update(
        started_at="2026-12-13T23:00:00+00:00",
        finished_at="2026-12-13T23:30:00+00:00"),
    lambda r: r["functional"].update(finished_at="2026-12-14T00:00:04+00:00"),
    lambda r: r["functional"].pop("finished_at"),
])
def test_full_execution_report_invariants_reject_stale_or_out_of_order_sequence(mutate):
    report = _full_report()
    mutate(report)
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


def _sealed_full_report(**overrides):
    report = _full_report(**overrides)
    report["manifest"] = contract.full_report_manifest(report)
    return report


def test_full_report_manifest_round_trips_and_rejects_substituted_components():
    report = _sealed_full_report()
    assert contract.validate_execution_report(report) == report
    round_trip = json.loads(json.dumps(report))
    assert contract.validate_execution_report(round_trip) == round_trip
    older = _sealed_full_report()
    older["functional"]["observations"] = {"older_component": True}
    older["functional"]["invocation_id"] = "older-invocation"
    for mutate in (
        lambda r: r["functional"].update(older["functional"]),
        lambda r: r["revision_identity"].update(reason="older but individually valid reason"),
        lambda r: r["runtime_before"]["checks"].update({"older": "PASS"}),
        lambda r: r["functional"]["cleanup"].update(reason="older valid cleanup reason"),
        lambda r: r["functional"].update(observations={"older": True}),
    ):
        mutated = deepcopy(report)
        mutate(mutated)
        with pytest.raises(ValueError):
            contract.validate_execution_report(mutated)
    older["manifest"] = contract.full_report_manifest(older)
    assert contract.validate_execution_report(older) == older


def test_full_report_manifest_rejects_malformed_shapes():
    valid = contract.full_report_manifest(_full_report())
    malformed = [
        "sha256", [], {},
        {**valid, "schema_version": 2},
        {**valid, "schema_version": True},
        {**valid, "algorithm": "md5"},
        {**valid, "outer": "short"},
        {**valid, "outer": "0" * 64},
        {**valid, "components": {**valid["components"], "extra": "0" * 64}},
        {**valid, "components": {**valid["components"], "functional": "short"}},
        {**valid, "components": {**valid["components"], "functional": "0" * 64}},
    ]
    for manifest in malformed:
        report = _full_report()
        report["manifest"] = manifest
        with pytest.raises(ValueError):
            contract.validate_execution_report(report)


@pytest.mark.parametrize("mutate", [
    lambda r: r["runtime_before"]["deployment"].update(commit="c" * 40),
    lambda r: r["runtime_after"]["deployment"].update(commit="c" * 40),
    lambda r: r["runtime_after"].update(
        deployment={"commit": REVISION, "version": "2.0.0", "operation_mode": "PERSONAL"}),
    lambda r: r["runtime_before"].update(ready=False),
    lambda r: r["runtime_before"].update(checks={"Application worker": "FAIL"}),
    lambda r: r["runtime_before"].update(ready="yes"),
    lambda r: r["runtime_before"].pop("deployment"),
    lambda r: r["runtime_after"]["deployment"].pop("version"),
    lambda r: r["revision_identity"]["source_before"].update(revision="c" * 40),
    lambda r: r["revision_identity"]["source_after"].update(source_sha256="c" * 64),
    lambda r: r["revision_identity"].update(functional_inputs_match=False),
    lambda r: r["revision_identity"].update(working_tree_clean=False),
    lambda r: r["revision_identity"].update(status="FAIL"),
    lambda r: r["revision_identity"].update(reason="   "),
    lambda r: r["revision_identity"].pop("source_before"),
    lambda r: r["functional"].update(revision="c" * 40),
])
def test_full_execution_report_rejects_mismatched_or_unproven_run_identity(mutate):
    report = _full_report()
    mutate(report)
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


def test_full_execution_report_rejects_dry_run_inner_evidence_for_full_pass():
    report = _full_report()
    report["functional"] = _completed_report(
        "DRY_RUN", started_at="2026-12-14T00:00:01+00:00",
        finished_at="2026-12-14T00:00:02+00:00")
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


def test_full_execution_report_accepts_valid_matching_partial_exit_two():
    report = _full_report(status="FAIL", exit_code=2)
    next(iter(report["functional"]["checks"].values()))["status"] = "NOT_RUN"
    assert contract.validate_execution_report(report) == report


@pytest.mark.parametrize("mutate", [
    lambda r: r["functional"].pop("schema_version"),
    lambda r: r["functional"].update(schema_version=1),
    lambda r: r["functional"].update(schema_version=3),
    lambda r: r["functional"].update(schema_version="2"),
    lambda r: r["functional"].update(schema_version=True),
    lambda r: r["functional"].update(schema_version=2.0),
])
def test_full_execution_report_requires_version_two_functional_body(mutate):
    report = _sealed_full_report()
    mutate(report)
    report["manifest"] = contract.full_report_manifest(report)
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


@pytest.mark.parametrize("status", [[], {}, ["PASS"], {"value": "PASS"}])
def test_full_execution_report_rejects_unhashable_status_as_value_error(status):
    report = _sealed_full_report(status=status)
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


@pytest.mark.parametrize("mutate", [
    lambda r: r["runtime_after"]["deployment"].update(commit="c" * 40),
    lambda r: r["revision_identity"].update(functional_inputs_match=False),
])
def test_full_execution_report_rejects_mismatched_partial_identity(mutate):
    report = _full_report(status="FAIL", exit_code=2)
    next(iter(report["functional"]["checks"].values()))["status"] = "NOT_RUN"
    mutate(report)
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


def test_full_execution_report_accepts_partial_without_optional_sections():
    report = _full_report(status="FAIL", exit_code=2)
    next(iter(report["functional"]["checks"].values()))["status"] = "NOT_RUN"
    for key in ("observations", "runtime", "workspace"):
        report["functional"].pop(key, None)
    for snapshot in ("runtime_before", "runtime_after"):
        report[snapshot].pop("scope", None)
        report[snapshot].pop("api_origin", None)
    assert contract.validate_execution_report(report) == report


@pytest.mark.parametrize("label", ["runtime_before", "runtime_after"])
@pytest.mark.parametrize("mutation", [
    "empty_checks", "missing_identity_check", "identity_not_run_with_deployment",
    "identity_pass_without_deployment", "ready_without_deployment",
])
def test_full_execution_report_rejects_incoherent_deployment_readiness(label, mutation):
    report = _full_report(status="FAIL", exit_code=1)
    snapshot = report[label]
    if mutation == "empty_checks":
        snapshot["checks"] = {}
    elif mutation == "missing_identity_check":
        snapshot["checks"].pop("Deployment identity")
    elif mutation == "identity_not_run_with_deployment":
        snapshot.update(ready=False)
        snapshot["checks"]["Deployment identity"] = "NOT_RUN"
    elif mutation == "identity_pass_without_deployment":
        snapshot.update(ready=False, deployment=None)
    else:
        assert mutation == "ready_without_deployment"
        snapshot.pop("deployment")
        snapshot["checks"].pop("Deployment identity")
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


def test_full_execution_report_accepts_failed_readiness_without_deployment():
    report = _full_report(status="FAIL", exit_code=1)
    for snapshot in ("runtime_before", "runtime_after"):
        report[snapshot].update(
            ready=False, deployment=None,
            checks={"Deployment identity": "NOT_RUN", "Application worker": "NOT_RUN"})
    assert contract.validate_execution_report(report) == report


@pytest.mark.parametrize("operation_mode", ["PERSONAL", "FIXTURE"])
@pytest.mark.parametrize("checks_state", ["all_pass", "partial_not_run"])
def test_full_execution_report_rejects_fail_exit_one_contradicting_coherent_evidence(
        operation_mode, checks_state):
    report = _full_report(status="FAIL", exit_code=1)
    for snapshot in ("runtime_before", "runtime_after"):
        report[snapshot]["deployment"]["operation_mode"] = operation_mode
    report["functional"]["runtime"] = {
        "pid": 123, "python": "3.12.10", "dependencies": {"pytest": "9.0.3"}}
    if checks_state == "partial_not_run":
        next(iter(report["functional"]["checks"].values()))["status"] = "NOT_RUN"
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


def test_full_execution_report_accepts_fail_exit_one_with_failed_check_evidence():
    report = _full_report(status="FAIL", exit_code=1)
    report["functional"]["runtime"] = {
        "pid": 123, "python": "3.12.10", "dependencies": {"pytest": "9.0.3"}}
    next(iter(report["functional"]["checks"].values()))["status"] = "FAIL"
    assert contract.validate_execution_report(report) == report


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(unexpected={"bad": True}),
    lambda r: r["functional"].update(unexpected="bad"),
    lambda r: r["runtime_before"].update(unexpected="bad"),
    lambda r: r["revision_identity"].update(unexpected="bad"),
    lambda r: r["functional"]["cleanup"].update(unexpected="bad"),
    lambda r: next(iter(r["functional"]["checks"].values())).update(unexpected="bad"),
    lambda r: r["functional"].update(observations="not-an-object"),
    lambda r: r["functional"].update(runtime=[]),
    lambda r: r["functional"].update(workspace=["bad"]),
])
def test_full_execution_report_rejects_unexpected_or_malformed_extra_data(mutate):
    report = _full_report()
    mutate(report)
    with pytest.raises(ValueError):
        contract.validate_execution_report(report)


def test_full_execution_report_invariants_accept_and_reject():
    full = _full_report()
    functional = full["functional"]
    assert contract.validate_execution_report(full) == full
    failed = dict(full, status="FAIL", exit_code=1,
                  functional=dict(functional, cleanup={"status": "BLOCKED", "reason": "synthetic"}))
    assert contract.validate_execution_report(failed) == failed

    for change in (
        {"status": "PARTIAL"}, {"exit_code": 7}, {"functional": None},
        {"status": None}, {"status": "PASS", "exit_code": 1},
        {"status": "PASS", "exit_code": 2},
    ):
        mutated = dict(full, **change)
        with pytest.raises(ValueError):
            contract.validate_execution_report(mutated)
    for functional_change in (
        {"cleanup": "PASS"},
        {"cleanup": {"status": "PASS"}},
        {"cleanup": {"status": "BLOCKED", "reason": "synthetic"}},
        {"cleanup": {"status": "NOT_RUN", "reason": "synthetic"}},
        {"cleanup": {"status": "PASS", "reason": "   "}},
    ):
        mutated = dict(full, functional=dict(functional, **functional_change))
        with pytest.raises(ValueError):
            contract.validate_execution_report(mutated)
    failed_check = _completed_report(
        started_at="2026-12-14T00:00:01+00:00",
        finished_at="2026-12-14T00:00:02+00:00")
    next(iter(failed_check["checks"].values()))["status"] = "FAIL"
    mutated = dict(full, functional=failed_check)
    with pytest.raises(ValueError):
        contract.validate_execution_report(mutated)


def test_no_document_claims_resumption_or_submission():
    verification = cli.readiness_document(observed())
    error = contract.error_envelope(mode="READINESS", code=contract.ERROR_CODE_USAGE,
                                    message=contract.CANONICAL_MESSAGES[contract.ERROR_CODE_USAGE])
    for document in (verification, error):
        assert document["resumable"] is False
        assert "resume_token" not in document and "cursor" not in document
        assert document.get("external_submission_enabled") is not True
