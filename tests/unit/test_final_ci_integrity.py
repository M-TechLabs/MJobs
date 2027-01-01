"""Regression controls for the final independent CI integrity review."""
from __future__ import annotations

import copy
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from _pytest.junitxml import bin_xml_escape, mangle_test_address
from sqlalchemy.engine import make_url

from fixtures.postgres_ci_template import (
    OwnedDatabaseTemplate,
    disposable_url,
    require_template_inputs,
)
from tests.unit.test_shard_evidence import evidence, write_report
from tools.ci.junit_identity import canonical_junit_identity, load_hosted_skips, verify_hosted_skip
from tools.ci.shard_evidence import verify_shard
from tools.ci.unit_shard_evidence import reconcile as reconcile_unit

ROOT = Path(__file__).resolve().parents[2]
URL = "postgresql+psycopg://mjobs@127.0.0.1:5432/mjobs_test"


@pytest.mark.parametrize("name,value", [
    ("PGHOSTADDR", "192.0.2.1"),
    ("PGHOST", "192.0.2.1"),
    ("PGPORT", "6543"),
    ("PGDATABASE", "unowned"),
    ("PGSERVICE", "unowned"),
    ("PGSERVICEFILE", "unowned-service.conf"),
    ("PGOPTIONS", "-csearch_path=unowned"),
])
def test_inherited_fixture_overrides_rejected_before_engine(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with patch("fixtures.postgres_ci_template.create_engine") as engine:
        with pytest.raises(ValueError, match="Inherited PostgreSQL.*" + name):
            OwnedDatabaseTemplate(URL)
        engine.assert_not_called()
    with pytest.raises(ValueError, match="Inherited PostgreSQL.*" + name):
        require_template_inputs({"MJOBS_TEST_POSTGRES_URL": URL,
                                 "MJOBS_CI_POSTGRES_DUMP_CONTAINER": "a"*64, name: value})


@pytest.mark.parametrize("host,expected", [("localhost","127.0.0.1"),("127.0.0.1","127.0.0.1"),("[::1]","::1")])
def test_fixture_url_pins_numeric_hostaddr_and_port(host, expected):
    url = disposable_url(f"postgresql+psycopg://mjobs@{host}/mjobs_test", env={})
    assert url.host == url.query["hostaddr"] == expected
    assert url.port == 5432
    clone = make_url(url.set(database="mjobs_test_ci_"+"a"*32).update_query_dict(
        {"options":"-csearch_path=fixture"}).render_as_string(hide_password=False))
    assert clone.host == clone.query["hostaddr"] == expected
    assert clone.port == 5432 and clone.query["options"] == "-csearch_path=fixture"


@pytest.mark.parametrize("node", [
    "tests/unit/test_example.py::test_simple",
    "tests/browser/test_example.py::Fixture::test_param[dot.a]",
    "tests/integration/nested/test_example.py::Fixture::test_param[colon::b[inside]]",
    r"tests/unit/test_example.py::test_param[\u03bb]",
])
def test_canonical_identity_matches_actual_pytest(node):
    names = mangle_test_address(node)
    assert canonical_junit_identity(node) == (".".join(names[:-1]), bin_xml_escape(names[-1]))


def test_swapped_manifest_labels_are_rejected(tmp_path):
    target = "tests/browser/test_pair.py"
    m = evidence([target+"::test_one", target+"::test_two"])
    p = tmp_path/"browser.xml"
    write_report(p,m)
    bad = copy.deepcopy(m)
    bad["selected"][0]["name"], bad["selected"][1]["name"] = bad["selected"][1]["name"], bad["selected"][0]["name"]
    with pytest.raises(ValueError, match="node ID does not match JUnit identity"):
        verify_shard(bad,p,[target],split=False)


def test_hosted_skip_allowance_is_exact_and_never_covers_missing_spa(tmp_path):
    allow = load_hosted_skips(ROOT,"browser")
    allowed_node = next(iter(allow))
    required = "tests/browser/test_application_review_answers.py::Fixture::test_answer_resume"
    m = evidence([allowed_node,required])
    targets = sorted({node.split("::",1)[0] for node in (allowed_node,required)})
    p=tmp_path/"browser.xml"
    write_report(p,m,skip=[allowed_node])
    xml = ET.parse(p)
    s=next(xml.iter("skipped"))
    s.set("type","pytest.skip"); s.set("message",allow[allowed_node])
    xml.write(p,encoding="utf-8")
    assert verify_shard(m,p,targets,split=False,allowed_skips=allow)[0]=={allowed_node,required}
    s.set("message","Build apps/web before browser acceptance")
    xml.write(p,encoding="utf-8")
    with pytest.raises(ValueError,match="Unexpected hosted skip"):
        verify_shard(m,p,targets,split=False,allowed_skips=allow)
    write_report(p,m,skip=[required])
    xml=ET.parse(p); s=next(xml.iter("skipped"))
    s.set("type","pytest.skip"); s.set("message",allow[allowed_node])
    xml.write(p,encoding="utf-8")
    with pytest.raises(ValueError,match="Unexpected hosted skip"):
        verify_shard(m,p,targets,split=False,allowed_skips=allow)
    # Native/local evidence still accepts legitimate host-specific skips.
    assert verify_shard(m,p,targets,split=False)[0]=={allowed_node,required}


def test_same_count_unit_substitution_and_unexpected_skip_fail(tmp_path):
    allowed = load_hosted_skips(ROOT,"unit")
    known = next(iter(allowed))
    required = "tests/unit/test_pair.py::test_required[dot.a::b]"
    nodes = sorted([known,required])
    manifest = {"index":0,"count":1,"inventory":nodes,"selected":nodes,"completed":nodes}
    (tmp_path/"unit-collection.json").write_text(json.dumps(manifest),encoding="utf-8")
    p=tmp_path/"unit.xml"
    root=ET.Element("testsuites"); suite=ET.SubElement(root,"testsuite")
    for node in nodes:
        classname,name=canonical_junit_identity(node)
        case=ET.SubElement(suite,"testcase",classname=classname,name=name)
        if node==known:
            ET.SubElement(case,"skipped",type="pytest.skip",message=allowed[node])
        else:
            required_case=case
    ET.ElementTree(root).write(p,encoding="utf-8")
    assert reconcile_unit(tmp_path,1,tmp_path/"combined.xml",single=True,hosted=True)==2
    classname,name=canonical_junit_identity(required)
    required_case.set("name","unrelated_test")
    ET.ElementTree(root).write(p,encoding="utf-8")
    with pytest.raises(ValueError,match="Unexpected unit JUnit identity"):
        reconcile_unit(tmp_path,1,tmp_path/"combined.xml",single=True,hosted=True)
    required_case.set("name",name)
    ET.SubElement(required_case,"skipped",type="pytest.skip",message=allowed[known])
    ET.ElementTree(root).write(p,encoding="utf-8")
    with pytest.raises(ValueError,match="Unexpected hosted skip"):
        reconcile_unit(tmp_path,1,tmp_path/"combined.xml",single=True,hosted=True)


def test_hosted_skip_ignores_pytest_xfail_but_rejects_unknown_skip_type():
    xfail = ET.fromstring(
        '<testcase classname="tests.unit.test_x" name="test_x">'
        '<skipped type="pytest.xfail" message="known gap"/></testcase>'
    )
    verify_hosted_skip("tests/unit/test_x.py::test_x", xfail, {})
    unknown = ET.fromstring(
        '<testcase classname="tests.unit.test_x" name="test_x">'
        '<skipped type="other" message="known gap"/></testcase>'
    )
    with pytest.raises(ValueError, match="Unexpected hosted skip"):
        verify_hosted_skip("tests/unit/test_x.py::test_x", unknown, {})


def test_all_hosted_workflows_enforce_skip_contract():
    for suite,count in (("unit",138),("browser",5),("integration",80)):
        assert len(load_hosted_skips(ROOT,suite))==count
    unit_skips=load_hosted_skips(ROOT,"unit")
    assert unit_skips.get("tests/unit/test_e2e_quality_monitor.py::test_windows_monitor_private_diagnostics_do_not_inherit_run_root_acl") == "Windows ACL integration"
    for workflow, commands in (
        ("ci.yml",["tools.ci.unit_shard_evidence"]),
        ("browser-regression.yml",["tools.ci.run_shard","tools.ci.shard_evidence"]),
        ("integration.yml",["tools.ci.run_shard","tools.ci.shard_evidence"]),
    ):
        jobs=yaml.load((ROOT/".github/workflows"/workflow).read_text(encoding="utf-8"),Loader=yaml.BaseLoader)["jobs"]
        for command in commands:
            matching=[step["run"] for job in jobs.values() for step in job.get("steps",[]) if command in step.get("run","")]
            assert len(matching)==1 and "--hosted" in matching[0]


def test_cancel_sensitive_pr_workflows_rerun_when_draft_becomes_ready():
    ci = yaml.load(
        (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    events = ci["on"]["pull_request"]
    assert "ready_for_review" in events.get("types", [])
    assert "synchronize" in events.get("types", [])
    assert "labeled" not in events.get("types", [])
    assert "unlabeled" not in events.get("types", [])
    for workflow in ("integration.yml", "connected-acceptance.yml",
                     "dependency-review.yml", "secret-scan.yml"):
        doc = yaml.load(
            (ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8"),
            Loader=yaml.BaseLoader,
        )
        assert "workflow_call" in doc["on"], workflow
        assert "pull_request" not in doc["on"] and "merge_group" not in doc["on"], workflow
    for job_id in ("integration", "connected_acceptance"):
        condition = " ".join(ci["jobs"][job_id]["if"].split())
        assert condition == "github.event_name == 'merge_group'"
        assert "audit-go" not in condition
    for job_id in ("dependency_review", "secret_scan"):
        condition = " ".join(ci["jobs"][job_id]["if"].split())
        assert condition == (
            "(github.event_name == 'merge_group') || "
            "(github.event_name == 'pull_request' && github.event.pull_request.draft == false)")
        assert "audit-go" not in condition


def test_only_main_writes_github_caches_and_setup_actions_do_not_cache():
    cache_pin = "55cc8345863c7cc4c66a329aec7e433d2d1c52a9"
    restores = saves = 0
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        doc = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        for job_id, job in doc.get("jobs", {}).items():
            for step in job.get("steps", []):
                uses = str(step.get("uses", ""))
                action = uses.split("@", 1)[0]
                inputs = step.get("with", {})
                if action in {"actions/setup-python", "actions/setup-node"}:
                    assert "cache" not in inputs, (path.name, job_id, action)
                if action == "actions/cache/restore":
                    restores += 1
                    assert uses == f"{action}@{cache_pin}", (path.name, job_id)
                    assert step.get("if") == "runner.environment == 'github-hosted'"
                    assert inputs.get("path") and inputs.get("key")
                if action == "actions/cache/save":
                    saves += 1
                    assert uses == f"{action}@{cache_pin}", (path.name, job_id)
                    condition = str(step.get("if", ""))
                    assert "github.ref == 'refs/heads/main'" in condition
                    assert "runner.environment == 'github-hosted'" in condition
                if action == "docker/build-push-action" and inputs.get("cache-to"):
                    assert "github.ref == 'refs/heads/main'" in str(inputs["cache-to"]), (path.name, job_id)
    assert restores == saves and restores >= 10


def test_startup_requires_win32_skips_are_registered_under_their_exact_marker_reason():
    # Every @_REQUIRES_WIN32 startup test must be allowed with the marker's exact skip reason.
    from xml.etree.ElementTree import Element, SubElement
    import importlib
    import tools.ci.junit_identity as ji
    startup = importlib.import_module("tests.unit.test_mjobs_user_startup_397")
    reason = startup._REQUIRES_WIN32.kwargs["reason"]
    allowed = load_hosted_skips(ROOT, "unit")
    watchdog = [n for n in allowed if "test_mjobs_user_startup_397" in n and "watchdog" in n]
    assert len(watchdog) == 6
    for nodeid in watchdog:
        case = Element("testcase")
        SubElement(case, "skipped", {"type": "pytest.skip", "message": reason})
        ji.verify_hosted_skip(nodeid, case, allowed)  # raises on a reason mismatch


def test_browser_driver_native_skips_reconcile_with_exact_source_reasons(tmp_path):
    from tests.unit import test_browser_driver_bounds_004 as driver_tests

    allowed = load_hosted_skips(ROOT, "unit")
    nodes = []
    suite = ET.Element("testsuite")
    for name, parameters in (
        ("test_stalled_driver_initialization_reaps_owned_descendant", ("[False]", "[True]")),
        ("test_wedged_shutdown_kills_driver_and_browser_then_fresh_runtime_recovers", ("",)),
    ):
        marker = next(mark for mark in getattr(driver_tests, name).pytestmark
                      if mark.name == "skipif")
        for parameter in parameters:
            node = f"tests/unit/test_browser_driver_bounds_004.py::{name}{parameter}"
            nodes.append(node)
            classname, test_name = canonical_junit_identity(node)
            case = ET.SubElement(suite, "testcase", classname=classname, name=test_name)
            ET.SubElement(case, "skipped", type="pytest.skip", message=marker.kwargs["reason"])
            verify_hosted_skip(node, case, allowed)

    nodes.sort()
    manifest = {"index": 0, "count": 1, "inventory": nodes,
                "selected": nodes, "completed": nodes}
    (tmp_path / "unit-collection.json").write_text(json.dumps(manifest), encoding="utf-8")
    report = tmp_path / "unit.xml"
    ET.ElementTree(suite).write(report, encoding="utf-8")
    assert reconcile_unit(tmp_path, 1, tmp_path / "combined.xml", single=True, hosted=True) == 3

    # A missing browser is not an allowed Linux platform skip for these nodes.
    next(suite.iter("skipped")).set("message", "matching cached Chromium unavailable")
    ET.ElementTree(suite).write(report, encoding="utf-8")
    with pytest.raises(ValueError, match="Unexpected hosted skip"):
        reconcile_unit(tmp_path, 1, tmp_path / "combined.xml", single=True, hosted=True)


def test_windows_owner_only_acl_and_launcher_skips_are_registered_with_exact_reasons():
    from tests.unit import test_mj_req_127_windows_private_files as acl_tests
    from xml.etree.ElementTree import Element, SubElement

    allowed = load_hosted_skips(ROOT, "unit")
    reason = acl_tests._WINDOWS_ONLY_REASON
    prefix = "tests/unit/test_mj_req_127_windows_private_files.py::"
    registered = {node: value for node, value in allowed.items() if node.startswith(prefix)}
    assert len(registered) == 16
    assert set(registered.values()) == {reason}
    for nodeid in registered:
        case = Element("testcase")
        SubElement(case, "skipped", {"type": "pytest.skip", "message": reason})
        verify_hosted_skip(nodeid, case, allowed)

    launcher = (
        "tests/unit/test_start_mjobs.py::StartMJobsTests::"
        "test_unusable_windows_environment_path_fails_before_compose_without_path_or_secret"
    )
    launcher_reason = "Windows ACL restriction is Windows-only"
    assert allowed.get(launcher) == launcher_reason
    case = Element("testcase")
    SubElement(case, "skipped", {"type": "pytest.skip", "message": launcher_reason})
    verify_hosted_skip(launcher, case, allowed)
    case = Element("testcase")
    SubElement(case, "skipped", {"type": "pytest.skip", "message": "PowerShell is unavailable"})
    with pytest.raises(ValueError, match="Unexpected hosted skip"):
        verify_hosted_skip(launcher, case, allowed)
