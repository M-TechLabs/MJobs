"""Synthetic fixtures only. Nothing here is evidence that any B1 gate has passed."""
from __future__ import annotations

import hashlib

import pytest

from tools.local_runner import activation_receipts as core
from tools.local_runner import pilot_gates as gates

Refused = core.ReceiptRefused


def fake(seed: str, size: int = 64) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()[:size]


WORKFLOW = b"name: synthetic pilot workflow\n"
RUNNER = "sha256:" + fake("runner")
MAIN = fake("main", 40)
APP = fake("app", 40)
NOW = core._timestamp("2030-01-01T00:05:00Z")


def approve(receipt):
    return core.Approval(receipt["kind"], core.receipt_digest(receipt))


def bundle(consumed, *, binding_changes=None, ownership_changes=None, release_changes=None,
           run_changes=None, **overrides):
    ownership = {
        "schema_version": 1, "kind": gates.OWNERSHIP, "decision_id": "synthetic-decision",
        "owner": "synthetic-owner", "repository": core.REPOSITORY,
        "generation": fake("generation", 32), "listener_network_id": fake("network"),
        "executor_network_id": fake("executor-network"),
        "egress_network_id": fake("egress"), "proxy_container_id": fake("proxy"),
        "proxy_image_id": gates.PROXY_IMAGE, "runner_group_id": 1,
        "observed_at": "2030-01-01T00:00:00Z", **(ownership_changes or {})}
    received = {"qualified_input_tree_hash": fake("tree"), "components": {"image_pins": {
        "runner_image_sha256": RUNNER, "proxy_image_sha256": gates.PROXY_IMAGE}}}
    binding = {
        "schema_version": 1, "kind": gates.BINDING, "repository": core.REPOSITORY,
        "decision_id": "synthetic-decision", "owner": "synthetic-owner",
        "workflow_path": gates.WORKFLOW_PATH,
        "workflow_blob_sha": gates.git_blob_sha(WORKFLOW), "requested_sha": APP,
        "source_ref": "refs/heads/main", "source_tree": fake("source", 40),
        "recipe_sha": fake("recipe", 40),
        "runner_image_id": RUNNER, "proxy_image_id": gates.PROXY_IMAGE,
        "proxy_config_digest": gates.PROXY_CONFIG, "proxy_binary_sha256": gates.PROXY_BINARY,
        "profile_sha256": gates.PROFILE, "input_binding_sha256": fake("input-binding"),
        "input_receipt_sha256": core.receipt_digest(received),
        "ownership_receipt_sha256": core.receipt_digest(ownership), **(binding_changes or {})}
    release = {
        "schema_version": 1, "kind": gates.RELEASE, "purpose": "live-qualification",
        "operator": "synthetic-operator", "nonce": fake("nonce"),
        "issued_at": "2030-01-01T00:00:00Z", "expires_at": "2030-01-01T00:30:00Z",
        "binding_sha256": core.receipt_digest(binding), "slots": 2,
        "peer_access_accepted": True, **(release_changes or {})}
    repo = {"full_name": core.REPOSITORY, "fork": False}
    run = {"id": 10, "run_attempt": 1, "head_sha": MAIN, "head_branch": "main",
           "event": "workflow_dispatch", "status": "queued", "path": gates.WORKFLOW_PATH,
           "created_at": "2030-01-01T00:01:00Z", "repository": repo,
           "head_repository": repo, **(run_changes or {})}
    values = {
        "binding": binding, "binding_approval": approve(binding), "ownership": ownership,
        "ownership_approval": approve(ownership), "release": release,
        "release_approval": approve(release), "input_receipt": received,
        "input_result": {"status": "INPUTS_MATCH", "current_main_sha": MAIN,
                         "qualified_input_tree_hash": fake("tree")},
        "main_sha": MAIN, "run": run, "workflow_content": WORKFLOW, "workflow_ref_sha": MAIN,
        "fast_lane_runners": 0, "fast_lane_containers": 0, "consumed_directory": consumed,
        "now": NOW}
    values.update(overrides)
    return values


def executor_id(registration):
    return fake(f"executor-{registration['slot']}")


def checkout(lease, registration, **changes):
    return {"container_id": executor_id(registration), "head_sha": APP,
            "source_tree": lease["source_tree"], "clean": True,
            "observed_at": "2030-01-01T00:10:00Z", **changes}


