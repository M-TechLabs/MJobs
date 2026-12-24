"""Exercise pytest-xdist transport of unittest subtest display context."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def _run(tmp_path: Path, source: str) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[2]
    shutil.copy(root / 'conftest.py', tmp_path / 'conftest.py')
    suite = tmp_path / 'tests/unit'
    suite.mkdir(parents=True)
    (tmp_path / 'pytest.ini').write_text('[pytest]\n', encoding='utf-8')
    (suite / 'test_subtests.py').write_text(source, encoding='utf-8')
    return subprocess.run(
        [sys.executable, '-m', 'pytest', '-q', '-n', '2', 'tests/unit'],
        cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, check=False)


def test_xdist_transports_non_serializable_subtest_context(tmp_path):
    result = _run(
        tmp_path,
        'import datetime\n'
        'import enum\n'
        'import pathlib\n'
        'import unittest\n'
        'class Mode(str, enum.Enum):\n'
        '    ACTIVE = "active"\n'
        'class SubtestReportTransportTests(unittest.TestCase):\n'
        '    def test_non_transportable_labels(self):\n'
        '        labels = (Mode.ACTIVE, lambda: None, pathlib.Path("x"),\n'
        '                  datetime.datetime(2026, 1, 1), "\\ud800",\n'
        '                  ValueError("x"), self.assertTrue)\n'
        '        for label in labels:\n'
        '            with self.subTest(label=label):\n'
        '                self.assertTrue(True)\n')
    assert result.returncode == 0, result.stdout + result.stderr
    assert '1 passed' in result.stdout
    assert '7 subtests passed' in result.stdout


def test_xdist_still_reports_failed_subtests(tmp_path):
    result = _run(
        tmp_path,
        'import unittest\n'
        'class FailedSubtestReportTests(unittest.TestCase):\n'
        '    def test_failed_subtest(self):\n'
        '        with self.subTest(response=lambda: None):\n'
        '            self.fail("expected subtest failure")\n')
    assert result.returncode == 1, result.stdout + result.stderr
    assert '1 failed' in result.stdout
    assert 'expected subtest failure' in result.stdout
