"""Fixed first-party construction boundary for campaign dependency admission.

Production configuration is read only from the current user's LOCALAPPDATA
MJobs directory. Configuration describes trusted campaign inputs; it cannot
select Python imports, executables, commands, or production paths. Worker
messages are never parsed here as configuration or authority.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import uuid
from dataclasses import dataclass, replace
from typing import Any, Mapping


CONFIG_SCHEMA_VERSION = 1
CONFIG_FILENAME = "campaign-admission.json"
DATABASE_FILENAME = "dependency-admission.sqlite3"
MAX_CONFIG_BYTES = 512 * 1024
MAX_REGISTRATIONS = 500
MAX_PINS = 4096
MAX_EVIDENCE_SOURCES = 4096
MAX_VERIFIERS = 500
MAX_REMEDIATION_RULES = 100
MAX_APPROVED_REMEDIATION_PLANS = 100
MAX_APPROVED_PLAN_SPEC_CHARS = 20_000
# OrcaTransport currently bounds --limit to 100. Keep the caller's request at
# that exact adapter ceiling; a full page is explicitly marked truncated.
MAX_COORDINATOR_INBOX_ROWS = 100
MAX_REGISTERED_WORKTREES = 4096
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_TASK = re.compile(r"^task_[A-Za-z0-9]{6,64}$")
_IDENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$")

_TOP_KEYS = frozenset({
    "schema_version", "project", "repo_id", "run_id", "item_number",
    "campaign_id", "coordinator_handle", "registrations", "approved_verifiers",
    "evidence_sources", "remediation_rules", "gate_policy", "approved_remediation_plans",
})
_TOP_REQUIRED_KEYS = _TOP_KEYS - {"approved_remediation_plans"}
_REGISTRATION_KEYS = frozenset({
    "issue_number", "task_id", "actor_id", "sender_handle", "retry_limit",
    "placement", "launch_settings", "contract", "execution_class",
})
# Optional, operator-authored execution_class is fail-closed when absent or
# unknown. Only "ordinary_local" scopes out native/operator actions; the
# restrictive gate_policy booleans can still add holds and never grant them.
_REGISTRATION_REQUIRED_KEYS = _REGISTRATION_KEYS - {"execution_class"}
_PIN_KEYS = frozenset({
    "id", "kind", "producer_task_id", "content_sha256", "schema_id",
    "source_ref", "depends_on", "human_gated", "producer_actor_id",
})
_VERIFIER_KEYS = frozenset({
    "pin_id", "task_id", "dispatch_id", "actor_id", "run_id", "workspace_id",
})
_SOURCE_KEYS = frozenset({
    "pin_id", "kind", "producer_task_id", "producer_dispatch_id", "workspace_id", "verifier_id",
    "verifier_report_path", "relative_path", "content_sha256", "schema_id",
    "source_commit", "source_ref", "proof_type",
})
_RULE_KEYS = frozenset({
    "blocker_class", "dependency_id", "target_issue_number", "target_task_id",
    "approved_plan_id", "retry_limit",
})
_PLAN_KEYS = frozenset({
    "plan_id", "target_issue_number", "prerequisite_contract_fingerprint",
    "approval_ref", "spec", "registration",
})
_PLAN_REGISTRATION_KEYS = frozenset({
    "actor_id", "placement", "launch_settings", "contract", "retry_limit",
    "execution_class",
})
_GATE_KEYS = frozenset({"operator_hold", "native_hold", "host_hold", "policy_hold"})
_KINDS = frozenset({
    "producer_task_completion", "artifact", "schema", "source_commit",
    "validation_evidence", "input_contract",
})
_PROOF_TYPES = frozenset({"dispatch_report", "artifact_sha256", "git_object", "schema_conformance", "input_conformance"})
MAX_EVIDENCE_BYTES = 16 * 1024 * 1024


class RuntimeConfigError(ValueError):
    """Invalid or ambiguous trusted local runtime configuration."""


class EvidenceUnavailable(RuntimeConfigError):
    """An exact prerequisite or independent report is not currently recoverable."""


def _pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise RuntimeConfigError(f"duplicate configuration key: {key}")
        value[key] = item
    return value


def _object(value: Any, keys: frozenset[str], name: str, required: frozenset[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise RuntimeConfigError(f"{name} must be an object")
    unknown = set(value) - keys
    if unknown:
        raise RuntimeConfigError(f"{name} has unknown fields")
    if required is not None and not required <= set(value):
        raise RuntimeConfigError(f"{name} is missing required fields")
    return value


def _text(value: Any, name: str, *, pattern: re.Pattern[str] | None = None, maximum: int = 512) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum or value != value.strip():
        raise RuntimeConfigError(f"{name} must be bounded non-empty text")
    if any(ord(char) < 0x20 or ord(char) == 0x7f for char in value):
        raise RuntimeConfigError(f"{name} contains control characters")
    if pattern is not None and pattern.fullmatch(value) is None:
        raise RuntimeConfigError(f"{name} has an invalid format")
    return value


def _integer(value: Any, name: str, minimum: int, maximum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
        raise RuntimeConfigError(f"{name} is outside its allowed range")
    return value


def _array(value: Any, name: str, maximum: int, *, minimum: int = 0) -> list[Any]:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise RuntimeConfigError(f"{name} has an invalid length")
    return value


def _validate_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize v1 config without opening worker-controlled paths."""
    root = dict(_object(raw, _TOP_KEYS, "configuration", _TOP_REQUIRED_KEYS))
    if root["schema_version"] != CONFIG_SCHEMA_VERSION or isinstance(root["schema_version"], bool):
        raise RuntimeConfigError("unsupported configuration schema version")
    if root["project"] != "MulattoTech/MJobs":
        raise RuntimeConfigError("project must be MulattoTech/MJobs")
    _text(root["repo_id"], "repo_id", pattern=re.compile(r"^id:[A-Za-z0-9_.:-]{1,120}$"))
    _text(root["run_id"], "run_id", pattern=re.compile(r"^run_[A-Za-z0-9]{6,64}$"))
    _integer(root["item_number"], "item_number", 1, 10**9)
    _text(root["campaign_id"], "campaign_id", pattern=_IDENT)
    _text(root["coordinator_handle"], "coordinator_handle", pattern=_IDENT)

    regs = _array(root["registrations"], "registrations", MAX_REGISTRATIONS, minimum=1)
    task_ids: set[str] = set()
    issue_ids: set[int] = set()
    campaign_pin_ids: set[str] = set()
    pin_count = 0
    for index, entry in enumerate(regs):
        name = f"registrations[{index}]"
        row = _object(entry, _REGISTRATION_KEYS, name, _REGISTRATION_REQUIRED_KEYS)
        issue = _integer(row["issue_number"], f"{name}.issue_number", 1, 10**9)
        task = _text(row["task_id"], f"{name}.task_id", pattern=_TASK)
        _text(row["actor_id"], f"{name}.actor_id", pattern=_IDENT)
        _text(row["sender_handle"], f"{name}.sender_handle", pattern=_IDENT)
        if "execution_class" in row:
            _text(row["execution_class"], f"{name}.execution_class", maximum=64)
        _integer(row["retry_limit"], f"{name}.retry_limit", 0, 20)
        if issue in issue_ids or task in task_ids:
            raise RuntimeConfigError("registration issue and task identities must be unique")
        issue_ids.add(issue)
        task_ids.add(task)
        placement = row["placement"]
        if not isinstance(placement, dict):
            raise RuntimeConfigError(f"{name}.placement must be typed")
        if placement.get("kind") == "existing":
            placement = _object(placement, frozenset({"kind", "workspace_id"}),
                                f"{name}.placement", frozenset({"kind", "workspace_id"}))
            _text(placement["workspace_id"], f"{name}.placement.workspace_id",
                  pattern=re.compile(r"^id:[A-Za-z0-9_.:\\/-]{1,200}$"))
        elif placement.get("kind") == "new_child":
            placement = _object(placement, frozenset({"kind", "repo", "base_pin", "name"}),
                                f"{name}.placement", frozenset({"kind", "repo", "base_pin", "name"}))
            if placement["repo"] != root["repo_id"]:
                raise RuntimeConfigError("new-child placement must use the exact registered repo_id")
            _text(placement["repo"], f"{name}.placement.repo",
                  pattern=re.compile(r"^id:[A-Za-z0-9_.:-]{1,120}$"))
            _text(placement["base_pin"], f"{name}.placement.base_pin",
                  pattern=re.compile(r"^[0-9a-f]{40}$"))
            _text(placement["name"], f"{name}.placement.name",
                  pattern=re.compile(r"^[A-Za-z0-9._-]{3,80}$"))
        else:
            raise RuntimeConfigError(f"{name}.placement kind is unsupported")
        launch = _object(row["launch_settings"], frozenset({"profile", "timeout_ms"}),
                         f"{name}.launch_settings", frozenset({"profile", "timeout_ms"}))
        if launch["profile"] != "codex-gpt-6-luna-medium":
            raise RuntimeConfigError("launch profile is not in the fixed approved set")
        _integer(launch["timeout_ms"], f"{name}.launch_settings.timeout_ms", 1000, 300000)
        contract = _object(row["contract"], frozenset({"pins"}), f"{name}.contract", frozenset({"pins"}))
        pins = _array(contract["pins"], f"{name}.contract.pins", MAX_PINS)
        pin_ids: set[str] = set()
        for pin_index, pin_value in enumerate(pins):
            p = _object(pin_value, _PIN_KEYS, f"{name}.contract.pins[{pin_index}]", frozenset({"id", "kind", "producer_task_id"}))
            pin_id = _text(p["id"], "pin id", pattern=_IDENT)
            if pin_id in pin_ids or pin_id in campaign_pin_ids:
                raise RuntimeConfigError("dependency pin IDs must be unique within this campaign")
            pin_ids.add(pin_id)
            campaign_pin_ids.add(pin_id)
            if not isinstance(p["kind"], str) or p["kind"] not in _KINDS:
                raise RuntimeConfigError("dependency pin kind is unsupported")
            _text(p["producer_task_id"], "producer_task_id", pattern=_TASK)
            _text(p["producer_actor_id"], "producer_actor_id", pattern=_IDENT)
            if p["kind"] == "source_commit":
                _text(p.get("source_ref"), "source_ref", pattern=_COMMIT)
            if p["kind"] == "schema" and not p.get("schema_id"):
                raise RuntimeConfigError("schema dependency requires an exact schema_id")
            if "content_sha256" in p:
                _text(p["content_sha256"], "content_sha256", pattern=_SHA256)
            if "schema_id" in p:
                _text(p["schema_id"], "schema_id", pattern=_IDENT)
            if "source_ref" in p:
                _text(p["source_ref"], "source_ref", maximum=512)
            deps = _array(p.get("depends_on", []), "depends_on", MAX_PINS)
            if any(not isinstance(dep, str) or dep not in pin_ids for dep in deps):
                # Forward edges are checked after the complete pin set below.
                if any(not isinstance(dep, str) or not _IDENT.fullmatch(dep) for dep in deps):
                    raise RuntimeConfigError("depends_on contains an invalid pin ID")
            if len(set(deps)) != len(deps):
                raise RuntimeConfigError("depends_on contains duplicate IDs")
            if "human_gated" in p and not isinstance(p["human_gated"], bool):
                raise RuntimeConfigError("human_gated must be boolean")
            pin_count += 1
            if pin_count > MAX_PINS:
                raise RuntimeConfigError("too many dependency pins")
        for p in pins:
            if any(dep not in pin_ids for dep in p.get("depends_on", [])):
                raise RuntimeConfigError("dependency edge points to an unknown pin")

    verifiers = _array(root["approved_verifiers"], "approved_verifiers", MAX_VERIFIERS)
    verifier_ids: set[str] = set()
    for index, entry in enumerate(verifiers):
        row = _object(entry, _VERIFIER_KEYS, f"approved_verifiers[{index}]", _VERIFIER_KEYS)
        pin = _text(row["pin_id"], "verifier.pin_id", pattern=_IDENT)
        task = _text(row["task_id"], "verifier.task_id", pattern=_TASK)
        _text(row["dispatch_id"], "verifier.dispatch_id", pattern=re.compile(r"^ctx_[A-Za-z0-9]{6,64}$"))
        _text(row["actor_id"], "verifier.actor_id", pattern=_IDENT)
        _text(row["run_id"], "verifier.run_id", pattern=re.compile(r"^run_[A-Za-z0-9]{6,64}$"))
        _text(row["workspace_id"], "verifier.workspace_id",
              pattern=re.compile(r"^id:[A-Za-z0-9_.:\\/-]{1,200}$"))
        key = f"{pin}:{task}"
        if key in verifier_ids:
            raise RuntimeConfigError("duplicate approved verifier binding")
        verifier_ids.add(key)

    sources = _array(root["evidence_sources"], "evidence_sources", MAX_EVIDENCE_SOURCES)
    source_pins: set[str] = set()
    configured_pins = {
        pin["id"]: pin
        for registration in regs
        for pin in registration["contract"]["pins"]
    }
    raw_plans = root.get("approved_remediation_plans", [])
    if isinstance(raw_plans, list):
        for raw_plan in raw_plans:
            if not isinstance(raw_plan, dict):
                continue
            raw_registration = raw_plan.get("registration")
            raw_contract = raw_registration.get("contract") if isinstance(raw_registration, dict) else None
            raw_pins = raw_contract.get("pins") if isinstance(raw_contract, dict) else None
            if isinstance(raw_pins, list):
                for pin in raw_pins:
                    if isinstance(pin, dict) and isinstance(pin.get("id"), str):
                        configured_pins.setdefault(pin["id"], pin)
    configured_producers = {
        registration["task_id"]: registration["actor_id"]
        for registration in regs
    }
    verifier_bindings = {
        (entry["pin_id"], entry["task_id"]): entry
        for entry in verifiers
    }
    for index, entry in enumerate(sources):
        row = _object(entry, _SOURCE_KEYS, f"evidence_sources[{index}]", frozenset({
            "pin_id", "kind", "producer_task_id", "producer_dispatch_id", "workspace_id", "verifier_id",
            "verifier_report_path", "relative_path", "proof_type",
        }))
        pin = _text(row["pin_id"], "evidence.pin_id", pattern=_IDENT)
        if pin in source_pins:
            raise RuntimeConfigError("evidence source pin must be unique")
        source_pins.add(pin)
        if (not isinstance(row["kind"], str) or row["kind"] not in _KINDS
                or not isinstance(row["proof_type"], str) or row["proof_type"] not in _PROOF_TYPES):
            raise RuntimeConfigError("unsupported evidence kind or proof type")
        _text(row["producer_task_id"], "evidence.producer_task_id", pattern=_TASK)
        _text(row["producer_dispatch_id"], "evidence.producer_dispatch_id",
              pattern=re.compile(r"^ctx_[A-Za-z0-9]{6,64}$"))
        _text(row["workspace_id"], "evidence.workspace_id",
              pattern=re.compile(r"^id:[A-Za-z0-9_.:\\/-]{1,200}$"))
        _text(row["verifier_id"], "evidence.verifier_id", pattern=_IDENT)
        _evidence_relative_path(row["verifier_report_path"])
        contract_pin = configured_pins.get(pin)
        if contract_pin is None:
            raise RuntimeConfigError("evidence source is not bound to a configured dependency pin")
        if row["kind"] != contract_pin["kind"] or row["producer_task_id"] != contract_pin["producer_task_id"]:
            raise RuntimeConfigError("evidence source does not match its dependency pin")
        verifier = verifier_bindings.get((pin, row["verifier_id"]))
        if verifier is None or verifier["task_id"] == row["producer_task_id"]:
            raise RuntimeConfigError("evidence source lacks a distinct pinned verifier")
        if verifier["run_id"] != root["run_id"]:
            raise RuntimeConfigError("verifier binding is outside the configured run")
        if (verifier["actor_id"] == configured_producers.get(row["producer_task_id"])
                or verifier["actor_id"] == contract_pin.get("producer_actor_id")
                or verifier["task_id"] == row["producer_task_id"]):
            raise RuntimeConfigError("producer and verifier actors must be distinct")
        _evidence_relative_path(row["relative_path"])
        for field in ("content_sha256",):
            if field in row:
                _text(row[field], field, pattern=_SHA256)
                if contract_pin.get(field) != row[field]:
                    raise RuntimeConfigError("evidence digest differs from its immutable pin")
        if "schema_id" in row:
            _text(row["schema_id"], "schema_id", pattern=_IDENT)
            if contract_pin.get("schema_id") != row["schema_id"]:
                raise RuntimeConfigError("evidence schema identity differs from its immutable pin")
        if "source_commit" in row:
            _text(row["source_commit"], "source_commit", pattern=_COMMIT)
            if contract_pin.get("source_ref") != row["source_commit"]:
                raise RuntimeConfigError("evidence commit differs from its immutable pin")
        if "source_ref" in row:
            _text(row["source_ref"], "source_ref", maximum=512)
        if contract_pin["kind"] == "source_commit" and row.get("source_commit") != contract_pin.get("source_ref"):
            raise RuntimeConfigError("source commit evidence must pin the exact dependency source_ref")
        expected_proof_type = {
            "producer_task_completion": "dispatch_report",
            "artifact": "artifact_sha256",
            "validation_evidence": "artifact_sha256",
            "schema": "schema_conformance",
            "input_contract": "input_conformance",
            "source_commit": "git_object",
        }[contract_pin["kind"]]
        if row["proof_type"] != expected_proof_type:
            raise RuntimeConfigError("evidence proof type does not match the deterministic verifier")

    approved_plans = _array(root.get("approved_remediation_plans", []),
                            "approved_remediation_plans", MAX_APPROVED_REMEDIATION_PLANS)
    plans_by_id: dict[str, dict[str, Any]] = {}
    for index, entry in enumerate(approved_plans):
        name = f"approved_remediation_plans[{index}]"
        plan = dict(_object(entry, _PLAN_KEYS, name, _PLAN_KEYS))
        plan_id = _text(plan["plan_id"], f"{name}.plan_id", pattern=_IDENT)
        if plan_id in plans_by_id:
            raise RuntimeConfigError("approved remediation plan IDs must be unique")
        _integer(plan["target_issue_number"], f"{name}.target_issue_number", 1, 10**9)
        _text(plan["prerequisite_contract_fingerprint"],
              f"{name}.prerequisite_contract_fingerprint", pattern=_SHA256)
        _text(plan["approval_ref"], f"{name}.approval_ref",
              pattern=re.compile(r"^operator-registration:[A-Za-z0-9_.:-]{1,180}$"), maximum=200)
        spec = plan["spec"]
        if isinstance(spec, str):
            if "\r" in spec.replace("\r\n", ""):
                raise RuntimeConfigError(f"{name}.spec contains a non-normalized line ending")
            spec = spec.replace("\r\n", "\n")
        if (not isinstance(spec, str) or not spec or len(spec) > MAX_APPROVED_PLAN_SPEC_CHARS
                or spec != spec.strip() or "\x00" in spec
                or "mjobs-remediation-" in spec
                or any((ord(char) < 0x20 and char not in "\n\t") or ord(char) == 0x7f
                       for char in spec)):
            raise RuntimeConfigError(f"{name}.spec must be bounded literal operator-approved task text")
        # Normalize platform line endings before the canonical plan fingerprint is computed.
        plan["spec"] = spec
        plan_registration = _object(
            plan["registration"], _PLAN_REGISTRATION_KEYS,
            f"{name}.registration", _PLAN_REGISTRATION_KEYS,
        )
        _text(plan_registration["actor_id"], f"{name}.registration.actor_id", pattern=_IDENT)
        _integer(plan_registration["retry_limit"], f"{name}.registration.retry_limit", 0, 20)
        if plan_registration["execution_class"] != "ordinary_local":
            raise RuntimeConfigError("approved remediation plans must use ordinary_local execution")
        placement = plan_registration["placement"]
        if not isinstance(placement, dict):
            raise RuntimeConfigError(f"{name}.registration.placement must be typed")
        if placement.get("kind") == "existing":
            placement = _object(placement, frozenset({"kind", "workspace_id"}),
                                f"{name}.registration.placement", frozenset({"kind", "workspace_id"}))
            _text(placement["workspace_id"], f"{name}.registration.placement.workspace_id",
                  pattern=re.compile(r"^id:[A-Za-z0-9_.:\\/-]{1,200}$"))
        elif placement.get("kind") == "new_child":
            placement = _object(placement, frozenset({"kind", "repo", "base_pin", "name"}),
                                f"{name}.registration.placement", frozenset({"kind", "repo", "base_pin", "name"}))
            if placement["repo"] != root["repo_id"]:
                raise RuntimeConfigError("approved remediation placement has a different repo scope")
            _text(placement["repo"], f"{name}.registration.placement.repo",
                  pattern=re.compile(r"^id:[A-Za-z0-9_.:-]{1,120}$"))
            _text(placement["base_pin"], f"{name}.registration.placement.base_pin",
                  pattern=re.compile(r"^[0-9a-f]{40}$"))
            _text(placement["name"], f"{name}.registration.placement.name",
                  pattern=re.compile(r"^[A-Za-z0-9._-]{3,80}$"))
        else:
            raise RuntimeConfigError(f"{name}.registration.placement kind is unsupported")
        launch = _object(plan_registration["launch_settings"], frozenset({"profile", "timeout_ms"}),
                         f"{name}.registration.launch_settings", frozenset({"profile", "timeout_ms"}))
        if launch["profile"] != "codex-gpt-6-luna-medium":
            raise RuntimeConfigError("approved remediation profile is not in the fixed approved set")
        _integer(launch["timeout_ms"], f"{name}.registration.launch_settings.timeout_ms", 1000, 300000)
        contract = _object(plan_registration["contract"], frozenset({"pins"}),
                           f"{name}.registration.contract", frozenset({"pins"}))
        plan_pins = _array(contract["pins"], f"{name}.registration.contract.pins", MAX_PINS)
        plan_pin_ids: set[str] = set()
        for pin_index, pin_value in enumerate(plan_pins):
            pin_name = f"{name}.registration.contract.pins[{pin_index}]"
            pin = _object(pin_value, _PIN_KEYS, pin_name,
                          frozenset({"id", "kind", "producer_task_id", "producer_actor_id"}))
            pin_id = _text(pin["id"], f"{pin_name}.id", pattern=_IDENT)
            if pin_id in plan_pin_ids or pin_id in campaign_pin_ids:
                raise RuntimeConfigError("dependency pin IDs must be unique within this campaign")
            plan_pin_ids.add(pin_id)
            campaign_pin_ids.add(pin_id)
            if not isinstance(pin["kind"], str) or pin["kind"] not in _KINDS:
                raise RuntimeConfigError("approved plan dependency kind is unsupported")
            _text(pin["producer_task_id"], f"{pin_name}.producer_task_id", pattern=_TASK)
            _text(pin["producer_actor_id"], f"{pin_name}.producer_actor_id", pattern=_IDENT)
            if pin["kind"] == "source_commit":
                _text(pin.get("source_ref"), f"{pin_name}.source_ref", pattern=_COMMIT)
            if pin["kind"] == "schema" and not pin.get("schema_id"):
                raise RuntimeConfigError("schema dependency requires an exact schema_id")
            if "content_sha256" in pin:
                _text(pin["content_sha256"], f"{pin_name}.content_sha256", pattern=_SHA256)
            if "schema_id" in pin:
                _text(pin["schema_id"], f"{pin_name}.schema_id", pattern=_IDENT)
            if "source_ref" in pin:
                _text(pin["source_ref"], f"{pin_name}.source_ref", maximum=512)
            dependencies = _array(pin.get("depends_on", []), f"{pin_name}.depends_on", MAX_PINS)
            if any(not isinstance(dep, str) or not _IDENT.fullmatch(dep) for dep in dependencies):
                raise RuntimeConfigError("approved plan dependency edge is malformed")
            if len(set(dependencies)) != len(dependencies):
                raise RuntimeConfigError("approved plan dependency edge is duplicated")
            if "human_gated" in pin and not isinstance(pin["human_gated"], bool):
                raise RuntimeConfigError("human_gated must be boolean")
            pin_count += 1
            if pin_count > MAX_PINS:
                raise RuntimeConfigError("too many dependency pins")
        for pin in plan_pins:
            if any(dep not in plan_pin_ids for dep in pin.get("depends_on", [])):
                raise RuntimeConfigError("approved plan dependency edge points to an unknown pin")
            if pin["id"] not in source_pins:
                raise RuntimeConfigError("approved plan dependency lacks its exact evidence source")
        plans_by_id[plan_id] = plan

    rules = _array(root["remediation_rules"], "remediation_rules", MAX_REMEDIATION_RULES)
    registration_pairs = {(row["issue_number"], row["task_id"]) for row in regs}
    plan_rule_keys: set[str] = set()
    for index, entry in enumerate(rules):
        row = _object(entry, _RULE_KEYS, f"remediation_rules[{index}]",
                      _RULE_KEYS - {"target_task_id", "approved_plan_id"})
        _text(row["blocker_class"], "remediation.blocker_class", pattern=_IDENT)
        _text(row["dependency_id"], "remediation.dependency_id", pattern=_IDENT)
        _integer(row["target_issue_number"], "remediation.target_issue_number", 1, 10**9)
        target_task_id = row.get("target_task_id")
        approved_plan_id = row.get("approved_plan_id")
        if bool(target_task_id) == bool(approved_plan_id):
            raise RuntimeConfigError("remediation rule needs exactly one existing target or approved plan")
        if target_task_id is not None:
            _text(target_task_id, "remediation.target_task_id", pattern=_TASK)
            if (row["target_issue_number"], target_task_id) not in registration_pairs:
                raise RuntimeConfigError("remediation target is not an exact configured registration")
        else:
            _text(approved_plan_id, "remediation.approved_plan_id", pattern=_IDENT)
            plan = plans_by_id.get(approved_plan_id)
            if plan is None or plan["target_issue_number"] != row["target_issue_number"]:
                raise RuntimeConfigError("remediation rule does not match an exact approved plan issue")
            if approved_plan_id in plan_rule_keys:
                raise RuntimeConfigError("approved remediation plan is multiply mapped")
            plan_rule_keys.add(approved_plan_id)
        _integer(row["retry_limit"], "remediation.retry_limit", 0, 20)
    if set(plans_by_id) != plan_rule_keys:
        raise RuntimeConfigError("every approved remediation plan must have one exact rule mapping")

    gate = _object(root["gate_policy"], _GATE_KEYS, "gate_policy", _GATE_KEYS)
    if any(not isinstance(value, bool) for value in gate.values()):
        raise RuntimeConfigError("gate_policy values must be restrictive booleans")
    # Hold settings can only add restrictions. False means no configured hold;
    # it is not a release token: runtime readback must still prove clear gates.
    if "approved_remediation_plans" in root:
        root["approved_remediation_plans"] = list(plans_by_id.values())
    return root


