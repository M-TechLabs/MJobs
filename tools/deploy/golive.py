"""Deprecated read-only go-live planner and parsing regression utilities.

Deployment execution is owned by infra/deploy/windows/deploy_sha.ps1. This
module intentionally exposes no Docker, staging, ACL mutation, or deploy mode.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from urllib.parse import urlsplit

REQUIRED_CHECKS = ("CI / required", "Deployment / candidate")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def parse_icacls_acl(output: str, principal: str = r"MULATTOTECHBOX\Dylan") -> bool:
    """Require exactly one owner ACE, including when icacls joins it to the path."""
    if not isinstance(output, str):
        return False
    ace = re.compile(r"(?:^|\s)(?P<identity>[A-Za-z0-9_. -]+\\[A-Za-z0-9_$ .-]+):(?P<rights>(?:\([A-Z,]+\))+)$", re.I)
    grants = []
    for line in output.splitlines():
        match = ace.search(line.rstrip())
        if match:
            grants.append((match.group("identity").strip(), match.group("rights")))
    allowed = re.compile(r"^(?:\(F\)|\(OI\)\(CI\)\(F\))$", re.I)
    return len(grants) == 1 and grants[0][0].casefold() == principal.casefold() and bool(allowed.fullmatch(grants[0][1]))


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


def parse_redirect(status: int, headers, public_host: str) -> str:
    """Accept only an Access login redirect; never follow it."""
    location = headers.get("Location", "") if hasattr(headers, "get") else ""
    if status != 302 or not isinstance(location, str) or not isinstance(public_host, str):
        raise ValueError("Public endpoint is not an Access redirect")
    if not re.fullmatch(r"(?i)(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", public_host):
        raise ValueError("Public host is not a valid DNS name")
    try:
        target = urlsplit(location)
        port = target.port
    except ValueError:
        raise ValueError("Public redirect URL is invalid") from None
    if (target.scheme.lower() != "https" or target.username or target.password or port not in (None, 443)
            or not re.fullmatch(r"(?:[a-z0-9-]+\.)+cloudflareaccess\.com", target.hostname or "", re.I)
            or target.path.casefold() != f"/cdn-cgi/access/login/{public_host}".casefold()):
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


def inspect_plan(sha: str) -> dict:
    return {"sha": sha, "mode": "read-only plan", "controller": "infra/deploy/windows/deploy_sha.ps1",
            "steps": ["exact-SHA CI and Deployment candidate gates",
                      "stage protected release and verify compose hashes/ACL",
                      "verify live endpoints, updater, database, queues and backup",
                      "classify baseline/data-bearing and require copy rehearsals",
                      "guarded migration; explicit writers stop/start; verify or rollback"],
            "live_mutation": False}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", action="store_true", required=True,
                        help="print a read-only outline; execution is handled by deploy_sha.ps1")
    parser.add_argument("--sha", required=True)
    args = parser.parse_args(argv)
    if not SHA_RE.fullmatch(args.sha):
        parser.error("--sha must be a full lowercase commit hash")
    try:
        print(json.dumps(inspect_plan(args.sha), indent=2, sort_keys=True))
        return 0
    except Exception as error:
        print(f"PLAN_REFUSED {type(error).__name__}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
