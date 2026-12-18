"""Malformed-input regression for tools.verification.source_capsule (refs #80, MJ-REQ-079).

The helper file itself is ported verbatim from the retained donor commit 222eed92a5, so these
tests do not edit it. Inputs that already fail closed are asserted directly. Two inputs that
currently raise TypeError instead of returning a verification error are recorded as strict
expected failures so that a future fix must remove the marker deliberately.
"""
from __future__ import annotations

import copy
import os
import subprocess
from pathlib import Path

import pytest

from tools.verification import source_capsule as sc


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True, env=env)
    return done.stdout.decode("utf-8").strip()


@pytest.fixture()
def manifest(tmp_path: Path) -> tuple[Path, dict]:
    root = tmp_path / "synthetic"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.txt").write_text("alpha\n", encoding="utf-8")
    (root / "b.txt").write_text("beta\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "synthetic base")
    return root, sc.build_manifest(root, "HEAD", ["a.txt", "b.txt"])


def _mutated(manifest_pair: tuple[Path, dict], mutate) -> tuple[Path, dict]:
    root, good = manifest_pair
    bad = copy.deepcopy(good)
    mutate(bad)
    return root, bad


MALFORMED_FAIL_CLOSED = [
    ("files_not_list", lambda m: m.update(files="a.txt")),
    ("files_empty", lambda m: m.update(files=[])),
    ("entry_not_object", lambda m: m["files"].__setitem__(0, 5)),
    ("commit_not_sha", lambda m: m.update(commit=5)),
    ("tree_not_sha", lambda m: m.update(tree="not-a-sha")),
    ("unknown_schema", lambda m: m.update(schema="other.v1")),
    ("bytes_not_int", lambda m: m["files"][0].update(bytes="x")),
    ("sha256_malformed", lambda m: m["files"][0].update(sha256="zz")),
    ("null_path_single", lambda m: m.update(files=[{"path": None}])),
    ("duplicate_paths", lambda m: m["files"].append(dict(m["files"][0]))),
]


@pytest.mark.parametrize(("name", "mutate"), MALFORMED_FAIL_CLOSED, ids=[n for n, _ in MALFORMED_FAIL_CLOSED])
def test_malformed_manifest_returns_errors_without_raising(manifest, name, mutate) -> None:
    root, bad = _mutated(manifest, mutate)
    errors = sc.verify_manifest(root, bad)
    assert errors, f"{name} must not verify"
    assert all(isinstance(e, str) for e in errors)


def test_untampered_manifest_still_verifies(manifest) -> None:
    root, good = manifest
    assert sc.verify_manifest(root, good) == []


@pytest.mark.xfail(strict=True, raises=TypeError,
                   reason="known gap: sorted() over a None and a str path raises instead of returning errors")
def test_mixed_none_and_string_paths_fail_closed(manifest) -> None:
    root, bad = _mutated(manifest, lambda m: m["files"].append({"path": None}))
    assert sc.verify_manifest(root, bad)


@pytest.mark.xfail(strict=True, raises=TypeError,
                   reason="known gap: sorted() over a non-string path mixed with str paths raises TypeError at source_capsule.py:142 instead of returning errors")
def test_non_string_path_fails_closed(manifest) -> None:
    root, bad = _mutated(manifest, lambda m: m["files"].__setitem__(0, {"path": 5}))
    assert sc.verify_manifest(root, bad)
