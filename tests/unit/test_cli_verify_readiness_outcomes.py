"""Readiness evidence maps to truthful status and exit codes (MJ-REF-040).

Confirmed blocking evidence is FAIL/1. Absent or unavailable evidence is
NOT_RUN/2 and must never be reported as a confirmed failure.
"""
from __future__ import annotations

import json

import pytest

from cli import contract
from cli import verify_readiness as cli


PASS, FAIL, NOT_RUN = "PASS", "FAIL", "NOT_RUN"


def _checks(**overrides):
    checks = {"Configuration valid": PASS, "PostgreSQL reachable": PASS}
    checks.update(overrides)
    return checks


def _degraded_payload():
    """All checks true but the service does not declare readiness."""
    return {"status": "degraded", "db_backend": "postgresql", "checks": {
        "configuration": True, "schema": True, "database": True, "queue": True,
        "scheduler": True, "worker": True,
        "workers": {name: True for name, _ in cli._QUEUE_LABELS}}}


def _blocked_payload():
    return {"status": "ready", "db_backend": "postgresql", "checks": {
        "configuration": True, "schema": True, "database": False, "queue": True,
        "scheduler": True, "worker": True,
        "workers": {name: True for name, _ in cli._QUEUE_LABELS}}}


def _mixed_payload():
    """One explicit failure plus several absent checks."""
    return {"status": "ready", "db_backend": "postgresql", "checks": {
        "configuration": True, "database": False}}


@pytest.mark.parametrize(("checks", "ready", "status", "exit_code", "evidence"), [
    (_checks(), True, "PASS", 0, "READY"),
    (_checks(**{"Scheduler healthy": FAIL}), False, "FAIL", 1, "CONFIRMED_NOT_READY"),
    (_checks(**{"PostgreSQL reachable": FAIL}), False, "FAIL", 1, "CONFIRMED_NOT_READY"),
    # All checks pass but the service did not declare readiness: an explicit
    # negative answer, not missing evidence.
    (_checks(), False, "FAIL", 1, "CONFIRMED_NOT_READY"),
    # Some evidence, no explicit failure: incomplete, not failure.
    (_checks(**{"Scheduler healthy": NOT_RUN}), False, "NOT_RUN", 2, "INCOMPLETE"),
    (_checks(**{"Scheduler healthy": NOT_RUN, "PostgreSQL reachable": NOT_RUN}),
     False, "NOT_RUN", 2, "INCOMPLETE"),
    # No evidence at all.
    ({"Configuration valid": NOT_RUN, "PostgreSQL reachable": NOT_RUN},
     False, "NOT_RUN", 2, "UNAVAILABLE"),
    ({}, False, "NOT_RUN", 2, "UNAVAILABLE"),
    # A confirmed failure wins over unavailable siblings.
    ({"Configuration valid": PASS, "Scheduler healthy": FAIL,
      "PostgreSQL reachable": NOT_RUN}, False, "FAIL", 1, "CONFIRMED_NOT_READY"),
    ({"Configuration valid": FAIL, "PostgreSQL reachable": NOT_RUN},
     False, "FAIL", 1, "CONFIRMED_NOT_READY"),
])
def test_evidence_maps_to_documented_status_and_exit(checks, ready, status, exit_code, evidence):
    mapped = contract.readiness_document_status(checks, ready=ready)
    assert mapped == (status, exit_code, evidence)
    document = contract.verification_envelope(
        status=status, exit_code=exit_code, evidence=evidence,
        observed_at="2026-12-14T00:00:00+00:00", api_origin="http://127.0.0.1:18700",
        scope=contract.READINESS_SCOPE, checks=checks or {"Configuration valid": NOT_RUN})
    assert contract.validate_document(document) == document
    assert document["evidence"] == evidence


def test_unavailable_probe_is_not_run_not_fail():
    """A closed port is absent evidence; it must not read as a confirmed failure."""
    result = cli.collect_readiness("http://127.0.0.1:1", timeout=0.5)
    assert result["ready"] is False
    status, exit_code, evidence = contract.readiness_document_status(
        result["checks"], ready=result["ready"])
    assert (status, exit_code, evidence) == ("NOT_RUN", 2, "UNAVAILABLE")
    assert all(value == "NOT_RUN" for value in result["checks"].values())


def test_confirmed_failure_is_fail_and_exit_one():
    result = cli.evaluate_readiness(_blocked_payload())
    status, exit_code, evidence = contract.readiness_document_status(
        result["checks"], ready=result["ready"])
    assert (status, exit_code, evidence) == ("FAIL", 1, "CONFIRMED_NOT_READY")
    assert result["checks"]["PostgreSQL reachable"] == "FAIL"


def test_mixed_confirmed_failure_and_unavailable_is_fail():
    result = cli.evaluate_readiness(_mixed_payload())
    values = set(result["checks"].values())
    assert FAIL in values and NOT_RUN in values
    status, exit_code, evidence = contract.readiness_document_status(
        result["checks"], ready=result["ready"])
    assert (status, exit_code, evidence) == ("FAIL", 1, "CONFIRMED_NOT_READY")


