"""Synthetic receipts and archives only. No job, artifact or gate is real here."""
from __future__ import annotations

import hashlib
import json

import pytest

from tests.unit import test_local_runner_pilot_supervisor as fakes
from tools.local_runner import activation_receipts as core
from tools.local_runner import pilot_gates as gates
from tools.local_runner import pilot_job_receipt as job_receipt

Refused = core.ReceiptRefused
fake = fakes.fake
MAIN = fakes.fixtures.MAIN
NAME = job_receipt.artifact_name(10, 1, 5)
NOW = core._timestamp("2030-01-01T00:15:00Z")


@pytest.fixture
def world(tmp_path):
    return fakes.Harness(tmp_path).world


def select(listing):
    return job_receipt.select_artifact(listing, name=NAME, run_id=10, head_sha=MAIN,
                                       repository_id=fakes.REPOSITORY_ID, now=NOW)


def listing(data=b"zip", **changes):
    return {"total_count": 1, "artifacts": [{**fakes.artifact_record(NAME, data), **changes}]}


def host_records(world):
    lease = {"generation": fake("generation", 32), "run_id": 10, "run_attempt": 1,
             "workflow_head_sha": MAIN,
             "workflow_blob_sha": gates.git_blob_sha(fakes.fixtures.WORKFLOW),
             "release_sha256": world.lease_release, "binding_sha256": world.lease_binding}
    return {"lease": lease, "attribution": {"slot": 0, "shard": 5, "job_id": 20},
            "checkout": {"app_sha": fakes.fixtures.APP, "source_tree": fake("source", 40)},
            "result": {key: world.receipt(0)[key] for key in
                       ("status", "test_exit", "runtime_report_sha256", "outcomes_sha256")},
            "conclusion": "success"}


def match(world, receipt, **changes):
    raw = json.dumps(receipt).encode()
    return job_receipt.match(artifact_bytes=raw, **{
        "container_bytes": raw, **host_records(world), **changes})


def test_artifact_name():
    assert NAME == "b1-pilot-receipt-10-1-shard-5"


def test_matching_receipt_stays_a_job_claim(world):
    result = match(world, world.receipt(0))
    assert (result["source"], result["live_proof"]) == ("job-written", "NOT_ESTABLISHED")
    assert "PASS" not in result.values()


def test_failed_tests_are_recorded_not_passed(world):
    receipt = world.receipt(0, status="FAIL_TESTS", reason="tests", test_exit=1)
    result = {**host_records(world)["result"], "status": "FAIL_TESTS", "test_exit": 1}
    assert match(world, receipt, conclusion="failure",
                 result=result)["status"] == "FAIL_TESTS"


@pytest.mark.parametrize("change", [
    {"schema_version": True}, {"kind": "other"}, {"status": "PASS"}, {"reason": "other"},
    {"extra": 1}, {"slot": False}, {"shard": 0}, {"run_id": "10"}, {"job_id": 0},
    {"requested_sha": "A" * 40}, {"test_exit": True},
    {"status": "REFUSED", "reason": "admission"},
])
def test_bad_schema_is_refused(world, change):
    with pytest.raises(Refused):
        job_receipt.parse(json.dumps({**world.receipt(0), **change}).encode())


def test_unadmitted_refusal_parses_with_null_identity_but_never_matches(world):
    receipt = {**world.receipt(0), **dict.fromkeys(job_receipt.IDENTITY),
               "status": "REFUSED", "reason": "admission", "test_exit": None,
               "runtime_report_sha256": None, "outcomes_sha256": None}
    assert job_receipt.parse(json.dumps(receipt).encode())["status"] == "REFUSED"
    with pytest.raises(Refused, match="no completed test run"):
        match(world, receipt)


@pytest.mark.parametrize("raw", [
    None, b"", b"[]", b"{}{}", b'{"a":1,"a":1}', b"\xef\xbb\xbf{}", b" " * 16385,
], ids=["absent", "empty", "array", "two", "duplicate", "bom", "oversized"])
def test_strict_bytes(raw):
    with pytest.raises(Refused):
        job_receipt.parse(raw)


@pytest.mark.parametrize("key", [*job_receipt.IDENTITY, "runtime_report_sha256"])
def test_every_identity_must_match_the_host(world, key):
    wrong = {"slot": 1, "shard": 4, "run_id": 11, "run_attempt": 2, "job_id": 21,
             "generation": fake("x", 32)}.get(key, fake("x", 64 if "256" in key else 40))
    for value in (wrong, None):
        with pytest.raises(Refused, match="differs from host"):
            match(world, {**world.receipt(0), key: value})


