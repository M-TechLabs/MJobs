"""Read-only MJ-REQ-294 deliverable map check; never acceptance or merge authority.

The reviewed manifest maps each numbered deliverable to canonical requirements,
source paths, tests, known open gaps and owning issues. Dispositions are derived
from the canonical capability matrix on every run. A deliverable is PASS only
when every mapped requirement is PASS with a tracked evidence file, at least one
test is mapped and no open gap is recorded. Every non-PASS deliverable names its
owning issues, and every non-PASS requirement must be mapped or excluded with a
reason. Tests and evidence are located, not executed or read.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = "planning/acceptance/MJ-REQ-294-deliverables.json"
MATRIX = "planning/CAPABILITY_MATRIX.json"
SPEC = "docs/spec/source/MJobs_Startup_Prompt.original.md"
UMBRELLA = "MJ-REQ-294"
RESULTS = ("PASS", "PARTIAL", "NOT_RUN")
FIELDS = {"number", "title", "requirements", "paths", "tests", "open_gaps",
          "owning_issues"}


def required_titles(spec: str) -> list[str]:
    """Return the numbered deliverable names from the authoritative spec section."""
    section = re.search(r"^# 294\. .*?(?=^# 295\. )", spec, re.MULTILINE | re.DOTALL)
    if section is None:
        raise ValueError("Deliverable section is missing from the specification")
    rows = re.findall(r"^(\d+)\.[ \t]+(.+?)[ \t]*$", section.group(0), re.MULTILINE)
    if not rows or [int(number) for number, _ in rows] != list(range(1, len(rows) + 1)):
        raise ValueError("Specification deliverables are not sequentially numbered")
    return [title.rstrip(".") for _, title in rows]


def _strings(value: object) -> bool:
    return (isinstance(value, list) and all(isinstance(item, str) and item for item in value)
            and len(value) == len(set(value)))


def _issues(value: object) -> bool:
    return (isinstance(value, list)
            and all(isinstance(item, int) and not isinstance(item, bool) and item > 0
                    for item in value)
            and len(value) == len(set(value)))


def _inside(root: Path, relative: str) -> Path | None:
    path = Path(relative)
    if path.is_absolute() or path.drive or ".." in path.parts or not path.parts:
        return None
    return root / path


def _has_evidence(root: Path, row: dict) -> bool:
    for entry in row.get("evidence") or []:
        if isinstance(entry, str) and entry and not any(char.isspace() for char in entry):
            target = _inside(root, entry)
            if target is not None and target.is_file():
                return True
    return False


def assess(root: Path, manifest: dict, titles: list[str], matrix: dict) -> dict:
    """Validate the manifest and derive each deliverable's disposition."""
    if (not isinstance(manifest, dict) or manifest.get("schema_version") != 1
            or manifest.get("requirement") != UMBRELLA or manifest.get("issue") != 295
            or not isinstance(manifest.get("deliverables"), list)):
        raise ValueError("Invalid deliverable manifest identity")
    excluded = manifest.get("excluded_requirements")
    if not isinstance(excluded, dict):
        raise ValueError("excluded_requirements must map requirement IDs to reasons")
    results = {}
    evidenced = set()
    for row in matrix["requirements"]:
        if row["result"] not in RESULTS:
            raise ValueError(f"Unknown canonical result for {row['requirement_id']}")
        results[row["requirement_id"]] = row["result"]
        if _has_evidence(root, row):
            evidenced.add(row["requirement_id"])
    rows = manifest["deliverables"]
    if len(rows) != len(titles):
        raise ValueError(f"Expected {len(titles)} deliverables, found {len(rows)}")

    errors: list[str] = []
    deliverables = []
    mapped: set[str] = set()
    for number, (title, row) in enumerate(zip(titles, rows), start=1):
        label = f"deliverable {number}"
        if not isinstance(row, dict) or set(row) != FIELDS:
            errors.append(f"{label}: fields must be exactly {', '.join(sorted(FIELDS))}")
            continue
        if row["number"] != number or row["title"] != title:
            errors.append(f"{label}: number or title differs from the specification")
        requirements, paths, tests = row["requirements"], row["paths"], row["tests"]
        gaps, owning_issues = row["open_gaps"], row["owning_issues"]
        if not (_strings(requirements) and requirements and _strings(paths) and paths
                and _strings(tests) and _strings(gaps) and _issues(owning_issues)):
            errors.append(f"{label}: requirements, paths, tests and open_gaps "
                          "must be unique strings and owning_issues positive integers")
            continue
        mapped.update(requirements)
        unknown = [item for item in requirements if item not in results or item == UMBRELLA]
        errors.extend(f"{label}: unusable requirement {item}" for item in unknown)
        for item in paths:
            target = _inside(root, item)
            if target is None or not target.exists():
                errors.append(f"{label}: missing path {item}")
        for item in tests:
            target = _inside(root, item)
            if (target is None or not item.startswith("tests/") or not item.endswith(".py")
                    or not target.is_file()):
                errors.append(f"{label}: missing test {item}")
        if unknown:
            continue
        unproven = [item for item in requirements
                    if results[item] == "PASS" and item not in evidenced]
        if not gaps:
            if not tests:
                errors.append(f"{label}: no test is mapped and no open gap is recorded")
            errors.extend(f"{label}: {item} is PASS without an evidence file"
                          for item in unproven)
        blocking = [f"{item}:{results[item]}" for item in requirements
                    if results[item] != "PASS"]
        blocking += [f"{item}:NO_EVIDENCE" for item in unproven]
        if not blocking and tests and not gaps:
            disposition = "PASS"
        elif all(results[item] == "NOT_RUN" for item in requirements):
            disposition = "NOT_RUN"
        else:
            disposition = "PARTIAL"
        if disposition == "PASS" and owning_issues:
            errors.append(f"{label}: PASS must not name owning issues")
        if disposition != "PASS" and not owning_issues:
            errors.append(f"{label}: non-PASS must name at least one owning issue")
        deliverables.append({
            "number": number, "title": title, "disposition": disposition,
            "blocking": blocking, "open_gaps": gaps, "has_tests": bool(tests),
            "owning_issues": owning_issues,
        })
    for item, reason in excluded.items():
        if item not in results or item in mapped or not (isinstance(reason, str) and reason.strip()):
            errors.append(f"excluded {item}: must be an unmapped requirement with a reason")
    errors.extend(f"{item}: {result} but neither mapped nor excluded"
                  for item, result in results.items()
                  if result != "PASS" and item != UMBRELLA
                  and item not in mapped and item not in excluded)
    counts = Counter(item["disposition"] for item in deliverables)
    return {
        "requirement": UMBRELLA,
        "valid": not errors,
        "errors": errors,
        "complete": not errors and counts["PASS"] == len(titles),
        "tests_executed": False,
        "counts": {result: counts[result] for result in RESULTS},
        "without_tests": [item["number"] for item in deliverables if not item["has_tests"]],
        "deliverables": deliverables,
    }


def load(root: Path) -> dict:
    def read_json(relative: str) -> dict:
        return json.loads((root / relative).read_text(encoding="utf-8"))

    titles = required_titles((root / SPEC).read_text(encoding="utf-8"))
    return assess(root, read_json(MANIFEST), titles, read_json(MATRIX))


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    parser.add_argument("--require-complete", action="store_true",
                        help="exit 2 unless every deliverable is PASS")
    args = parser.parse_args(argv)
    try:
        report = load(root)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"MJ-REQ-294 deliverables: INVALID ({error})")
        return 1
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        counts = ", ".join(f"{key}={value}" for key, value in report["counts"].items())
        print(f"MJ-REQ-294 deliverables: {counts} (tests not executed)")
        for item in report["deliverables"]:
            if item["disposition"] != "PASS":
                owners = ", ".join(f"#{number}" for number in item["owning_issues"])
                print(f"  {item['number']:>2} {item['disposition']:<7} {item['title']}: "
                      f"{', '.join(item['blocking'] + item['open_gaps'])} "
                      f"(owning issues: {owners})")
        for error in report["errors"]:
            print(f"ERROR {error}")
    if not report["valid"]:
        return 1
    return 2 if args.require_complete and not report["complete"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