def _strict_json(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_CONFIG_BYTES:
        raise RuntimeConfigError("configuration exceeds the size limit")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs_no_duplicates,
                           parse_constant=lambda _: (_ for _ in ()).throw(RuntimeConfigError("non-finite number")))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeConfigError("configuration is not valid UTF-8 JSON") from exc
    return _validate_config(value)


def _config_fingerprint(config: Mapping[str, Any]) -> str:
    encoded = json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _typed_dependency_contract(contract_config: Mapping[str, Any], scope: Any):
    from tools.verification.dependency_admission import DependencyContract, DependencyKind, DependencyPin

    pins = tuple(DependencyPin(
        id=pin["id"], kind=DependencyKind(pin["kind"]),
        producer_task_id=pin["producer_task_id"],
        producer_actor_id=pin.get("producer_actor_id"),
        content_sha256=pin.get("content_sha256"), schema_id=pin.get("schema_id"),
        source_ref=pin.get("source_ref"), depends_on=tuple(pin.get("depends_on", ())),
        human_gated=pin.get("human_gated", False),
    ) for pin in contract_config["pins"])
    return DependencyContract(pins=pins, scope=scope)


def _typed_plan_registration_fields(registration_config: Mapping[str, Any], scope: Any):
    from tools.verification.dependency_admission_orca import LaunchSettings, Placement

    placement_config = registration_config["placement"]
    placement = (
        Placement.existing(placement_config["workspace_id"])
        if placement_config["kind"] == "existing"
        else Placement.new_child(repo=placement_config["repo"], base_pin=placement_config["base_pin"],
                                name=placement_config["name"])
    )
    settings_config = registration_config["launch_settings"]
    settings = LaunchSettings(profile=settings_config["profile"], timeout_ms=settings_config["timeout_ms"])
    contract = _typed_dependency_contract(registration_config["contract"], scope)
    return contract, placement, settings


