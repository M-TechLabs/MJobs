"""Synthetic fixtures only. Nothing here is evidence that any B1 gate has passed."""
from __future__ import annotations

import copy
import json

import pytest

from tools.local_runner import activation_receipts as gates

MAIN = "a" * 40
BINDING = "b" * 64
TREE = "f" * 64
RUNNER = "sha256:" + "c" * 64
PROXY = "sha256:" + "d" * 64
NOW = gates._timestamp("2030-01-01T00:05:00Z")
PINS = {"binding_sha256": BINDING, "runner_image_id": RUNNER, "proxy_image_id": PROXY}


def approve(receipt, kind=None):
    return gates.Approval(kind or receipt["kind"], gates.receipt_digest(receipt))


def ownership(**changes):
    return {"schema_version": 1, "kind": gates.OWNERSHIP, "decision_id": gates.DECISION_ID,
            "owner": gates.PAIR_OWNER, "repository": gates.REPOSITORY, "generation": "1" * 32,
            "network_id": "2" * 64, "egress_network_id": "3" * 64,
            "proxy_container_id": "4" * 64, "proxy_image_id": PROXY, "runner_group_id": 1,
            "observed_at": "2030-01-01T00:00:00Z", **changes}


def qualification(owned, **changes):
    return {"schema_version": 1, "kind": gates.QUALIFICATION, **PINS,
            "input_tree_sha256": TREE,
            "ownership_receipt_sha256": gates.receipt_digest(owned), "release_sha256": "5" * 64,
            "observed_at": "2030-01-01T00:00:00Z",
            "checks": {name: {"status": "PASS", "evidence_sha256": "6" * 64}
                       for name in gates.REQUIRED_CHECKS}, **changes}


def inputs(**pins):
    return {"status": "PASS", "qualified_input_tree_hash": TREE, "components": {"image_pins": {
        "runner_image_sha256": RUNNER, "proxy_image_sha256": PROXY, **pins}}}


def comparison(**changes):
    return {"status": "INPUTS_MATCH", "current_main_sha": MAIN,
            "qualified_input_tree_hash": TREE, **changes}


def release(owned, qualified, received, **changes):
    return {"schema_version": 1, "kind": gates.RELEASE, "purpose": "activation",
            "operator": "synthetic-operator", "nonce": "7" * 64,
            "issued_at": "2030-01-01T00:00:00Z", "expires_at": "2030-01-01T00:30:00Z", **PINS,
            "input_receipt_sha256": gates.receipt_digest(received),
            "ownership_receipt_sha256": gates.receipt_digest(owned),
            "live_qualification_sha256": gates.receipt_digest(qualified),
            "slots": 2, "peer_access_accepted": True, **changes}


def bundle(**overrides):
    owned = overrides.get("ownership") or ownership()
    qualified = overrides.get("qualification") or qualification(owned)
    received = overrides.get("input_receipt") or inputs()
    released = overrides.get("release") or release(owned, qualified, received)
    values = {"ownership": owned, "ownership_approval": approve(owned),
              "qualification": qualified, "qualification_approval": approve(qualified),
              "release": released, "release_approval": approve(released),
              "input_receipt": received,
              "input_result": comparison(), "main_sha": MAIN,
              "fast_lane_runners": 0, "fast_lane_containers": 0, "now": NOW, **PINS}
    values.update(overrides)
    return values


def test_complete_bundle_composes_pool_values():
    values = bundle()
    result = gates.activation_contract(**values)
    # Field names mirror pool Contract/SharedPair at PR 1907 head 2318ac538.
    assert set(result["shared_pair"]) == {
        "generation", "network_id", "egress_network_id", "proxy_container_id",
        "ownership_receipt_sha256", "operator_release_sha256", "runner_group_id",
        "decision_id", "owner", "peer_access_accepted"}
    assert result["contract"]["expires_at"] == NOW + 600
    assert result["contract"]["receipt_sha256"] == gates.receipt_digest(values["input_receipt"])
    assert result["shared_pair"]["operator_release_sha256"] == gates.receipt_digest(
        values["release"])


