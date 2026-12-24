"""Read-only MJ-REQ-294 deliverable map check; never acceptance or merge authority.

The reviewed manifest maps each numbered deliverable to canonical requirements,
source paths and tests. Dispositions are derived from the canonical capability
matrix on every run, so the map cannot carry its own stale status. Tests are
located, not executed.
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
FIELDS = {"number", "title", "requirements", "paths", "tests"}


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


def _inside(root: Path, relative: str) -> Path | None:
    path = Path(relative)
    if path.is_absolute() or path.drive or ".." in path.parts or not path.parts:
        return None
    return root / path


def assess(root: Path, manifest: dict, titles: list[str], matrix: dict) -> dict:
    """Validate the manifest and derive each deliverable's disposition."""
    if (not isinstance(manifest, dict) or manifest.get("schema_version") != 1
            or manifest.get("requirement") != UMBRELLA or manifest.get("issue") != 295
            or not isinstance(manifest.get("deliverables"), list)):
        raise ValueError("Invalid deliverable manifest identity")
    results = {}
    for row in matrix["requirements"]:
        if row["result"] not in RESULTS:
            raise ValueError(f"Unknown canonical result for {row['requirement_id']}")
        results[row["requirement_id"]] = row["result"]
    rows = manifest["deliverables"]
    if len(rows) != len(titles):
        raise ValueError(f"Expected {len(titles)} deliverables, found {len(rows)}")

    errors: list[str] = []
    deliverables = []
    for number, (title, row) in enumerate(zip(titles, rows), start=1):
        label = f"deliverable {number}"
        if not isinstance(row, dict) or set(row) != FIELDS:
            errors.append(f"{label}: fields must be exactly {', '.join(sorted(FIELDS))}")
            continue
        if row["number"] != number or row["title"] != title:
            errors.append(f"{label}: number or title differs from the specification")
        requirements, paths, tests = row["requirements"], row["paths"], row["tests"]
        if not (_strings(requirements) and requirements and _strings(paths) and paths
                and _strings(tests)):
            errors.append(f"{label}: requirements, paths and tests must be unique strings")
            continue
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
        found = {results[item] for item in requirements}
        disposition = found.pop() if len(found) == 1 else "PARTIAL"
        deliverables.append({
            "number": number, "title": title, "disposition": disposition,
            "blocking": [f"{item}:{results[item]}" for item in requirements
                         if results[item] != "PASS"],
            "has_tests": bool(tests),
        })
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
                        help="exit 2 unless every deliverable's requirements are PASS")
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
        print(f"MJ-REQ-294 deliverables: {counts} (canonical results; tests not executed)")
        for item in report["deliverables"]:
            if item["blocking"]:
                print(f"  {item['number']:>2} {item['disposition']:<7} {item['title']}: "
                      f"{', '.join(item['blocking'])}")
        for error in report["errors"]:
            print(f"ERROR {error}")
    if not report["valid"]:
        return 1
    return 2 if args.require_complete and not report["complete"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
