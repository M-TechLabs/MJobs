"""Mode authority and combined reports must not invent current execution."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import socketserver
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from cli import contract
from cli import verify_readiness as cli
from cli.verification_checks import CHECKS, DRY_RUN_CHECKS, new_report, validate_report
from services.ai.providers import transport


REVISION = "a" * 40
DIGEST = "b" * 64
EDITED_DIGEST = "c" * 64
OTHER_REVISION = "b" * 40
OTHER_DIGEST = "d" * 64


def functional_report():
    report = new_report("current", REVISION, DIGEST)
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic unit contract")
    report["cleanup"] = {"status": "PASS", "reason": "synthetic unit contract"}
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    return report


def runtime_report():
    return {"ready": True,
            "checks": {"Application worker": "PASS", "Deployment identity": "PASS"},
            "deployment": {"commit": REVISION, "version": "1.0.0", "operation_mode": "PERSONAL"}}


def deep_observation_value(depth=1200):
    value = 0
    for _ in range(depth):
        value = [value]
    return value


def ready_payload():
    return {"status": "ready", "db_backend": "postgresql", "checks": {
        "configuration": True, "schema": True, "database": True, "queue": True,
        "scheduler": True, "worker": True, "workers": {name: True for name, _ in cli._QUEUE_LABELS}},
        "private": "do-not-return-this"}


def json_stream(value):
    return httpx.Response(200, stream=httpx.ByteStream(json.dumps(value).encode()))


def test_dry_run_has_a_distinct_exact_inventory_and_cannot_be_changed_by_child():
    expected = new_report("invocation", REVISION, DIGEST, mode="DRY_RUN")
    assert set(expected["checks"]) == set(DRY_RUN_CHECKS)
    assert "mock confirmation" not in expected["checks"]
    assert "duplicate-submission protection" not in expected["checks"]
    assert "Scoring functional" in expected["checks"]
    received = deepcopy(expected)
    received.update(runtime={"pid": 123, "python": sys.version.split()[0]},
                    finished_at=datetime.now(timezone.utc).isoformat())
    validate_report(received, expected, pid=123)
    received["execution_mode"] = "CONNECTED"
    with pytest.raises(ValueError, match="identity mismatch"):
        validate_report(received, expected, pid=123)
    received["execution_mode"] = "DRY_RUN"
    received["checks"]["mock confirmation"] = {"status": "PASS", "reason": "forged"}
    with pytest.raises(ValueError, match="check set"):
        validate_report(received, expected, pid=123)
    with pytest.raises(ValueError):
        new_report("invocation", REVISION, DIGEST, mode="unknown")


@pytest.mark.parametrize("failure", [None, "runtime", "missing", "cleanup", "different",
                                         "changed", "dirty", "missing_identity"])
def test_full_report_requires_live_health_executed_checks_cleanup_and_same_source(monkeypatch, failure):
    observations = []
    created = []

    def observe(*_args, **_kwargs):
        index = len(observations)
        observation = runtime_report()
        if failure == "runtime" and index == 1:
            observation["ready"] = False
            observation["checks"]["Application worker"] = "FAIL"
        if failure == "changed" and index == 1:
            observation["deployment"]["commit"] = "b" * 40
        if failure == "missing_identity":
            observation["deployment"] = None
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        observations.append(observation)
        return observation

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: failure != "dirty")
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    calls = []

    def execute(**kwargs):
        calls.append(kwargs)
        report = functional_report()
        if failure == "missing":
            report["checks"]["Browser worker healthy"]["status"] = "NOT_RUN"
        if failure == "cleanup":
            report["cleanup"]["status"] = "BLOCKED"
        if failure == "different":
            report["revision"] = "b" * 40
        created.append(report)
        return report

    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    result = cli.run_full("http://127.0.0.1:18801", fixture=True)
    before, after = observations
    functional = created[0]
    assert calls == [{"fixture": True, "timeout": 120}]
    assert result["runtime_after"] is after
    assert result["functional"] is functional
    assert set(functional["checks"]) == set(CHECKS)
    assert result["status"] == ("PASS" if failure is None else "FAIL")
    assert (result["exit_code"] == 0) is (failure is None)
    if failure == "missing":
        assert result["exit_code"] == 2
    if failure == "runtime":
        assert result["functional"]["checks"]["Browser worker healthy"]["status"] == "PASS"
        assert result["runtime_after"]["checks"]["Application worker"] == "FAIL"


@pytest.mark.parametrize("change", ["transient_edit", "checkout_after_functional"])
def test_full_rejects_source_changes_during_live_probes_even_when_final_tree_is_clean(monkeypatch, change):
    source = {"revision": REVISION, "digest": DIGEST, "clean": True}
    probes = []
    created = []

    def observe(*_args, **_kwargs):
        probes.append(len(probes) + 1)
        if change == "transient_edit":
            # The child sees one stable edited tree throughout its execution;
            # both outer cleanliness observations still see the original tree.
            source.update(digest=EDITED_DIGEST if len(probes) == 1 else DIGEST,
                          clean=len(probes) == 2)
        elif len(probes) == 2:
            # A clean checkout can change after the child has returned without
            # changing the live deployment or the child's reported revision.
            source.update(revision=OTHER_REVISION, digest=OTHER_DIGEST)
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    def execute(**_kwargs):
        report = functional_report()
        report.update(revision=source["revision"], source_sha256=source["digest"])
        created.append(report)
        return report

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: source["clean"])
    monkeypatch.setattr("cli.verification_checks.source_identity",
                        lambda: (source["revision"], source["digest"]))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    result = cli.run_full("http://127.0.0.1:18801", fixture=True)
    functional = created[0]
    assert probes == [1, 2]
    assert result["runtime_before"]["ready"] and result["runtime_after"]["ready"]
    assert all(row["status"] == "PASS" for row in functional["checks"].values())
    assert functional["cleanup"]["status"] == "PASS"
    assert result["revision_identity"]["working_tree_clean"]
    assert result["status"] == "FAIL" and result["exit_code"] == 1
    assert result["revision_identity"]["status"] == "FAIL"
    assert result["revision_identity"]["source_before"] == {"revision": REVISION, "source_sha256": DIGEST}
    assert result["revision_identity"]["source_after"] == {
        "revision": source["revision"], "source_sha256": source["digest"]}
    assert result["revision_identity"]["functional_inputs_match"] is False


def test_interrupted_full_sequence_refuses_stale_functional_report_snapshot(monkeypatch, capsys):
    def observe(*_args, **_kwargs):
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    first = []

    def execute_first(**kwargs):
        report = functional_report()
        first.append(report)
        return report

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute_first)
    assert cli.main(["--full", "--fixture", "--json"]) == 0
    first_report = json.loads(capsys.readouterr().out)
    assert first_report["status"] == "PASS"
    stale_snapshot = deepcopy(first_report["functional"])
    time.sleep(0.02)
    monkeypatch.setattr("cli.verification_checks.run_connected",
                        lambda **kwargs: deepcopy(stale_snapshot))
    status = cli.main(["--full", "--fixture", "--json"])
    second_report = json.loads(capsys.readouterr().out)
    assert status == 1
    assert second_report["status"] == "FAIL"
    assert second_report["exit_code"] == 1


def test_interrupted_full_sequence_refuses_stale_runtime_snapshot(monkeypatch, capsys):
    stale = runtime_report()
    stale["observed_at"] = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    calls = []

    def observe(*_args, **_kwargs):
        calls.append(len(calls) + 1)
        if len(calls) == 2:
            return stale
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected",
                        lambda **kwargs: functional_report())
    status = cli.main(["--full", "--fixture", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert status == 1
    assert report["status"] == "FAIL"
    assert report["exit_code"] == 1


def test_full_cli_refuses_mismatched_inner_outer_report_despite_ordered_times(
        monkeypatch, capsys):
    def observe(*_args, **_kwargs):
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected",
                        lambda **kwargs: functional_report())
    valid = cli.run_full("http://127.0.0.1:18801", fixture=True)
    assert valid["status"] == "PASS" and valid["exit_code"] == 0
    mismatched = deepcopy(valid)
    mismatched["runtime_before"]["deployment"]["commit"] = OTHER_REVISION
    monkeypatch.setattr(cli, "run_full", lambda *args, **kwargs: deepcopy(mismatched))
    results = []
    for extra in ([], ["--json"]):
        status = cli.main(["--full", "--fixture", *extra])
        output = capsys.readouterr()
        results.append((status, output.out, output.err))
    assert results[0][0] == results[1][0] == 1
    document = json.loads(results[1][1])
    assert document["status"] == "FAIL" and document["exit_code"] == 1
    assert "Traceback" not in results[0][1] + results[0][2] + results[1][1] + results[1][2]


@pytest.mark.parametrize("mutation", ["failed_check_with_ready", "incomplete_deployment"])
def test_full_run_refuses_inconsistent_outer_runtime_snapshot(
        monkeypatch, mutation):
    def observe(*_args, **_kwargs):
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        if mutation == "failed_check_with_ready":
            observation["checks"] = {"Application worker": "FAIL"}
        else:
            assert mutation == "incomplete_deployment"
            observation["deployment"] = {"commit": REVISION}
        return observation

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected",
                        lambda **kwargs: functional_report())
    result = cli.run_full("http://127.0.0.1:18801", fixture=True)
    assert result["status"] == "FAIL"
    assert result["exit_code"] == 1


def test_full_partial_exit_is_preserved_for_matching_ordered_evidence(
        monkeypatch, capsys):
    def observe(*_args, **_kwargs):
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    def execute(**kwargs):
        report = functional_report()
        next(iter(report["checks"].values()))["status"] = "NOT_RUN"
        return report

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    results = []
    for extra in ([], ["--json"]):
        status = cli.main(["--full", "--fixture", *extra])
        results.append((status, capsys.readouterr().out))
    assert results[0][0] == results[1][0] == 2
    assert "Traceback" not in results[0][1] + results[1][1]
    report = json.loads(results[1][1])
    assert report["status"] == "FAIL" and report["exit_code"] == 2


@pytest.mark.parametrize("base_kind", ["pass", "partial"])
@pytest.mark.parametrize("loss", [
    "cleanup", "revision_identity", "source_before", "source_after",
    "runtime_before", "runtime_after", "deployment_before", "deployment_after",
    "functional", "runtime_checks_before", "runtime_observed_after",
    "revision_identity_shape",
])
def test_full_cli_missing_evidence_fails_closed_without_crashing(
        monkeypatch, capsys, base_kind, loss):
    def observe(*_args, **_kwargs):
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    def execute(**kwargs):
        report = functional_report()
        if base_kind == "partial":
            next(iter(report["checks"].values()))["status"] = "NOT_RUN"
        return report

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    valid = cli.run_full("http://127.0.0.1:18801", fixture=True)
    assert valid["exit_code"] == (0 if base_kind == "pass" else 2)
    damaged = deepcopy(valid)
    if loss == "cleanup":
        damaged["functional"].pop("cleanup", None)
    elif loss == "revision_identity":
        damaged.pop("revision_identity", None)
    elif loss == "source_before":
        damaged["revision_identity"].pop("source_before", None)
    elif loss == "source_after":
        damaged["revision_identity"].pop("source_after", None)
    elif loss == "runtime_before":
        damaged.pop("runtime_before", None)
    elif loss == "runtime_after":
        damaged.pop("runtime_after", None)
    elif loss == "deployment_before":
        damaged["runtime_before"].pop("deployment", None)
    elif loss == "deployment_after":
        damaged["runtime_after"].pop("deployment", None)
    elif loss == "functional":
        damaged.pop("functional", None)
    elif loss == "runtime_checks_before":
        damaged["runtime_before"].pop("checks", None)
    elif loss == "runtime_observed_after":
        damaged["runtime_after"].pop("observed_at", None)
    else:
        assert loss == "revision_identity_shape"
        damaged["revision_identity"] = []
    monkeypatch.setattr(cli, "run_full", lambda *args, **kwargs: deepcopy(damaged))
    text_status = cli.main(["--full", "--fixture"])
    text_output = capsys.readouterr()
    json_status = cli.main(["--full", "--fixture", "--json"])
    json_output = capsys.readouterr()
    assert text_status == json_status == 1
    combined = text_output.out + text_output.err + json_output.out + json_output.err
    assert "Traceback" not in combined
    document = json.loads(json_output.out)
    assert document["status"] == "FAIL" and document["exit_code"] == 1


@pytest.mark.parametrize(("base_kind", "component"), [
    ("pass", "revision_identity"),
    ("partial", "functional_observations"),
    ("pass", "runtime_before_checks"),
])
def test_full_cli_refuses_substituted_older_component(
        monkeypatch, capsys, base_kind, component):
    def observe(*_args, **_kwargs):
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    def execute(**kwargs):
        report = functional_report()
        if base_kind == "partial":
            next(iter(report["checks"].values()))["status"] = "NOT_RUN"
        return report

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    valid = cli.run_full("http://127.0.0.1:18801", fixture=True)
    assert valid["exit_code"] == (0 if base_kind == "pass" else 2)
    substituted = deepcopy(valid)
    if component == "revision_identity":
        substituted["revision_identity"]["reason"] = "older individually valid identity reason"
    elif component == "functional_observations":
        substituted["functional"]["observations"] = {"older_valid_component": True}
    else:
        assert component == "runtime_before_checks"
        substituted["runtime_before"]["checks"] = {
            "Application worker": "PASS", "older component": "PASS"}
    monkeypatch.setattr(cli, "run_full", lambda *args, **kwargs: deepcopy(substituted))
    for extra in ([], ["--json"]):
        status = cli.main(["--full", "--fixture", *extra])
        output = capsys.readouterr()
        assert status == 1, output.out + output.err
        assert "Traceback" not in output.out + output.err
        if extra:
            document = json.loads(output.out)
            assert document["status"] == "FAIL" and document["exit_code"] == 1


def test_full_partial_without_optional_sections_stays_readable(
        monkeypatch, capsys):
    def observe(*_args, **_kwargs):
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    def execute(**kwargs):
        report = functional_report()
        next(iter(report["checks"].values()))["status"] = "NOT_RUN"
        return report

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    valid = cli.run_full("http://127.0.0.1:18801", fixture=True)
    partial = deepcopy(valid)
    partial.pop("manifest", None)
    for key in ("observations", "runtime", "workspace"):
        partial["functional"].pop(key, None)
    for snapshot in ("runtime_before", "runtime_after"):
        partial[snapshot].pop("scope", None)
        partial[snapshot].pop("api_origin", None)
    monkeypatch.setattr(cli, "run_full", lambda *args, **kwargs: deepcopy(partial))
    results = []
    for extra in ([], ["--json"]):
        status = cli.main(["--full", "--fixture", *extra])
        results.append((status, capsys.readouterr()))
    assert results[0][0] == results[1][0] == 2
    combined = (results[0][1].out + results[0][1].err
                + results[1][1].out + results[1][1].err)
    assert "Traceback" not in combined
    document = json.loads(results[1][1].out)
    assert document["status"] == "FAIL" and document["exit_code"] == 2


@pytest.mark.parametrize("sealed", [True, False])
@pytest.mark.parametrize("extra_kind", [
    "top_level", "functional", "runtime_before", "revision_identity",
    "cleanup", "check_row", "observations_type",
])
def test_full_cli_refuses_extra_malformed_partial_data(
        monkeypatch, capsys, sealed, extra_kind):
    def observe(*_args, **_kwargs):
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    def execute(**kwargs):
        report = functional_report()
        next(iter(report["checks"].values()))["status"] = "NOT_RUN"
        return report

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    valid = cli.run_full("http://127.0.0.1:18801", fixture=True)
    assert valid["exit_code"] == 2
    damaged = deepcopy(valid)
    if not sealed:
        damaged.pop("manifest", None)
    if extra_kind == "top_level":
        damaged["extra_malformed"] = {"unexpected": True}
    elif extra_kind == "functional":
        damaged["functional"]["extra_malformed"] = "bad"
    elif extra_kind == "runtime_before":
        damaged["runtime_before"]["extra_malformed"] = "bad"
    elif extra_kind == "revision_identity":
        damaged["revision_identity"]["extra_malformed"] = "bad"
    elif extra_kind == "cleanup":
        damaged["functional"]["cleanup"]["extra_malformed"] = "bad"
    elif extra_kind == "check_row":
        next(iter(damaged["functional"]["checks"].values()))["extra_malformed"] = "bad"
    else:
        assert extra_kind == "observations_type"
        damaged["functional"]["observations"] = "bad"
    monkeypatch.setattr(cli, "run_full", lambda *args, **kwargs: deepcopy(damaged))
    for extra in ([], ["--json"]):
        status = cli.main(["--full", "--fixture", *extra])
        output = capsys.readouterr()
        assert status == 1, output.out + output.err
        assert "Traceback" not in output.out + output.err
        if extra:
            document = json.loads(output.out)
            assert document["status"] == "FAIL" and document["exit_code"] == 1
        else:
            assert "[FAIL]" in output.out


@pytest.mark.parametrize("malformed", ["empty_checks", "missing_identity_check"])
def test_full_partial_cli_reports_precise_incoherent_readiness(
        monkeypatch, capsys, malformed):
    def observe(*_args, **_kwargs):
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    def execute(**kwargs):
        report = functional_report()
        next(iter(report["checks"].values()))["status"] = "NOT_RUN"
        return report

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    valid = cli.run_full("http://127.0.0.1:18801", fixture=True)
    assert valid["exit_code"] == 2
    damaged = deepcopy(valid)
    damaged.pop("manifest", None)
    for snapshot in ("runtime_before", "runtime_after"):
        if malformed == "empty_checks":
            damaged[snapshot]["checks"] = {}
        else:
            assert malformed == "missing_identity_check"
            damaged[snapshot]["checks"].pop("Deployment identity")
    monkeypatch.setattr(cli, "run_full", lambda *args, **kwargs: deepcopy(damaged))
    results = []
    for extra in ([], ["--json"]):
        status = cli.main(["--full", "--fixture", *extra])
        results.append((status, capsys.readouterr()))
    assert results[0][0] == results[1][0] == 1
    combined = (results[0][1].out + results[0][1].err
                + results[1][1].out + results[1][1].err)
    assert "Traceback" not in combined
    document = json.loads(results[1][1].out)
    assert document["status"] == "FAIL" and document["exit_code"] == 1
    expected_reason = ("checks are empty" if malformed == "empty_checks"
                       else "deployment identity contradicts its checks")
    assert f"[FAIL] Completion report: full execution report runtime_before {expected_reason}" \
        in results[0][1].out


@pytest.mark.parametrize("base_kind", ["pass", "partial"])
@pytest.mark.parametrize("operation_mode", ["PERSONAL", "FIXTURE"])
def test_full_cli_rejects_fail_exit_one_contradicting_coherent_evidence(
        monkeypatch, capsys, base_kind, operation_mode):
    def observe(*_args, **_kwargs):
        observation = runtime_report()
        observation["deployment"]["operation_mode"] = operation_mode
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    def execute(**kwargs):
        report = functional_report()
        report["runtime"] = {"pid": 123, "python": "3.12.10",
                             "dependencies": {"pytest": "9.0.3"}}
        if base_kind == "partial":
            next(iter(report["checks"].values()))["status"] = "NOT_RUN"
        return report

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    valid = cli.run_full("http://127.0.0.1:18801", fixture=True)
    expected = 0 if base_kind == "pass" else 2
    assert valid["exit_code"] == expected
    assert contract.validate_execution_report(valid) == valid
    coherent = []
    for extra in ([], ["--json"]):
        status = cli.main(["--full", "--fixture", *extra])
        coherent.append((status, capsys.readouterr()))
    assert coherent[0][0] == coherent[1][0] == expected
    damaged = deepcopy(valid)
    damaged["status"] = "FAIL"
    damaged["exit_code"] = 1
    damaged.pop("manifest", None)
    damaged["manifest"] = contract.full_report_manifest(damaged)
    monkeypatch.setattr(cli, "run_full", lambda *args, **kwargs: deepcopy(damaged))
    text_status = cli.main(["--full", "--fixture"])
    text_output = capsys.readouterr()
    json_status = cli.main(["--full", "--fixture", "--json"])
    json_output = capsys.readouterr()
    combined = (text_output.out + text_output.err
                + json_output.out + json_output.err)
    assert "Traceback" not in combined
    assert text_status == json_status == 1
    assert ("[FAIL] Completion report: full execution report FAIL status "
            "contradicts coherent pass/partial evidence") in text_output.out
    document = json.loads(json_output.out)
    assert document["status"] == "FAIL" and document["exit_code"] == 1


@pytest.mark.parametrize("status", [[], {}, ["PASS"], {"value": "PASS"}])
def test_full_readback_refuses_unhashable_status_without_crashing(
        monkeypatch, capsys, status):
    def observe(*_args, **_kwargs):
        observation = runtime_report()
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        return observation

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: True)
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected",
                        lambda **kwargs: functional_report())
    valid = cli.run_full("http://127.0.0.1:18801", fixture=True)
    assert valid["status"] == "PASS" and valid["exit_code"] == 0
    damaged = deepcopy(valid)
    damaged["status"] = status
    damaged["manifest"] = contract.full_report_manifest(damaged)
    monkeypatch.setattr(cli, "run_full", lambda *args, **kwargs: deepcopy(damaged))
    text_status = cli.main(["--full", "--fixture"])
    text_output = capsys.readouterr()
    json_status = cli.main(["--full", "--fixture", "--json"])
    json_output = capsys.readouterr()
    combined = (text_output.out + text_output.err
                + json_output.out + json_output.err)
    assert "Traceback" not in combined
    assert text_status == json_status == 1
    assert "[FAIL] Completion report:" in text_output.out
    document = json.loads(json_output.out)
    assert document["status"] == "FAIL" and document["exit_code"] == 1


@pytest.mark.parametrize(("mode_args", "report_mode"), [
    (["--connected", "--fixture"], "CONNECTED"),
    (["--dry-run", "--fixture"], "DRY_RUN"),
])
@pytest.mark.parametrize(("check_state", "cleanup_state", "expected"), [
    ("partial", "pass", 2),
    ("partial", "not_run", 1),
    ("all_not_run", "not_run", 2),
    ("all_not_run", "pass", 2),
])
def test_standalone_partial_readback_distinguishes_coherent_from_inconsistent_cleanup(
        monkeypatch, capsys, mode_args, report_mode, check_state, cleanup_state, expected):
    report = new_report("invocation", REVISION, DIGEST, mode=report_mode)
    if check_state == "partial":
        for row in report["checks"].values():
            row.update(status="PASS", reason="synthetic")
        next(iter(report["checks"].values()))["status"] = "NOT_RUN"
    if cleanup_state == "pass":
        report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    else:
        report["cleanup"] = {"status": "NOT_RUN", "reason": "synthetic"}
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr("cli.verification_checks.run_connected",
                        lambda **kwargs: deepcopy(report))
    results = []
    for extra in ([], ["--json"]):
        status = cli.main([*mode_args, *extra])
        results.append((status, capsys.readouterr()))
    assert results[0][0] == results[1][0] == expected
    combined = (results[0][1].out + results[0][1].err
                + results[1][1].out + results[1][1].err)
    assert "Traceback" not in combined
    if expected == 1:
        assert "[FAIL]" in results[0][1].out
    else:
        assert "[FAIL]" not in results[0][1].out


@pytest.mark.parametrize(("mode_args", "report_mode"), [
    (["--connected", "--fixture"], "CONNECTED"),
    (["--dry-run", "--fixture"], "DRY_RUN"),
])
@pytest.mark.parametrize(("runtime", "expected"), [
    (None, 2),
    ({}, 2),
    ({"pid": 123}, 2),
    ({"python": "3.12.10", "dependencies": {"pytest": "9.0.3"}}, 2),
    ({"pid": "bad"}, 1),
    ({"pid": True}, 1),
    ({"dependencies": []}, 1),
    ({"extra": "malformed"}, 1),
])
def test_standalone_partial_runtime_report_readback(
        monkeypatch, capsys, mode_args, report_mode, runtime, expected):
    report = new_report("invocation", REVISION, DIGEST, mode=report_mode)
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    next(iter(report["checks"].values()))["status"] = "NOT_RUN"
    report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    if runtime is not None:
        report["runtime"] = runtime
    monkeypatch.setattr("cli.verification_checks.run_connected",
                        lambda **kwargs: deepcopy(report))
    results = []
    for extra in ([], ["--json"]):
        status = cli.main([*mode_args, *extra])
        results.append((status, capsys.readouterr()))
    assert results[0][0] == results[1][0] == expected
    combined = (results[0][1].out + results[0][1].err
                + results[1][1].out + results[1][1].err)
    assert "Traceback" not in combined
    document = json.loads(results[1][1].out)
    if expected == 2:
        assert contract.validate_execution_report(document) == document
    else:
        assert "[FAIL]" in results[0][1].out
        with pytest.raises(ValueError):
            contract.validate_execution_report(document)


@pytest.mark.parametrize(("malformed", "expected_reason"), [
    ("runtime_pid", "execution report has unstable runtime pid"),
    ("cleanup_not_run", "execution report has incomplete cleanup evidence"),
])
def test_standalone_partial_text_reports_precise_malformed_shape(
        monkeypatch, capsys, malformed, expected_reason):
    report = new_report("invocation", REVISION, DIGEST)
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    next(iter(report["checks"].values()))["status"] = "NOT_RUN"
    report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    if malformed == "runtime_pid":
        report["runtime"] = {"pid": "bad"}
    else:
        assert malformed == "cleanup_not_run"
        report["cleanup"] = {"status": "NOT_RUN", "reason": "synthetic"}
    monkeypatch.setattr("cli.verification_checks.run_connected",
                        lambda **kwargs: deepcopy(report))
    assert cli.main(["--connected", "--fixture"]) == 1
    output = capsys.readouterr().out
    assert f"[FAIL] Completion report: {expected_reason}" in output


@pytest.mark.parametrize(("mode_args", "report_mode"), [
    (["--connected", "--fixture"], "CONNECTED"),
    (["--dry-run", "--fixture"], "DRY_RUN"),
])
@pytest.mark.parametrize("malformed", [
    "dependency_key", "lifecycle_tuple", "lifecycle_key", "cleanup_key",
])
def test_standalone_partial_text_json_agree_on_non_strict_optional_observations(
        monkeypatch, capsys, mode_args, report_mode, malformed):
    report = new_report("invocation", REVISION, DIGEST, mode=report_mode)
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic")
    next(iter(report["checks"].values()))["status"] = "NOT_RUN"
    report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["runtime"] = {"pid": 123, "python": "3.12.10",
                         "dependencies": {"pytest": "9.0.3"}}
    report["observations"] = {
        "dry_run_submission_count": 0, "persisted_state": "DRY_RUN_COMPLETE"}
    monkeypatch.setattr("cli.verification_checks.run_connected",
                        lambda **kwargs: deepcopy(report))
    coherent = []
    for extra in ([], ["--json"]):
        status = cli.main([*mode_args, *extra])
        coherent.append((status, capsys.readouterr()))
    assert coherent[0][0] == coherent[1][0] == 2
    assert json.loads(coherent[1][1].out) == report

    damaged = deepcopy(report)
    if malformed == "dependency_key":
        damaged["runtime"]["dependencies"] = {1: "9.0.3"}
    elif malformed == "lifecycle_tuple":
        damaged["observations"]["persisted_state"] = ("DRY_RUN_COMPLETE",)
    elif malformed == "lifecycle_key":
        damaged["observations"][1] = "coerced"
    else:
        assert malformed == "cleanup_key"
        damaged["cleanup"][1] = "coerced"
    assert contract.valid_json_evidence(damaged) is False
    monkeypatch.setattr("cli.verification_checks.run_connected",
                        lambda **kwargs: deepcopy(damaged))
    text_status = cli.main(list(mode_args))
    text_output = capsys.readouterr()
    json_status = cli.main([*mode_args, "--json"])
    json_output = capsys.readouterr()
    combined = (text_output.out + text_output.err
                + json_output.out + json_output.err)
    assert "Traceback" not in combined
    assert text_status == json_status == 1
    assert "[FAIL] Completion report:" in text_output.out
    assert json_output.out.strip() == ""
    assert "completion report is not valid JSON evidence" in json_output.err


def test_render_completion_json_refuses_coerced_optional_observations():
    report = functional_report()
    report["observations"] = {1: "coerced"}
    assert cli._render_completion_json(report) is None


def test_render_completion_json_handles_deep_strict_json_observations():
    report = functional_report()
    next(iter(report["checks"].values()))["status"] = "NOT_RUN"
    report["runtime"] = {"pid": 123, "python": "3.12.10",
                         "dependencies": {"playwright": "unavailable"}}
    report["observations"] = {"nested": deep_observation_value()}
    assert contract.valid_json_evidence(report)
    rendered = cli._render_completion_json(report)
    assert isinstance(rendered, str)
    document = json.loads(rendered)
    assert document["runtime"]["dependencies"] == {"playwright": "unavailable"}
    assert "nested" in document["observations"]


def test_standalone_deep_partial_unavailable_observation_text_json_exit_agree(
        monkeypatch, capsys):
    def build():
        report = new_report("invocation", REVISION, DIGEST)
        for row in report["checks"].values():
            row.update(status="PASS", reason="synthetic")
        next(iter(report["checks"].values())).update(
            status="NOT_RUN", reason="required local Python dependency unavailable")
        report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        report["runtime"] = {"pid": 123, "python": "3.12.10",
                             "dependencies": {"playwright": "unavailable", "pytest": "9.0.3"}}
        report["observations"] = {"dry_run_submission_count": 0,
                                  "nested": deep_observation_value()}
        return report

    monkeypatch.setattr("cli.verification_checks.run_connected",
                        lambda **kwargs: build())
    text_status = cli.main(["--connected", "--fixture"])
    text_output = capsys.readouterr()
    json_status = cli.main(["--connected", "--fixture", "--json"])
    json_output = capsys.readouterr()
    assert text_status == json_status == 2
    assert "Traceback" not in text_output.out + text_output.err
    assert json_output.err == ""
    document = json.loads(json_output.out)
    contract.validate_execution_report(document)
    assert document["runtime"]["dependencies"]["playwright"] == "unavailable"
    assert "nested" in document["observations"]


@pytest.mark.parametrize("failure", ["dirty_source", "changed_deployment", "missing_identity"])
def test_full_failure_with_unavailable_partial_observation_preserves_text_json_readback(
        monkeypatch, capsys, failure):
    observations = []

    def observe(*_args, **_kwargs):
        index = len(observations)
        observation = runtime_report()
        if failure == "changed_deployment" and index == 1:
            observation["deployment"]["commit"] = OTHER_REVISION
        if failure == "missing_identity":
            observation.update(
                ready=False, deployment=None,
                checks={"Application worker": "PASS", "Deployment identity": "NOT_RUN"})
        observation["observed_at"] = datetime.now(timezone.utc).isoformat()
        observations.append(index + 1)
        return observation

    def execute(**_kwargs):
        report = new_report("invocation", REVISION, DIGEST)
        for row in report["checks"].values():
            row.update(status="PASS", reason="synthetic")
        next(iter(report["checks"].values())).update(
            status="NOT_RUN", reason="required local Python dependency unavailable")
        report["cleanup"] = {"status": "PASS", "reason": "synthetic"}
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        report["runtime"] = {"pid": 123, "python": "3.12.10",
                             "dependencies": {"playwright": "unavailable", "pytest": "9.0.3"}}
        report["observations"] = {"dry_run_submission_count": 0,
                                  "nested": deep_observation_value()}
        return report

    monkeypatch.setattr(cli, "collect_readiness", observe)
    monkeypatch.setattr(cli, "working_tree_clean", lambda: failure != "dirty_source")
    monkeypatch.setattr("cli.verification_checks.source_identity", lambda: (REVISION, DIGEST))
    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    observations.clear()
    text_status = cli.main(["--full", "--fixture"])
    text_output = capsys.readouterr()
    observations.clear()
    json_status = cli.main(["--full", "--fixture", "--json"])
    json_output = capsys.readouterr()
    combined = text_output.out + text_output.err + json_output.out + json_output.err
    assert "Traceback" not in combined
    assert text_status == json_status == 1
    assert "[FAIL] Revision identity:" in text_output.out
    assert "[FAIL] Complete verification" in text_output.out
    assert json_output.err == ""
    document = json.loads(json_output.out)
    assert document["status"] == "FAIL" and document["exit_code"] == 1
    contract.validate_execution_report(document)
    assert document["functional"]["runtime"]["dependencies"]["playwright"] == "unavailable"
    assert "nested" in document["functional"]["observations"]


def test_live_collection_only_retains_valid_identity_and_structural_checks(monkeypatch):
    client = httpx.Client
    requests = []

    def respond(request):
        requests.append(request.url.path)
        if request.url.path == "/readiness":
            return json_stream(ready_payload())
        return json_stream({**runtime_report()["deployment"], "private": "do-not-return-this"})

    monkeypatch.setattr(cli.httpx, "Client", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(respond)))
    result = cli.collect_readiness("http://127.0.0.1:18801", include_identity=True)
    assert result["ready"]
    assert requests == ["/readiness", "/__deployment"]
    assert result["deployment"] == runtime_report()["deployment"]
    assert "do-not-return-this" not in repr(result)


@pytest.mark.parametrize("identity", [[], {}, "transport_failure"])
def test_unavailable_or_malformed_identity_preserves_observed_readiness(monkeypatch, identity):
    client = httpx.Client

    def respond(request):
        if request.url.path == "/readiness":
            return json_stream(ready_payload())
        if identity == "transport_failure":
            raise httpx.ConnectError("do-not-return-this")
        return json_stream({**runtime_report()["deployment"], "operation_mode": identity})

    monkeypatch.setattr(cli.httpx, "Client", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(respond)))
    result = cli.collect_readiness("http://127.0.0.1:18801", include_identity=True)
    assert result["checks"]["PostgreSQL reachable"] == "PASS"
    assert result["checks"]["Deployment identity"] == "NOT_RUN"
    assert not result["ready"] and result["deployment"] is None
    assert "do-not-return-this" not in repr(result)


@pytest.mark.parametrize("endpoint", ["/readiness", "/__deployment"])
def test_deeply_nested_json_is_an_unavailable_probe_without_losing_other_evidence(monkeypatch, endpoint):
    client = httpx.Client
    nested = b"[" * 10000 + b"0" + b"]" * 10000
    assert len(nested) < cli.MAX_RESPONSE_BYTES
    with pytest.raises(RecursionError):
        json.loads(nested)

    def respond(request):
        if request.url.path == endpoint:
            return httpx.Response(200, stream=httpx.ByteStream(nested))
        return json_stream(ready_payload() if request.url.path == "/readiness"
                           else runtime_report()["deployment"])

    monkeypatch.setattr(cli.httpx, "Client", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(respond)))
    result = cli.collect_readiness("http://127.0.0.1:18801", include_identity=True)
    assert not result["ready"]
    assert result["checks"]["PostgreSQL reachable"] == ("NOT_RUN" if endpoint == "/readiness" else "PASS")
    assert result["checks"]["Deployment identity"] == ("NOT_RUN" if endpoint == "/__deployment" else "PASS")


@pytest.mark.parametrize("headers", [{}, {"Content-Length": "999999"}, {"Content-Encoding": "gzip"}])
def test_runtime_body_is_bounded_and_compressed_bodies_are_not_decompressed(monkeypatch, headers):
    client = httpx.Client

    class Body(httpx.SyncByteStream):
        chunks = 0
        closed = False

        def __iter__(self):
            for _ in range(100):
                self.chunks += 1
                yield b" " * 4096

        def close(self):
            self.closed = True

    body = Body()
    monkeypatch.setattr(cli.httpx, "Client", lambda **kwargs: client(**kwargs,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, headers=headers, stream=body))))
    result = cli.collect_readiness("http://127.0.0.1:18801")
    assert not result["ready"]
    assert body.closed and body.chunks <= 17
    if headers:
        assert body.chunks == 0


@pytest.mark.parametrize("setup_seconds, expected_ready", [(.125, True), (.25, False)])
def test_client_setup_consumes_the_absolute_runtime_budget(monkeypatch, setup_seconds, expected_ready):
    now = 100.0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(transport, "time", clock)
    requests = []

    def respond(request):
        requests.append(request.url.path)
        return json_stream(ready_payload())

    client = httpx.Client(base_url="http://127.0.0.1:18801", transport=httpx.MockTransport(respond))

    def construct(**kwargs):
        nonlocal now
        assert kwargs["timeout"] == .25
        now += setup_seconds
        return client

    monkeypatch.setattr(cli.httpx, "Client", construct)
    result = cli.collect_readiness("http://127.0.0.1:18801", timeout=.25)
    assert client.is_closed
    assert requests == (["/readiness"] if expected_ready else [])
    assert result["ready"] is expected_ready


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_real_slow_drip_is_stopped_by_absolute_runtime_deadline(monkeypatch, phase):
    release = threading.Event()
    connected = threading.Event()
    dripped = threading.Event()
    headers_received = threading.Event()

    # Preload the CA bundle before timing the socket. Keep the real client,
    # its per-request timeout, and the production guard on a fresh transport.
    network = httpx.HTTPTransport(trust_env=False)
    client = httpx.Client
    monkeypatch.setattr(cli.httpx, "Client", lambda **kwargs: client(
        **kwargs, transport=network, event_hooks={"response": [lambda response: headers_received.set()]}))

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(2)
            if not self.request.recv(4096):
                return
            connected.set()
            prefix = (b"HTTP/1.1 200 OK\r\nX-Slow: " if phase == "headers" else
                      b"HTTP/1.1 200 OK\r\nContent-Length: 9999\r\n\r\n{")
            try:
                self.request.sendall(prefix)
                while not release.wait(.02):
                    self.request.sendall(b" ")
                    dripped.set()
            except OSError:
                pass

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True

    with Server(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        try:
            started = time.monotonic()
            result = cli.collect_readiness(f"http://127.0.0.1:{server.server_address[1]}", timeout=.25)
            elapsed = time.monotonic() - started
            assert connected.is_set(), "fixture did not reach the measured transport phase"
            assert dripped.is_set(), "server never sent a continuation byte"
            assert headers_received.is_set() == (phase == "body")
            assert elapsed < 10, (phase, elapsed)
            assert not result["ready"]
            assert not any(t.name in ("mjobs-request-deadline", "mjobs-request-clock")
                           for t in threading.enumerate())
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=2)


@pytest.mark.parametrize("args", [["--full"], ["--dry-run"], ["--full", "--dry-run", "--fixture"],
    ["--dry-run", "--fixture", "--api", "https://employer.invalid"],
    ["--full", "--fixture", "--api", "https://secret@example.invalid"],
    ["--full", "--fixture", "--api", "http://127.0.0.1:invalid"],
    ["--full", "--fixture", "--api", "http://127.0.0.1:99999"]])
def test_invalid_mode_admission_cannot_touch_live_or_fixture_services(monkeypatch, args):
    def forbidden(*_args, **_kwargs):
        pytest.fail("invalid admission reached execution")

    monkeypatch.setattr(cli, "collect_readiness", forbidden)
    monkeypatch.setattr("cli.verification_checks.run_connected", forbidden)
    with pytest.raises(SystemExit) as result:
        cli.main(args)
    assert result.value.code == 2


@pytest.mark.parametrize(("failure", "expected_status"), (("FAIL", 1), ("NOT_RUN", 2)))
def test_main_dry_run_json_forwards_admission_and_maps_mocked_status(
        monkeypatch, capsys, failure, expected_status):
    report = new_report("synthetic-dry-run", REVISION, DIGEST, mode="DRY_RUN")
    for row in report["checks"].values():
        row.update(status="PASS", reason="synthetic unit contract")
    report["cleanup"] = {"status": "PASS", "reason": "synthetic unit contract"}
    next(iter(report["checks"].values())).update(
        status=failure, reason="synthetic unit contract")
    calls = []

    def execute(**kwargs):
        calls.append(kwargs)
        return report

    monkeypatch.setattr("cli.verification_checks.run_connected", execute)
    status = cli.main(["--dry-run", "--fixture", "--json"])

    assert calls == [{"fixture": True, "timeout": 120, "mode": "DRY_RUN"}]
    captured = capsys.readouterr()
    assert json.loads(captured.out) == report
    assert report["execution_mode"] == "DRY_RUN"
    assert status == expected_status
