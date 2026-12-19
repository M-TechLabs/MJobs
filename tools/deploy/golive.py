"""Guarded, exact-SHA MJobs deployment and isolated copy rehearsal.

The live project is intentionally not accepted by rehearsal.  Production use is
an explicit operator action after exact-SHA gates and a reviewed evidence file.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid

REPO = "MulattoTech/MJobs"
LIVE_PROJECT = "mjobs-micro"
WRITERS = ("api", "worker", "source-worker", "company-discovery-worker",
           "ai-worker", "document-worker", "scheduler", "migrate")
APP_SERVICES = ("api", "worker", "scheduler", "source-worker",
                "company-discovery-worker", "ai-worker", "document-worker", "migrate")
REQUIRED_CHECKS = ("CI / required", "MJobs deployment candidate")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def parse_icacls_acl(output: str, principal: str = r"MULATTECHBOX\Dylan") -> bool:
    """Require a matching file header and exactly one explicit Dylan grant line."""
    if not isinstance(output, str):
        return False
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    grants = [line for line in lines if re.match(r"^[^:]+:\([^)]*\)$", line)]
    allowed = re.compile(r"^" + re.escape(principal) + r":\((?:F|OI\)\(CI\)F)\)$", re.I)
    return len(grants) == 1 and bool(allowed.fullmatch(grants[0]))


def parse_psql_tuples(output: str, expected_columns: int | None = None) -> list[list[str]]:
    """Parse psql -A -t tuples only; ignore banners/row counts, reject noise."""
    rows = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or re.fullmatch(r"\(\d+ rows?\)", line):
            continue
        if re.fullmatch(r"(?:INSERT|UPDATE|DELETE|COPY|CREATE|ALTER|DROP|SET|BEGIN|COMMIT)(?:\s+.*)?", line, re.I):
            raise ValueError("psql returned a command tag instead of tuples")
        cols = line.split("|")
        if expected_columns is not None and len(cols) != expected_columns:
            raise ValueError("Unexpected psql tuple shape")
        rows.append(cols)
    if not rows:
        raise ValueError("No psql tuples returned")
    return rows


def parse_redirect(status: int, headers) -> str:
    """Accept only an Access login redirect; never follow it."""
    location = headers.get("Location", "") if hasattr(headers, "get") else ""
    if status != 302 or not isinstance(location, str):
        raise ValueError("Public endpoint is not an Access redirect")
    match = re.match(r"^https://[^/]+/cdn-cgi/access/login/[^/?#]+(?:[?#].*)?$", location, re.I)
    if not match:
        raise ValueError("Public redirect does not target Cloudflare Access login")
    return "access-302"


def deployment_gates(checks: dict[str, str], image_sha: str, release_sha: str) -> None:
    if any(checks.get(name) != "success" for name in REQUIRED_CHECKS):
        raise ValueError("Exact-SHA deployment checks are not green")
    if image_sha != release_sha:
        raise ValueError("Image and source SHA differ")


def database_mode(counts: dict[str, int], baseline: dict[str, int]) -> str:
    if set(counts) != set(baseline) or any(type(v) is not int or v < 0 for v in counts.values()):
        raise ValueError("Invalid table row-count inventory")
    return "baseline" if counts == baseline else "data-bearing"


def require_data_safety(mode: str, *, fresh_backup: bool, restore_proof: bool,
                        lossy_rehearsal: bool) -> None:
    if mode not in {"baseline", "data-bearing"}:
        raise ValueError("Unknown database mode")
    if mode == "data-bearing" and not (fresh_backup and restore_proof and lossy_rehearsal):
        raise ValueError("Data-bearing deployment requires fresh backup and both copy rehearsals")


def run(args, *, cwd=None, env=None, check=True, timeout=180):
    result = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True,
                            timeout=timeout, check=False, shell=False)
    if check and result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}): {Path(args[0]).name}")
    return result


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def private_acl(path: Path, principal: str) -> None:
    run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{principal}:(OI)(CI)F" if path.is_dir() else f"{principal}:(F)"], timeout=30)
    result = run(["icacls", str(path)], timeout=30)
    if not parse_icacls_acl(result.stdout, principal):
        raise RuntimeError("Owner-only ACL verification failed")


def stage_release(repo: Path, sha: str, root: Path, env_source: Path, principal: str) -> Path:
    if not SHA_RE.fullmatch(sha):
        raise ValueError("SHA must be a full lowercase commit hash")
    root.mkdir(parents=True, exist_ok=False)
    private_acl(root, principal)
    target = root / sha
    # Use git's archive file mode to avoid buffering binary archive bytes in memory.
    archive_file = root / "source.tar"
    run(["git", "archive", "--format=tar", "-o", str(archive_file), sha], cwd=repo, timeout=180)
    target.mkdir()
    run(["tar", "-xf", str(archive_file), "-C", str(target)], timeout=180)
    archive_file.unlink()
    overlay = target / "compose.micro.yml"
    shutil.copy2(repo / "infra/deploy/windows/compose.micro.yml", overlay)
    shutil.copy2(env_source, target / ".env")
    private_acl(target, principal)
    private_acl(target / ".env", principal)
    expected = run(["git", "rev-parse", f"{sha}:compose.yml"], cwd=repo, timeout=30).stdout.strip()
    blob = run(["git", "hash-object", str(target / "compose.yml")], cwd=repo, timeout=30).stdout.strip()
    if blob != expected:
        raise RuntimeError("Staged compose hash mismatch")
    if sha256(overlay) != sha256(repo / "infra/deploy/windows/compose.micro.yml"):
        raise RuntimeError("Staged production compose overlay mismatch")
    return target


def access_probe(url: str) -> str:
    request = urllib.request.Request(url, method="GET")
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        response = opener.open(request, timeout=15)
    except urllib.error.HTTPError as error:
        return parse_redirect(error.code, error.headers)
    return parse_redirect(response.status, response.headers)


def inspect_plan(sha: str) -> dict:
    return {"sha": sha, "project": LIVE_PROJECT, "mode": "read-only plan",
            "steps": ["exact-SHA CI and Deployment candidate gates",
                      "stage protected release and verify compose hashes/ACL",
                      "verify live endpoints, updater, database, queues and backup",
                      "classify baseline/data-bearing and require copy rehearsals",
                      "guarded migration; explicit writers stop/start; verify or rollback"],
            "live_mutation": False}


def compose(project: str, release: Path, *args, env: dict) -> subprocess.CompletedProcess:
    if project == LIVE_PROJECT:
        raise ValueError("Live project requires the separate production command")
    return run(["docker", "compose", "-p", project, "--env-file", str(release / ".env"),
                "-f", str(release / "compose.yml"), "-f", str(release / "compose.micro.yml"), *args],
               env=env, cwd=release, timeout=7200)


def ensure_migrate_identity(project: str, release: Path, env: dict) -> bool:
    """Create the stopped one-shot service identity before guarded migration."""
    result = compose(project, release, "ps", "--all", "--services", env=env)
    services = {line.strip() for line in result.stdout.splitlines() if line.strip()}
    if "migrate" in services:
        return False
    compose(project, release, "up", "--no-start", "--no-deps", "migrate", env=env)
    return True


def rehearsal(args) -> dict:
    """Create a uniquely named copy stack, exercise explicit start/stop and always clean it."""
    token = uuid.uuid4().hex[:10]
    project = f"mjobs-golive-copy-{token}"
    if project == LIVE_PROJECT or not project.startswith("mjobs-golive-copy-"):
        raise RuntimeError("Unsafe rehearsal project name")
    principal = args.owner
    temp_root = Path(tempfile.mkdtemp(prefix=f"mjobs-golive-copy-{token}-", dir=args.temp_parent))
    private_acl(temp_root, principal)
    release = None
    cleanup = "NOT_RUN"
    try:
        release = stage_release(args.repo, args.sha, temp_root / "release-root", args.env_file, principal)
        env = os.environ.copy()
        env.update({"MJOBS_PORT": str(args.port), "MJOBS_OPERATION_MODE": "FIXTURE",
                    "MJOBS_COMPOSE_MOCK": "1", "MJOBS_PUBLIC_HOST": "localhost",
                    "MJOBS_NOTIFICATIONS_ENABLED": "0", "MJOBS_DEPLOY_SHA": args.sha,
                    "MJOBS_IMAGE": f"mjobs-micro:sha-{args.sha}"})
        compose(project, release, "config", "--quiet", env=env)
        # Copy-only rehearsal uses a bounded disposable project, and never overlays notifications.
        migrate_created = ensure_migrate_identity(project, release, env)
        compose(project, release, "up", "-d", "--no-build", "--no-deps", "--wait",
                "--wait-timeout", "150", *APP_SERVICES, env=env)
        result = {"result": "PASS", "project": project, "sha": args.sha,
                  "release_compose_sha256": sha256(release / "compose.yml"),
                  "migrate_identity_created": migrate_created, "port": args.port, "cleanup": "pending"}
    finally:
        try:
            if release:
                # Project-scoped cleanup only; no global prune or live project reference.
                run(["docker", "compose", "-p", project, "-f", str(release / "compose.yml"),
                     "-f", str(release / "compose.micro.yml"), "down", "--volumes", "--remove-orphans"],
                    cwd=release, timeout=600, check=True)
            cleanup = "PASS"
        finally:
            if temp_root.exists():
                shutil.rmtree(temp_root)
    result["cleanup"] = cleanup
    return result


def production_guard(args) -> None:
    if args.project != LIVE_PROJECT:
        raise ValueError("Production deployment requires project mjobs-micro")
    raise RuntimeError("Production execution is disabled in this tool build; use --plan or --rehearsal")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--rehearsal", action="store_true")
    mode.add_argument("--deploy", action="store_true")
    parser.add_argument("--sha", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--env-file", type=Path, default=Path(r"H:\MJobs-Local\secrets\mjobs-micro-NEW-env"))
    parser.add_argument("--temp-parent", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--owner", default=r"MULATTECHBOX\Dylan")
    parser.add_argument("--port", type=int, default=18961)
    parser.add_argument("--project", default=LIVE_PROJECT)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args(argv)
    if not SHA_RE.fullmatch(args.sha):
        parser.error("--sha must be a full lowercase commit hash")
    try:
        result = inspect_plan(args.sha) if args.plan else rehearsal(args) if args.rehearsal else production_guard(args)
        encoded = json.dumps(result, indent=2, sort_keys=True) + "\n"
        if args.evidence:
            args.evidence.parent.mkdir(parents=True, exist_ok=True)
            args.evidence.write_text(encoded, encoding="utf-8")
        print(encoded, end="")
        return 0
    except Exception as error:
        print(f"DEPLOY_REFUSED {type(error).__name__}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
