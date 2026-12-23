"""Read-only MJ-REQ-293 close-last preflight; never acceptance or merge authority.

An explicit campaign plan is compared with the reviewed repository scope. GitHub
reads fetch every scoped issue, including closed issues, rather than assuming
that absence from a capped open-issue list means closed. Offline replay is
always labelled and cannot establish current provider state.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "M-TechLabs/MJobs"
SCOPE = "planning/acceptance/MJ-REQ-293-scope.json"
INDEX = "planning/REQUIREMENT_INDEX.json"
ROW = re.compile(r"^\|\s*(?:\d+\s*\|\s*)?#([1-9][0-9]*)\s+", re.MULTILINE)


def plan_issues(text: str) -> list[int]:
    numbers = [int(value) for value in ROW.findall(text)]
    if not numbers or len(numbers) != len(set(numbers)) or 294 not in numbers:
        raise ValueError("Plan has missing or duplicate issue rows")
    return sorted(numbers)


def validate_scope(scope: dict) -> list[int]:
    if (not isinstance(scope, dict) or scope.get("schema_version") != 1 or scope.get("repository") != REPOSITORY
            or scope.get("umbrella_issue") != 294):
        raise ValueError("Invalid scope identity")
    numbers = scope.get("issues")
    if (not isinstance(numbers, list) or not numbers
            or any(type(n) is not int or n <= 0 for n in numbers)
            or numbers != sorted(set(numbers)) or 294 not in numbers):
        raise ValueError("Invalid scoped issues")
    return numbers


def assess(scope: dict, plan: str, issues: list[dict], index: dict) -> dict:
    numbers = validate_scope(scope)
    planned = plan_issues(plan)
    if planned != numbers:
        raise ValueError("SCOPE_MISMATCH: plan and reviewed manifest differ")
    if not isinstance(issues, list):
        raise ValueError("Issue inventory must be a list")
    by_number = {}
    for row in issues:
        if not isinstance(row, dict):
            raise ValueError("Invalid issue record")
        number = row.get("number")
        if type(number) is not int or number not in numbers or number in by_number:
            raise ValueError("Unexpected or duplicate issue")
        if row.get("state") not in ("OPEN", "CLOSED"):
            raise ValueError("Invalid issue state")
        if row.get("state") == "CLOSED" and row.get("stateReason") not in (
                "COMPLETED", "NOT_PLANNED", "DUPLICATE"):
            raise ValueError("Missing or invalid closure reason")
        by_number[number] = row
    if set(by_number) != set(numbers):
        raise ValueError("Incomplete issue inventory; missing does not mean closed")
    blockers = []
    for number, row in sorted(by_number.items()):
        if number == 294:
            continue
        if row["state"] == "OPEN":
            blockers.append({"issue": number, "reason": "OPEN_PREREQUISITE"})
        elif row["stateReason"] != "COMPLETED":
            blockers.append({"issue": number, "reason": "OWNER_DISPOSITION_REVIEW_REQUIRED"})
    seen = set()
    if not isinstance(index, dict) or not isinstance(index.get("requirements"), list):
        raise ValueError("Invalid requirement index")
    for row in index["requirements"]:
        if not isinstance(row, dict) or type(row.get("issue")) is not int:
            raise ValueError("Invalid requirement row")
        number = row["issue"]
        if number not in numbers:
            continue
        if number in seen:
            raise ValueError("Duplicate requirement issue mapping")
        seen.add(number)
        if row["status"] != "PASS":
            blockers.append({"issue": number, "requirement": row["id"],
                             "reason": "RECORDED_ACCEPTANCE_NOT_PASS",
                             "status": row["status"]})
    # Freeze the requirement identities as well as issue numbers: deleting a
    # row from the derived index must not silently remove its acceptance gate.
    expected = scope.get("requirements")
    actual = {str(row["issue"]): row["id"] for row in index["requirements"]
              if row["issue"] in numbers}
    if not isinstance(expected, dict) or actual != expected or actual.get("294") != "MJ-REQ-293":
        raise ValueError("REQUIREMENT_MAPPING_MISMATCH")
    if by_number[294]["state"] != "OPEN":
        blockers.append({"issue": 294, "reason": "UMBRELLA_ALREADY_CLOSED_RECONCILE"})
    return {"schema_version": 1, "requirement": "MJ-REQ-293",
            "tracked_issues": len(numbers),
            "open_prerequisites": [n for n in numbers if n != 294 and by_number[n]["state"] == "OPEN"],
            "blockers": blockers,
            "result": "BLOCKED" if blockers else "PREREQUISITES_CLEAR_REVIEW_REQUIRED",
            "acceptance_proof": "NOT_EVALUATED",
            "closure_authorized": False,
            "limitations": "Recorded PASS and closed issues are not evidence proof; exact-source acceptance, owner dispositions, independent review, CI and publication gates require separate review."}


def github_issues(numbers: list[int]) -> list[dict]:
    result = []
    for offset in range(0, len(numbers), 30):
        batch = numbers[offset:offset + 30]
        fields = " ".join(f"i{n}:issue(number:{n}){{number state stateReason}}" for n in batch)
        query = 'query{repository(owner:"M-TechLabs",name:"MJobs"){' + fields + '}}'
        completed = subprocess.run(["gh", "api", "graphql", "-f", "query=" + query],
                                   capture_output=True, text=True, check=True, timeout=30)
        payload = json.loads(completed.stdout)
        if payload.get("errors"):
            raise ValueError("GitHub returned GraphQL errors")
        rows = payload["data"]["repository"]
        if set(rows) != {f"i{n}" for n in batch}:
            raise ValueError("Incomplete GitHub response")
        result.extend(rows[f"i{n}"] for n in batch)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, type=Path, help="Read-only authoritative campaign plan")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--github", action="store_true")
    source.add_argument("--issues-json", type=Path, help="Offline list of every scoped issue and closure reason")
    args = parser.parse_args()
    try:
        started = datetime.now(timezone.utc).isoformat()
        inputs = {SCOPE: (ROOT / SCOPE).read_bytes(), INDEX: (ROOT / INDEX).read_bytes(),
                  "campaign_plan": args.plan.read_bytes(),
                  "tools/verification/dod_close_last.py": Path(__file__).read_bytes()}
        revision = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True, timeout=10).stdout.strip()
        scope = json.loads(inputs[SCOPE])
        numbers = validate_scope(scope)
        plan = inputs["campaign_plan"].decode("utf-8-sig")
        if plan_issues(plan) != numbers:
            raise ValueError("SCOPE_MISMATCH: plan and reviewed manifest differ")
        issues = github_issues(numbers) if args.github else json.loads(args.issues_json.read_text(encoding="utf-8-sig"))
        report = assess(scope, plan, issues, json.loads(inputs[INDEX]))
        report.update({"source_revision": revision,
                       "provider_mode": "LIVE_READ" if args.github else "OFFLINE_REPLAY",
                       "started_at": started, "finished_at": datetime.now(timezone.utc).isoformat(),
                       "input_sha256": {key: hashlib.sha256(value).hexdigest() for key, value in inputs.items()},
                       "issues": issues})
        print(json.dumps(report, indent=2))
        return 1 if report["blockers"] else 0
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"result": "BLOCKED_INPUT", "error_type": type(exc).__name__,
                          "detail": str(exc) if isinstance(exc, ValueError) else "Input could not be read or validated",
                          "closure_authorized": False}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