def report(lease, slot, **changes):
    return {"app_sha": APP, "source_tree": lease["source_tree"],
            "request": {"source_sha": APP, "source_ref": "refs/heads/main",
                        "shard": gates.SHARDS[slot]}, **changes}


def runner(lease, slot, **changes):
    names = ["self-hosted", "Linux", "X64", "mjobs-local-pr", "mjobs-local-pool",
             "mjobs-b1-pilot", gates.SHARD_LABELS[slot]]
    return {"id": 30 + slot, "name": lease["slots"][slot]["runner_name"],
            "runner_group_id": 1, "labels": [{"name": name} for name in names], **changes}


def job(lease, slot, **changes):
    return {"id": 20 + slot, "run_id": 10, "run_attempt": 1, "head_sha": MAIN,
            "status": "in_progress", "name": f"B1 qualification / shard {gates.SHARDS[slot]}",
            "runner_id": 30 + slot, "runner_name": lease["slots"][slot]["runner_name"],
            "runner_group_id": 1, "labels": sorted(gates.slot_labels(slot)), **changes}


@pytest.fixture
def live(tmp_path):
    """A synthetic lease with both slots registered and attributed."""
    values = bundle(tmp_path)
    lease = gates.admit(**values)
    registrations = [gates.verify_registration(
        lease, slot=slot, container_id=fake(f"container-{slot}"),
        runner=runner(lease, slot), now=NOW) for slot in gates.SHARDS]
    attributions = [gates.attribute_assignment(
        lease, registrations[slot], run=values["run"], job=job(lease, slot))
        for slot in gates.SHARDS]
    checkouts = [gates.verify_checkout(
        lease, item, executor_container_id=executor_id(item), observed=checkout(lease, item),
        runtime_report=report(lease, item["slot"])) for item in registrations]
    observations = [{
        "slot": item["slot"], "runner_id": item["runner_id"],
        "container_id": item["container_id"], "container_present": False,
        "executor_container_id": executor_id(item), "executor_present": False,
        "runner_http_status": 404, "artifact_sha256": fake("artifact"),
        "job_log_sha256": fake("log"), "observed_at": "2030-01-01T00:20:00Z"}
        for item in registrations]
    return {"lease": lease, "run": values["run"], "registrations": registrations,
            "attributions": attributions, "checkouts": checkouts,
            "observations": observations}


def test_git_blob_sha_matches_git():
    assert gates.git_blob_sha(b"") == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"


def test_admission_fixes_shards_and_keeps_workflow_and_application_sha_apart(tmp_path):
    lease = gates.admit(**bundle(tmp_path))
    assert [(item["slot"], item["shard"]) for item in lease["slots"]] == [(0, 5), (1, 4)]
    assert (lease["workflow_head_sha"], lease["requested_sha"]) == (MAIN, APP)
    assert lease["live_proof"] == "NOT_ESTABLISHED"


def test_replayed_release_is_refused(tmp_path):
    gates.admit(**bundle(tmp_path))
    with pytest.raises(Refused, match="already consumed"):
        gates.admit(**bundle(tmp_path))


@pytest.mark.parametrize(("name", "value"), [
    ("workflow_content", WORKFLOW + b"\n"), ("workflow_ref_sha", APP),
    ("main_sha", APP), ("input_receipt", {"status": "PASS"}), ("input_result", None),
    ("fast_lane_runners", 1), ("fast_lane_containers", False),
    ("now", core._timestamp("2030-01-01T00:30:00Z")),
    ("now", core._timestamp("2029-12-31T23:59:59Z")),
    ("binding_approval", None), ("ownership_approval", None), ("release_approval", None),
])
def test_wrong_or_stale_input_is_refused_without_burning_the_nonce(tmp_path, name, value):
    with pytest.raises(Refused):
        gates.admit(**bundle(tmp_path, **{name: value}))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("key", [
    "workflow_blob_sha", "requested_sha", "source_tree", "recipe_sha", "runner_image_id",
    "input_binding_sha256", "input_receipt_sha256", "ownership_receipt_sha256",
])
@pytest.mark.parametrize("pending", [None, "PENDING", "NOT_BUILT", "0" * 40, "0" * 64,
                                     "sha256:" + "0" * 64])
