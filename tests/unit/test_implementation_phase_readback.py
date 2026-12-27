"""Normal-caller tests for the read-only MJ-REQ-290 phase readback."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
LEDGER_REL = Path("planning/acceptance/MJ-REQ-290-phase-readback.json")
SPEC_REL = Path("docs/spec/areas/delivery_control.md")
EVIDENCE_DOC = "docs/evidence/2026-12-27-mj-req-290-implementation-phase-readback.md"

SPEC_TEXT = """# 290. IMPLEMENTATION PHASES

Use the following checklist.

## PHASE A — SAFE BASELINE

Inspect:

```text
alpha
beta
```

## PHASE B — DO THE THING

Continue:

```text
gamma | pipe
```

# 291. TEST MATRIX
"""


def base_ledger() -> dict:
    return {
        "schema_version": 1,
        "requirement_id": "MJ-REQ-290",
        "issue": 291,
        "claim_scope": "IMPLEMENTATION_PHASE_READBACK_NOT_CANONICAL_ACCEPTANCE",
        "recorded_at_utc": "2026-12-27T00:00:00Z",
        "tested_source_commit": "b" * 40,
        "tested_source_tree": "c" * 40,
        "specification": "docs/spec/areas/delivery_control.md",
        "environment": {
            "checked_at_utc": "2026-12-27T00:00:00Z",
            "free_physical_gib": 12.5,
            "committed_percent": 50.0,
            "os": "test-host",
        },
        "open_dependencies": [{
            "issue": 172,
            "requirement": "MJ-REQ-171",
            "state": "OPEN",
            "affects": ["phase B"],
        }],
        "executed_checks": [{
            "command": "python -m tests.fixture",
            "result": "PASS",
        }],
        "phases": [
            {
                "letter": "A",
                "title": "SAFE BASELINE",
                "items": [
                    {
                        "criterion": "alpha",
                        "status": "PASS",
                        "verification": "LOCAL_EXECUTED",
                        "evidence": ["src/ok.py"],
                    },
                    {
                        "criterion": "beta",
                        "status": "PARTIAL",
                        "verification": "RECORDED_EVIDENCE",
                        "evidence": ["dir/child.txt"],
                        "gap": "recorded evidence only",
                    },
                ],
            },
            {
                "letter": "B",
                "title": "DO THE THING",
                "items": [
                    {
                        "criterion": "gamma | pipe",
                        "status": "BLOCKED",
                        "verification": "SOURCE_PRESENT",
                        "evidence": ["src/ok.py"],
                        "gap": "blocked by the open dependency",
                        "blocked_by": [172],
                    },
                ],
            },
        ],
    }


class PhaseReadbackCliTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / SPEC_REL).parent.mkdir(parents=True)
        (self.root / SPEC_REL).write_text(SPEC_TEXT, encoding="utf-8")
        (self.root / "src").mkdir()
        (self.root / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
        (self.root / "dir").mkdir()
        (self.root / "dir" / "child.txt").write_text("child\n", encoding="utf-8")
        (self.root / "empty.txt").write_text("", encoding="utf-8")
        (self.root / "emptydir").mkdir()
        self.write_ledger(base_ledger())

    def write_ledger(self, ledger: object) -> None:
        path = self.root / LEDGER_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(ledger, str):
            path.write_text(ledger, encoding="utf-8")
        else:
            path.write_text(json.dumps(ledger, indent=2), encoding="utf-8")

    def run_cli(self, *args: str, root: Path | None = None):
        command = [sys.executable, "-m", "tools.verification.implementation_phase_readback"]
        if root is not None:
            command.extend(["--root", str(root)])
        command.extend(args)
        return subprocess.run(
            command,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )

    def snapshot(self) -> dict[str, str]:
        return {
            path.relative_to(self.root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def test_valid_fixture_passes_check_and_is_read_only(self) -> None:
        before = self.snapshot()
        result = self.run_cli("--check", root=self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "Phase readback validation: PASS (2 phases, 3 criteria; "
            "PASS=1 PARTIAL=1 NOT_RUN=0 BLOCKED=1)",
            result.stdout,
        )
        self.assertEqual(self.snapshot(), before)

    def test_json_output_is_deterministic_and_derives_dispositions(self) -> None:
        first = self.run_cli("--format", "json", root=self.root)
        second = self.run_cli("--format", "json", root=self.root)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        report = json.loads(first.stdout)
        self.assertTrue(report["valid"])
        self.assertFalse(report["complete"])
        self.assertEqual(report["summary"]["phase_count"], 2)
        self.assertEqual(report["summary"]["criterion_count"], 3)
        self.assertEqual(
            report["summary"]["counts"],
            {"PASS": 1, "PARTIAL": 1, "NOT_RUN": 0, "BLOCKED": 1},
        )
        self.assertEqual(report["phases"][0]["disposition"], "PARTIAL")
        self.assertEqual(report["phases"][1]["disposition"], "BLOCKED")
        self.assertEqual(report["phases"][1]["items"][0]["blocked_by"], [172])

    def test_markdown_output_escapes_pipes_and_lists_evidence(self) -> None:
        result = self.run_cli("--format", "markdown", root=self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith("# MJ-REQ-290 (#291) implementation phase readback\n"))
        self.assertIn("gamma \\| pipe", result.stdout)
        self.assertIn("### Phase A - SAFE BASELINE (PARTIAL)", result.stdout)
        self.assertIn("blocked_by: #172", result.stdout)
        self.assertIn("recorded evidence only", result.stdout)
        self.assertNotIn("\r", result.stdout)

    def test_require_complete_exits_two_until_every_criterion_passes(self) -> None:
        incomplete = self.run_cli("--check", "--require-complete", root=self.root)
        self.assertEqual(incomplete.returncode, 2, incomplete.stdout + incomplete.stderr)
        self.assertIn("Phase readback incomplete", incomplete.stdout)
        ledger = base_ledger()
        for item in ledger["phases"][0]["items"][1:]:
            item.pop("gap", None)
            item.pop("blocked_by", None)
        ledger["phases"][0]["items"][1].update(
            status="PASS", verification="LOCAL_EXECUTED", evidence=["src/ok.py"]
        )
        ledger["phases"][1]["items"][0].update(
            status="PASS", verification="LOCAL_EXECUTED", evidence=["src/ok.py"]
        )
        ledger["phases"][1]["items"][0].pop("gap", None)
        ledger["phases"][1]["items"][0].pop("blocked_by", None)
        self.write_ledger(ledger)
        complete = self.run_cli("--check", "--require-complete", root=self.root)
        self.assertEqual(complete.returncode, 0, complete.stdout + complete.stderr)
        report = json.loads(self.run_cli("--format", "json", root=self.root).stdout)
        self.assertTrue(report["complete"])
        self.assertEqual(report["summary"]["counts"]["PASS"], 3)

    def test_pass_requires_local_execution_and_existing_nonempty_evidence(self) -> None:
        changes = {
            "pass with recorded evidence": (
                lambda d: d["phases"][0]["items"][0].update(verification="RECORDED_EVIDENCE"),
                "does not allow verification RECORDED_EVIDENCE",
            ),
            "pass with source present": (
                lambda d: d["phases"][0]["items"][0].update(verification="SOURCE_PRESENT"),
                "does not allow verification SOURCE_PRESENT",
            ),
            "pass with not executed": (
                lambda d: d["phases"][0]["items"][0].update(verification="NOT_EXECUTED"),
                "does not allow verification NOT_EXECUTED",
            ),
            "pass without evidence": (
                lambda d: d["phases"][0]["items"][0].update(evidence=[]),
                "PASS requires existing evidence paths",
            ),
            "pass with missing evidence": (
                lambda d: d["phases"][0]["items"][0].update(evidence=["gone.py"]),
                "evidence path does not exist: gone.py",
            ),
            "pass with empty evidence file": (
                lambda d: d["phases"][0]["items"][0].update(evidence=["empty.txt"]),
                "evidence file is empty: empty.txt",
            ),
            "pass with empty evidence dir": (
                lambda d: d["phases"][0]["items"][0].update(evidence=["emptydir"]),
                "evidence directory is empty: emptydir",
            ),
            "pass with gap": (
                lambda d: d["phases"][0]["items"][0].update(gap="not allowed"),
                "gap is not allowed for PASS",
            ),
            "pass with blocked_by": (
                lambda d: d["phases"][0]["items"][0].update(blocked_by=[172]),
                "blocked_by is not allowed for PASS",
            ),
        }
        for name, (mutate, expected) in changes.items():
            with self.subTest(name):
                ledger = deepcopy(base_ledger())
                mutate(ledger)
                self.write_ledger(ledger)
                result = self.run_cli("--check", root=self.root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Phase readback validation: FAIL", result.stdout)
                self.assertIn(expected, result.stdout)

    def test_evidence_paths_fail_closed_on_traversal_absolute_and_duplicates(self) -> None:
        cases = {
            "traversal": (["../outside.py"], "must stay inside the repository"),
            "absolute posix": (["/tmp/ok.py"], "relative POSIX path"),
            "absolute windows": (["C:/tmp/ok.py"], "relative POSIX path"),
            "backslash": (["src\\ok.py"], "relative POSIX path"),
            "duplicate": (["src/ok.py", "src/ok.py"], "must not contain duplicates"),
            "whitespace": ([" src/ok.py"], "non-empty relative paths"),
        }
        for name, (evidence, expected) in cases.items():
            with self.subTest(name):
                ledger = deepcopy(base_ledger())
                ledger["phases"][0]["items"][0]["evidence"] = evidence
                self.write_ledger(ledger)
                result = self.run_cli("--check", root=self.root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)

    def test_ledger_identity_timestamps_and_environment_fail_closed(self) -> None:
        cases = {
            "schema": (lambda d: d.update(schema_version=2), "schema_version must be 1"),
            "requirement": (lambda d: d.update(requirement_id="MJ-REQ-291"), "requirement_id must be MJ-REQ-290"),
            "issue": (lambda d: d.update(issue=292), "issue must be 291"),
            "claim scope": (lambda d: d.update(claim_scope="ACCEPTANCE"), "claim_scope must be"),
            "missing top field": (lambda d: d.pop("environment"), "missing fields: environment"),
            "extra top field": (lambda d: d.update(notes="x"), "unknown fields: notes"),
            "bad timestamp": (lambda d: d.update(recorded_at_utc="2026-12-27T00:00:00+02:00"), "must be in UTC"),
            "invalid timestamp": (lambda d: d.update(recorded_at_utc="not-a-date"), "ISO-8601"),
            "short commit": (lambda d: d.update(tested_source_commit="abc"), "40-character"),
            "uppercase tree": (lambda d: d.update(tested_source_tree="C" * 40), "40-character"),
            "wrong specification": (lambda d: d.update(specification="docs/other.md"), "specification must be"),
            "env extra": (lambda d: d["environment"].update(extra=1), "environment fields must be exactly"),
            "env negative free": (lambda d: d["environment"].update(free_physical_gib=-1), "non-negative"),
            "env commit over 100": (lambda d: d["environment"].update(committed_percent=101), "between 0 and 100"),
            "env bad time": (lambda d: d["environment"].update(checked_at_utc="2026-12-27"), "must be in UTC"),
        }
        for name, (mutate, expected) in cases.items():
            with self.subTest(name):
                ledger = deepcopy(base_ledger())
                mutate(ledger)
                self.write_ledger(ledger)
                result = self.run_cli("--check", root=self.root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)

    def test_dependencies_checks_and_blocked_by_fail_closed(self) -> None:
        cases = {
            "duplicate dependency": (
                lambda d: d["open_dependencies"].append(deepcopy(d["open_dependencies"][0])),
                "duplicates #172",
            ),
            "bad dependency state": (
                lambda d: d["open_dependencies"][0].update(state="UNKNOWN"),
                "state must be OPEN or CLOSED",
            ),
            "bad requirement": (
                lambda d: d["open_dependencies"][0].update(requirement="MJ-171"),
                "must match MJ-REQ-NNN",
            ),
            "empty affects": (
                lambda d: d["open_dependencies"][0].update(affects=[]),
                "must not be empty",
            ),
            "closed blocked_by": (
                lambda d: d["open_dependencies"][0].update(state="CLOSED"),
                "is not an OPEN open_dependency",
            ),
            "unknown blocked_by": (
                lambda d: d["phases"][1]["items"][0].update(blocked_by=[999]),
                "is not an OPEN open_dependency",
            ),
            "blocked without blocked_by": (
                lambda d: d["phases"][1]["items"][0].pop("blocked_by"),
                "BLOCKED requires blocked_by issues",
            ),
            "blocked without gap": (
                lambda d: d["phases"][1]["items"][0].pop("gap"),
                "BLOCKED requires a non-empty gap",
            ),
            "blocked duplicate issue": (
                lambda d: d["phases"][1]["items"][0].update(blocked_by=[172, 172]),
                "must not contain duplicates",
            ),
            "empty executed checks": (
                lambda d: d.update(executed_checks=[]),
                "at least one executed check",
            ),
            "bad check shape": (
                lambda d: d.update(executed_checks=[{"command": "x"}]),
                "fields must be exactly command, result",
            ),
            "partial without gap": (
                lambda d: d["phases"][0]["items"][1].pop("gap"),
                "PARTIAL requires a non-empty gap",
            ),
            "partial with not executed": (
                lambda d: d["phases"][0]["items"][1].update(verification="NOT_EXECUTED"),
                "does not allow verification NOT_EXECUTED",
            ),
            "partial without evidence": (
                lambda d: d["phases"][0]["items"][1].update(evidence=[]),
                "PARTIAL requires existing evidence paths",
            ),
            "not run with blocked_by": (
                lambda d: d["phases"][1]["items"][0].update(
                    status="NOT_RUN", verification="NOT_EXECUTED"
                ),
                "must not include blocked_by",
            ),
            "not run without gap": (
                lambda d: (
                    d["phases"][1]["items"][0].update(
                        status="NOT_RUN", verification="NOT_EXECUTED"
                    ),
                    d["phases"][1]["items"][0].pop("gap"),
                    d["phases"][1]["items"][0].pop("blocked_by"),
                ),
                "NOT_RUN requires a non-empty gap",
            ),
        }
        for name, (mutate, expected) in cases.items():
            with self.subTest(name):
                ledger = deepcopy(base_ledger())
                mutate(ledger)
                self.write_ledger(ledger)
                result = self.run_cli("--check", root=self.root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)

    def test_phase_and_criterion_inventory_mismatches_fail_closed(self) -> None:
        cases = {
            "missing phase": (
                lambda d: d["phases"].pop(),
                "must contain exactly 2 phases",
            ),
            "wrong phase letter": (
                lambda d: d["phases"][1].update(letter="C"),
                "letter differs from the specification",
            ),
            "wrong phase title": (
                lambda d: d["phases"][0].update(title="OTHER"),
                "title differs from the specification",
            ),
            "missing criterion": (
                lambda d: d["phases"][0]["items"].pop(),
                "must contain exactly 2 criteria",
            ),
            "wrong criterion text": (
                lambda d: d["phases"][0]["items"][0].update(criterion="wrong"),
                "criterion differs from the specification",
            ),
            "bad status": (
                lambda d: d["phases"][0]["items"][0].update(status="DONE"),
                "status must be one of",
            ),
            "bad verification": (
                lambda d: d["phases"][0]["items"][0].update(verification="TRUST_ME"),
                "verification must be one of",
            ),
            "extra item key": (
                lambda d: d["phases"][0]["items"][0].update(comment="x"),
                "unknown fields: comment",
            ),
            "missing item key": (
                lambda d: d["phases"][0]["items"][0].pop("evidence"),
                "missing fields: evidence",
            ),
            "empty gap": (
                lambda d: d["phases"][0]["items"][1].update(gap="   "),
                "gap must be non-empty text",
            ),
            "numeric evidence": (
                lambda d: d["phases"][0]["items"][0].update(evidence=[7]),
                "must be a list of repository paths",
            ),
        }
        for name, (mutate, expected) in cases.items():
            with self.subTest(name):
                ledger = deepcopy(base_ledger())
                mutate(ledger)
                self.write_ledger(ledger)
                result = self.run_cli("--check", root=self.root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)

    def test_specification_and_ledger_read_errors_fail_closed(self) -> None:
        cases = {
            "missing section": ("# 290. OTHER\n\n# 291. TEST MATRIX\n", "Section 290 IMPLEMENTATION PHASES is missing"),
            "non-contiguous phases": (
                "# 290. IMPLEMENTATION PHASES\n\n## PHASE A — ONE\n\n```text\na\n```\n\n"
                "## PHASE C — TWO\n\n```text\nc\n```\n\n# 291. TEST MATRIX\n",
                "must be contiguous from A",
            ),
            "duplicate item": (
                "# 290. IMPLEMENTATION PHASES\n\n## PHASE A — ONE\n\n```text\na\na\n```\n\n"
                "# 291. TEST MATRIX\n",
                "repeats checklist item",
            ),
            "empty phase": (
                "# 290. IMPLEMENTATION PHASES\n\n## PHASE A — ONE\n\n"
                "# 291. TEST MATRIX\n",
                "has no checklist items or prose",
            ),
        }
        for name, (spec, expected) in cases.items():
            with self.subTest(name):
                (self.root / SPEC_REL).write_text(spec, encoding="utf-8")
                result = self.run_cli("--check", root=self.root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Phase readback validation: FAIL", result.stdout)
                self.assertIn(expected, result.stdout)
        # Prose-only phases are still required checklist criteria.
        prose_spec = (
            "# 290. IMPLEMENTATION PHASES\n\n## PHASE A — ONE\n\n"
            "Do the one required thing.\n\n# 291. TEST MATRIX\n"
        )
        (self.root / SPEC_REL).write_text(prose_spec, encoding="utf-8")
        ledger = base_ledger()
        ledger["phases"] = [{
            "letter": "A", "title": "ONE", "items": [{
                "criterion": "Do the one required thing.", "status": "PASS",
                "verification": "LOCAL_EXECUTED", "evidence": ["src/ok.py"],
            }],
        }]
        self.write_ledger(ledger)
        self.assertEqual(self.run_cli("--check", root=self.root).returncode, 0)
        # Malformed and missing ledgers fail closed.
        self.write_ledger("{not json")
        malformed = self.run_cli("--check", root=self.root)
        self.assertEqual(malformed.returncode, 1)
        self.assertIn("cannot read or parse ledger", malformed.stdout)
        missing_dir = tempfile.TemporaryDirectory()
        self.addCleanup(missing_dir.cleanup)
        missing_root = Path(missing_dir.name)
        (missing_root / SPEC_REL).parent.mkdir(parents=True)
        (missing_root / SPEC_REL).write_text(SPEC_TEXT, encoding="utf-8")
        missing = self.run_cli("--check", root=missing_root)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("cannot read or parse ledger", missing.stdout)

    def test_checked_in_repository_readback_passes_normal_caller(self) -> None:
        check = self.run_cli("--check")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("Phase readback validation: PASS", check.stdout)
        self.assertIn("23 phases, 144 criteria", check.stdout)
        report = json.loads(self.run_cli("--format", "json").stdout)
        self.assertTrue(report["valid"])
        self.assertFalse(report["complete"])
        self.assertEqual(report["summary"]["phase_count"], 23)
        self.assertEqual(report["summary"]["criterion_count"], 144)
        self.assertEqual(
            sorted(dep["issue"] for dep in report["open_dependencies"]),
            [110, 156, 172, 173],
        )
        for phase in report["phases"]:
            for item in phase["items"]:
                if item["status"] == "PASS":
                    self.assertEqual(item["verification"], "LOCAL_EXECUTED")
        incomplete = self.run_cli("--check", "--require-complete")
        self.assertEqual(incomplete.returncode, 2, incomplete.stdout + incomplete.stderr)

    def test_checked_in_markdown_document_matches_normal_caller_output(self) -> None:
        rendered = self.run_cli("--format", "markdown")
        self.assertEqual(rendered.returncode, 0, rendered.stdout + rendered.stderr)
        checked_in = (REPO_ROOT / EVIDENCE_DOC).read_text(encoding="utf-8")
        self.assertEqual(checked_in, rendered.stdout)


if __name__ == "__main__":
    unittest.main()
