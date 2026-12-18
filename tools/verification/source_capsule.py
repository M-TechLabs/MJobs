"""Offline source capsule manifests bound to explicit Git blobs.

A capsule records, for an explicit list of repository paths at one commit, the
Git blob object id, file mode, byte length and SHA-256 of each file, together
with the commit and tree that contain them. Verification recomputes every value
from the repository object database; it never trusts recorded values and never
needs a network, a database or a service.

Usage:
  python -m tools.verification.source_capsule build --repo . --commit REV \
      --path a.py --path b.py --output capsule.json
  python -m tools.verification.source_capsule verify --repo . --manifest capsule.json

Only regular, non-symlink blobs (modes 100644 and 100755) are accepted. Paths must
be repository-relative POSIX paths without traversal, backslashes or duplicates.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

SCHEMA = "mjobs.source_capsule.v1"
ALLOWED_MODES = {"100644", "100755"}
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class CapsuleError(ValueError):
    """Raised when a capsule cannot be built or does not verify."""


def _git(repo: Path, *args: str) -> bytes:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=False,
    )
    if completed.returncode:
        detail = completed.stderr.decode("utf-8", "replace").strip()[-300:]
        raise CapsuleError(f"git {args[0]} failed: {detail}")
    return completed.stdout


def resolve_commit(repo: Path, rev: str) -> tuple[str, str]:
    """Return (commit sha, tree sha) for a revision, refusing ambiguous input."""
    commit = _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    commit_sha = commit.decode("ascii").strip()
    if not SHA1_RE.fullmatch(commit_sha):
        raise CapsuleError("revision did not resolve to a full commit id")
    tree_sha = _git(repo, "rev-parse", f"{commit_sha}^{{tree}}").decode("ascii").strip()
    if not SHA1_RE.fullmatch(tree_sha):
        raise CapsuleError("commit tree did not resolve to a full tree id")
    return commit_sha, tree_sha


def validate_paths(paths: Iterable[str]) -> list[str]:
    """Return sorted, validated repository-relative paths."""
    cleaned: list[str] = []
    for raw in paths:
        if not raw or "\\" in raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
            raise CapsuleError(f"unsafe path: {raw!r}")
        parts = raw.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise CapsuleError(f"unsafe path segment in: {raw!r}")
        cleaned.append(raw)
    if len(set(cleaned)) != len(cleaned):
        raise CapsuleError("duplicate paths are not allowed")
    if not cleaned:
        raise CapsuleError("at least one path is required")
    return sorted(cleaned)


def _entry_at(repo: Path, commit: str, path: str) -> tuple[str, str, str]:
    """Return (mode, object type, blob sha) for an exact path at a commit."""
    listing = _git(repo, "ls-tree", "-z", commit, "--", path)
    records = [item for item in listing.split(b"\0") if item]
    if len(records) != 1:
        raise CapsuleError(f"path is not present exactly once at commit: {path}")
    meta, _, name = records[0].partition(b"\t")
    if name.decode("utf-8", "replace") != path:
        raise CapsuleError(f"ls-tree returned an unexpected path for: {path}")
    mode, obj_type, blob = meta.decode("ascii").split(" ")
    return mode, obj_type, blob


def _digest_blob(repo: Path, blob: str) -> tuple[int, str]:
    content = _git(repo, "cat-file", "blob", blob)
    return len(content), hashlib.sha256(content).hexdigest()


def _manifest_digest(body: dict[str, Any]) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def build_manifest(repo: Path, rev: str, paths: Iterable[str]) -> dict[str, Any]:
    commit, tree = resolve_commit(repo, rev)
    entries = []
    for path in validate_paths(paths):
        mode, obj_type, blob = _entry_at(repo, commit, path)
        if obj_type != "blob" or mode not in ALLOWED_MODES:
            raise CapsuleError(f"path is not a regular file: {path} (mode {mode})")
        size, sha256 = _digest_blob(repo, blob)
        entries.append({"path": path, "mode": mode, "blob": blob,
                        "bytes": size, "sha256": sha256})
    body: dict[str, Any] = {"schema": SCHEMA, "commit": commit, "tree": tree,
                            "files": entries}
    body["manifest_sha256"] = _manifest_digest(body)
    return body


def verify_manifest(repo: Path, manifest: dict[str, Any]) -> list[str]:
    """Return a list of verification errors; an empty list means the capsule verifies."""
    errors: list[str] = []
    if manifest.get("schema") != SCHEMA:
        return ["unknown capsule schema"]
    commit = manifest.get("commit")
    tree = manifest.get("tree")
    files = manifest.get("files")
    if not isinstance(commit, str) or not SHA1_RE.fullmatch(commit):
        return ["capsule commit is not a full sha"]
    if not isinstance(tree, str) or not SHA1_RE.fullmatch(tree):
        return ["capsule tree is not a full sha"]
    if not isinstance(files, list) or not files:
        return ["capsule lists no files"]
    body = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    if manifest.get("manifest_sha256") != _manifest_digest(body):
        errors.append("manifest digest does not match its contents")
    try:
        live_commit, live_tree = resolve_commit(repo, commit)
    except CapsuleError as exc:
        return errors + [f"commit cannot be resolved: {exc}"]
    if live_commit != commit or live_tree != tree:
        errors.append("commit or tree does not match the repository")
    recorded_paths = [entry.get("path") for entry in files if isinstance(entry, dict)]
    if recorded_paths != sorted(recorded_paths) or len(set(recorded_paths)) != len(recorded_paths):
        errors.append("recorded paths are not sorted and unique")
    for entry in files:
        if not isinstance(entry, dict):
            errors.append("file entry is not an object")
            continue
        path = entry.get("path")
        try:
            validate_paths([path])
            mode, obj_type, blob = _entry_at(repo, commit, path)
            if obj_type != "blob" or mode not in ALLOWED_MODES:
                raise CapsuleError("not a regular file")
            if blob != entry.get("blob") or mode != entry.get("mode"):
                errors.append(f"blob or mode differs for {path}")
            size, sha256 = _digest_blob(repo, blob)
            if size != entry.get("bytes") or sha256 != entry.get("sha256"):
                errors.append(f"content digest differs for {path}")
            if not isinstance(entry.get("sha256"), str) or not SHA256_RE.fullmatch(entry["sha256"]):
                errors.append(f"recorded sha256 is malformed for {path}")
        except CapsuleError as exc:
            errors.append(f"{path}: {exc}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="write a capsule for explicit paths at a commit")
    build.add_argument("--repo", type=Path, default=Path("."))
    build.add_argument("--commit", required=True)
    build.add_argument("--path", action="append", required=True)
    build.add_argument("--output", type=Path, required=True)
    check = sub.add_parser("verify", help="verify a capsule offline against Git objects")
    check.add_argument("--repo", type=Path, default=Path("."))
    check.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            manifest = build_manifest(args.repo, args.commit, args.path)
            args.output.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                                   encoding="utf-8", newline="\n")
            print(f"wrote capsule for {manifest['commit']} with {len(manifest['files'])} files")
            return 0
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        errors = verify_manifest(args.repo, manifest)
    except (CapsuleError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if errors:
        for error in errors:
            print(f"FAIL: {error}")
        return 1
    print("PASS: capsule verifies against repository objects")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
