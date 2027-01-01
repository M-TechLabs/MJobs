"""Normal-caller tests for the read-only MJ-REQ-290 phase readback."""
from copy import deepcopy
import hashlib
import json
import os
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
        "evidence_bindings": [
            {
                "path": "src/ok.py",
                "sha256": "9e26bf369911c45c243c684147b23fc9e1dcfcf257d299a1c632016a6fcd33f4",
            },
            {
                "path": "dir/child.txt",
                "sha256": "2fa14f53e6b15cac9ac77846c7be87862c2a7e9ec0c6cea319db939317f126ed",
            },
        ],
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
        (self.root / "src" / "ok.py").write_bytes(b"x = 1\n")
        (self.root / "dir").mkdir()
        (self.root / "dir" / "child.txt").write_bytes(b"child\n")
        (self.root / "empty.txt").write_bytes(b"")
        (self.root / "emptydir").mkdir()
        (self.root / "hiddenonly").mkdir()
        (self.root / "hiddenonly" / ".keep").write_bytes(b"")
        (self.root / "cacheonly").mkdir()
        (self.root / "cacheonly" / "__pycache__").mkdir()
        (self.root / "cacheonly" / "__pycache__" / "cache.pyc").write_bytes(b"\x00")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.email", "fixture@example.invalid"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.name", "Fixture"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "."], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-qm", "fixture"], cwd=self.root, check=True)
        self.fixture_commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()
        self.write_ledger(base_ledger())

    def write_ledger(self, ledger: object) -> None:
        path = self.root / LEDGER_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(ledger, str):
            path.write_text(ledger, encoding="utf-8")
        else:
            path.write_text(json.dumps(ledger, indent=2), encoding="utf-8")

    def write_fixture_receipt(self, **changes: object) -> tuple[str, str]:
        receipt = {
            "schema_version": 1,
            "evidence_id": "MJ-REQ-290-FIXTURE-RECEIPT",
            "issue": 291,
            "requirement": "MJ-REQ-290",
            "local_docs_only": True,
            "canonical_acceptance_changed": False,
            "issue_291_disposition": "OPEN_PARTIAL_UNCHANGED",
            "safety": {
                "read_only_verification": True,
                "canonical_files_changed": False,
                "publication": False,
            },
        }
        receipt.update(changes)
        relative = "docs/evidence/fixture-receipt.json"
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(receipt), encoding="utf-8")
        return relative, hashlib.sha256(path.read_bytes()).hexdigest()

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
        ledger["evidence_bindings"] = [
            row for row in ledger["evidence_bindings"] if row["path"] == "src/ok.py"
        ]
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

    def test_directory_evidence_requires_manifest_visible_files(self) -> None:
        for directory in ("hiddenonly", "cacheonly"):
            with self.subTest(directory):
                ledger = base_ledger()
                ledger["phases"][0]["items"][0]["evidence"] = [directory]
                ledger["evidence_bindings"].append({
                    "path": directory,
                    "sha256": hashlib.sha256(b"").hexdigest(),
                })
                self.write_ledger(ledger)
                result = self.run_cli("--check", root=self.root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Phase readback validation: FAIL", result.stdout)
                self.assertIn(f"evidence directory is empty: {directory}", result.stdout)

        # A symlinked subdirectory is not silently omitted from a directory
        # binding; it must fail closed as an unsupported evidence entry.
        target = self.root / "dir" / "nested"
        target.mkdir()
        (target / "child.txt").write_bytes(b"nested\n")
        try:
            os.symlink(target, self.root / "dir" / "linked", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation is unavailable")
        ledger = base_ledger()
        ledger["phases"][0]["items"][1]["evidence"] = ["dir"]
        ledger["evidence_bindings"] = [
            row for row in ledger["evidence_bindings"]
            if row["path"] != "dir/child.txt"
        ]
        ledger["evidence_bindings"].append({
            "path": "dir",
            "sha256": hashlib.sha256(b"child.txt\0" + hashlib.sha256(b"child\n").hexdigest().encode() + b"\n").hexdigest(),
        })
        self.write_ledger(ledger)
        result = self.run_cli("--check", root=self.root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Phase readback validation: FAIL", result.stdout)
        self.assertIn("evidence directory contains an unsupported entry: dir", result.stdout)

    def test_mixed_or_malformed_phase_reports_fail_closed_without_false_pass(self) -> None:
        from tools.verification.implementation_phase_readback import validate_readback

        ledger = base_ledger()
        ledger["phases"][0]["items"].pop()
        self.write_ledger(ledger)
        report = validate_readback(self.root)
        self.assertFalse(report["valid"])
        self.assertEqual(report["summary"]["criterion_count"], 3)
        self.assertEqual(report["phases"][0]["disposition"], "NOT_RUN")
        self.assertEqual(report["phases"][0]["items"][1]["criterion"], "beta")
        self.assertEqual(report["phases"][0]["items"][1]["status"], "NOT_RUN")

        ledger = base_ledger()
        ledger["phases"].pop()
        self.write_ledger(ledger)
        report = validate_readback(self.root)
        self.assertFalse(report["valid"])
        self.assertEqual(report["summary"]["phase_count"], 2)
        self.assertEqual(report["summary"]["criterion_count"], 3)
        self.assertEqual(report["phases"][1]["letter"], "B")
        self.assertEqual(report["phases"][1]["disposition"], "NOT_RUN")
        self.assertEqual(report["phases"][1]["items"][0]["criterion"], "gamma | pipe")
        self.assertEqual(report["phases"][1]["items"][0]["status"], "NOT_RUN")

        for bad_status in (["PASS"], {"PASS": True}):
            with self.subTest(bad_status=bad_status):
                ledger = base_ledger()
                ledger["phases"][0]["items"][0]["status"] = bad_status
                self.write_ledger(ledger)
                result = self.run_cli("--check", root=self.root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Phase readback validation: FAIL", result.stdout)
                self.assertIn("status must be one of", result.stdout)
                self.assertNotIn("Traceback", result.stderr)

        raw = json.dumps(base_ledger(), indent=2).replace(
            '"free_physical_gib": 12.5', '"free_physical_gib": NaN'
        )
        self.write_ledger(raw)
        result = self.run_cli("--check", root=self.root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Phase readback validation: FAIL", result.stdout)
        self.assertIn("cannot read or parse ledger", result.stdout)

        ledger = base_ledger()
        ledger["tested_source_commit"] = "b" * 40 + "\n"
        self.write_ledger(ledger)
        result = self.run_cli("--check", root=self.root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("40-character lowercase commit/tree SHA", result.stdout)

        ledger = base_ledger()
        ledger["open_dependencies"][0]["requirement"] = "MJ-REQ-171\n"
        self.write_ledger(ledger)
        result = self.run_cli("--check", root=self.root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("must match MJ-REQ-NNN", result.stdout)

    def test_corrupt_or_missing_scoped_binding_isolates_phase_and_keeps_later_readable(self) -> None:
        from tools.verification.implementation_phase_readback import validate_readback

        def all_pass_ledger() -> dict:
            ledger = base_ledger()
            ledger["phases"][0]["items"][1].pop("gap")
            ledger["phases"][0]["items"][1].update(
                status="PASS", verification="LOCAL_EXECUTED", evidence=["dir/child.txt"]
            )
            ledger["phases"][1]["items"][0].pop("gap")
            ledger["phases"][1]["items"][0].pop("blocked_by")
            ledger["phases"][1]["items"][0].update(
                status="PASS", verification="LOCAL_EXECUTED", evidence=["dir/child.txt"]
            )
            return ledger

        baseline = all_pass_ledger()
        self.write_ledger(baseline)
        report = validate_readback(self.root)
        self.assertTrue(report["valid"])
        self.assertTrue(report["complete"])

        cases = {
            "stale": (
                lambda d: d["evidence_bindings"][0].update(sha256="0" * 64),
                "evidence_bindings[0] evidence is stale: src/ok.py",
            ),
            "missing": (
                lambda d: d.update(evidence_bindings=[
                    row for row in d["evidence_bindings"] if row["path"] != "src/ok.py"
                ]),
                "evidence path is unbound: src/ok.py",
            ),
            "malformed row": (
                lambda d: d["evidence_bindings"].__setitem__(
                    0, {"path": "src/ok.py"}
                ),
                "evidence_bindings[0] fields must be exactly path, sha256, commit for directories or path, sha256 for files",
            ),
        }
        for name, (mutate, expected) in cases.items():
            with self.subTest(name):
                ledger = all_pass_ledger()
                mutate(ledger)
                self.write_ledger(ledger)
                report = validate_readback(self.root)
                self.assertFalse(report["valid"])
                self.assertFalse(report["complete"])
                self.assertIn(expected, report["errors"])
                self.assertEqual(
                    report["summary"]["counts"],
                    {"PASS": 2, "PARTIAL": 0, "NOT_RUN": 1, "BLOCKED": 0},
                )
                self.assertEqual(
                    report["summary"]["phase_dispositions"],
                    {"PASS": 1, "PARTIAL": 0, "NOT_RUN": 1, "BLOCKED": 0},
                )
                affected = report["phases"][0]
                self.assertEqual(affected["disposition"], "NOT_RUN")
                self.assertEqual(affected["items"][0]["status"], "NOT_RUN")
                self.assertEqual(affected["items"][0]["verification"], "NOT_EXECUTED")
                self.assertIn(
                    "evidence binding is invalid or item validation failed",
                    affected["items"][0]["gap"],
                )
                self.assertEqual(affected["items"][1]["status"], "PASS")
                later = report["phases"][1]
                self.assertEqual(later["letter"], "B")
                self.assertEqual(later["disposition"], "PASS")
                self.assertEqual(later["items"][0]["status"], "PASS")

                check = self.run_cli("--check", root=self.root)
                self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
                self.assertIn("Phase readback validation: FAIL", check.stdout)
                self.assertIn(expected, check.stdout)
                incomplete = self.run_cli("--check", "--require-complete", root=self.root)
                self.assertEqual(incomplete.returncode, 1, incomplete.stdout + incomplete.stderr)
                self.assertIn("Phase readback validation: FAIL", incomplete.stdout)

    def test_mixed_phase_status_status_and_exit_behavior(self) -> None:
        from tools.verification.implementation_phase_readback import validate_readback

        self.write_ledger(base_ledger())
        report = validate_readback(self.root)
        self.assertTrue(report["valid"])
        self.assertFalse(report["complete"])
        self.assertEqual(
            report["summary"]["counts"],
            {"PASS": 1, "PARTIAL": 1, "NOT_RUN": 0, "BLOCKED": 1},
        )
        self.assertEqual(
            report["summary"]["phase_dispositions"],
            {"PASS": 0, "PARTIAL": 1, "NOT_RUN": 0, "BLOCKED": 1},
        )
        self.assertEqual(
            [phase["disposition"] for phase in report["phases"]],
            ["PARTIAL", "BLOCKED"],
        )

        check = self.run_cli("--check", root=self.root)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn(
            "PASS=1 PARTIAL=1 NOT_RUN=0 BLOCKED=1", check.stdout
        )
        incomplete = self.run_cli("--check", "--require-complete", root=self.root)
        self.assertEqual(incomplete.returncode, 2, incomplete.stdout + incomplete.stderr)
        self.assertIn("Phase readback incomplete", incomplete.stdout)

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
        ledger["evidence_bindings"] = [
            row for row in ledger["evidence_bindings"] if row["path"] == "src/ok.py"
        ]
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
        self.assertIn(
            "PASS=20 PARTIAL=104 NOT_RUN=3 BLOCKED=17", check.stdout
        )
        report = json.loads(self.run_cli("--format", "json").stdout)
        self.assertTrue(report["valid"])
        self.assertFalse(report["complete"])
        self.assertEqual(report["summary"]["phase_count"], 23)
        self.assertEqual(report["summary"]["criterion_count"], 144)
        self.assertEqual(
            report["tested_source_commit"],
            "5fb0f2f62c50e9de579cb932380f618f8868f5e6",
        )
        self.assertEqual(
            report["tested_source_tree"],
            "6334eb967981cd0183c92a3ff6410a8dc63c25bb",
        )
        dependencies = {
            dep["issue"]: dep for dep in report["open_dependencies"]
        }
        self.assertEqual(sorted(dependencies), [110, 156, 172, 173])
        self.assertEqual(dependencies[156]["state"], "CLOSED")
        for issue in (110, 172, 173):
            self.assertEqual(dependencies[issue]["state"], "OPEN")
        for phase in report["phases"]:
            for item in phase["items"]:
                if item["status"] == "PASS":
                    self.assertEqual(item["verification"], "LOCAL_EXECUTED")
        self.assertEqual(report["protected_receipts"], [{
            "path": "docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json",
            "sha256": "e97c60e10171101780cfc44db39318cea5038ac9a6874eb7c5c5029070f1402f",
            "evidence_id": "MJ-REQ-290-PROTECTED-MERGE-GROUP-RECEIPT-20261226",
        }])
        self.assertGreater(len(report["evidence_bindings"]), 0)
        self.assertEqual(
            [row["path"] for row in report["evidence_bindings"]],
            sorted(row["path"] for row in report["evidence_bindings"]),
        )
        for phase in report["phases"]:
            if phase["letter"] in ("T", "V"):
                for item in phase["items"]:
                    self.assertIn(
                        "docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json",
                        item["evidence"],
                    )
                    self.assertIn("03f41d965", item["gap"])
        for phase in report["phases"]:
            if phase["letter"] == "F":
                for item in phase["items"]:
                    if item["criterion"] == "scheduler":
                        self.assertEqual(item["status"], "PARTIAL")
                        self.assertEqual(item["verification"], "RECORDED_EVIDENCE")
                        self.assertNotIn("blocked_by", item)
                        self.assertIn("#156 is CLOSED/completed", item["gap"])
                        self.assertIn("467b6131b", item["gap"])
        for phase in report["phases"]:
            if phase["letter"] == "T":
                self.assertEqual(phase["disposition"], "PARTIAL")
                for item in phase["items"]:
                    self.assertEqual(item["status"], "PARTIAL")
                    self.assertEqual(item["verification"], "RECORDED_EVIDENCE")
                    self.assertNotIn("blocked_by", item)
                    self.assertIn(
                        "tests/integration/test_phase_t_public_api_readback_291.py",
                        item["evidence"],
                    )
                    self.assertIn(
                        "tests/integration/test_phase_t_mock_application_confirmation_291.py",
                        item["evidence"],
                    )
                    self.assertIn(
                        "tests/integration/test_phase_t_failure_restart_291.py",
                        item["evidence"],
                    )
                    self.assertIn("headless Chromium", item["gap"])
                    self.assertIn("confirmation-receipt outage", item["gap"])
                    self.assertIn("#156 is CLOSED/completed", item["gap"])
                    self.assertIn("467b6131b", item["gap"])
        executed_partial = {
            ("C", "Redis/task system"),
            ("R", "history"),
            ("R", "audit"),
            ("R", "confirmation"),
            ("V", "worker checks"),
        }
        for phase in report["phases"]:
            for item in phase["items"]:
                if (phase["letter"], item["criterion"]) in executed_partial:
                    self.assertEqual(item["status"], "PARTIAL")
                    self.assertEqual(item["verification"], "LOCAL_EXECUTED")
                    self.assertIn(
                        "tests/integration/test_phase_t_failure_restart_291.py",
                        item["evidence"],
                    )
                    self.assertIn(
                        "test_phase_t_failure_restart_291.py", item["gap"]
                    )
        self.assertTrue(any(
            row["command"] == (
                "python -m pytest -q -p no:cacheprovider "
                "tests/integration/test_phase_t_failure_restart_291.py"
            )
            and "1 passed" in row["result"]
            for row in report["executed_checks"]
        ))
        self.assertTrue(any(
            "tests/integration/test_phase_t_mock_application_confirmation_291.py"
            in row["command"]
            and "7 passed" in row["result"]
            for row in report["executed_checks"]
        ))
        incomplete = self.run_cli("--check", "--require-complete")
        self.assertEqual(incomplete.returncode, 2, incomplete.stdout + incomplete.stderr)

    def test_protected_receipts_are_byte_bound_and_document_only(self) -> None:
        def prepare(
            receipt_changes: dict | None = None,
            entry_changes: dict | None = None,
            *,
            cite: bool = True,
            raw: str | None = None,
            ledger_mutate=None,
            duplicate: bool = False,
        ) -> dict:
            relative, digest = self.write_fixture_receipt(**(receipt_changes or {}))
            if raw is not None:
                (self.root / relative).write_text(raw, encoding="utf-8")
                digest = hashlib.sha256((self.root / relative).read_bytes()).hexdigest()
            ledger = base_ledger()
            entry = {
                "path": relative,
                "sha256": digest,
                "evidence_id": "MJ-REQ-290-FIXTURE-RECEIPT",
            }
            entry.update(entry_changes or {})
            ledger["protected_receipts"] = [entry, deepcopy(entry)] if duplicate else [entry]
            if cite:
                ledger["phases"][0]["items"][0]["evidence"].append(relative)
                ledger["evidence_bindings"].append({"path": relative, "sha256": digest})
            if ledger_mutate is not None:
                ledger_mutate(ledger)
            self.write_ledger(ledger)
            return ledger

        prepare()
        valid = self.run_cli("--check", root=self.root)
        self.assertEqual(valid.returncode, 0, valid.stdout + valid.stderr)
        report = json.loads(self.run_cli("--format", "json", root=self.root).stdout)
        self.assertEqual(report["protected_receipts"][0]["evidence_id"],
                         "MJ-REQ-290-FIXTURE-RECEIPT")
        rendered = self.run_cli("--format", "markdown", root=self.root).stdout
        self.assertIn("## Protected receipts", rendered)
        self.assertIn("docs/evidence/fixture-receipt.json", rendered)
        self.assertIn(report["protected_receipts"][0]["sha256"], rendered)

        cases = [
            ("not a list", None, None,
             lambda d: d.update(protected_receipts="receipt"),
             {}, "protected_receipts must be a list"),
            ("missing entry field", None, None,
             lambda d: d["protected_receipts"][0].pop("evidence_id"),
             {}, "fields must be exactly path, sha256, evidence_id"),
            ("extra entry field", None, None,
             lambda d: d["protected_receipts"][0].update(extra=1),
             {}, "fields must be exactly path, sha256, evidence_id"),
            ("bad hash format", None, {"sha256": "xyz"}, None, {}, "64-character lowercase SHA-256"),
            ("hash mismatch", None, {"sha256": "0" * 64}, None, {}, "sha256 does not match receipt bytes"),
            ("missing file", None, {"path": "docs/evidence/missing.json"}, None, {},
             "evidence path does not exist: docs/evidence/missing.json"),
            ("directory path", None, {"path": "docs/evidence"}, None, {}, "must name a receipt file"),
            ("traversal", None, {"path": "../fixture.json"}, None, {},
             "must stay inside the repository"),
            ("evidence id mismatch", None, {"evidence_id": "OTHER"}, None, {},
             "receipt evidence_id does not match"),
            ("not cited", None, None, None, {"cite": False}, "not cited by any readback item"),
            ("duplicate entry", None, None, None, {"duplicate": True}, "duplicates docs/evidence/fixture-receipt.json"),
            ("malformed json", None, None, None, {"raw": "{not json"}, "not valid JSON"),
            ("receipt not object", None, None, None, {"raw": "[]"}, "must be a JSON object"),
            ("wrong issue", {"issue": 292}, None, None, {}, "receipt issue must be 291"),
            ("wrong requirement", {"requirement": "MJ-REQ-291"}, None, None, {},
             "receipt requirement must be MJ-REQ-290"),
            ("receipt evidence id mismatch", {"evidence_id": "OTHER"}, None, None, {},
             "receipt evidence_id does not match"),
            ("canonical docs claim", {"local_docs_only": False}, None, None, {},
             "must declare local_docs_only true"),
            ("canonical acceptance change", {"canonical_acceptance_changed": True}, None, None, {},
             "must not change canonical acceptance"),
            ("closed issue claim", {"issue_291_disposition": "CLOSED"}, None, None, {},
             "must keep issue #291 OPEN"),
            ("safety canonical change", {"safety": {
                "read_only_verification": True, "canonical_files_changed": True, "publication": False,
            }}, None, None, {}, "safety must declare"),
            ("safety publication", {"safety": {
                "read_only_verification": True, "canonical_files_changed": False, "publication": True,
            }}, None, None, {}, "safety must declare"),
            ("safety not read-only", {"safety": {
                "read_only_verification": False, "canonical_files_changed": False, "publication": False,
            }}, None, None, {}, "safety must declare"),
        ]
        for name, receipt_changes, entry_changes, ledger_mutate, options, expected in cases:
            with self.subTest(name):
                prepare(receipt_changes, entry_changes, ledger_mutate=ledger_mutate, **options)
                result = self.run_cli("--check", root=self.root)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Phase readback validation: FAIL", result.stdout)
                self.assertIn(expected, result.stdout)

    def test_protected_receipt_binding_is_checkout_eol_independent(self) -> None:
        # Protected receipts are text evidence cited by readback criteria. Their
        # exact SHA-256 binding must validate on a Windows CRLF checkout and a
        # Linux LF checkout, while a changed receipt still fails closed.
        relative = "docs/evidence/fixture-receipt.json"
        receipt = {
            "schema_version": 1,
            "evidence_id": "MJ-REQ-290-FIXTURE-RECEIPT",
            "issue": 291,
            "requirement": "MJ-REQ-290",
            "local_docs_only": True,
            "canonical_acceptance_changed": False,
            "issue_291_disposition": "OPEN_PARTIAL_UNCHANGED",
            "safety": {
                "read_only_verification": True,
                "canonical_files_changed": False,
                "publication": False,
            },
        }
        lf_bytes = (json.dumps(receipt, indent=2) + "\n").encode("utf-8")
        canonical_digest = hashlib.sha256(lf_bytes).hexdigest()
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(lf_bytes)
        ledger = base_ledger()
        ledger["protected_receipts"] = [{
            "path": relative,
            "sha256": canonical_digest,
            "evidence_id": "MJ-REQ-290-FIXTURE-RECEIPT",
        }]
        ledger["phases"][0]["items"][0]["evidence"].append(relative)
        ledger["evidence_bindings"].append({"path": relative, "sha256": canonical_digest})
        self.write_ledger(ledger)
        lf_check = self.run_cli("--check", root=self.root)
        self.assertEqual(lf_check.returncode, 0, lf_check.stdout + lf_check.stderr)

        path.write_bytes(lf_bytes.replace(b"\n", b"\r\n"))
        crlf_check = self.run_cli("--check", root=self.root)
        self.assertEqual(crlf_check.returncode, 0, crlf_check.stdout + crlf_check.stderr)

        edited = (json.dumps(receipt, indent=4) + "\n").encode("utf-8").replace(
            b"\n", b"\r\n"
        )
        path.write_bytes(edited)
        stale_check = self.run_cli("--check", root=self.root)
        self.assertEqual(stale_check.returncode, 1, stale_check.stdout + stale_check.stderr)
        self.assertIn("sha256 does not match receipt bytes", stale_check.stdout)

    def test_checked_in_markdown_document_matches_normal_caller_output(self) -> None:
        rendered = self.run_cli("--format", "markdown")
        self.assertEqual(rendered.returncode, 0, rendered.stdout + rendered.stderr)
        checked_in = (REPO_ROOT / EVIDENCE_DOC).read_text(encoding="utf-8")
        self.assertEqual(checked_in, rendered.stdout)

    def test_stale_or_unbound_evidence_is_rejected(self) -> None:
        def check(mutate, expected: str) -> None:
            ledger = base_ledger()
            mutate(ledger)
            self.write_ledger(ledger)
            result = self.run_cli("--check", root=self.root)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("Phase readback validation: FAIL", result.stdout)
            self.assertIn(expected, result.stdout)

        # Unbound cited evidence cannot pass merely because the file exists.
        check(
            lambda d: d.update(evidence_bindings=[
                row for row in d["evidence_bindings"] if row["path"] != "src/ok.py"
            ]),
            "evidence path is unbound: src/ok.py",
        )
        # A stale binding for a changed file is rejected.
        self.write_ledger(base_ledger())
        (self.root / "src" / "ok.py").write_bytes(b"x = 2\n")
        stale = self.run_cli("--check", root=self.root)
        self.assertEqual(stale.returncode, 1, stale.stdout + stale.stderr)
        self.assertIn("evidence is stale: src/ok.py", stale.stdout)
        (self.root / "src" / "ok.py").write_bytes(b"x = 1\n")
        # Orphan bindings and duplicate bindings fail closed.
        check(
            lambda d: d["evidence_bindings"].append({
                "path": "empty.txt",
                "sha256": hashlib.sha256(b"").hexdigest(),
            }),
            "evidence binding is not cited by any readback item: empty.txt",
        )
        check(
            lambda d: d["evidence_bindings"].append(deepcopy(d["evidence_bindings"][0])),
            "duplicates src/ok.py",
        )
        check(
            lambda d: d["evidence_bindings"][0].update(sha256="not-a-hash"),
            "64-character lowercase SHA-256",
        )
        check(
            lambda d: d["evidence_bindings"][0].update(path="gone.py"),
            "evidence path does not exist: gone.py",
        )
        # Directory evidence must be bound to an ancestor commit, not the live tree.
        directory_digest = hashlib.sha256(
            b"child.txt\0" + hashlib.sha256(b"child\n").hexdigest().encode() + b"\n"
        ).hexdigest()

        def directory_ledger(ledger: dict) -> None:
            ledger["phases"][0]["items"][1]["evidence"] = ["dir"]
            ledger["evidence_bindings"] = [
                row for row in ledger["evidence_bindings"] if row["path"] != "dir/child.txt"
            ]
            manifest = [{"path": "child.txt", "sha256": hashlib.sha256(b"child\n").hexdigest()}]
            ledger["evidence_bindings"].append({"path": "dir", "sha256": directory_digest, "commit": self.fixture_commit, "manifest": manifest})

        ledger = base_ledger()
        directory_ledger(ledger)
        self.write_ledger(ledger)
        valid = self.run_cli("--check", root=self.root)
        self.assertEqual(valid.returncode, 0, valid.stdout + valid.stderr)
        (self.root / "dir" / "changed.txt").write_bytes(b"changed\n")
        unchanged_snapshot = self.run_cli("--check", root=self.root)
        self.assertEqual(unchanged_snapshot.returncode, 0, unchanged_snapshot.stdout + unchanged_snapshot.stderr)
        wrong_digest = deepcopy(ledger)
        wrong_digest["evidence_bindings"][-1]["sha256"] = "0" * 64
        self.write_ledger(wrong_digest)
        rejected_digest = self.run_cli("--check", root=self.root)
        self.assertEqual(rejected_digest.returncode, 1, rejected_digest.stdout + rejected_digest.stderr)
        self.assertIn("evidence is stale: dir", rejected_digest.stdout)
        unreadable = deepcopy(ledger)
        unreadable["evidence_bindings"][-1]["commit"] = "f" * 40
        self.write_ledger(unreadable)
        rejected_commit = self.run_cli("--check", root=self.root)
        self.assertEqual(rejected_commit.returncode, 1, rejected_commit.stdout + rejected_commit.stderr)
        self.assertIn("directory binding commit is unreadable", rejected_commit.stdout)

    def test_directory_manifest_mismatch_is_rejected(self) -> None:
        ledger = base_ledger()
        ledger["phases"][0]["items"][1]["evidence"] = ["dir"]
        ledger["evidence_bindings"] = [row for row in ledger["evidence_bindings"] if row["path"] != "dir/child.txt"]
        manifest = [{"path": "child.txt", "sha256": "0" * 64}]
        ledger["evidence_bindings"].append({"path": "dir", "sha256": hashlib.sha256(b"child.txt\0" + b"0" * 64 + b"\n").hexdigest(), "commit": self.fixture_commit, "manifest": manifest})
        self.write_ledger(ledger)
        rejected = self.run_cli("--check", root=self.root)
        self.assertEqual(rejected.returncode, 1, rejected.stdout + rejected.stderr)
        self.assertIn("directory binding manifest differs from commit: dir", rejected.stdout)

    def test_committed_file_binding_survives_later_product_edit_and_rejects_wrong_digest(self) -> None:
        original = hashlib.sha256(b"x = 1\n").hexdigest()
        ledger = base_ledger()
        ledger["evidence_bindings"] = [
            row for row in ledger["evidence_bindings"] if row["path"] != "src/ok.py"
        ]
        ledger["evidence_bindings"].append({
            "path": "src/ok.py", "sha256": original, "commit": self.fixture_commit,
        })
        self.write_ledger(ledger)
        initial = self.run_cli("--check", root=self.root)
        self.assertEqual(initial.returncode, 0, initial.stdout + initial.stderr)

        (self.root / "src" / "ok.py").write_bytes(b"x = 2\n")
        subprocess.run(["git", "add", "src/ok.py"], cwd=self.root, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-qm", "later product edit"], cwd=self.root,
                       check=True, capture_output=True)
        after_edit = self.run_cli("--check", root=self.root)
        self.assertEqual(after_edit.returncode, 0, after_edit.stdout + after_edit.stderr)

        bound_file = next(
            row for row in ledger["evidence_bindings"] if row["path"] == "src/ok.py"
        )
        bound_file["sha256"] = "0" * 64
        self.write_ledger(ledger)
        wrong_digest = self.run_cli("--check", root=self.root)
        self.assertEqual(wrong_digest.returncode, 1, wrong_digest.stdout + wrong_digest.stderr)
        self.assertIn("evidence is stale: src/ok.py", wrong_digest.stdout)

    def test_shallow_clone_accepts_manifest_when_commit_unavailable(self) -> None:
        ledger = base_ledger()
        ledger["phases"][0]["items"][1]["evidence"] = ["dir"]
        ledger["evidence_bindings"] = [row for row in ledger["evidence_bindings"] if row["path"] != "dir/child.txt"]
        manifest = [{"path": "child.txt", "sha256": hashlib.sha256(b"child\n").hexdigest()}]
        digest = hashlib.sha256(b"child.txt\0" + manifest[0]["sha256"].encode() + b"\n").hexdigest()
        ledger["evidence_bindings"].append({"path": "dir", "sha256": digest, "commit": "f" * 40, "manifest": manifest})
        self.write_ledger(ledger)
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True, capture_output=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "fixture"], cwd=self.root, check=True, capture_output=True)
        shallow = self.root / "shallow"
        subprocess.run(["git", "clone", "--depth", "1", f"file://{self.root}", str(shallow)], check=True, capture_output=True)
        result = self.run_cli("--check", root=shallow)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("unreadable in shallow clone", result.stdout)

    def test_evidence_bindings_are_checkout_eol_independent(self) -> None:
        # A Windows autocrlf checkout has CRLF text while the repository blob
        # and Linux CI checkout have LF. Text evidence must bind canonical LF
        # bytes on both checkouts; binary evidence stays byte-exact; a real
        # content edit must still be rejected as stale.
        (self.root / "src" / "ok.py").write_bytes(b"x = 1\r\n")
        (self.root / "dir" / "child.txt").write_bytes(b"child\r\n")
        self.write_ledger(base_ledger())
        checkout = self.run_cli("--check", root=self.root)
        self.assertEqual(checkout.returncode, 0, checkout.stdout + checkout.stderr)
        self.assertIn("Phase readback validation: PASS", checkout.stdout)

        directory_digest = hashlib.sha256(
            b"child.txt\0" + hashlib.sha256(b"child\n").hexdigest().encode() + b"\n"
        ).hexdigest()
        binary_bytes = b"\x00binary\r\npayload\r\n"
        (self.root / "src" / "binary.dat").write_bytes(binary_bytes)
        ledger = base_ledger()
        ledger["phases"][0]["items"][0]["evidence"].append("src/binary.dat")
        ledger["phases"][0]["items"][1]["evidence"] = ["dir"]
        ledger["evidence_bindings"] = [
            row for row in ledger["evidence_bindings"] if row["path"] != "dir/child.txt"
        ]
        ledger["evidence_bindings"].append({"path": "dir", "sha256": directory_digest})
        ledger["evidence_bindings"].append({
            "path": "src/binary.dat",
            "sha256": hashlib.sha256(binary_bytes).hexdigest(),
        })
        self.write_ledger(ledger)
        binary_checkout = self.run_cli("--check", root=self.root)
        self.assertEqual(
            binary_checkout.returncode, 0, binary_checkout.stdout + binary_checkout.stderr
        )

        (self.root / "src" / "ok.py").write_bytes(b"x = 2\r\n")
        stale = self.run_cli("--check", root=self.root)
        self.assertEqual(stale.returncode, 1, stale.stdout + stale.stderr)
        self.assertIn("evidence is stale: src/ok.py", stale.stdout)


if __name__ == "__main__":
    unittest.main()