def test_pending_final_hash_is_refused(tmp_path, key, pending):
    with pytest.raises(Refused):
        gates.admit(**bundle(tmp_path, binding_changes={key: pending}))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("changes", [
    {"binding_changes": {"runner_image_id": gates.TOOLS_IMAGE}},
    {"binding_changes": {"runner_image_id": gates.RUNNER_TEMPLATE}},
    {"binding_changes": {"proxy_image_id": "sha256:" + fake("p")}},
    {"binding_changes": {"proxy_config_digest": "sha256:" + fake("c")}},
    {"binding_changes": {"profile_sha256": fake("profile")}},
    {"binding_changes": {"workflow_path": ".github/workflows/ci.yml"}},
    {"binding_changes": {"extra": 1}},
    {"binding_changes": {"source_ref": None}},
    {"binding_changes": {"source_ref": "refs/tags/v1"}},
    {"binding_changes": {"source_ref": "refs/heads/a..b"}},
    {"ownership_changes": {"owner": "someone-else"}},
    {"ownership_changes": {"egress_network_id": fake("network")}},
    {"ownership_changes": {"executor_network_id": fake("network")}},
    {"ownership_changes": {"runner_group_id": True}},
    {"release_changes": {"purpose": "activation"}},
    {"release_changes": {"expires_at": "2030-01-01T00:30:01Z"}},
    {"release_changes": {"binding_sha256": fake("binding")}},
    {"release_changes": {"slots": 1}},
    {"release_changes": {"peer_access_accepted": False}},
    {"run_changes": {"event": "pull_request"}},
    {"run_changes": {"head_branch": "feature"}},
    {"run_changes": {"status": "completed"}},
    {"run_changes": {"created_at": "2029-12-31T23:59:59Z"}},
    {"run_changes": {"path": gates.WORKFLOW_PATH + "@refs/heads/feature"}},
    {"run_changes": {"head_repository": {"full_name": "fork/MJobs", "fork": True}}},
])
def test_wrong_receipt_or_run_is_refused(tmp_path, changes):
    with pytest.raises(Refused):
        gates.admit(**bundle(tmp_path, **changes))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("change", [
    {"name": "other"}, {"id": "30"}, {"runner_group_id": 2}, {"runner_group_id": None},
    {"labels": [{"name": name} for name in sorted(gates.LABELS)]},
    {"labels": [{"name": name} for name in [*sorted(gates.LABELS), "mjobs-b1-shard-4"]]},
    {"labels": [{"name": name} for name in [*sorted(gates.slot_labels(0)), "mjobs-b1-shard-4"]]},
    {"labels": [{"name": name} for name in [*sorted(gates.LABELS), "linux"]]},
])
def test_wrong_registration_readback_is_refused(live, change):
    lease = live["lease"]
    with pytest.raises(Refused):
        gates.verify_registration(lease, slot=0, container_id=fake("container-0"),
                                  runner=runner(lease, 0, **change), now=NOW)


def test_registration_after_the_window_is_refused(live):
    lease = live["lease"]
    with pytest.raises(Refused, match="window"):
        gates.verify_registration(lease, slot=0, container_id=fake("c"),
                                  runner=runner(lease, 0), now=lease["expires_at"])


@pytest.mark.parametrize("change", [
    {"name": "B1 qualification / shard 4"}, {"runner_id": 31}, {"runner_group_id": 2},
    {"run_id": 11}, {"run_attempt": 2}, {"head_sha": APP}, {"status": "queued"},
    {"labels": ["self-hosted", "mjobs-local-pool"]},
    {"labels": sorted(gates.LABELS)}, {"labels": sorted(gates.slot_labels(1))},
    {"labels": [*sorted(gates.slot_labels(0)), "mjobs-b1-shard-4"]},
])
def test_wrong_assignment_is_refused(live, change):
    with pytest.raises(Refused):
        gates.attribute_assignment(live["lease"], live["registrations"][0], run=live["run"],
                                   job=job(live["lease"], 0, **change))


@pytest.mark.parametrize("change", [{"id": 11}, {"run_attempt": 2}, {"head_sha": APP}])
def test_stale_run_cannot_be_attributed(live, change):
    with pytest.raises(Refused):
        gates.attribute_assignment(live["lease"], live["registrations"][0],
                                   run={**live["run"], **change}, job=job(live["lease"], 0))


