"""Offline qualification of tools.verification.source_capsule using synthetic Git repos."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tools.verification import source_capsule as sc


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          check=True, env=env, input=input_bytes)
    return done.stdout.decode("utf-8").strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "synthetic"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "pkg").mkdir()
    (root / "pkg" / "a.py").write_text("print('a')\n", encoding="utf-8")
    (root / "b.txt").write_text("beta\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "synthetic base")
    return root


def test_build_and_verify_round_trip(repo: Path, tmp_path: Path) -> None:
    manifest = sc.build_manifest(repo, "HEAD", ["pkg/a.py", "b.txt"])
    assert [f["path"] for f in manifest["files"]] == ["b.txt", "pkg/a.py"]
    assert sc.verify_manifest(repo, manifest) == []
    out = tmp_path / "capsule.json"
    out.write_text(json.dumps(manifest), encoding="utf-8")
    assert sc.main(["verify", "--repo", str(repo), "--manifest", str(out)]) == 0


def test_later_commit_does_not_alter_bound_capsule(repo: Path) -> None:
    manifest = sc.build_manifest(repo, "HEAD", ["b.txt"])
    (repo / "b.txt").write_text("changed\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "change")
    # The capsule is bound to its own commit objects, so a later commit does not break it.
    assert sc.verify_manifest(repo, manifest) == []
    # Pointing the capsule at the new commit's id without rebuilding it must fail.
    moved = dict(manifest, commit=_git(repo, "rev-parse", "HEAD"))
    moved.pop("manifest_sha256")
    moved["manifest_sha256"] = sc._manifest_digest(moved)
    errors = sc.verify_manifest(repo, moved)
    assert any("blob or mode differs" in e or "content digest" in e for e in errors)


def test_tampered_manifest_digest_fails(repo: Path) -> None:
    manifest = sc.build_manifest(repo, "HEAD", ["b.txt"])
    manifest["files"][0]["sha256"] = "0" * 64
    errors = sc.verify_manifest(repo, manifest)
    assert any("manifest digest" in e for e in errors)


def test_recorded_blob_mismatch_is_detected_even_with_recomputed_digest(repo: Path) -> None:
    manifest = sc.build_manifest(repo, "HEAD", ["b.txt"])
    manifest["files"][0]["blob"] = "1" * 40
    manifest.pop("manifest_sha256")
    manifest["manifest_sha256"] = sc._manifest_digest(manifest)
    errors = sc.verify_manifest(repo, manifest)
    assert any("blob or mode differs" in e for e in errors)


@pytest.mark.parametrize("bad", ["../x", "/abs", "a\\b", "a//b", "C:x", "", "./a"])
def test_unsafe_paths_are_refused(bad: str) -> None:
    with pytest.raises(sc.CapsuleError):
        sc.validate_paths([bad])


def test_duplicate_and_empty_path_lists_are_refused() -> None:
    with pytest.raises(sc.CapsuleError):
        sc.validate_paths(["a.py", "a.py"])
    with pytest.raises(sc.CapsuleError):
        sc.validate_paths([])


def test_symlink_and_missing_paths_are_refused(repo: Path) -> None:
    blob = _git(repo, "hash-object", "-w", "--stdin", input_bytes=b"b.txt")
    _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},link")
    _git(repo, "commit", "-q", "-m", "symlink")
    with pytest.raises(sc.CapsuleError, match="not a regular file"):
        sc.build_manifest(repo, "HEAD", ["link"])
    with pytest.raises(sc.CapsuleError, match="exactly once"):
        sc.build_manifest(repo, "HEAD", ["missing.py"])


def test_unknown_schema_is_rejected(repo: Path) -> None:
    assert sc.verify_manifest(repo, {"schema": "other"}) == ["unknown capsule schema"]