@pytest.mark.parametrize("key", ["status", "test_exit", "outcomes_sha256"])
def test_receipt_must_equal_the_delivered_result(world, key):
    wrong = {"status": "FAIL_TESTS", "test_exit": 1, "outcomes_sha256": fake("x")}[key]
    result = {**host_records(world)["result"], key: wrong}
    with pytest.raises(Refused, match="differs from host"):
        match(world, world.receipt(0), result=result)


def test_outcomes_digest_must_match_the_runtime_report(world):
    with pytest.raises(Refused, match="differs from host"):
        match(world, world.receipt(0, outcomes_sha256=fake("outcomes")))


@pytest.mark.parametrize(("changes", "conclusion"), [
    ({"test_exit": 1}, "success"), ({"test_exit": None}, "success"),
    ({"reason": "tests"}, "success"), ({}, "failure"), ({"outcomes_sha256": None}, "success"),
    ({"status": "FAIL_TESTS"}, "failure"),
    ({"status": "FAIL_SETUP", "reason": "setup"}, "failure"),
])
def test_contradictory_or_incomplete_status_is_refused(world, changes, conclusion):
    with pytest.raises(Refused):
        match(world, world.receipt(0, **changes), conclusion=conclusion)


def test_container_copy_must_be_byte_identical(world):
    receipt = world.receipt(0)
    with pytest.raises(Refused, match="container copy"):
        match(world, receipt, container_bytes=json.dumps(receipt).encode() + b"\n")


def test_single_current_record_is_selected():
    assert select(listing())["name"] == NAME


@pytest.mark.parametrize("change", [
    {"name": NAME + "x"}, {"id": None}, {"expired": True}, {"expired": None},
    {"expires_at": None}, {"expires_at": "2030-01-01T00:15:00Z"}, {"created_at": None},
    {"updated_at": None}, {"digest": None}, {"digest": "0" * 64}, {"size_in_bytes": None},
    {"size_in_bytes": 32769}, {"workflow_run": None},
])
def test_missing_or_nullable_metadata_is_refused(change):
    with pytest.raises(Refused):
        select(listing(**change))


@pytest.mark.parametrize("change", [
    {"id": 11}, {"head_sha": fakes.fixtures.APP}, {"head_branch": "feature"},
    {"repository_id": 1}, {"head_repository_id": 1}, {"head_repository_id": None},
])
def test_record_from_another_run_or_head_is_refused(change):
    record = listing()["artifacts"][0]
    with pytest.raises(Refused, match="another run"):
        select(listing(workflow_run={**record["workflow_run"], **change}))


@pytest.mark.parametrize("bad", [
    None, {}, {"total_count": 0, "artifacts": []},
    {"total_count": 2, "artifacts": listing()["artifacts"]},
    {"total_count": 2, "artifacts": listing()["artifacts"] * 2},
])
def test_exactly_one_record(bad):
    with pytest.raises(Refused):
        select(bad)


def read(data, **changes):
    return job_receipt.read_archive(data, fakes.artifact_record(NAME, data, **changes))


def test_single_entry_is_read_in_memory():
    assert read(fakes.zipped([(job_receipt.FILE_NAME, b"{}")])) == b"{}"


@pytest.mark.parametrize("entries", [
    [], [("other.json", b"{}")], [("dir/b1-pilot-receipt.json", b"{}")],
    [("../b1-pilot-receipt.json", b"{}")],
    [("b1-pilot-receipt.json", b"{}"), ("second", b"")],
    [("b1-pilot-receipt.json", b" " * 16385)],
], ids=["empty", "name", "nested", "traversal", "two", "bomb"])
def test_archive_layout(entries):
    with pytest.raises(Refused):
        read(fakes.zipped(entries))


def test_archive_must_match_api_digest_and_size():
    data = fakes.zipped([(job_receipt.FILE_NAME, b"{}")])
    for change in ({"digest": "sha256:" + hashlib.sha256(b"x").hexdigest()},
                   {"size_in_bytes": len(data) + 1}):
        with pytest.raises(Refused, match="differ from API"):
            read(data, **change)
    with pytest.raises(Refused, match="malformed"):
        read(b"not a zip")