def test_slots_carry_exactly_their_own_shard_label(live):
    first, second = live["lease"]["slots"]
    assert set(first["labels"]) - gates.LABELS == {"mjobs-b1-shard-5"}
    assert set(second["labels"]) - gates.LABELS == {"mjobs-b1-shard-4"}


def test_readback_without_runner_group_is_refused(live):
    lease = live["lease"]
    readback = runner(lease, 0)
    del readback["runner_group_id"]
    with pytest.raises(Refused):
        gates.verify_registration(lease, slot=0, container_id=fake("container-0"),
                                  runner=readback, now=NOW)


@pytest.mark.parametrize("change", [
    {"head_sha": MAIN}, {"head_sha": None}, {"source_tree": fake("other", 40)},
    {"clean": False}, {"clean": 1}, {"container_id": fake("elsewhere")},
    {"requested_sha": APP},
])
def test_host_observed_checkout_must_match_the_binding(live, change):
    lease, registration = live["lease"], live["registrations"][0]
    with pytest.raises(Refused, match="observed checkout"):
        gates.verify_checkout(lease, registration,
                              executor_container_id=executor_id(registration),
                              observed=checkout(lease, registration, **change),
                              runtime_report=report(lease, 0))


@pytest.mark.parametrize("change", [
    {"app_sha": MAIN}, {"app_sha": None}, {"source_tree": None}, {"request": None},
    {"request": {"source_sha": MAIN, "source_ref": "refs/heads/main", "shard": 5}},
    {"request": {"source_sha": APP, "source_ref": "refs/heads/main", "shard": 4}},
    {"request": {"source_sha": APP, "source_ref": "refs/heads/other", "shard": 5}},
])
def test_runtime_report_must_agree(live, change):
    lease, registration = live["lease"], live["registrations"][0]
    with pytest.raises(Refused, match="runtime report"):
        gates.verify_checkout(lease, registration,
                              executor_container_id=executor_id(registration), observed=checkout(lease, registration),
                              runtime_report=report(lease, 0, **change))


def test_runtime_report_alone_is_not_an_observation(live):
    lease, registration = live["lease"], live["registrations"][0]
    with pytest.raises(Refused):
        gates.verify_checkout(lease, registration,
                              executor_container_id=executor_id(registration), observed=None,
                              runtime_report=report(lease, 0))


def test_exact_cleanup_identity_is_accepted_but_not_called_proof(live):
    result = gates.verify_cleanup(
        live["lease"], registrations=live["registrations"],
        attributions=live["attributions"], checkouts=live["checkouts"],
        observations=live["observations"])
    assert [item["slot"] for item in result["removed"]] == [0, 1]
    assert result["live_proof"] == "NOT_ESTABLISHED"


@pytest.mark.parametrize("change", [
    {"container_present": True}, {"container_present": None}, {"runner_http_status": 200},
    {"container_id": fake("elsewhere")}, {"runner_id": "99"}, {"job_log_sha256": None},
    {"artifact_sha256": "0" * 64}, {"slot": 1}, {"extra": 1},
    {"executor_present": True}, {"executor_present": None},
    {"executor_container_id": fake("elsewhere")},
])
def test_unproven_or_foreign_cleanup_is_refused(live, change):
    first, second = live["observations"]
    with pytest.raises(Refused):
        gates.verify_cleanup(
            live["lease"], registrations=live["registrations"],
            attributions=live["attributions"], checkouts=live["checkouts"],
            observations=[{**first, **change}, second])


@pytest.mark.parametrize("name", ["registrations", "attributions", "checkouts", "observations"])
def test_cleanup_needs_both_slots_once(live, name):
    records = {key: live[key] for key in
               ("registrations", "attributions", "checkouts", "observations")}
    for bad in (live[name][:1], [live[name][0], live[name][0]]):
        with pytest.raises(Refused):
            gates.verify_cleanup(live["lease"], **{**records, name: bad})


def test_executor_must_not_be_the_listener(live):
    lease, registration = live["lease"], live["registrations"][0]
    with pytest.raises(Refused, match="separate executor"):
        gates.verify_checkout(
            lease, registration, executor_container_id=registration["container_id"],
            observed=checkout(lease, registration), runtime_report=report(lease, 0))