@pytest.mark.parametrize("name", ["ownership", "qualification", "release"])
def test_every_receipt_needs_its_own_approval(name):
    values = bundle()
    good = values[name + "_approval"]
    for bad in (None, gates.Approval("other", good.receipt_sha256),
                gates.Approval(good.kind, "0" * 64)):
        with pytest.raises(gates.ReceiptRefused):
            gates.activation_contract(**{**values, name + "_approval": bad})


def test_edited_receipt_is_refused():
    values = bundle()
    values["release"] = {**values["release"], "nonce": "8" * 64}
    with pytest.raises(gates.ReceiptRefused, match="does not match its approval"):
        gates.activation_contract(**values)


@pytest.mark.parametrize("change", [
    {"purpose": "live-qualification"}, {"slots": 4}, {"slots": True},
    {"peer_access_accepted": False}, {"binding_sha256": "e" * 64},
    {"runner_image_id": "sha256:" + "e" * 64}, {"ownership_receipt_sha256": "e" * 64},
    {"live_qualification_sha256": None}, {"live_qualification_sha256": "e" * 64},
    {"expires_at": "2030-01-01T00:30:01Z"}, {"expires_at": "2030-01-01T00:05:00Z"},
    {"issued_at": "2030-01-01T00:05:01Z"}, {"issued_at": "2030-13-01T00:00:00Z"},
    {"extra": 1},
])
def test_release_mismatch_is_refused(change):
    values = bundle()
    altered = {**values["release"], **change}
    with pytest.raises(gates.ReceiptRefused):
        gates.activation_contract(**{**values, "release": altered,
                                     "release_approval": approve(altered)})


@pytest.mark.parametrize("change", [
    {"owner": "someone-else"}, {"repository": "fork/MJobs"}, {"network_id": "2" * 12},
    {"egress_network_id": "2" * 64}, {"runner_group_id": 0},
    {"proxy_image_id": "sha256:" + "e" * 64},
])
def test_ownership_mismatch_is_refused(change):
    owned = ownership(**change)
    with pytest.raises(gates.ReceiptRefused):
        gates.verify_ownership(owned, approve(owned), proxy_image_id=PROXY)


@pytest.mark.parametrize("result", [
    {"status": "NOT_RUN", "evidence_sha256": "6" * 64},
    {"status": "PASS", "evidence_sha256": ""}, {"status": "PASS"}, None,
])
def test_unproven_or_missing_live_check_is_refused(result):
    owned = ownership()
    for name in sorted(gates.REQUIRED_CHECKS):
        qualified = qualification(owned)
        if result is None:
            del qualified["checks"][name]
        else:
            qualified["checks"][name] = result
        with pytest.raises(gates.ReceiptRefused):
            gates.activation_contract(**bundle(ownership=owned, qualification=qualified))


def test_live_qualification_window_cannot_cite_a_result():
    owned = ownership()
    arguments = {"purpose": "live-qualification", "now": NOW,
                 "ownership_sha256": gates.receipt_digest(owned), **PINS}
    window = release(owned, qualification(owned), inputs(), purpose="live-qualification",
                     live_qualification_sha256=None)
    assert gates.verify_release(window, approve(window), **arguments)
    cited = {**window, "live_qualification_sha256": "9" * 64}
    with pytest.raises(gates.ReceiptRefused):
        gates.verify_release(cited, approve(cited), **arguments)


@pytest.mark.parametrize("change", [
    {"fast_lane_runners": 1}, {"fast_lane_containers": 2}, {"fast_lane_runners": False},
    {"input_result": comparison(current_main_sha="e" * 40)},
    {"input_result": comparison(status="BLOCKED")},
    {"input_result": comparison(qualified_input_tree_hash="e" * 64)},
    {"input_receipt": {"status": "PASS"}},
])
def test_live_preconditions_are_required(change):
    values = bundle()
    values.update(change)
    with pytest.raises(gates.ReceiptRefused):
        gates.activation_contract(**values)


def test_unrelated_main_commit_keeps_qualification_but_changed_inputs_do_not():
    later = "e" * 40
    assert gates.activation_contract(**bundle(
        main_sha=later, input_result=comparison(current_main_sha=later)))
    owned = ownership()
    stale = qualification(owned, input_tree_sha256="e" * 64)
    with pytest.raises(gates.ReceiptRefused, match="requalify"):
        gates.activation_contract(**bundle(ownership=owned, qualification=stale))