def _approved_plan_spec_fingerprint(config: Mapping[str, Any], plan: Mapping[str, Any],
                                    scope: Any | None = None) -> str:
    from tools.verification.dependency_admission_controller import ScopeIdentity

    plan_scope = scope or ScopeIdentity(
        project_id=config["repo_id"], run_id=config["run_id"], campaign_id=config["campaign_id"],
    )
    contract, placement, settings = _typed_plan_registration_fields(plan["registration"], plan_scope)
    placement_material = {
        "kind": placement.kind,
        "workspace_id": placement.workspace_id,
        "repo": placement.repo,
        "base_pin": placement.base_pin,
        "name": placement.name,
    }
    material = {
        "schema": "mjobs.approved_remediation_plan",
        "version": 1,
        "plan_id": plan["plan_id"],
        "target_issue_number": plan["target_issue_number"],
        "prerequisite_contract_fingerprint": plan["prerequisite_contract_fingerprint"],
        "approval_ref": plan["approval_ref"],
        "spec": plan["spec"],
        "scope": {"project_id": plan_scope.project_id, "run_id": plan_scope.run_id,
                  "campaign_id": plan_scope.campaign_id},
        "registration": {
            "actor_id": plan["registration"]["actor_id"],
            "retry_limit": plan["registration"]["retry_limit"],
            "execution_class": plan["registration"]["execution_class"],
            "contract_fingerprint": contract.fingerprint,
            "placement": placement_material,
            "launch_settings": {"profile": settings.profile, "timeout_ms": settings.timeout_ms},
        },
    }
    return _config_fingerprint(material)


def _dependency_pin_fingerprint(pin: Any, scope: Any) -> str:
    """Return the exact controller canonical pin hash used for approved plan matching."""
    material = {
        "pin_id": pin.id,
        "kind": getattr(pin.kind, "value", pin.kind),
        "producer_task_id": pin.producer_task_id,
        "producer_actor_id": pin.producer_actor_id,
        "content_sha256": pin.content_sha256,
        "schema_id": pin.schema_id,
        "source_ref": pin.source_ref,
        "depends_on": sorted(pin.depends_on),
        "human_gated": pin.human_gated,
    }
    return _config_fingerprint(material)


def _evidence_relative_path(value: str) -> Path:
    """Parse a config path without allowing absolute, traversal, or drive paths."""
    _text(value, "evidence path", maximum=512)
    if "\\" in value or ":" in value or value.startswith("/"):
        raise RuntimeConfigError("evidence path must be a normalized relative path")
    path = Path(value)
    if path.is_absolute() or not path.parts or any(part in ("", ".", "..") for part in path.parts):
        raise RuntimeConfigError("evidence path must be a normalized relative path")
    return path


def _read_local_evidence(root: Path, relative_path: str, *, maximum_bytes: int = MAX_EVIDENCE_BYTES) -> bytes:
    """Read one bounded regular file under an already trusted workspace root."""
    relative = _evidence_relative_path(relative_path)
    trusted_root = root.resolve(strict=True)
    candidate = trusted_root
    for part in relative.parts:
        candidate = candidate / part
        try:
            info = candidate.lstat()
        except OSError as exc:
            if isinstance(exc, FileNotFoundError):
                raise EvidenceUnavailable("configured evidence file is not present yet") from exc
            raise RuntimeConfigError("configured evidence file is unavailable") from exc
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeConfigError("evidence path cannot traverse a symbolic link")
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(trusted_root)
        info = resolved.stat()
    except FileNotFoundError as exc:
        raise EvidenceUnavailable("configured evidence file is not present yet") from exc
    except (OSError, ValueError) as exc:
        raise RuntimeConfigError("evidence path escaped or is unavailable") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_size > maximum_bytes:
        raise RuntimeConfigError("evidence must be a bounded regular file")
    with resolved.open("rb") as handle:
        data = handle.read(maximum_bytes + 1)
    if len(data) > maximum_bytes:
        raise RuntimeConfigError("evidence exceeds the size limit")
    return data