def test_degraded_status_is_a_confirmed_negative():
    result = cli.evaluate_readiness(_degraded_payload())
    assert result["ready"] is False
    assert all(value == "PASS" for value in result["checks"].values())
    assert contract.readiness_document_status(
        result["checks"], ready=result["ready"]) == ("FAIL", 1, "CONFIRMED_NOT_READY")


def test_parsed_body_with_error_status_is_a_confirmed_negative():
    """If a caller has a validated body plus an error status, that is positive
    negative evidence; the live collector never does this because it refuses a
    non-200 body, which stays UNAVAILABLE."""
    result = cli.evaluate_readiness({**_degraded_payload(), "status": "ready"},
                                    http_status=503)
    assert result["ready"] is False
    assert contract.readiness_document_status(
        result["checks"], ready=result["ready"]) == ("FAIL", 1, "CONFIRMED_NOT_READY")


def test_json_document_carries_evidence_and_is_one_document(monkeypatch, capsys):
    from unittest import mock

    unavailable = {"ready": False, "checks": {"Configuration valid": NOT_RUN},
                   "observed_at": "2026-12-14T00:00:00+00:00",
                   "scope": contract.READINESS_SCOPE,
                   "api_origin": "http://127.0.0.1:18700"}
    with mock.patch.object(cli, "collect_readiness", return_value=unavailable):
        assert cli.main(["--json"]) == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    document = json.loads(captured.out)
    assert contract.validate_document(document) == document
    assert (document["status"], document["exit_code"], document["evidence"]) == (
        "NOT_RUN", 2, "UNAVAILABLE")


def test_text_mode_keeps_the_historical_zero_or_one_result(monkeypatch, capsys):
    """Text output stays 0/1; only the JSON document distinguishes absent evidence."""
    from unittest import mock

    unavailable = {"ready": False, "checks": {"Configuration valid": NOT_RUN},
                   "observed_at": "2026-12-14T00:00:00+00:00",
                   "scope": contract.READINESS_SCOPE,
                   "api_origin": "http://127.0.0.1:18700"}
    with mock.patch.object(cli, "collect_readiness", return_value=unavailable):
        assert cli.run("http://127.0.0.1:18700") == 1
    text = capsys.readouterr()
    assert "[NOT_RUN] Configuration valid" in text.out
    assert not text.out.lstrip().startswith("{")
    # The same result through --json keeps the truthful tri-state.
    with mock.patch.object(cli, "collect_readiness", return_value=unavailable):
        assert cli.main(["--json"]) == 2
    document = json.loads(capsys.readouterr().out)
    assert (document["status"], document["exit_code"], document["evidence"]) == (
        "NOT_RUN", 2, "UNAVAILABLE")

    blocked = cli.evaluate_readiness(_blocked_payload())
    blocked.update(observed_at="2026-12-14T00:00:00+00:00",
                   scope=contract.READINESS_SCOPE, api_origin="http://127.0.0.1:18700")
    with mock.patch.object(cli, "collect_readiness", return_value=blocked):
        assert cli.run("http://127.0.0.1:18700") == 1

    ready = cli.evaluate_readiness({
        "status": "ready", "db_backend": "postgresql", "checks": {
            "configuration": True, "schema": True, "database": True, "queue": True,
            "scheduler": True, "worker": True,
            "workers": {name: True for name, _ in cli._QUEUE_LABELS}}})
    ready.update(observed_at="2026-12-14T00:00:00+00:00",
                 scope=contract.READINESS_SCOPE, api_origin="http://127.0.0.1:18700")
    with mock.patch.object(cli, "collect_readiness", return_value=ready):
        assert cli.run("http://127.0.0.1:18700") == 0


def test_parser_refusals_and_input_omission_are_preserved(capsys):
    cases = (["--full"], ["--dry-run"], ["--full", "--dry-run"],
             ["--json", "--fixture"], ["--json", "--timeout", "nan"],
             ["--json", "--api", "https://user:synthetic-secret@example.invalid"])
    for argv in cases:
        with pytest.raises(SystemExit) as result:
            cli.main(argv)
        assert result.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "synthetic-secret" not in captured.err


def test_origin_contract_stays_credential_free_http_or_https():
    # Preserved: an explicit self-hosted HTTP(S) origin is accepted, and the
    # loopback URL is only the documented default.
    assert cli.DEFAULT_API == "http://127.0.0.1:18700"
    for accepted in ("https://self-hosted.example", "http://127.0.0.1:18700",
                     "http://127.0.0.1:18700/"):
        assert cli.validate_api_origin(accepted)
    for rejected in ("https://user:secret@example.invalid", "ftp://example.invalid",
                     "https://example.invalid/api", "https://example.invalid?x=1"):
        with pytest.raises(ValueError):
            cli.validate_api_origin(rejected)