def test_input_receipt_for_another_runner_image_is_refused():
    received = inputs(runner_image_sha256="sha256:" + "e" * 64)
    with pytest.raises(gates.ReceiptRefused, match="different images"):
        gates.activation_contract(**bundle(input_receipt=received))


def test_superseded_proxy_is_refused_even_with_consistent_receipts(monkeypatch):
    old = "sha256:6bb2d7bd4c23c94b766555bdbec81a197fa1c0e936368ae288385c986d5908b3"
    assert old in gates.SUPERSEDED_PROXY_IMAGES
    owned = ownership(proxy_image_id=old)
    received = inputs(proxy_image_sha256=old)
    qualified = qualification(owned, proxy_image_id=old)
    values = bundle(ownership=owned, qualification=qualified, input_receipt=received,
                    release=release(owned, qualified, received, proxy_image_id=old),
                    proxy_image_id=old)
    with pytest.raises(gates.ReceiptRefused, match="superseded proxy"):
        gates.activation_contract(**values)
    monkeypatch.setattr(gates, "SUPERSEDED_PROXY_IMAGES", frozenset())
    assert gates.activation_contract(**values)


def test_release_is_consumed_once(tmp_path):
    gates.consume_release(tmp_path, "a" * 64, "7" * 64)
    with pytest.raises(gates.ReceiptRefused, match="already consumed"):
        gates.consume_release(tmp_path, "b" * 64, "7" * 64)
    with pytest.raises(gates.ReceiptRefused):
        gates.consume_release(tmp_path / "missing", "a" * 64, "8" * 64)


@pytest.mark.parametrize("raw", [
    b"", b"[]", b"{", b'{"a":1,"a":2}', b'{"a":NaN}', b"\xff",
    json.dumps({"a": "x" * gates.MAX_RECEIPT_BYTES}).encode(),
], ids=["empty", "array", "truncated", "duplicate", "nan", "not-utf8", "oversized"])
def test_strict_receipt_loading(raw):
    with pytest.raises(gates.ReceiptRefused):
        gates.load_receipt(raw)


RUN = {"id": 10, "run_attempt": 1, "head_sha": MAIN, "event": "pull_request",
       "head_branch": "feature", "path": ".github/workflows/ci.yml",
       "repository": {"full_name": gates.REPOSITORY, "fork": False},
       "head_repository": {"full_name": gates.REPOSITORY, "fork": False}}
JOB = {"id": 20, "run_id": 10, "run_attempt": 1, "head_sha": MAIN, "status": "in_progress",
       "runner_id": 30, "runner_name": "mjobs-pool-1", "runner_group_id": 1,
       "labels": ["self-hosted", "mjobs-local-pool"]}
LEASE = {"runner_id": "30", "runner_name": "mjobs-pool-1", "runner_group_id": 1,
         "release_sha256": "a" * 64}


def test_assigned_same_repository_job_is_attributed():
    record = gates.attribute_job(RUN, JOB, **LEASE)
    assert (record["job_id"], record["runner_id"]) == (20, "30")
    assert len(gates.receipt_digest(record)) == 64


@pytest.mark.parametrize(("target", "change"), [
    ("run", {"head_repository": {"full_name": "fork/MJobs", "fork": True}}),
    ("run", {"head_repository": None}), ("run", {"event": "merge_group"}),
    ("run", {"event": "pull_request_target"}), ("run", {"event": ["push"]}),
    ("run", {"event": "push"}), ("run", {"path": "other.yml"}),
    ("job", {"run_id": 11}), ("job", {"run_attempt": 2}), ("job", {"head_sha": "e" * 40}),
    ("job", {"status": "queued"}), ("job", {"runner_id": 31}),
    ("job", {"runner_name": "other"}), ("job", {"runner_group_id": 2}),
    ("job", {"labels": ["self-hosted"]}),
    ("job", {"labels": ["mjobs-local-pool", "mjobs-fastlane"]}),
])
def test_foreign_or_mismatched_job_is_refused(target, change):
    run, job = copy.deepcopy(RUN), copy.deepcopy(JOB)
    (run if target == "run" else job).update(change)
    with pytest.raises(gates.ReceiptRefused):
        gates.attribute_job(run, job, **LEASE)