def _verify_pinned_git_object(
    repository: Path, *, commit: str, relative_path: str, expected_sha256: str,
) -> str:
    """Prove the exact commit object and file content using fixed local Git argv."""
    _text(commit, "source commit", pattern=_COMMIT)
    _text(expected_sha256, "expected SHA-256", pattern=_SHA256)
    relative = _evidence_relative_path(relative_path).as_posix()
    repo = repository.resolve(strict=True)
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{commit}^{{commit}}"],
            capture_output=True, check=False, shell=False, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeConfigError("local Git object verification is unavailable") from exc
    if result.returncode != 0:
        raise RuntimeConfigError("pinned Git commit object is absent")
    try:
        blob = subprocess.run(
            ["git", "-C", str(repo), "show", f"{commit}:{relative}"],
            capture_output=True, check=False, shell=False, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeConfigError("pinned Git artifact read is unavailable") from exc
    if blob.returncode != 0 or len(blob.stdout) > MAX_EVIDENCE_BYTES:
        raise RuntimeConfigError("pinned Git artifact is absent or oversized")
    observed = hashlib.sha256(blob.stdout).hexdigest()
    if observed != expected_sha256:
        raise RuntimeConfigError("pinned Git artifact content hash does not match")
    return observed


def _decode_local_document(raw: bytes) -> Any:
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise RuntimeConfigError("evidence document exceeds the size limit")
    try:
        return json.loads(
            raw.decode("utf-8"), object_pairs_hook=_pairs_no_duplicates,
            parse_constant=lambda _: (_ for _ in ()).throw(RuntimeConfigError("non-finite number")),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeConfigError("evidence is not valid UTF-8 JSON") from exc


def _schema_type_ok(value: Any, kind: str) -> bool:
    return {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
        "null": lambda v: v is None,
    }.get(kind, lambda _: False)(value)


def _validate_local_schema(value: Any, schema: Any, *, depth: int = 0) -> None:
    """Validate a pinned JSON Schema subset locally; refs and remote lookup are refused."""
    if depth > 32 or not isinstance(schema, dict):
        raise RuntimeConfigError("pinned schema is malformed or too deeply nested")
    if any(key in schema for key in ("$ref", "$dynamicRef", "definitions", "$defs")):
        raise RuntimeConfigError("schema references and external resolution are unsupported")
    allowed = {"type", "properties", "required", "additionalProperties", "items", "enum", "const",
               "minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems"}
    if set(schema) - allowed:
        raise RuntimeConfigError("pinned schema uses unsupported keywords")
    if "const" in schema and value != schema["const"]:
        raise RuntimeConfigError("evidence does not satisfy pinned schema const")
    if "enum" in schema:
        enum = schema["enum"]
        if not isinstance(enum, list) or value not in enum:
            raise RuntimeConfigError("evidence does not satisfy pinned schema enum")
    kind = schema.get("type")
    if kind is not None and (not isinstance(kind, str) or not _schema_type_ok(value, kind)):
        raise RuntimeConfigError("evidence does not satisfy pinned schema type")
    if isinstance(value, dict):
        required = schema.get("required", [])
        properties = schema.get("properties", {})
        if (not isinstance(required, list) or any(not isinstance(k, str) for k in required)
                or not isinstance(properties, dict) or any(not isinstance(k, str) for k in properties)):
            raise RuntimeConfigError("pinned schema object rules are malformed")
        if any(key not in value for key in required):
            raise RuntimeConfigError("evidence omits a required schema property")
        additional = schema.get("additionalProperties", True)
        if type(additional) is not bool:
            raise RuntimeConfigError("schema additionalProperties must be boolean")
        if not additional and set(value) - set(properties):
            raise RuntimeConfigError("evidence contains an additional schema property")
        for key, child in value.items():
            if key in properties:
                _validate_local_schema(child, properties[key], depth=depth + 1)
    if isinstance(value, list):
        if type(schema.get("minItems", 0)) is not int or type(schema.get("maxItems", MAX_EVIDENCE_BYTES)) is not int:
            raise RuntimeConfigError("pinned schema array bounds are malformed")
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", MAX_EVIDENCE_BYTES):
            raise RuntimeConfigError("evidence array length is outside the pinned schema")
        if "items" in schema:
            for child in value:
                _validate_local_schema(child, schema["items"], depth=depth + 1)
    if isinstance(value, str):
        if type(schema.get("minLength", 0)) is not int or type(schema.get("maxLength", MAX_EVIDENCE_BYTES)) is not int:
            raise RuntimeConfigError("pinned schema string bounds are malformed")
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", MAX_EVIDENCE_BYTES):
            raise RuntimeConfigError("evidence string length is outside the pinned schema")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        for key, predicate in (("minimum", lambda n: value >= n), ("maximum", lambda n: value <= n)):
            if key in schema:
                bound = schema[key]
                if not isinstance(bound, (int, float)) or isinstance(bound, bool) or not predicate(bound):
                    raise RuntimeConfigError("evidence number is outside the pinned schema")


def _default_config_path() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise RuntimeConfigError("LOCALAPPDATA is required for the local campaign runtime")
    root = Path(local).resolve(strict=True)
    return root / "MJobs" / CONFIG_FILENAME


def _git_read(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, check=False,
            shell=False, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeConfigError("registered workspace metadata is unavailable") from exc
    if result.returncode != 0 or len(result.stdout) > 2 * 1024 * 1024:
        raise RuntimeConfigError("registered workspace metadata is incomplete")
    try:
        return result.stdout.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError as exc:
        raise RuntimeConfigError("registered workspace metadata is not UTF-8") from exc


def _is_symlink_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction) and is_junction():
        return True
    return bool(getattr(info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _verify_mjobs_checkout(repo: Path) -> Path:
    if _is_symlink_or_reparse(repo) or not repo.is_dir():
        raise RuntimeConfigError("runtime repository root is missing or symbolic")
    root = repo.resolve(strict=True)
    top = Path(_git_read(root, "rev-parse", "--show-toplevel")).resolve(strict=True)
    if top != root:
        raise RuntimeConfigError("runtime source is not an exact Git worktree root")
    remote = _git_read(root, "config", "--get", "remote.origin.url").replace("\\", "/").lower()
    if not re.search(r"(?:^|[:/])mulattotech/mjobs(?:\.git)?/?$", remote):
        raise RuntimeConfigError("runtime checkout is not the registered MulattoTech/MJobs repository")
    return root


@dataclass(frozen=True)
class _WorktreeRecord:
    path: Path
    head: str
    branch: str | None
    detached: bool


def _worktree_records_from_metadata(metadata: str) -> tuple[_WorktreeRecord, ...]:
    """Parse the complete bounded Git worktree roster, holding malformed records."""
    if sum(line.startswith("worktree ") for line in metadata.splitlines()) > MAX_REGISTERED_WORKTREES:
        raise RuntimeConfigError("Git worktree metadata exceeds the bound")
    records: list[_WorktreeRecord] = []
    entry_count = 0
    current: dict[str, Any] | None = None

    def finish() -> None:
        nonlocal current
        if current is None:
            return
        if current["prunable"]:
            current = None
            return
        if (not current["head"] or (current["branch"] is None) == (not current["detached"])):
            raise RuntimeConfigError("Git worktree metadata is incomplete")
        records.append(_WorktreeRecord(Path(current["path"]), current["head"],
                                       current["branch"], current["detached"]))
        current = None

    for line in metadata.splitlines():
        if not line:
            finish()
            continue
        if line.startswith("worktree "):
            entry_count += 1
            if entry_count > MAX_REGISTERED_WORKTREES:
                raise RuntimeConfigError("Git worktree metadata exceeds the bound")
            finish()
            raw_path = line[len("worktree "):]
            if (not raw_path or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path)):
                raise RuntimeConfigError("Git worktree metadata is empty, unsafe or exceeds the bound")
            if not Path(raw_path).is_absolute():
                raise RuntimeConfigError("Git worktree metadata contains a relative root")
            current = {"path": raw_path, "head": None, "branch": None,
                       "detached": False, "prunable": False}
            continue
        if current is None:
            raise RuntimeConfigError("Git worktree metadata has an unscoped record")
        if line.startswith("HEAD "):
            head = line[len("HEAD "):]
            if current["head"] is not None or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head):
                raise RuntimeConfigError("Git worktree metadata has an invalid HEAD")
            current["head"] = head
        elif line.startswith("branch "):
            branch = line[len("branch "):]
            if (current["branch"] is not None or current["detached"] or not branch.startswith("refs/heads/")
                    or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in branch)):
                raise RuntimeConfigError("Git worktree metadata has an invalid branch")
            current["branch"] = branch
        elif line == "detached":
            if current["detached"] or current["branch"] is not None:
                raise RuntimeConfigError("Git worktree metadata has contradictory branch state")
            current["detached"] = True
        elif line == "locked" or line.startswith("locked "):
            pass
        elif line == "prunable" or line.startswith("prunable "):
            current["prunable"] = True
        else:
            raise RuntimeConfigError("Git worktree metadata has an unknown record")
    finish()
    if not records:
        raise RuntimeConfigError("Git worktree metadata is empty or exceeds the bound")
    return tuple(records)


def _worktree_paths_from_metadata(metadata: str) -> tuple[Path, ...]:
    """Compatibility/test view of parsed worktree paths."""
    return tuple(record.path for record in _worktree_records_from_metadata(metadata))


class _RegisteredWorktreeIndex:
    """One pass-scoped bounded roster; revalidate only each selected root on use."""

    def __init__(self, repository: Path):
        self.repository = _verify_mjobs_checkout(repository)
        common_value = _git_read(self.repository, "rev-parse", "--git-common-dir")
        common = Path(common_value)
        if not common.is_absolute():
            common = self.repository / common
        self.common = common.resolve(strict=True)
        self.records = _worktree_records_from_metadata(
            _git_read(self.repository, "worktree", "list", "--porcelain")
        )
        self._by_path: dict[str, list[_WorktreeRecord]] = {}
        self._by_name: dict[str, list[_WorktreeRecord]] = {}
        self._by_branch: dict[str, list[_WorktreeRecord]] = {}
        for record in self.records:
            path_key = os.path.normcase(os.path.abspath(str(record.path)))
            self._by_path.setdefault(path_key, []).append(record)
            self._by_name.setdefault(os.path.normcase(record.path.name), []).append(record)
            if record.branch is not None:
                branch = record.branch.removeprefix("refs/heads/")
                self._by_branch.setdefault(os.path.normcase(branch), []).append(record)
        if any(len(values) != 1 for values in self._by_path.values()):
            raise RuntimeConfigError("Git worktree metadata contains duplicate or aliased roots")

    def _validate_selected_root(self, record: _WorktreeRecord) -> Path:
        entry = record.path
        if _is_symlink_or_reparse(entry) or not entry.is_dir():
            raise RuntimeConfigError("selected registered workspace is missing or symbolic")
        resolved = entry.resolve(strict=True)
        lexical = Path(os.path.abspath(str(entry)))
        if os.path.normcase(str(lexical)) != os.path.normcase(str(resolved)):
            raise RuntimeConfigError("selected registered workspace path is an alias")
        readback = _git_read(resolved, "rev-parse", "--show-toplevel", "--git-common-dir").splitlines()
        if len(readback) != 2:
            raise RuntimeConfigError("selected workspace Git identity readback is incomplete")
        top = Path(readback[0]).resolve(strict=True)
        common = Path(readback[1])
        if not common.is_absolute():
            common = resolved / common
        if top != resolved or common.resolve(strict=True) != self.common:
            raise RuntimeConfigError("selected workspace is not the exact registered MJobs worktree")
        return resolved

    def resolve(self, workspace_id: str) -> Path:
        _text(workspace_id, "workspace identity", pattern=re.compile(r"^id:[A-Za-z0-9_.:\/-]{1,200}$"))
        tail = workspace_id[3:]
        path = Path(tail)
        if path.is_absolute():
            candidates = self._by_path.get(os.path.normcase(os.path.abspath(str(path))), [])
        else:
            candidates = self._by_name.get(os.path.normcase(tail), [])
            if not candidates:
                candidates = self._by_branch.get(os.path.normcase(tail.removeprefix("refs/heads/")), [])
        if len(candidates) != 1:
            raise RuntimeConfigError("workspace ID has no unique local registered worktree root")
        return self._validate_selected_root(candidates[0])


def _registered_worktree_roots(repository: Path) -> tuple[Path, ...]:
    """Strict diagnostic enumeration; production uses the pass-scoped index."""
    index = _RegisteredWorktreeIndex(repository)
    return tuple(index._validate_selected_root(record) for record in index.records)


def _workspace_root_from_metadata(repository: Path, workspace_id: str) -> Path:
    """Resolve an exact Orca workspace ID against the registered local Git metadata."""
    _text(workspace_id, "workspace identity", pattern=re.compile(r"^id:[A-Za-z0-9_.:\\/-]{1,200}$"))
    return _RegisteredWorktreeIndex(repository).resolve(workspace_id)


def _read_config(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise RuntimeConfigError("local campaign configuration is missing or symbolic")
    if path.stat().st_size > MAX_CONFIG_BYTES:
        raise RuntimeConfigError("configuration exceeds the size limit")
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        raise RuntimeConfigError("local campaign configuration is unavailable") from exc
    return _strict_json(raw)


class _FirstPartyCampaignRuntime:
    """Concrete adapter for the controller Protocol; all authority is read back."""

    def __init__(self, *, config: dict[str, Any], api: Any, adapter: Any, store: Any, transport: Any,
                 scope: Any, repository_root: Path, registrations: tuple[Any, ...]):
        self.config = config
        self._api = api
        self._adapter = adapter
        self.store = store
        self.transport = transport
        self.run_id = config["run_id"]
        self.scope = scope
        self.coordinator_handle = config["coordinator_handle"]
        self.trusted_verifier_ids = frozenset(row["task_id"] for row in config["approved_verifiers"])
        self.repository_root = repository_root
        self._registrations = registrations
        self._by_task = {row.task_id: row for row in registrations}
        self._execution_class = {
            row["task_id"]: row.get("execution_class", "unknown")
            for row in config["registrations"]
        }
        self._by_source = {row["pin_id"]: row for row in config["evidence_sources"]}
        self._verifiers = {(row["pin_id"], row["task_id"]): row for row in config["approved_verifiers"]}
        self._worktree_index: _RegisteredWorktreeIndex | None = None

    def _snapshot(self):
        snapshot = self.transport.list_tasks(self.run_id)
        if snapshot.run_id != self.run_id or snapshot.legacy_read_only:
            raise RuntimeConfigError("Orca task scope is legacy, incomplete or different")
        return snapshot

    def registrations(self, run_id: str) -> tuple[Any, ...]:
        # This call marks one controller admission pass; never carry the Git
        # inventory forward across the next pass or a reconstructed runtime.
        self._worktree_index = None
        if run_id != self.run_id:
            raise RuntimeConfigError("registration request names another run")
        snapshot = self._snapshot()
        rows = {row.get("id"): row for row in snapshot.tasks if isinstance(row, Mapping)}
        for registration in self._registrations:
            task = rows.get(registration.task_id)
            if task is None or task.get("run_id", self.run_id) != self.run_id:
                raise RuntimeConfigError("configured task is absent from the exact Orca run")
        self._registrations = self._load_bound_plan_registrations(snapshot)
        self._by_task = {row.task_id: row for row in self._registrations}
        for registration in self._registrations:
            self._execution_class.setdefault(registration.task_id, "ordinary_local")
        self._worktree_index = _RegisteredWorktreeIndex(self.repository_root)
        return self._registrations

    def _plan_title_and_spec(self, plan: Mapping[str, Any], marker: str) -> tuple[str, str]:
        title = f"MJobs remediation #{plan['target_issue_number']}"
        return title, f"{plan['spec']}\n\n{marker}"

    def _accepted_plan_readback(self, plan: Mapping[str, Any], marker: str,
                                snapshot: Any | None = None, *, require_pending: bool = True):
        """Require full explicit run/task/title/spec/status proof for a bound marker."""
        snapshot = snapshot or self.transport.list_tasks(self.run_id)
        if snapshot.run_id != self.run_id or snapshot.legacy_read_only \
                or getattr(snapshot, "result_run", None) != self.run_id:
            return None
        title, spec = self._plan_title_and_spec(plan, marker)
        marker_hits = [row for row in snapshot.tasks
                       if isinstance(row, Mapping) and isinstance(row.get("spec"), str)
                       and self._adapter._marker_hits(row["spec"], marker)]
        if len(marker_hits) != 1:
            return None
        task = marker_hits[0]
        allowed_statuses = (self._adapter.TASK_ACCEPTED_STATUSES if require_pending
                            else self._adapter.TASK_STATUSES)
        if (task.get("run_id") != self.run_id
                or task.get("task_title") != title or task.get("spec") != spec
                or task.get("status") not in allowed_statuses):
            return None
        request_fingerprint = self._adapter.request_fingerprint(
            self.run_id, title, spec, marker, None, task.get("id"),
        )
        if require_pending and any(task.get(key) not in (None, "") for key in (
                "actorId", "actor_id", "assigneeHandle", "assignee_handle",
                "senderHandle", "sender_handle")):
            return None
        accepted = self._adapter.AcceptedTaskRegistration(
            run_id=self.run_id, task_id=task["id"], marker=marker,
            spec_sha256=hashlib.sha256(spec.encode("utf-8")).hexdigest(),
            task_title=title, status=task["status"], request_fingerprint=request_fingerprint,
        )
        return accepted, task

    def _dispatch_assignee(self, task_id: str, dispatch_id: str) -> str:
        """Read the assignee from one exact worker-show receipt, never the inbox sender alone."""
        record = self.transport._invoke(
            "worker-show", ("--dispatch", dispatch_id, "--full"), mutating=False,
        )
        result = self.transport._require_ok(record)
        dispatch = result.get("dispatch")
        worker = result.get("worker")
        if (not isinstance(dispatch, Mapping) or not isinstance(worker, Mapping)
                or dispatch.get("id") != dispatch_id or dispatch.get("runId") != self.run_id
                or dispatch.get("taskId") != task_id or worker.get("dispatchId") != dispatch_id):
            raise RuntimeConfigError("worker-show does not bind the exact run/task/dispatch")
        assignee = dispatch.get("assigneeHandle")
        if not isinstance(assignee, str) or not self._adapter.HANDLE_RE.fullmatch(assignee):
            raise RuntimeConfigError("exact dispatch has no authenticated assignee handle")
        return assignee

    def _registration_from_bound_plan(self, plan: Mapping[str, Any], reservation: Any,
                                      snapshot: Any | None = None):
        if reservation.state != "CREATED" or not reservation.task_id:
            return None
        accepted = self._accepted_plan_readback(
            plan, reservation.marker, snapshot, require_pending=False,
        )
        if accepted is None:
            return None
        receipt, task = accepted
        if receipt.task_id != reservation.task_id:
            return None
        dispatch_id = self.transport.task_dispatch(self.run_id, receipt.task_id)
        sender_handle = None
        if dispatch_id is not None:
            self.transport.show_dispatch(dispatch_id, self.run_id, receipt.task_id)
            sender_handle = self._dispatch_assignee(receipt.task_id, dispatch_id)
        elif (task.get("status") not in {"pending", "ready"}
              or any(task.get(key) not in (None, "") for key in (
                  "actorId", "actor_id", "assigneeHandle", "assignee_handle",
                  "senderHandle", "sender_handle"))):
            return None
        contract, placement, settings = _typed_plan_registration_fields(plan["registration"], self.scope)
        return self._api.Registration(
            issue_number=plan["target_issue_number"], task_id=receipt.task_id,
            actor_id=plan["registration"]["actor_id"], sender_handle=sender_handle,
            contract=contract, campaign_fingerprint=_config_fingerprint(self.config),
            launch_settings=settings, placement=placement,
            retry_limit=plan["registration"]["retry_limit"],
        )

    def _load_bound_plan_registrations(self, snapshot: Any) -> tuple[Any, ...]:
        registrations = list(self._registrations)
        for plan in self.config.get("approved_remediation_plans", []):
            try:
                reservation = self.store.get_registration(
                    approved_plan_id=plan["plan_id"], run_id=self.run_id,
                    project_id=self.scope.project_id, campaign_id=self.scope.campaign_id,
                    prerequisite_contract_fingerprint=plan["prerequisite_contract_fingerprint"],
                    plan_spec_fingerprint=_approved_plan_spec_fingerprint(self.config, plan, self.scope),
                )
            except (KeyError, self._api.NotFound):
                continue
            if reservation.state != "CREATED" or not reservation.task_id:
                continue
            materialized = self._registration_from_bound_plan(plan, reservation, snapshot)
            if materialized is None:
                continue
            existing = next((row for row in registrations
                             if row.task_id == materialized.task_id), None)
            if existing is not None:
                if existing != materialized:
                    # A newly created task is deliberately unassigned. Once its
                    # exact dispatch exists, refresh only that previously-unset
                    # sender from worker-show; every other trusted field must
                    # remain byte-for-byte equal.
                    if (existing.sender_handle is None
                            and materialized.sender_handle is not None
                            and replace(existing, sender_handle=materialized.sender_handle)
                            == materialized):
                        registrations = [materialized if row is existing else row
                                         for row in registrations]
                    else:
                        raise RuntimeConfigError("bound remediation conflicts with a configured registration")
                continue
            issue_conflict = next((row for row in registrations
                                   if row.issue_number == materialized.issue_number), None)
            if issue_conflict is not None:
                raise RuntimeConfigError("bound remediation conflicts with a configured registration")
            registrations.append(materialized)
        return tuple(registrations)

    def _workspace_root(self, workspace_id: str) -> Path:
        # Direct unit/API use outside the controller pass gets a fresh index on
        # first use; production pass entry always replaces it in registrations().
        if self._worktree_index is None:
            self._worktree_index = _RegisteredWorktreeIndex(self.repository_root)
        return self._worktree_index.resolve(workspace_id)

    def remediation_rules(self) -> tuple[Any, ...]:
        return tuple(self._api.RemediationRule(**row) for row in self.config["remediation_rules"])

    def materialize_remediation(self, rule: Any, source_registration: Any, unmet_pin: Any):
        """Create or recover only one exact, operator-approved remediation Task."""
        hold = self._api.RemediationMaterializationHold
        try:
            if source_registration not in self._registrations:
                return hold("source_registration_untrusted")
            configured_rule = next((row for row in self.config["remediation_rules"]
                                    if row.get("approved_plan_id") == getattr(rule, "approved_plan_id", None)), None)
            if configured_rule is None or rule != self._api.RemediationRule(**configured_rule):
                return hold("plan_rule_untrusted")
            plan = next((row for row in self.config["approved_remediation_plans"]
                         if row["plan_id"] == configured_rule["approved_plan_id"]), None)
            if plan is None or source_registration.contract.scope != self.scope:
                return hold("plan_scope_untrusted")
            if getattr(unmet_pin, "state", None) == self._api.DependencyState.READY:
                return hold("prerequisite_not_unmet")
            pin = next((value for value in source_registration.contract.pins
                        if value.id == getattr(unmet_pin, "pin_id", None)), None)
            if pin is None or _dependency_pin_fingerprint(pin, self.scope) != plan[
                    "prerequisite_contract_fingerprint"]:
                return hold("prerequisite_pin_mismatch")
            gates = self.gates(self.run_id, source_registration.task_id)
            if not isinstance(gates, self._api.Gates) or not gates.clear:
                return hold("source_gate_held")
            contract, placement, settings = _typed_plan_registration_fields(plan["registration"], self.scope)
            plan_fingerprint = _approved_plan_spec_fingerprint(self.config, plan, self.scope)

            # An already registered exact target is the only path that can be
            # returned without creating or learning any identity from worker text.
            existing = next((row for row in self._registrations
                             if row.issue_number == plan["target_issue_number"]), None)
            if existing is not None:
                if (existing.actor_id == plan["registration"]["actor_id"]
                        and existing.contract == contract and existing.placement == placement
                        and existing.launch_settings == settings
                        and existing.retry_limit == plan["registration"]["retry_limit"]):
                    return existing
                return hold("existing_target_conflict")

            reservation = self.store.get_or_reserve_registration(
                approved_plan_id=plan["plan_id"], run_id=self.run_id,
                project_id=self.scope.project_id, campaign_id=self.scope.campaign_id,
                prerequisite_contract_fingerprint=plan["prerequisite_contract_fingerprint"],
                plan_spec_fingerprint=plan_fingerprint,
                source_consumer_id=f"{source_registration.task_id}:{pin.id}",
                authenticated_approval_ref=plan["approval_ref"],
            )
            if (reservation.approved_plan_id != plan["plan_id"]
                    or reservation.run_id != self.run_id
                    or reservation.project_id != self.scope.project_id
                    or reservation.campaign_id != self.scope.campaign_id
                    or reservation.prerequisite_contract_fingerprint
                    != plan["prerequisite_contract_fingerprint"]
                    or reservation.plan_spec_fingerprint != plan_fingerprint):
                return hold("plan_reservation_scope_mismatch")
            if reservation.state == "CREATED" and reservation.task_id:
                registration = self._registration_from_bound_plan(plan, reservation)
                if registration is None:
                    return hold("bound_task_readback_mismatch")
                self._cache_materialized_registration(registration)
                return registration

            title, spec = self._plan_title_and_spec(plan, reservation.marker)
            if reservation.state in {"CREATING", "UNKNOWN", "INTERVENTION"}:
                recovered = self.transport.recover_remediation_task(
                    self.run_id, title=title, spec=spec, marker=reservation.marker,
                )
                if self._accepted_create_outcome(recovered, plan, reservation.marker, title, spec,
                                                 allowed={"recovered"}):
                    claim_id = reservation.current_claim_id
                    if not claim_id:
                        return hold("recovery_claim_unavailable")
                    bound = self.store.reconcile_created_task(
                        reservation.registration_id, expected_version=reservation.version,
                        claim_id=claim_id, actual_task_id=recovered.registration.task_id,
                        marker=reservation.marker,
                        authenticated_readback_ref=self._create_receipt_ref(
                            reservation, recovered.registration,
                        ),
                    )
                    if bound.state != "CREATED":
                        return hold("late_task_bound_under_intervention")
                    registration = self._registration_from_bound_plan(plan, bound)
                    if registration is None:
                        return hold("recovered_task_readback_mismatch")
                    self._cache_materialized_registration(registration)
                    return registration
                # A missing/unscoped snapshot and an exact absence are both
                # inconclusive. Never convert them into a create retry.
                return hold("plan_creation_unresolved")
            if reservation.state != "PENDING":
                return hold("plan_creation_unresolved")

            # Confirm a complete exact run inventory before the create claim.
            # Absence here only permits the single fresh claimed attempt; it is
            # never used later as proof that an earlier create had no effect.
            inventory = self.transport.list_tasks(self.run_id)
            if (inventory.run_id != self.run_id or inventory.legacy_read_only
                    or getattr(inventory, "result_run", None) != self.run_id
                    or any(row.get("run_id") != self.run_id for row in inventory.tasks
                           if isinstance(row, Mapping))):
                return hold("task_inventory_scope_unproven")
            if any(isinstance(row, Mapping) and self._adapter._marker_hits(
                    row.get("spec", ""), reservation.marker) for row in inventory.tasks):
                # PENDING plus an existing marker is contradictory; retain the
                # ledger state and require exact operator reconciliation.
                return hold("unclaimed_marker_present")

            claim_id = "create-" + uuid.uuid4().hex
            claimed = self.store.claim_create(
                reservation.registration_id, expected_version=reservation.version,
                claim_id=claim_id,
            )
            if (claimed.state != "CREATING" or claimed.current_claim_id != claim_id
                    or claimed.version != reservation.version + 1):
                return hold("plan_create_claim_mismatch")
            outcome = self.transport.create_remediation_task(
                self.run_id, title=title,
                spec=spec, marker=claimed.marker,
            )
            accepted = self._accepted_create_outcome(
                outcome, plan, claimed.marker, title, spec, allowed={"created"},
            )
            if accepted:
                receipt = outcome.registration
                bound = self.store.bind_created_task(
                    claimed.registration_id, expected_version=claimed.version,
                    claim_id=claim_id, actual_task_id=receipt.task_id,
                    marker=claimed.marker,
                    authenticated_receipt_ref=self._create_receipt_ref(claimed, receipt),
                )
                if bound.state != "CREATED" or bound.task_id != receipt.task_id:
                    return hold("created_task_binding_unresolved")
                registration = self._registration_from_bound_plan(plan, bound)
                if registration is None:
                    return hold("created_task_readback_mismatch")
                self._cache_materialized_registration(registration)
                return registration

            # The create may have succeeded despite an unqualified result. A
            # separate scoped positive readback is the only recovery path.
            recovered = self.transport.recover_remediation_task(
                self.run_id, title=title, spec=spec, marker=claimed.marker,
            )
            if self._accepted_create_outcome(recovered, plan, claimed.marker, title, spec,
                                             allowed={"recovered"}):
                bound = self.store.reconcile_created_task(
                    claimed.registration_id, expected_version=claimed.version,
                    claim_id=claim_id, actual_task_id=recovered.registration.task_id,
                    marker=claimed.marker,
                    authenticated_readback_ref=self._create_receipt_ref(
                        claimed, recovered.registration,
                    ),
                )
                if bound.state != "CREATED":
                    return hold("recovered_task_bound_under_intervention")
                registration = self._registration_from_bound_plan(plan, bound)
                if registration is None:
                    return hold("recovered_task_readback_mismatch")
                self._cache_materialized_registration(registration)
                return registration

            if outcome.outcome in {"not_launched", "rejected", "refused"}:
                no_effect_ref = self._no_effect_create_ref(claimed, outcome)
                self.store.authorize_no_effect_retry(
                    claimed.registration_id, expected_version=claimed.version,
                    claim_id=claim_id, authenticated_no_effect_ref=no_effect_ref,
                )
            else:
                uncertain_ref = self._uncertain_create_ref(claimed, outcome)
                self.store.mark_create_uncertain(
                    claimed.registration_id, expected_version=claimed.version,
                    claim_id=claim_id, authenticated_uncertainty_ref=uncertain_ref,
                )
            return hold("plan_creation_unresolved")
        except Exception:
            return hold("plan_readback_unavailable")

    def _accepted_create_outcome(self, outcome: Any, plan: Mapping[str, Any], marker: str,
                                 title: str, spec: str, *, allowed: set[str]) -> bool:
        registration = getattr(outcome, "registration", None)
        if (getattr(outcome, "outcome", None) not in allowed
                or not isinstance(registration, self._adapter.AcceptedTaskRegistration)
                or outcome.task_id != registration.task_id or registration.run_id != self.run_id
                or registration.marker != marker or registration.task_title != title
                or registration.status not in self._adapter.TASK_ACCEPTED_STATUSES
                or registration.spec_sha256 != hashlib.sha256(spec.encode("utf-8")).hexdigest()):
            return False
        expected_fp = self._adapter.request_fingerprint(
            self.run_id, title, spec, marker, None, registration.task_id,
        )
        if (registration.request_fingerprint != expected_fp
                or outcome.request_fingerprint != expected_fp):
            return False
        exact = self._accepted_plan_readback(plan, marker, require_pending=True)
        return exact is not None and exact[0] == registration

    @staticmethod
    def _create_receipt_ref(reservation: Any, accepted: Any) -> str:
        return "orca-task-registration:" + _config_fingerprint({
            "run_id": reservation.run_id, "registration_id": reservation.registration_id,
            "claim_id": reservation.current_claim_id, "task_id": accepted.task_id,
            "marker": accepted.marker, "spec_sha256": accepted.spec_sha256,
            "task_title": accepted.task_title, "status": accepted.status,
            "request_fingerprint": accepted.request_fingerprint,
        })

    @staticmethod
    def _no_effect_create_ref(reservation: Any, outcome: Any) -> str:
        return "orca-create-no-effect:" + _config_fingerprint({
            "run_id": reservation.run_id, "registration_id": reservation.registration_id,
            "claim_id": reservation.current_claim_id, "outcome": outcome.outcome,
            "error_code": outcome.error_code, "reason": outcome.reason,
            "request_fingerprint": outcome.request_fingerprint,
        })

    @staticmethod
    def _uncertain_create_ref(reservation: Any, outcome: Any) -> str:
        return "orca-create-uncertain:" + _config_fingerprint({
            "run_id": reservation.run_id, "registration_id": reservation.registration_id,
            "claim_id": reservation.current_claim_id, "outcome": outcome.outcome,
            "reason": outcome.reason, "request_fingerprint": outcome.request_fingerprint,
        })

    def _cache_materialized_registration(self, registration: Any) -> None:
        by_task = {row.task_id: row for row in self._registrations}
        if registration.task_id in by_task:
            if by_task[registration.task_id] != registration:
                raise RuntimeConfigError("materialized registration changed after binding")
            return
        self._registrations = (*self._registrations, registration)
        self._by_task[registration.task_id] = registration
        self._execution_class[registration.task_id] = "ordinary_local"

    def _task(self, run_id: str, task_id: str):
        if run_id != self.run_id:
            raise RuntimeConfigError("task readback names another run")
        snapshot = self._snapshot()
        task = self.transport.find_task(snapshot, task_id)
        if task is None or task.get("run_id", self.run_id) != run_id:
            raise RuntimeConfigError("exact task is absent from Orca run readback")
        return task

    def _intent_ids(self, registration: Any) -> tuple[str, ...]:
        identity = self._api._identity
        values = [identity("intent", self.run_id, registration.task_id, self.scope.campaign_id,
                           registration.contract.fingerprint)]
        for rule in self.config["remediation_rules"]:
            target = self._by_task.get(rule.get("target_task_id"))
            is_approved_target = (
                rule.get("approved_plan_id") is not None
                and rule.get("target_issue_number") == registration.issue_number
            )
            if ((target is not None and target.task_id == registration.task_id)
                    or is_approved_target):
                values.append(identity("remediation", self.scope.campaign_id,
                                       rule["dependency_id"], registration.task_id,
                                       registration.contract.fingerprint))
        return tuple(dict.fromkeys(values))

    def _intent_for_attempt(self, registration: Any, attempt_id: str):
        matches = []
        for intent_id in self._intent_ids(registration):
            try:
                intent = self.store.get_intent(intent_id)
            except (KeyError, self._api.NotFound):
                continue
            if (intent.intent_id == intent_id and intent.task_id == registration.task_id
                    and intent.run_id == self.run_id and intent.campaign_id == self.scope.campaign_id
                    and intent.attempt_id == attempt_id and intent.state in {"CLAIMED", "UNKNOWN"}):
                matches.append(intent)
        if len(matches) != 1:
            raise RuntimeConfigError("attempt does not identify one currently owned durable claim")
        return matches[0]

    def gates(self, run_id: str, task_id: str):
        cfg = self.config["gate_policy"]
        task_clear = False
        host_hold = True
        execution_class = self._execution_class.get(task_id, "unknown")
        ordinary_local = execution_class == "ordinary_local"
        source_parts = [f"execution-class:{execution_class}"]
        try:
            task = self._task(run_id, task_id)
            recon = self.transport.reconcile_task(run_id, task_id)
            task_status = task.get("status")
            initial_start_clear = (task_status == "ready" and recon.verdict == "absent"
                                   and recon.quiescent and not recon.needs_intervention
                                   and recon.task_status == "ready")
            settled_retry_clear = (task_status in {"failed", "dispatched"}
                                   and recon.verdict == "single" and recon.retry_candidate is not None
                                   and recon.quiescent and not recon.needs_intervention
                                   and recon.task_status == task_status)
            task_clear = initial_start_clear or settled_retry_clear
            # No authoritative machine capacity source is exposed by this Orca API.
            # Preserve a single-run active cap and keep host admission held when
            # the inventory is nonempty or malformed.
            active = self.transport.active_inventory(run_id)
            host_hold = bool(cfg["host_hold"] or active)
            source_parts.append(f"orca-task-readback:{task_id}:{task_status}:{recon.verdict}")
            source_parts.append(f"active-run-count:{len(active)}")
        except Exception:
            source_parts.append("task/host readback failed")
        # An explicitly classified ordinary local registration is governed by
        # exact task/evidence, campaign eligibility, and host/policy checks; it
        # has no native/operator action to release. Every other or unknown class
        # retains both holds because no fresh decision-readback API is exposed.
        return self._api.Gates(
            operator_hold=bool(cfg["operator_hold"] or not ordinary_local),
            native_hold=bool(cfg["native_hold"] or not ordinary_local),
            host_hold=host_hold,
            policy_hold=bool(cfg["policy_hold"]),
            task_dispatch_clear=task_clear,
            source_ref=";".join(source_parts),
        )

    def _worker_report(self, *, task_id: str, dispatch_id: str, actor_id: str,
                       workspace_id: str, expected_path: str):
        task = self._task(self.run_id, task_id)
        task_status = task.get("status")
        if task_status in {"ready", "dispatched", "running", "starting"}:
            raise EvidenceUnavailable("producer or verifier dispatch has not completed")
        if task_status != "completed":
            raise RuntimeConfigError("producer/verifier task is not completed")
        actual_dispatch = self.transport.task_dispatch(self.run_id, task_id)
        if actual_dispatch is None:
            raise EvidenceUnavailable("exact producer/verifier dispatch is not available yet")
        if actual_dispatch != dispatch_id:
            raise RuntimeConfigError("task-scoped Orca dispatch differs from the pinned dispatch")
        dispatch = self.transport.show_dispatch(dispatch_id, self.run_id, task_id)
        if (not dispatch.settled or dispatch.status != "completed"
                or dispatch.worker_state != "succeeded"):
            if not dispatch.settled or dispatch.status in {"starting", "dispatched", "running"} \
                    or dispatch.worker_state in {"starting", "ready", "running", "live"}:
                raise EvidenceUnavailable("exact producer/verifier dispatch is not settled yet")
            raise RuntimeConfigError("exact producer/verifier dispatch is not successfully settled")
        verdict, _ = self._adapter.placement_verdict(
            self._api.Placement.existing(workspace_id), dispatch.workspace_ids, dispatch.start_options,
        )
        if verdict != "matched":
            raise RuntimeConfigError("exact dispatch workspace is not the registered workspace")
        root = self._workspace_root(workspace_id)
        rows, saturated = self._coordinator_inbox()
        coordinator_terminal = f"run:{self.run_id}"
        matches = []
        for row in rows:
            if row.get("run_id") == self.run_id and row.get("type") == "worker_done":
                payload_text = row.get("payload")
                if not isinstance(payload_text, str) or len(payload_text.encode("utf-8")) > 16 * 1024:
                    continue
                try:
                    payload = _decode_local_document(payload_text.encode("utf-8"))
                except (RuntimeConfigError, UnicodeError):
                    continue
                if (isinstance(payload, dict) and payload.get("taskId") == task_id
                        and payload.get("dispatchId") == dispatch_id):
                    matches.append((row, payload))
        if len(matches) != 1:
            if not matches:
                detail = ("exact worker report is outside the saturated coordinator mailbox window; absence is unproven"
                          if saturated else "exact worker report is not available in the complete coordinator mailbox")
                raise EvidenceUnavailable(detail)
            raise RuntimeConfigError("exact Orca worker report is absent or ambiguous")
        row, payload = matches[0]
        if (row.get("from_handle") != actor_id
                or row.get("to_handle") != coordinator_terminal):
            raise RuntimeConfigError("worker report sender or destination differs from its exact registration")
        required_payload = {"taskId", "dispatchId", "outcome"}
        allowed_payload = required_payload | {"reportPath", "workerSettings", "filesModified"}
        if (not required_payload <= set(payload) or set(payload) - allowed_payload
                or payload.get("outcome") != "succeeded"
                or ("reportPath" in payload and payload.get("reportPath") != expected_path)):
            raise RuntimeConfigError("worker report does not match the immutable evidence path")
        if "workerSettings" in payload and not isinstance(payload["workerSettings"], dict):
            raise RuntimeConfigError("workerSettings completion metadata is malformed")
        if "filesModified" in payload and (
                not isinstance(payload["filesModified"], list)
                or len(payload["filesModified"]) > 100
                or any(not isinstance(path, str) or not path or len(path) > 512
                       for path in payload["filesModified"])):
            raise RuntimeConfigError("filesModified completion metadata is malformed")
        expected = self._api.Expected(
            self.run_id, task_id, dispatch_id, actor_id, coordinator_terminal,
        )
        parsed = self._api.parse_message(
            row, expected,
            read_report=lambda report_path: self._api.read_report_file(report_path, root),
        )
        if parsed.outcome != "succeeded" or parsed.identity.run_id != self.run_id:
            raise RuntimeConfigError("Orca worker envelope identity is not authenticated")
        raw = _read_local_evidence(root, expected_path, maximum_bytes=64 * 1024)
        return dispatch, root, raw, parsed.identity

    def evidence(self, registration: Any):
        from tools.verification.dependency_admission import (
            DependencyKind, EvaluationContext, FactState, ProducerFact, VerifierResult,
        )
        if registration not in self._registrations:
            raise RuntimeConfigError("evidence requested for an unregistered task")
        pins = registration.contract.pins
        if not pins:
            return EvaluationContext(scope=self.scope, trusted_verifier_ids=self.trusted_verifier_ids)
        facts: dict[str, Any] = {}
        verifiers: dict[str, Any] = {}
        by_schema = {pin.schema_id: pin for pin in pins if pin.kind == DependencyKind.SCHEMA}

        def pending_fact(pin):
            return ProducerFact(
                pin_id=pin.id, kind=pin.kind, producer_task_id=pin.producer_task_id,
                state=FactState.PENDING, schema_id=pin.schema_id, source_ref=pin.source_ref,
                producer_actor_id=pin.producer_actor_id, scope=self.scope,
            )

        for pin in pins:
            source = self._by_source.get(pin.id)
            if source is None or source["producer_task_id"] != pin.producer_task_id:
                raise RuntimeConfigError("dependency pin has no exact configured evidence source")
            try:
                producer, producer_root, raw, producer_message = self._worker_report(
                    task_id=pin.producer_task_id,
                    dispatch_id=source["producer_dispatch_id"],
                    actor_id=pin.producer_actor_id,
                    workspace_id=source["workspace_id"],
                    expected_path=source["relative_path"],
                )
            except EvidenceUnavailable:
                facts[pin.id] = pending_fact(pin)
                continue
            digest = hashlib.sha256(raw).hexdigest()
            if pin.content_sha256 is not None and digest != pin.content_sha256:
                raise RuntimeConfigError("evidence bytes differ from the immutable dependency pin")
            if pin.kind == DependencyKind.SOURCE_COMMIT:
                _verify_pinned_git_object(
                    producer_root, commit=pin.source_ref, relative_path=source["relative_path"],
                    expected_sha256=digest,
                )
            if pin.kind == DependencyKind.SCHEMA:
                schema_doc = _decode_local_document(raw)
                if (not isinstance(schema_doc, dict)
                        or set(schema_doc) != {"schema_id", "version", "json_schema"}
                        or schema_doc.get("schema_id") != pin.schema_id or schema_doc.get("version") != 1):
                    raise RuntimeConfigError("schema artifact does not match the local v1 schema envelope")
            if pin.kind == DependencyKind.INPUT_CONTRACT:
                schema_pin = by_schema.get(pin.schema_id)
                if schema_pin is None or schema_pin.id not in pin.depends_on:
                    raise RuntimeConfigError("input conformance lacks an explicitly pinned schema dependency")
                schema_source = self._by_source.get(schema_pin.id)
                if schema_source is None:
                    raise RuntimeConfigError("pinned schema source is unavailable")
                try:
                    schema_dispatch, schema_root, schema_raw, _ = self._worker_report(
                        task_id=schema_pin.producer_task_id,
                        dispatch_id=schema_source["producer_dispatch_id"],
                        actor_id=schema_pin.producer_actor_id,
                        workspace_id=schema_source["workspace_id"],
                        expected_path=schema_source["relative_path"],
                    )
                except EvidenceUnavailable:
                    facts[pin.id] = pending_fact(pin)
                    continue
                schema_digest = hashlib.sha256(schema_raw).hexdigest()
                if schema_digest != schema_pin.content_sha256:
                    raise RuntimeConfigError("schema file differs from its exact pinned digest")
                schema_doc = _decode_local_document(schema_raw)
                if (not isinstance(schema_doc, dict)
                        or set(schema_doc) != {"schema_id", "version", "json_schema"}
                        or schema_doc.get("schema_id") != pin.schema_id or schema_doc.get("version") != 1):
                    raise RuntimeConfigError("schema artifact identity or version does not match")
                _validate_local_schema(_decode_local_document(raw), schema_doc["json_schema"])
            evidence_id = f"sha256:{digest}"
            fact = ProducerFact(
                pin_id=pin.id, kind=pin.kind, producer_task_id=pin.producer_task_id,
                state=FactState.SUCCEEDED, evidence_id=evidence_id,
                content_sha256=digest if pin.content_sha256 is not None else None,
                schema_id=pin.schema_id, source_ref=pin.source_ref,
                producer_actor_id=pin.producer_actor_id, scope=self.scope,
            )
            verifier_cfg = self._verifiers.get((pin.id, source["verifier_id"]))
            if verifier_cfg is None:
                raise RuntimeConfigError("dependency source has no exact independent verifier")
            try:
                verify_dispatch, verify_root, proof_raw, verify_message = self._worker_report(
                    task_id=verifier_cfg["task_id"], dispatch_id=verifier_cfg["dispatch_id"],
                    actor_id=verifier_cfg["actor_id"], workspace_id=verifier_cfg["workspace_id"],
                    expected_path=source["verifier_report_path"],
                )
            except EvidenceUnavailable:
                facts[pin.id] = pending_fact(pin)
                continue
            proof = _decode_local_document(proof_raw)
            expected_proof = {
                "schema", "version", "run_id", "task_id", "dispatch_id", "contract_fingerprint",
                "pin_id", "proof_type", "producer_task_id", "producer_dispatch_id",
                "producer_actor_id", "evidence_sha256", "source_ref", "schema_id",
            }
            proof_type = source["proof_type"]
            if (not isinstance(proof, dict) or set(proof) != expected_proof
                    or proof.get("schema") != "mjobs.dependency_admission_evidence"
                    or proof.get("version") != 1 or proof.get("run_id") != self.run_id
                    or proof.get("task_id") != verifier_cfg["task_id"]
                    or proof.get("dispatch_id") != verifier_cfg["dispatch_id"]
                    or proof.get("contract_fingerprint") != registration.contract.fingerprint
                    or proof.get("pin_id") != pin.id or proof.get("proof_type") != proof_type
                    or proof.get("producer_task_id") != pin.producer_task_id
                    or proof.get("producer_dispatch_id") != source["producer_dispatch_id"]
                    or proof.get("producer_actor_id") != pin.producer_actor_id
                    or proof.get("evidence_sha256") != digest
                    or proof.get("source_ref") != pin.source_ref
                    or proof.get("schema_id") != pin.schema_id):
                raise RuntimeConfigError("independent verifier report is not bound to this exact evidence")
            facts[pin.id] = fact
            verifiers[pin.id] = VerifierResult(
                pin_id=pin.id, verifier_id=verifier_cfg["task_id"],
                contract_fingerprint=registration.contract.fingerprint,
                producer_task_id=pin.producer_task_id, evidence_id=evidence_id,
                content_sha256=digest if pin.content_sha256 is not None else None,
                schema_id=pin.schema_id, source_ref=pin.source_ref, verified=True, scope=self.scope,
            )
        return EvaluationContext(facts, verifiers, self.trusted_verifier_ids, self.scope)

    def _intent_claim_id(self, intent: Any, attempt_id: str, retry_of: str | None) -> str:
        if (intent.state != "CLAIMED" or intent.attempt_id != attempt_id
                or intent.task_id not in self._by_task or intent.run_id != self.run_id
                or intent.campaign_id != self.scope.campaign_id
                or intent.retry_of_dispatch_id != retry_of):
            raise RuntimeConfigError("durable store claim does not own this exact start attempt")
        digest = hashlib.sha256(
            f"{intent.intent_id}\0{attempt_id}\0{intent.version}".encode("utf-8")
        ).hexdigest()
        return f"store-claim:{digest}"

    def _settled_failure_readback(self, registration: Any, dispatch_id: str,
                                  *, expected_intent: Any | None = None):
        """Authenticate one bound failed dispatch against store and exact Orca readbacks."""
        if registration not in self._registrations or not re.fullmatch(
                r"^ctx_[A-Za-z0-9]{6,64}$", str(dispatch_id)):
            return None
        candidates = []
        for intent_id in self._intent_ids(registration):
            try:
                intent = self.store.get_intent(intent_id)
            except (KeyError, self._api.NotFound):
                continue
            if (intent.intent_id != intent_id or intent.task_id != registration.task_id
                    or intent.run_id != self.run_id or intent.campaign_id != self.scope.campaign_id
                    or intent.contract_fingerprint != registration.contract.fingerprint):
                continue
            if expected_intent is not None and intent_id != expected_intent.intent_id:
                continue
            events = self.store.events(intent_id)
            bound_events = [event for event in events
                            if event.get("event_type") == "DISPATCH_BOUND"
                            and event.get("payload", {}).get("dispatch_id") == dispatch_id]
            results = [event for event in events
                       if event.get("event_type") == "WORKER_RESULT"
                       and event.get("payload", {}).get("dispatch_id") == dispatch_id]
            if len(bound_events) != 1 or len(results) > 1:
                continue
            result = results[0] if results else None
            if result is not None and result.get("payload", {}).get("result") != "FAILED":
                continue
            attempt = bound_events[0].get("attempt_id")
            if result is not None and result.get("attempt_id") != attempt:
                continue
            if expected_intent is None:
                # Before the controller records the failed result, allow only
                # the exact currently bound attempt in CLAIMED/DISPATCHED state.
                owned_unrecorded = (
                    result is None and intent.state in {"CLAIMED", "DISPATCHED"}
                    and intent.attempt_id == attempt and intent.dispatch_id == dispatch_id
                )
                recorded_failure = (
                    result is not None and intent.state == "FAILED"
                    and intent.attempt_id == attempt and intent.dispatch_id == dispatch_id
                )
                if not (owned_unrecorded or recorded_failure):
                    continue
            else:
                if result is None:
                    continue
            candidates.append((intent, attempt, bound_events[0], result, events))
        if len(candidates) != 1:
            return None
        intent, failed_attempt, bound_event, result_event, events = candidates[0]
        if expected_intent is None:
            if (intent.attempt_id != failed_attempt or intent.dispatch_id != dispatch_id
                    or intent.state not in {"FAILED", "CLAIMED", "DISPATCHED"}):
                return None
        else:
            if (intent.state != "CLAIMED" or intent.attempt_id != expected_intent.attempt_id
                    or intent.retry_of_dispatch_id != dispatch_id):
                return None
        recon = self.transport.reconcile_task(self.run_id, registration.task_id)
        if (recon.run_id != self.run_id or recon.task_id != registration.task_id
                or recon.verdict != "single" or not recon.quiescent or recon.needs_intervention
                or recon.task_status not in {"failed", "dispatched", "ready"}
                or recon.retry_candidate != dispatch_id or len(recon.dispatches) != 1):
            return None
        dispatch = recon.dispatches[0]
        if (dispatch.dispatch_id != dispatch_id or dispatch.run_id != self.run_id
                or dispatch.task_id != registration.task_id or not dispatch.retry_proven_failed
                or dispatch.residual_resources or dispatch.retry_of == dispatch_id):
            return None
        if expected_intent is None and intent.retry_of_dispatch_id != dispatch.retry_of:
            return None
        try:
            retained = self.transport.read_retained_worker_failure(
                self.run_id, registration.task_id, dispatch_id,
            )
        except self._adapter.AdapterError:
            return None
        if (retained is None or not isinstance(retained.reported_by, str)
                or not retained.reported_by.strip()):
            return None
        try:
            assignee = self._dispatch_assignee(registration.task_id, dispatch_id)
        except Exception:
            return None
        if (retained.reported_by != assignee
                or (registration.sender_handle is not None and registration.sender_handle != assignee)):
            return None
        registration = self._bind_registration_sender(registration, assignee)
        verdict, _ = self._adapter.placement_verdict(
            registration.placement, dispatch.workspace_ids, dispatch.start_options,
        )
        if verdict != "matched":
            return None
        # ``reconcile_task`` only marks quiescent when the full retry lineage
        # resolves without a cycle, missing receipt or competing live dispatch.
        material = {
            "schema": "mjobs.authenticated_settled_failure.v1",
            "run_id": self.run_id, "task_id": registration.task_id,
            "intent_id": intent.intent_id, "contract_fingerprint": registration.contract.fingerprint,
            "campaign_fingerprint": registration.campaign_fingerprint,
            "failed_attempt_id": failed_attempt, "dispatch_id": dispatch_id,
            "bound_receipt_ref": bound_event["payload"]["receipt_ref"],
            "retained_failure": {
                "message_id": retained.message_id, "reported_by": retained.reported_by,
                "report_path": retained.report_path, "completed_at": retained.completed_at,
            },
            "status": dispatch.status, "worker_state": dispatch.worker_state,
            "residual_resources": list(dispatch.residual_resources),
            "retry_of": dispatch.retry_of, "created_at": dispatch.created_at,
            "workspace_ids": list(dispatch.workspace_ids),
            "start_options": dict(dispatch.start_options),
            "quiescent": recon.quiescent, "retry_candidate": recon.retry_candidate,
        }
        authenticated_ref = "orca-settled-failure:" + hashlib.sha256(
            json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        receipt = self._api.SettledFailureReceipt(
            run_id=self.run_id, task_id=registration.task_id, dispatch_id=dispatch_id,
            observation="FAILED", authenticated_ref=authenticated_ref,
        )
        return receipt, dispatch

    def _bind_registration_sender(self, registration: Any, sender_handle: str):
        if (not isinstance(sender_handle, str) or not sender_handle.strip()
                or not self._adapter.HANDLE_RE.fullmatch(sender_handle)):
            raise RuntimeConfigError("worker sender is not a valid exact assignee handle")
        if registration.sender_handle is not None:
            if registration.sender_handle != sender_handle:
                raise RuntimeConfigError("dispatch assignee differs from the trusted registration sender")
            return registration
        updated = replace(registration, sender_handle=sender_handle)
        self._registrations = tuple(updated if row == registration else row
                                    for row in self._registrations)
        self._by_task[updated.task_id] = updated
        return updated

    def settled_failure_receipt(self, run_id: str, task_id: str, dispatch_id: str):
        if run_id != self.run_id or task_id not in self._by_task:
            return None
        registration = self._by_task[task_id]
        try:
            readback = self._settled_failure_readback(registration, dispatch_id)
        except Exception:
            return None
        return None if readback is None else readback[0]

    def launch(self, registration: Any, attempt_id: str, *, retry_of: str | None = None):
        if registration not in self._registrations:
            raise RuntimeConfigError("launch registration is not trusted")
        intent = self._intent_for_attempt(registration, attempt_id)
        claim_id = self._intent_claim_id(intent, attempt_id, retry_of)
        if retry_of is None:
            if any(event.get("event_type") == "DISPATCH_BOUND"
                   for event in self.store.events(intent.intent_id)):
                raise RuntimeConfigError("first attempt conflicts with existing bound dispatch lineage")
        else:
            readback = self._settled_failure_readback(registration, retry_of, expected_intent=intent)
            auths = [event.get("payload") for event in self.store.events(intent.intent_id)
                     if event.get("event_type") == "SETTLED_FAILURE_RETRY_AUTHORIZED"
                     and event.get("payload", {}).get("failed_dispatch_id") == retry_of]
            if (readback is None or len(auths) != 1
                    or auths[0].get("authenticated_settled_failure_ref") != readback[0].authenticated_ref):
                raise RuntimeConfigError("retry lacks matching durable authorization and fresh failure readback")
            _, prior_dispatch = readback
            if not prior_dispatch.workspace_ids:
                raise RuntimeConfigError("retry has no authenticated prior workspace identity")
            workspace_selector = prior_dispatch.workspace_ids[0]
            if not workspace_selector.startswith("id:"):
                workspace_selector = f"id:{workspace_selector}"
            retry_placement = self._api.Placement.existing(workspace_selector)
            verdict, _ = self._adapter.placement_verdict(
                registration.placement, prior_dispatch.workspace_ids, prior_dispatch.start_options,
            )
            if verdict != "matched":
                raise RuntimeConfigError("retry workspace is outside its authorized placement")
        if retry_of is None:
            retry_placement = registration.placement
        return self.transport.start_task_worker(
            self.run_id, registration.task_id, registration.launch_settings,
            retry_placement, item=self.config["item_number"],
            retry_of=retry_of,
            store_claim_id=claim_id,
        )

    def bind_launch(self, intent_id: str, attempt_id: str, outcome: Any):
        matches = [registration for registration in self._registrations
                   if intent_id in self._intent_ids(registration)]
        if len(matches) != 1 or not isinstance(outcome, self._api.StartOutcome):
            raise RuntimeConfigError("launch receipt is not typed or bound to one registration")
        registration = matches[0]
        intent = self._intent_for_attempt(registration, attempt_id)
        dispatch_id = outcome.dispatch_id
        if not isinstance(dispatch_id, str) or not re.fullmatch(r"^ctx_[A-Za-z0-9]{6,64}$", dispatch_id):
            raise RuntimeConfigError("launch receipt lacks an exact dispatch identity")
        if self.transport.task_dispatch(self.run_id, registration.task_id) != dispatch_id:
            raise RuntimeConfigError("task-scoped Orca readback differs from the launch receipt")
        dispatch = self.transport.show_dispatch(dispatch_id, self.run_id, registration.task_id)
        assignee = self._dispatch_assignee(registration.task_id, dispatch_id)
        registration = self._bind_registration_sender(registration, assignee)
        verdict, _ = self._adapter.placement_verdict(
            registration.placement,
            tuple(sorted(set(dispatch.workspace_ids) | set(outcome.workspace_ids))),
            dispatch.start_options,
        )
        expected_retry = intent.retry_of_dispatch_id
        if verdict != "matched" or dispatch.retry_of != expected_retry:
            raise RuntimeConfigError("launch placement or retry lineage did not authenticate")
        material = {
            "run_id": self.run_id, "task_id": registration.task_id,
            "intent_id": intent_id, "attempt_id": attempt_id, "dispatch_id": dispatch_id,
            "created_at": dispatch.created_at, "status": dispatch.status,
            "worker_state": dispatch.worker_state, "workspace_ids": list(dispatch.workspace_ids),
            "start_options": dict(dispatch.start_options), "contract_fingerprint": registration.contract.fingerprint,
        }
        receipt = "orca-receipt:" + hashlib.sha256(
            json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return self.store.bind_dispatch(
            intent_id, expected_version=intent.version, attempt_id=attempt_id,
            actual_dispatch_id=dispatch_id, authenticated_receipt_ref=receipt,
        )

    def reconcile_launch(self, intent_id: str, registration: Any, attempt_id: str):
        if registration not in self._registrations or intent_id not in self._intent_ids(registration):
            raise RuntimeConfigError("reconciliation request is outside the exact registration")
        intent = self.store.get_intent(intent_id)
        if (intent.task_id != registration.task_id or intent.run_id != self.run_id
                or intent.campaign_id != self.scope.campaign_id or intent.attempt_id != attempt_id
                or intent.state not in {"CLAIMED", "UNKNOWN"}):
            raise RuntimeConfigError("store attempt identity is not current")
        recon = self.transport.reconcile_task(self.run_id, registration.task_id)
        dispatch_id = intent.dispatch_id
        observation = "UNKNOWN"
        proof_type = "AMBIGUOUS_READBACK"
        if recon.verdict == "task_absent":
            observation, proof_type = "TASK_ABSENT", "TASK_LIST_ABSENCE"
        elif recon.verdict == "absent":
            # Absence from task-scoped dispatch readback does not prove that a
            # recovered or delayed launch had no effect. Keep the claim held.
            observation, proof_type = "UNKNOWN", "AMBIGUOUS_READBACK"
        elif recon.verdict == "single" and recon.dispatches:
            found = recon.dispatches[0]
            if intent.retry_of_dispatch_id is not None and dispatch_id is None \
                    and found.dispatch_id == intent.retry_of_dispatch_id:
                # Orca still reports the prior settled failure. This does not
                # prove the retry had no effect, so retain an ambiguous claim.
                observation, proof_type = "UNKNOWN", "AMBIGUOUS_READBACK"
                found = None
            if found is None:
                pass
            else:
                if dispatch_id is not None and found.dispatch_id != dispatch_id:
                    raise RuntimeConfigError("task readback conflicts with the store-bound dispatch")
                if intent.retry_of_dispatch_id is not None and found.retry_of != intent.retry_of_dispatch_id:
                    raise RuntimeConfigError("retry dispatch readback has different prior lineage")
                dispatch_id = found.dispatch_id
                active = self.transport.active_inventory(self.run_id)
                live = [row for row in active if row.get("taskId") == registration.task_id
                        and row.get("dispatchId") == found.dispatch_id and row.get("runId") == self.run_id]
                if (len(live) == 1 and not found.settled and found.worker_state in {"starting", "ready", "running", "live"}):
                    observation, proof_type = "ACTIVE", "POSITIVE_READBACK"
                elif found.settled and found.status == "completed" and found.worker_state == "succeeded":
                    observation, proof_type = "SUCCEEDED", "POSITIVE_READBACK"
                elif not found.settled or found.status == "failed":
                    observation, proof_type = "UNKNOWN", "AMBIGUOUS_READBACK"
                else:
                    raise RuntimeConfigError("unrecognized task dispatch lifecycle remains held")
        record_material = {
            "run_id": self.run_id, "task_id": registration.task_id,
            "intent_id": intent_id, "attempt_id": attempt_id, "dispatch_id": dispatch_id,
            "retry_of_dispatch_id": intent.retry_of_dispatch_id,
            "verdict": recon.verdict, "task_status": recon.task_status,
            "quiescent": recon.quiescent, "needs_intervention": recon.needs_intervention,
            "observation": observation, "contract_fingerprint": registration.contract.fingerprint,
            "dispatches": [
                {"id": row.dispatch_id, "status": row.status, "worker_state": row.worker_state,
                 "retry_of": row.retry_of, "created_at": row.created_at,
                 "workspace_ids": list(row.workspace_ids), "residual_count": len(row.residual_resources)}
                for row in recon.dispatches
            ],
        }
        evidence_ref = "orca-evidence:" + hashlib.sha256(
            json.dumps(record_material, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        proof_ref = "orca-proof:" + hashlib.sha256(
            f"{evidence_ref}\0{proof_type}\0{observation}".encode("utf-8")
        ).hexdigest()
        return self.store.reconcile(
            intent_id, expected_version=intent.version, proof_ref=proof_ref,
            attempt_id=attempt_id, dispatch_id=dispatch_id, attempted_action="START",
            proof_type=proof_type, observation=observation, evidence_ref=evidence_ref,
        )

    def report_messages(self, run_id: str):
        if run_id != self.run_id:
            raise RuntimeConfigError("inbox read names another run")
        rows, _ = self._coordinator_inbox()
        # A coordinator mailbox is bounded and old messages age out. Recover a
        # report only from a dispatch already bound in the local durable ledger;
        # the adapter independently authenticates worker-show identity, assignee,
        # settled failure and quiescence. This never invents a mailbox row.
        retained = []
        reader = getattr(self.transport, "read_retained_worker_failure", None)
        if not callable(reader):
            raise RuntimeConfigError("OrcaTransport needs read_retained_worker_failure(run_id, task_id, dispatch_id)")
        for registration in self._registrations:
            for intent_id in self._intent_ids(registration):
                try:
                    intent = self.store.get_intent(intent_id)
                    events = self.store.events(intent_id)
                except (KeyError, self._api.NotFound):
                    continue
                if (intent.intent_id != intent_id or intent.run_id != self.run_id
                        or intent.task_id != registration.task_id
                        or intent.campaign_id != self.scope.campaign_id
                        or intent.contract_fingerprint != registration.contract.fingerprint):
                    continue
                bound_ids = {
                    event.get("payload", {}).get("dispatch_id")
                    for event in events if event.get("event_type") == "DISPATCH_BOUND"
                }
                for dispatch_id in sorted(value for value in bound_ids if isinstance(value, str)):
                    try:
                        failure = reader(self.run_id, registration.task_id, dispatch_id)
                    except self._adapter.AdapterError:
                        # A malformed/uncertain retained record holds only this
                        # candidate; it is not proof of absence and must not block
                        # independent scoped inbox messages or other registrations.
                        continue
                    if failure is None:
                        continue
                    if (failure.run_id != self.run_id or failure.task_id != registration.task_id
                            or failure.dispatch_id != dispatch_id
                            or not isinstance(failure.reported_by, str)
                            or not failure.reported_by.strip()):
                        continue
                    try:
                        assignee = self._dispatch_assignee(registration.task_id, dispatch_id)
                    except Exception:
                        continue
                    if (failure.reported_by != assignee
                            or (registration.sender_handle is not None
                                and registration.sender_handle != assignee)):
                        continue
                    registration = self._bind_registration_sender(registration, assignee)
                    retained.append(failure)
        return tuple(rows) + tuple(retained)

    def verify_worker_done_wake(self, run_id: str, task_id: str, dispatch_id: str, message_id: str):
        """Authenticate one exact coordinator completion event and settled worker lifecycle.

        This read-only callback check only wakes the normal selector pass. It does not
        consume mail, create a registration, or add evidence to a dependency contract.
        """
        wake_type = getattr(self._api, "VerifiedWorkerDoneWake", None)
        if wake_type is None or run_id != self.run_id:
            return None
        try:
            _text(run_id, "wake run", pattern=re.compile(r"^run_[A-Za-z0-9]{6,64}$"))
            _text(task_id, "wake task", pattern=_TASK)
            _text(dispatch_id, "wake dispatch", pattern=re.compile(r"^ctx_[A-Za-z0-9]{6,64}$"))
            _text(message_id, "wake message", pattern=re.compile(r"^msg_[A-Za-z0-9]{8,64}$"))
            registrations = self.registrations(run_id)
            workers = [row for row in registrations if row.task_id == task_id]
            verifiers = [row for row in self.config["approved_verifiers"]
                         if row["task_id"] == task_id and row["dispatch_id"] == dispatch_id
                         and row["run_id"] == run_id]
            if len(workers) + len(verifiers) != 1:
                return None
            worker_registration = workers[0] if workers else None
            verifier_binding = verifiers[0] if verifiers else None
            task = self._task(run_id, task_id)
            if self.transport.task_dispatch(run_id, task_id) != dispatch_id:
                return None
            dispatch = self.transport.show_dispatch(dispatch_id, run_id, task_id)
            if not dispatch.settled:
                return None
            expected_sender = self._dispatch_assignee(task_id, dispatch_id)
            if worker_registration is not None and worker_registration.sender_handle is not None:
                if worker_registration.sender_handle != expected_sender:
                    return None
            if verifier_binding is not None and verifier_binding["actor_id"] != expected_sender:
                return None
            if worker_registration is not None:
                worker_registration = self._bind_registration_sender(
                    worker_registration, expected_sender,
                )
            if (dispatch.status, dispatch.worker_state) == ("completed", "succeeded"):
                outcome = "succeeded"
                if task.get("status") != "completed":
                    return None
            elif dispatch.retry_proven_failed:
                outcome = "failed"
                if worker_registration is None or task.get("status") != "failed":
                    return None
            else:
                return None
            if verifier_binding is not None:
                if outcome != "succeeded":
                    return None
                for source in self.config["evidence_sources"]:
                    if source["verifier_id"] != task_id:
                        continue
                    pin = next((pin for registration in self.config["registrations"]
                                for pin in registration["contract"]["pins"]
                                if pin["id"] == source["pin_id"]), None)
                    if pin is not None and verifier_binding["actor_id"] == pin.get("producer_actor_id"):
                        return None

            rows, _truncated = self._coordinator_inbox()
            exact_rows = [row for row in rows if row.get("id") == message_id]
            if len(exact_rows) == 1:
                row = exact_rows[0]
                if (row.get("run_id") != run_id or row.get("type") != "worker_done"
                        or not isinstance(row.get("from_handle"), str)
                        or not row.get("from_handle", "").strip()
                        or row.get("from_handle") != expected_sender
                        or row.get("to_handle") != f"run:{run_id}"):
                    return None
                raw_payload = row.get("payload")
                if not isinstance(raw_payload, str) or len(raw_payload.encode("utf-8")) > 16 * 1024:
                    return None
                try:
                    payload = _decode_local_document(raw_payload.encode("utf-8"))
                except (RuntimeConfigError, UnicodeError):
                    return None
                if (not isinstance(payload, dict)
                        or not {"taskId", "dispatchId", "outcome"} <= set(payload)
                        or set(payload) - {"taskId", "dispatchId", "outcome", "reportPath",
                                           "workerSettings", "filesModified"}
                        or payload.get("taskId") != task_id
                        or payload.get("dispatchId") != dispatch_id
                        or payload.get("outcome") != outcome):
                    return None
                if "reportPath" in payload and (not isinstance(payload["reportPath"], str)
                                                 or len(payload["reportPath"]) > 512):
                    return None
                if "workerSettings" in payload and not isinstance(payload["workerSettings"], dict):
                    return None
                if "filesModified" in payload and (
                        not isinstance(payload["filesModified"], list)
                        or len(payload["filesModified"]) > 1000
                        or any(not isinstance(value, str) or not value or len(value) > 512
                               for value in payload["filesModified"])):
                    return None
                source_material = {
                    "run_id": run_id, "task_id": task_id, "dispatch_id": dispatch_id,
                    "message_id": message_id, "sender": expected_sender,
                    "destination": f"run:{run_id}", "outcome": outcome,
                    "dispatch_status": dispatch.status, "worker_state": dispatch.worker_state,
                    "created_at": dispatch.created_at,
                }
                reference = "orca-worker-done:" + _config_fingerprint(source_material)
                return wake_type(run_id, task_id, dispatch_id, message_id, outcome, reference)
            if exact_rows:
                return None
            if worker_registration is not None and outcome == "failed":
                reader = getattr(self.transport, "read_retained_worker_failure", None)
                if callable(reader):
                    failure = reader(run_id, task_id, dispatch_id)
                    if (failure is not None and failure.run_id == run_id
                            and failure.task_id == task_id and failure.dispatch_id == dispatch_id
                            and failure.message_id == message_id
                            and isinstance(failure.reported_by, str)
                            and bool(failure.reported_by.strip())
                            and failure.reported_by == expected_sender):
                        source_material = {
                            "run_id": run_id, "task_id": task_id, "dispatch_id": dispatch_id,
                            "message_id": message_id, "reported_by": failure.reported_by,
                            "report_path": failure.report_path, "completed_at": failure.completed_at,
                            "outcome": "failed", "dispatch_status": dispatch.status,
                            "worker_state": dispatch.worker_state, "created_at": dispatch.created_at,
                        }
                        reference = "orca-worker-done:" + _config_fingerprint(source_material)
                        return wake_type(run_id, task_id, dispatch_id, message_id, "failed", reference)
        except (self._adapter.AdapterError, RuntimeConfigError, OSError, ValueError, TypeError, KeyError):
            return None
        return None

    def _coordinator_inbox(self):
        """Read only the current coordinator mailbox through a narrow adapter seam.

        The worker-wide ``read_inbox(run_id, ...)`` view is deliberately not a
        fallback: it can saturate on unrelated workers and cannot establish
        absence of an exact coordinator message.
        """
        reader = getattr(self.transport, "read_coordinator_inbox", None)
        if not callable(reader):
            raise RuntimeConfigError(
                "OrcaTransport needs read_coordinator_inbox(run_id, limit) backed by --terminal run:<run_id>"
            )
        snapshot = reader(self.run_id, MAX_COORDINATOR_INBOX_ROWS)
        snapshot_type = getattr(self._adapter, "CoordinatorInbox", None)
        if snapshot_type is None or not isinstance(snapshot, snapshot_type):
            raise RuntimeConfigError("coordinator mailbox response is malformed or unbounded")
        rows, truncated = snapshot.rows, snapshot.truncated
        if not isinstance(truncated, bool) or not isinstance(rows, tuple) or len(rows) > MAX_COORDINATOR_INBOX_ROWS:
            raise RuntimeConfigError("coordinator mailbox response is malformed or unbounded")
        if any(not isinstance(row, Mapping) for row in rows):
            raise RuntimeConfigError("coordinator mailbox contains a malformed row")
        return rows, truncated

    def delivery_context(self, run_id: str, registrations: tuple[Any, ...], message: Any):
        retained_type = getattr(self._adapter, "RetainedWorkerFailure", None)
        if retained_type is not None and isinstance(message, retained_type):
            return self._retained_delivery_context(run_id, registrations, message)
        if run_id != self.run_id or not isinstance(message, Mapping):
            return None
        if message.get("run_id") != run_id or message.get("to_handle") != f"run:{run_id}":
            return None
        for registration in registrations:
            message_sender = message.get("from_handle")
            if (not isinstance(registration.sender_handle, str)
                    or not registration.sender_handle.strip()
                    or not isinstance(message_sender, str) or not message_sender.strip()
                    or message_sender != registration.sender_handle):
                continue
            for intent_id in self._intent_ids(registration):
                try:
                    intent = self.store.get_intent(intent_id)
                except (KeyError, self._api.NotFound):
                    continue
                if (intent.task_id != registration.task_id or intent.run_id != run_id
                        or intent.campaign_id != self.scope.campaign_id
                        or intent.state not in {"CLAIMED", "DISPATCHED", "UNKNOWN"}
                        or not intent.attempt_id or not intent.dispatch_id):
                    continue
                if self.transport.task_dispatch(run_id, registration.task_id) != intent.dispatch_id:
                    continue
                dispatch = self.transport.show_dispatch(intent.dispatch_id, run_id, registration.task_id)
                if self._dispatch_assignee(registration.task_id, intent.dispatch_id) != message_sender:
                    continue
                verdict, _ = self._adapter.placement_verdict(
                    registration.placement, dispatch.workspace_ids, dispatch.start_options,
                )
                if verdict != "matched" or dispatch.retry_of != intent.retry_of_dispatch_id:
                    continue
                root = self._workspace_root(
                    registration.placement.workspace_id
                    if registration.placement.kind == "existing"
                    else (dispatch.workspace_ids[0] if dispatch.workspace_ids else ""),
                )
                expected = self._api.Expected(
                    run_id, registration.task_id, intent.dispatch_id,
                    registration.sender_handle, f"run:{run_id}",
                    frozenset(pin.id for pin in registration.contract.pins),
                )
                return self._api.DeliveryContext(
                    registration, expected, root, intent_id, intent.attempt_id,
                )
        return None

    def _retained_delivery_context(self, run_id: str, registrations: tuple[Any, ...], message: Any):
        """Bind an aged-out report to exact durable and fresh failed-dispatch evidence."""
        if run_id != self.run_id or message.run_id != self.run_id or not message.report_path:
            return None
        if (not isinstance(message.reported_by, str) or not message.reported_by.strip()
                or not re.fullmatch(r"^[A-Za-z0-9_:.-]{1,128}$", message.reported_by)):
            return None
        reader = getattr(self.transport, "read_retained_worker_failure", None)
        if not callable(reader):
            raise RuntimeConfigError("OrcaTransport needs read_retained_worker_failure(run_id, task_id, dispatch_id)")
        for registration in registrations:
            if registration not in self._registrations or registration.task_id != message.task_id:
                continue
            try:
                fresh = reader(self.run_id, registration.task_id, message.dispatch_id)
            except self._adapter.AdapterError:
                continue
            if fresh != message:
                continue
            try:
                if self._dispatch_assignee(registration.task_id, message.dispatch_id) != message.reported_by:
                    continue
                if (registration.sender_handle is not None
                        and registration.sender_handle != message.reported_by):
                    continue
                registration = self._bind_registration_sender(registration, message.reported_by)
            except Exception:
                continue
            for intent_id in self._intent_ids(registration):
                try:
                    intent = self.store.get_intent(intent_id)
                except (KeyError, self._api.NotFound):
                    continue
                if intent.state == "CLAIMED" and intent.dispatch_id == message.dispatch_id:
                    expected_intent = None
                elif intent.state == "CLAIMED" and intent.retry_of_dispatch_id == message.dispatch_id:
                    expected_intent = intent
                elif intent.state in {"FAILED", "DISPATCHED"} and intent.dispatch_id == message.dispatch_id:
                    expected_intent = None
                else:
                    continue
                try:
                    prior = self._settled_failure_readback(
                        registration, message.dispatch_id, expected_intent=expected_intent,
                    )
                except self._adapter.AdapterError:
                    continue
                if prior is None:
                    continue
                if expected_intent is None and intent.dispatch_id != message.dispatch_id:
                    continue
                if expected_intent is not None and intent.retry_of_dispatch_id != message.dispatch_id:
                    continue
                dispatch = prior[1]
                workspace_ids = dispatch.workspace_ids
                if not workspace_ids:
                    continue
                workspace_id = workspace_ids[0]
                if not workspace_id.startswith("id:"):
                    workspace_id = f"id:{workspace_id}"
                verdict, _ = self._adapter.placement_verdict(
                    registration.placement, dispatch.workspace_ids, dispatch.start_options,
                )
                if verdict != "matched":
                    continue
                root = self._workspace_root(workspace_id)
                expected = self._api.Expected(
                    self.run_id, registration.task_id, message.dispatch_id,
                    registration.sender_handle, f"run:{self.run_id}",
                    frozenset(pin.id for pin in registration.contract.pins),
                )
                return self._api.DeliveryContext(
                    registration, expected, root, intent_id, intent.attempt_id,
                )
        return None


@dataclass(frozen=True)
class StatusInputs:
    """Scoped, read-only inputs for an admission status projection."""

    store: Any
    run_id: str
    scope: Any
    registrations: tuple[Any, ...]
    remediation_rules: tuple[Any, ...]


def _typed_config_inputs(config: Mapping[str, Any]):
    from tools.verification import dependency_admission_controller as api

    normalized = _validate_config(dict(config))
    scope = api.ScopeIdentity(
        project_id=normalized["repo_id"], run_id=normalized["run_id"],
        campaign_id=normalized["campaign_id"],
    )
    campaign_fingerprint = _config_fingerprint(normalized)
    registrations = []
    for row in normalized["registrations"]:
        contract, placement, settings = _typed_plan_registration_fields(row, scope)
        registrations.append(api.Registration(
            issue_number=row["issue_number"], task_id=row["task_id"], actor_id=row["actor_id"],
            sender_handle=row["sender_handle"], contract=contract,
            campaign_fingerprint=campaign_fingerprint, launch_settings=settings,
            placement=placement, retry_limit=row["retry_limit"],
        ))
    rule_fields = getattr(api.RemediationRule, "__dataclass_fields__", {})
    if any("approved_plan_id" in row for row in normalized["remediation_rules"]) \
            and "approved_plan_id" not in rule_fields:
        raise RuntimeConfigError("controller runtime API does not yet support approved remediation plans")
    rules = tuple(api.RemediationRule(**row) for row in normalized["remediation_rules"])
    return normalized, api, scope, tuple(registrations), rules


def _create_transport(*, coordinator_handle: str, coordinator_workspace_ids: tuple[str, ...], runner=None):
    from tools.verification.dependency_admission_orca import OrcaTransport
    return OrcaTransport(coordinator_handle=coordinator_handle,
                         coordinator_workspace_ids=coordinator_workspace_ids, runner=runner)


def _construct_runtime(config: Mapping[str, Any], database_path: Path, *, runner=None,
                       repository_root: Path | None = None):
    """Build fixed local services; tests inject only isolated storage/runner/root."""
    normalized, api, scope, registrations, _ = _typed_config_inputs(config)
    from tools.verification import dependency_admission_orca as adapter
    from tools.verification.dependency_admission_store import DependencyAdmissionStore

    repo = _verify_mjobs_checkout(repository_root or Path(__file__).resolve().parents[2])
    transport = _create_transport(
        coordinator_handle=normalized["coordinator_handle"],
        coordinator_workspace_ids=(f"id:{repo}",), runner=runner,
    )
    store = DependencyAdmissionStore(database_path)
    return _FirstPartyCampaignRuntime(
        config=normalized, api=api, adapter=adapter, store=store, transport=transport,
        scope=scope, repository_root=repo, registrations=registrations,
    )


def load_status_inputs() -> StatusInputs:
    """Load strict scoped status inputs and an existing read-only ledger only."""
    config_path = _default_config_path()
    config = _read_config(config_path)
    normalized, _, scope, registrations, rules = _typed_config_inputs(config)
    from tools.verification.dependency_admission_store import DependencyAdmissionStore
    try:
        store = DependencyAdmissionStore.open_read_only(
            config_path.parent / DATABASE_FILENAME,
        )
    except Exception as exc:
        raise RuntimeConfigError("read-only admission ledger is unavailable") from exc
    del normalized
    return StatusInputs(
        store=store,
        run_id=config["run_id"], scope=scope,
        registrations=registrations, remediation_rules=rules,
    )


def load_runtime():
    """Load fixed, first-party services from the user's versioned local config.

    No import path, executable, database path, or config path is configurable
    through the production interface. The local store is file-backed beside
    the config; _construct_runtime is the isolated unit-test seam.
    """
    config_path = _default_config_path()
    config = _read_config(config_path)
    return _construct_runtime(config, config_path.parent / DATABASE_FILENAME)
