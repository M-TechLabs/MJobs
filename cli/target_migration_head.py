"""Read one Alembic head from a source tree or git archive without importing migrations."""
from __future__ import annotations

import argparse
import ast
from pathlib import Path
import re
import subprocess
import tarfile

_REVISION = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _literal_assignments(source: bytes, name: str):
    tree = ast.parse(source.decode("utf-8"), filename="<migration>")
    found = []
    for node in ast.walk(tree):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        value = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
        if value is None or not any(isinstance(target, ast.Name) and target.id == name for target in targets):
            continue
        found.append(ast.literal_eval(value))
    return found


def _revision_values(value, *, field: str) -> set[str]:
    if value is None:
        return set()
    values = value if isinstance(value, (tuple, list, set)) else (value,)
    if not all(isinstance(item, str) and _REVISION.fullmatch(item) for item in values):
        raise ValueError(f"Invalid migration {field}")
    return set(values)


def _heads(files: list[tuple[str, bytes]]) -> str:
    revisions: dict[str, set[str]] = {}
    for name, source in files:
        revision_values = _literal_assignments(source, "revision")
        if not revision_values:
            continue
        if len(revision_values) != 1:
            raise ValueError(f"Ambiguous revision declaration in {name}")
        revision = revision_values[0]
        if not isinstance(revision, str) or not _REVISION.fullmatch(revision) or revision in revisions:
            raise ValueError("Invalid or duplicate migration revision")
        down_values = _literal_assignments(source, "down_revision")
        depends_values = _literal_assignments(source, "depends_on")
        if len(down_values) > 1 or len(depends_values) > 1:
            raise ValueError(f"Ambiguous migration graph in {name}")
        parents = _revision_values(down_values[0] if down_values else None, field="down_revision")
        parents |= _revision_values(depends_values[0] if depends_values else None, field="depends_on")
        revisions[revision] = parents
    if not revisions:
        raise ValueError("No Alembic revisions found")
    unknown = {parent for parents in revisions.values() for parent in parents if parent not in revisions}
    if unknown:
        raise ValueError("Migration graph has an unknown parent")
    heads = set(revisions) - {parent for parents in revisions.values() for parent in parents}
    if len(heads) != 1:
        raise ValueError("Migration graph must have exactly one head")
    return next(iter(heads))


def head_from_source(root: Path) -> str:
    versions = root / "migrations" / "versions"
    if not versions.is_dir():
        raise ValueError("Migration source directory is missing")
    files = [(str(path), path.read_bytes()) for path in sorted(versions.rglob("*.py"))]
    return _heads(files)


def head_from_archive(repo: Path, sha: str) -> str:
    process = subprocess.Popen(
        ["git", "-C", str(repo), "archive", "--format=tar", sha],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    files = []
    assert process.stdout is not None
    try:
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for member in archive:
                parts = Path(member.name.replace("\\", "/")).parts
                if len(parts) < 3 or parts[0] != "migrations" or parts[1] != "versions" or not member.name.endswith(".py"):
                    continue
                if not member.isfile():
                    raise ValueError("Migration archive contains a non-regular source file")
                stream = archive.extractfile(member)
                if stream is None:
                    raise ValueError("Migration archive source could not be read")
                files.append((member.name, stream.read()))
    finally:
        process.stdout.close()
    if process.wait() != 0:
        raise RuntimeError("Git archive could not be read")
    return _heads(files)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source", type=Path)
    mode.add_argument("--repo", type=Path)
    parser.add_argument("--sha")
    args = parser.parse_args(argv)
    if args.repo is not None and not args.sha:
        parser.error("--repo requires --sha")
    try:
        result = head_from_source(args.source) if args.source is not None else head_from_archive(args.repo, args.sha)
        print(result)
        return 0
    except Exception:
        print("Unable to determine the target Alembic head", file=__import__("sys").stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
