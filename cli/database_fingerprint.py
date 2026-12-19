"""Hash a streamed PostgreSQL data-only dump without exposing database bytes."""
from __future__ import annotations

import argparse
import hashlib
import re
import subprocess


def fingerprint(project: str, *, popen=subprocess.Popen) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project):
        raise ValueError("Invalid Compose project")
    process = popen(
        ["docker", "exec", f"{project}-postgres-1", "pg_dump", "-U", "mjobs", "-d", "mjobs",
         "--data-only", "--no-owner", "--no-privileges"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    if process.stdout is None:
        raise RuntimeError("Database dump stream is unavailable")
    digest = hashlib.sha256()
    try:
        while True:
            chunk = process.stdout.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    finally:
        process.stdout.close()
    if process.wait() != 0:
        raise RuntimeError("Database data fingerprint failed")
    return digest.hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)
    try:
        print(fingerprint(args.project))
        return 0
    except Exception:
        print("Unable to fingerprint database data", file=__import__("sys").stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
