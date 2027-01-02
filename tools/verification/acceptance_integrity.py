"""Read-only acceptance census. Pointers and matching bytes are never test passes.

Use --github to collect public issue/Project metadata, or --snapshot to replay a
previous capture. Output is an adjudication aid; this module never changes the
canonical matrices or provider state and never executes evidence commands.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import NamedTuple

from tools.mjobs_reconcile_planning import validate_reference_classification_overrides
from tools.verification.repository_provenance import GITHUB_PROVENANCE_ROOTS

REPOSITORY = "M-TechLabs/MJobs"
PROJECT_QUERY = '''query($endCursor:String){user(login:"MulattoTech"){
projectV2(number:1){items(first:100,after:$endCursor){totalCount
pageInfo{hasNextPage endCursor} nodes{id content{... on Issue{number
repository{nameWithOwner}}} fieldValues(first:100){nodes{
... on ProjectV2ItemFieldSingleSelectValue{name field{... on ProjectV2SingleSelectField{name}}}
... on ProjectV2ItemFieldTextValue{text field{... on ProjectV2Field{name}}}
} pageInfo{hasNextPage}}}}}}}'''
SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
TEST_PATH = re.compile(r"\btests/[\w./-]+\.py(?:\:[\w:.[\]-]+)?")
PROVENANCE_ROOT_RE = "|".join(map(re.escape, GITHUB_PROVENANCE_ROOTS))
PUBLIC_URL = re.compile(rf"(?:{PROVENANCE_ROOT_RE})(?:actions/[^\s\"<>]+|pull/\d+)")
REQUIREMENT = re.compile(r"\bMJ-(?:REQ|REF)-\d+(?:\.[A-Z]\d+)?\b")


def read_local_json(root: Path, relative: str):
    target = (root / relative).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError("Evidence path escapes repository")
    return json.loads(target.read_text(encoding="utf-8-sig"))


def read_evidence(root: Path, relative: str) -> dict:
    target = (root / relative).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError("Evidence path escapes repository")
    if target.suffix.lower() == ".md":
        return {"text": target.read_text(encoding="utf-8-sig")}
    return read_local_json(root, relative)


def project_items(pages: list[dict]) -> dict[int, dict]:
    """Reject incomplete or inconsistent snapshots, including nested truncation."""
    if not pages:
        raise ValueError("Missing Project pages")
    seen, cursors, result = set(), set(), {}
    total = None
    for index, page in enumerate(pages):
        if page.get("errors"):
            raise ValueError("GraphQL reported errors")
        connection = page["data"]["user"]["projectV2"]["items"]
        if total is None:
            total = connection["totalCount"]
        if total != connection["totalCount"]:
            raise ValueError("Project changed during pagination")
        info = connection["pageInfo"]
        if info["hasNextPage"] != (index < len(pages) - 1):
            raise ValueError("Incomplete Project pagination")
        if info["endCursor"] in cursors or (not connection["nodes"] and total):
            raise ValueError("Repeated or empty Project page")
        cursors.add(info["endCursor"])
        for item in connection["nodes"]:
            if item["id"] in seen:
                raise ValueError("Duplicate Project item")
            seen.add(item["id"])
            if item["fieldValues"]["pageInfo"]["hasNextPage"]:
                raise ValueError("Incomplete Project field pagination")
            content = item.get("content") or {}
            if content.get("repository", {}).get("nameWithOwner") != REPOSITORY:
                continue
            number = content["number"]
            if number in result:
                raise ValueError("Duplicate issue in Project")
            result[number] = {v["field"]["name"]: v.get("name", v.get("text"))
                              for v in item["fieldValues"]["nodes"] if v.get("field")}
    if len(seen) != total:
        raise ValueError("Project count does not match fetched items")
    return result


def lifecycle_flags(row: dict, issue: dict | None, project: dict | None) -> list[str]:
    flags = []
    if issue is None:
        flags.append("ISSUE_MISSING")
    elif issue.get("state", "").upper() == "CLOSED" and row["status"] != "PASS":
        flags.append("CLOSED_WITHOUT_PASS")
    if project is None:
        flags.append("PROJECT_ITEM_MISSING")
    else:
        if project.get("Status") == "Done" and row["status"] != "PASS":
            flags.append("PROJECT_DONE_WITHOUT_PASS")
        if project.get("Acceptance") != row["status"]:
            flags.append("PROJECT_ACCEPTANCE_DRIFT")
        if project.get("Priority") != row["priority"]:
            flags.append("PROJECT_PRIORITY_DRIFT")
    return flags


def compare_issue_contract(seed: str, body: str | None, identifier: str) -> dict:
    """Compare the entire seeded contract, allowing only bounded dated context.

    Never compare just the authoritative prose: identity, metadata, delivery
    clauses and traceability must all survive byte-for-byte after CRLF
    normalization. A recognized implementation preface is informational only.
    Unknown Markdown/HTML wrappers or ambiguous sections remain discrepancies.
    """
    result = {"matches": False, "basis": "DIFFERS_OR_AMBIGUOUS",
              "issue_body_sha256": hashlib.sha256(body.encode()).hexdigest()
              if isinstance(body, str) else None}
    if not isinstance(seed, str) or not isinstance(body, str):
        return result
    seed, body = (value.replace("\r\n", "\n").strip() for value in (seed, body))
    marker = f"<!-- mj-requirement:{identifier} -->"
    identity = f"Requirement-ID: `{identifier}`"
    sections = re.findall(r"^## .+$", seed, re.MULTILINE)
    required = {"## Child requirement", "## Acceptance"} if "## Child requirement" in sections else {
        "## Requirement", "## Authoritative requirement text", "## Delivery contract", "## Traceability"}
    if (not seed.startswith(marker + "\n") or not required.issubset(sections)
            or len(sections) != len(set(sections))):
        return result
    for text in (seed, body):
        if (len(re.findall(r"mj-requirement\s*:", text, re.IGNORECASE)) != 1
                or len(re.findall(rf"^{re.escape(marker)}$", text, re.MULTILINE)) != 1
                or len(re.findall(r"^[ \t]*Requirement-ID\s*:", text, re.MULTILINE | re.IGNORECASE)) != 1
                or len(re.findall(rf"^{re.escape(identity)}$", text, re.MULTILINE)) != 1):
            return result
    start = body.index(marker)
    if body[start:] != seed:
        return result
    prefix = body[:start].strip()
    if not prefix:
        return {**result, "matches": True, "basis": "EXACT_SEED"}
    # Intentionally narrow: the known dated implementation-note format, with
    # a separator before the seed. More formats require explicit reviewed tests.
    heading = re.fullmatch(r"## Current implementation \u2014 (\d{4}-\d{2}-\d{2})", prefix.splitlines()[0])
    if not heading or not prefix.endswith("\n\n---"):
        return result
    try:
        datetime.strptime(heading.group(1), "%Y-%m-%d")
    except ValueError:
        return result
    prose = "\n".join(prefix.splitlines()[1:-2])
    if (not prose.strip() or re.search(r"^[ \t]*#{1,6}[ \t]", prose, re.MULTILINE)
            or re.search(r"^[ \t]*(?:`{3,}|~{3,})", prose, re.MULTILINE)
            or "<" in prose or ">" in prose):
        return result
    return {**result, "matches": True, "basis": "SEED_WITH_DATED_CONTEXT",
            "context_date": heading.group(1),
            "normalized_context_sha256": hashlib.sha256(prefix.encode()).hexdigest()}


def _walk(value):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


class _References(NamedTuple):
    hashes: set[tuple[str, str]]
    tests: set[str]
    revisions: set[str]
    urls: set[str]


def _references(document: dict) -> _References:
    """Extract recorded identities without treating arbitrary prose as execution."""
    hashes, tests, revisions, urls = set(), set(), set(), set()
    for value in _walk(document):
        if isinstance(value, dict):
            digest = value.get("sha256")
            if (isinstance(value.get("path"), str) and isinstance(digest, str)
                    and SHA256.fullmatch(digest)):
                hashes.add((value["path"], digest.lower()))
            for key, child in value.items():
                if isinstance(child, str) and "/" in key and SHA256.fullmatch(child):
                    hashes.add((key, child.lower()))
                if isinstance(child, str) and re.fullmatch(r"[0-9a-f]{40}", child):
                    if any(word in key.lower() for word in ("commit", "revision", "head", "candidate", "base", "sha")) and "tree" not in key.lower():
                        revisions.add(child)
        elif isinstance(value, str):
            tests.update(TEST_PATH.findall(value.replace("\\", "/")))
            tests.update(m.group(0).replace(".", "/") + ".py"
                         for m in re.finditer(r"\btests\.(?:unit|integration|browser)\.test_\w+", value))
            urls.update(PUBLIC_URL.findall(value))
    tests.update(path for path, _ in hashes if path.startswith("tests/"))
    return _References(hashes, tests, revisions, urls)


def evidence_identity(document: dict, sources: dict[str, bytes]) -> dict:
    return _identity(_references(document), sources)


def _identity(refs: _References, sources: dict[str, bytes]) -> dict:
    hashes, tests, revisions, urls = refs
    counts = Counter({"matched": 0, "drifted": 0, "missing": 0})
    drifted = []
    for path, expected in sorted(hashes):
        actual = hashlib.sha256(sources[path]).hexdigest() if path in sources else None
        state = "missing" if actual is None else "matched" if actual == expected else "drifted"
        counts[state] += 1
        if state != "matched":
            drifted.append(path)
    return {
        "proof": "HISTORICAL_POINTERS_ONLY", "revisions": sorted(revisions),
        "source_hashes": dict(counts), "changed_or_missing_paths": sorted(set(drifted)),
        "tests": [{"path": test, "recorded_sha256": sorted(digest for path, digest in hashes
                                                           if path == test.split('::')[0]),
                   "current_sha256": hashlib.sha256(sources[test.split('::')[0]]).hexdigest()
                   if test.split('::')[0] in sources else None} for test in sorted(tests)],
        "check_urls": sorted(url for url in urls if "/actions/" in url),
        "pr_urls": sorted(url for url in urls if "/pull/" in url),
    }


# Local baseline: ~0.20s / 21.4MB for all Git blobs, ~0.06s for history.
# Allow substantial cold-disk/provider headroom without an unbounded census.
COMMAND_TIMEOUT_SECONDS = 60.0
MAX_COMMAND_OUTPUT_BYTES = 128 * 1024 * 1024
MAX_COMMAND_INPUT_BYTES = 8 * 1024 * 1024
_COMMAND_POLL_SECONDS = .001


class AuditCommandError(RuntimeError):
    """Explicitly incomplete census; never evidence of acceptance or absence."""


def _run(args: list[str], root: Path | None = None, *, input_data: bytes | None = None) -> bytes:
    """Own nonblocking pipes and child lifetime under one monotonic deadline.

    No reader/writer threads can remain blocked after the child exits. Python
    3.12 supports nonblocking anonymous pipes on Windows as well as POSIX.
    Command output is bounded in memory and never included in error messages.
    """
    if input_data is not None and len(input_data) > MAX_COMMAND_INPUT_BYTES:
        raise AuditCommandError("COMMAND_INPUT_LIMIT")
    deadline = time.monotonic() + COMMAND_TIMEOUT_SECONDS
    try:
        process = subprocess.Popen(args, cwd=root,
                                   stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        raise AuditCommandError("COMMAND_START_FAILED") from None
    buffers = {process.stdout: bytearray(), process.stderr: bytearray()}
    readers = set(buffers)
    written, captured = 0, 0

    def check_deadline():
        if time.monotonic() >= deadline:
            raise AuditCommandError("COMMAND_TIMEOUT")

    try:
        try:
            for stream in (*readers, process.stdin):
                if stream is not None:
                    os.set_blocking(stream.fileno(), False)
        except OSError:
            raise AuditCommandError("COMMAND_PIPE_SETUP_FAILED") from None
        while True:
            check_deadline()
            progress = False
            if process.stdin is not None and not process.stdin.closed:
                if written == len(input_data):
                    process.stdin.close()
                else:
                    try:
                        written += os.write(process.stdin.fileno(), input_data[written:written + 65536])
                        progress = True
                    except BlockingIOError:
                        pass
                    except OSError:
                        raise AuditCommandError("COMMAND_INPUT_INCOMPLETE") from None
            for stream in tuple(readers):
                # Bounded draining prevents one noisy pipe from starving the
                # other pipe, stdin, or the total deadline.
                for _ in range(16):
                    check_deadline()
                    try:
                        chunk = os.read(stream.fileno(), min(65536, MAX_COMMAND_OUTPUT_BYTES - captured + 1))
                    except BlockingIOError:
                        break
                    except OSError:
                        raise AuditCommandError("COMMAND_PIPE_FAILED") from None
                    if not chunk:
                        readers.remove(stream)
                        stream.close()
                        break
                    captured += len(chunk)
                    if captured > MAX_COMMAND_OUTPUT_BYTES:
                        raise AuditCommandError("COMMAND_OUTPUT_LIMIT")
                    buffers[stream].extend(chunk)
                    progress = True
            if process.poll() is not None and not readers:
                if input_data is not None and written != len(input_data):
                    raise AuditCommandError("COMMAND_INPUT_INCOMPLETE")
                if process.returncode:
                    raise AuditCommandError(f"COMMAND_FAILED (exit={process.returncode})")
                return bytes(buffers[process.stdout])
            if not progress:
                time.sleep(min(_COMMAND_POLL_SECONDS, max(0, deadline - time.monotonic())))
    finally:
        # Reap only the subprocess created by this invocation, never shared Git.
        try:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            raise AuditCommandError("COMMAND_REAP_FAILED") from None
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()


def git_sources(root: Path, revision: str, *, paths: set[str] | None = None) -> dict[str, bytes]:
    """Validate the full tree, then read complete Git bytes for selected paths."""
    tree = _run(["git", "ls-tree", "-rz", revision], root)
    entries = {}
    try:
        if tree and not tree.endswith(b"\0"):
            raise ValueError("truncated tree")
        for line in tree.split(b"\0"):
            if line:
                meta, path = line.split(b"\t", 1)
                mode, kind, oid = meta.split()
                if not re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", oid):
                    raise ValueError("invalid object identity")
                if kind == b"blob":
                    name = path.decode("utf-8")
                    if not name or name in entries:
                        raise ValueError("ambiguous path")
                    entries[name] = oid
    except (ValueError, UnicodeError):
        raise AuditCommandError("GIT_TREE_MALFORMED") from None
    oids = list(dict.fromkeys(entries.values()))
    # Keep the original whole-inventory input bound even for a sparse request.
    if sum(len(oid) + 1 for oid in oids) > MAX_COMMAND_INPUT_BYTES:
        raise AuditCommandError("COMMAND_INPUT_LIMIT")
    if paths is not None:
        entries = {path: oid for path, oid in entries.items() if path in paths}
        oids = list(dict.fromkeys(entries.values()))
    if not oids:
        return {}
    response = _run(["git", "cat-file", "--batch"], root,
                    input_data=b"\n".join(oids) + b"\n")
    blobs, offset = {}, 0
    try:
        for oid in oids:
            end = response.index(b"\n", offset)
            returned_oid, kind, raw_size = response[offset:end].split()
            if returned_oid != oid or kind != b"blob" or not raw_size.isdigit():
                raise ValueError("invalid batch identity")
            size = int(raw_size)
            stop = end + 1 + size
            if stop >= len(response) or response[stop:stop + 1] != b"\n":
                raise ValueError("truncated batch body")
            blobs[oid] = response[end + 1:stop]
            offset = stop + 1
        if offset != len(response):
            raise ValueError("unexpected trailing batch output")
    except ValueError:
        raise AuditCommandError("GIT_BATCH_MALFORMED") from None
    return {path: blobs[oid] for path, oid in entries.items()}


def capture_provider() -> dict:
    pages = json.loads(_run(["gh", "api", "graphql", "--paginate", "--slurp", "-f", "query=" + PROJECT_QUERY]))
    project_items(pages)
    issue_pages = json.loads(_run(["gh", "api", "--paginate", "--slurp",
                                  f"repos/{REPOSITORY}/issues?state=all&per_page=100"]))
    issues = [issue for page in issue_pages for issue in page if "pull_request" not in issue]
    pull_pages = json.loads(_run(["gh", "api", "--paginate", "--slurp",
                                 f"repos/{REPOSITORY}/pulls?state=all&per_page=100"]))
    return {"captured_at": datetime.now(timezone.utc).isoformat(), "project_pages": pages,
            "issues": issues, "pulls": [pull for page in pull_pages for pull in page]}


def pr_lineage(identifier: str, issue_number: int, pulls: list[dict]) -> list[dict]:
    """Text correlation is discoverability, never scope or acceptance proof."""
    result = []
    for pull in pulls:
        text = pull.get("title", "") + "\n" + (pull.get("body") or "")
        if identifier in REQUIREMENT.findall(text) or re.search(rf"(?<!\w)#{issue_number}(?!\d)", text):
            result.append({"number": pull["number"], "url": pull["html_url"],
                           "head_sha": pull["head"]["sha"], "merge_sha": pull.get("merge_commit_sha"),
                           "merged_at": pull.get("merged_at"), "basis": "TEXT_REFERENCE_ONLY"})
    return result


def commit_lineage(root: Path, revision: str) -> dict[str, list[str]]:
    raw = _run(["git", "log", revision, "--format=%H%x00%B%x00"], root).decode("utf-8")
    parts = raw.split("\0")
    result = {}
    for index in range(0, len(parts) - 1, 2):
        commit, body = parts[index].strip(), parts[index + 1]
        for identifier in set(REQUIREMENT.findall(body)):
            result.setdefault(identifier, []).append(commit)
    return result


def _evidence_index(root: Path, revision: str, canonical: dict) -> dict:
    # Use the same extracted references for selection and comparison. Any path,
    # including a binary artifact, can be named by a recorded digest.
    evidence, pending = {}, {}
    paths = set()
    for _, entry in sorted(canonical.items()):
        for path in entry.get("evidence", []):
            if path in evidence:
                continue
            try:
                document = read_evidence(root, path)
                digest = hashlib.sha256((root / path).read_bytes()).hexdigest()
                refs = _references(document)
            except (OSError, ValueError):
                evidence[path] = {"proof": "MISSING_OR_INVALID_RECORD"}
                continue
            evidence[path] = {"record_sha256": digest}
            pending[path] = refs
            paths.update(name for name, _ in refs.hashes)
            paths.update(test.split("::")[0] for test in refs.tests)

    sources = git_sources(root, revision, paths=paths)
    for path, refs in pending.items():
        evidence[path].update(_identity(refs, sources))
    return evidence


def build_census(root: Path, snapshot: dict | None = None) -> dict:
    revision = _run(["git", "rev-parse", "HEAD"], root).decode().strip()
    commits = commit_lineage(root, revision)
    matrix = read_local_json(root, "planning/CAPABILITY_MATRIX.json")
    reference = read_local_json(root, "planning/REFERENCE_GAP_MATRIX.json")
    index = read_local_json(root, "planning/REQUIREMENT_INDEX.json")
    original_map = read_local_json(root, "planning/GITHUB_ISSUE_MAP.json")["issues"]
    reference_map = read_local_json(root, "planning/REFERENCE_GAP_ISSUE_MAP.json")["issues"]
    seeds = [json.loads(line) for line in (root / "planning/ISSUE_SEED.jsonl").read_text(
        encoding="utf-8-sig").splitlines() if line.strip()]
    seed_by_id = {s["id"]: s for s in seeds}
    canonical = {r["requirement_id"]: r for r in matrix["requirements"]}
    if (len(seeds) != 366 or len(seed_by_id) != 366 or len(matrix["requirements"]) != 366
            or set(canonical) != set(seed_by_id)):
        raise ValueError("Original census must cover exactly 366 distinct seed requirements")
    expected_ref = {f"MJ-REF-{n:03d}" for n in range(1, 60)}
    if (len(reference["canonical_ids"]) != 59 or set(reference["canonical_ids"]) != expected_ref
            or set(reference["result_by_id"]) != expected_ref):
        raise ValueError("Supplemental census must cover exactly 59 distinct requirements")
    valid_areas = {path.stem for path in (root / "docs/spec/areas").glob("*.md")}
    overrides = validate_reference_classification_overrides(
        reference, expected_ref, valid_areas=valid_areas)
    if set(original_map) != set(canonical) or set(reference_map) != expected_ref:
        raise ValueError("Issue map coverage mismatch")
    canonical.update(reference["result_by_id"])
    issue_map = {**original_map, **reference_map}
    index_by_id = {r["id"]: r for r in index["requirements"]}
    if len(index["requirements"]) != 425 or set(index_by_id) != set(canonical):
        raise ValueError("Compact index coverage mismatch")
    projects = project_items(snapshot["project_pages"]) if snapshot else {}
    issues = {i["number"]: i for i in snapshot["issues"]} if snapshot else {}
    if snapshot and len(issues) != len(snapshot["issues"]):
        raise ValueError("Duplicate issue in snapshot")
    evidence = _evidence_index(root, revision, canonical)
    rows = []
    for rid, entry in sorted(canonical.items()):
        seed = seed_by_id.get(rid)
        feature = reference.get("commercial_features", {}).get(rid, {})
        override = overrides.get(rid, {})
        issue = issues.get(issue_map[rid])
        project = projects.get(issue_map[rid])
        priority = seed["priority"] if seed else override.get("priority", feature.get("priority", "P3"))
        area = seed["domain"] if seed else override.get(
            "owner_area", feature.get("owner_area", "untriaged"))
        row = {"id": rid, "issue": issue_map[rid], "priority": priority, "area": area,
               "status": entry["result"], "evidence": entry.get("evidence", []),
               "proposed_state": entry["result"], "fresh_acceptance": "NOT_RUN"}
        row["priority_basis"] = ("ISSUE_SEED" if seed else "CLASSIFICATION_OVERRIDE" if override
                                  else "COMMERCIAL_CONTRACT" if feature.get("priority")
                                  else "INFERRED_DEFAULT_REQUIRES_TRIAGE")
        row["implementation_lineage"] = {
            "basis": "TEXT_REFERENCE_ONLY_NOT_ACCEPTANCE", "commits": commits.get(rid, []),
            "pulls": pr_lineage(rid, issue_map[rid], snapshot.get("pulls", [])) if snapshot else [],
        }
        flags = lifecycle_flags(row, issue, project) if snapshot else ["PROVIDER_NOT_QUERIED"]
        if row["priority_basis"] == "INFERRED_DEFAULT_REQUIRES_TRIAGE" and "PROJECT_PRIORITY_DRIFT" in flags:
            flags.remove("PROJECT_PRIORITY_DRIFT")
            flags.append("INFERRED_PRIORITY_DIFFERS_FROM_PROJECT")
        indexed = index_by_id[rid]
        if any(indexed.get(key) != row[key] for key in ("status", "priority", "issue", "area")):
            flags.append("INDEX_DRIFT")
        contract = seed["body"] if seed else (issue or {}).get("body", "")
        row["contract"] = {"sha256": hashlib.sha256(contract.encode()).hexdigest() if contract else None,
                           "source": "ISSUE_SEED" if seed else "GITHUB_ISSUE",
                           "source_lines": seed.get("source_lines") if seed else None,
                           "spec": f"docs/spec/areas/{seed['domain']}.md" if seed else None}
        if not contract:
            flags.append("CONTRACT_NOT_CAPTURED")
        if issue:
            row["issue_state"] = {k: issue.get(k) for k in ("state", "state_reason", "closed_at")}
            if seed:
                comparison = compare_issue_contract(contract, issue.get("body"), rid)
                row["contract"]["issue_comparison"] = comparison
                if not comparison["matches"]:
                    flags.append("ISSUE_CONTRACT_DIFFERS")
            row["issue_labels"] = sorted(label["name"] for label in issue.get("labels", [])
                                         if label["name"].startswith(("acceptance:", "priority:")))
        row["project"] = {key: project.get(key) for key in ("Status", "Acceptance", "Priority")} if project else None
        for path in row["evidence"]:
            if evidence[path]["proof"] == "MISSING_OR_INVALID_RECORD":
                flags.append("EVIDENCE_MISSING_OR_INVALID")
        if row["status"] == "PASS" and not row["evidence"]:
            flags.append("PASS_WITHOUT_EVIDENCE")
            row["proposed_state"] = "NOT_RUN"
        if row["evidence"]:
            if any(evidence[p].get("source_hashes", {}).get("drifted") for p in row["evidence"]):
                flags.append("HISTORICAL_SOURCE_DRIFT")
            if not any(evidence[p].get("tests") for p in row["evidence"]):
                flags.append("TEST_IDENTITY_NOT_EXTRACTED")
        row["flags"] = sorted(set(flags))
        row["uncertainty"] = "Full contract not re-executed; historical drift is not disproof. Root adjudication required."
        rows.append(row)
    return {
        "schema_version": 1, "source_revision": revision,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider_captured_at": snapshot.get("captured_at") if snapshot else None,
        "input_sha256": {path: hashlib.sha256((root / path).read_bytes()).hexdigest()
                         for path in ("planning/CAPABILITY_MATRIX.json", "planning/REFERENCE_GAP_MATRIX.json",
                                      "planning/REQUIREMENT_INDEX.json", "planning/ISSUE_SEED.jsonl",
                                      "planning/GITHUB_ISSUE_MAP.json", "planning/REFERENCE_GAP_ISSUE_MAP.json")},
        "summary": {"original": dict(Counter(r["status"] for r in rows if r["id"].startswith("MJ-REQ"))),
                    "supplemental": dict(Counter(r["status"] for r in rows if r["id"].startswith("MJ-REF"))),
                    "p0": dict(Counter(r["status"] for r in rows if r["priority"] == "P0" and r["id"].startswith("MJ-REQ"))),
                    "flags": dict(Counter(f for r in rows for f in r["flags"]))},
        "policy": "Canonical recorded results only. No new acceptance PASS; no provider mutations. Source hashes use HEAD Git blobs. CI links are unverified historical pointers, not current checks.",
        "baseline_p0_ids": [r["id"] for r in rows if r["priority"] == "P0" and r["id"].startswith("MJ-REQ")],
        "requirements": rows, "evidence_index": evidence,
    }


def write_report(root: Path, output: Path, report: dict) -> None:
    """An explicit output destination cannot turn the census into a source edit."""
    root, output = root.resolve(), output.resolve()
    if output.is_relative_to(root / "planning"):
        raise ValueError("Census output must not overwrite canonical planning")
    # Linked worktrees have an untracked .git pointer, while their actual
    # administrative directories live outside the checkout. Resolve aliases
    # before comparing; WindowsPath also preserves Windows case semantics.
    if output.is_relative_to((root / ".git").resolve()):
        raise ValueError("Census output must not overwrite Git administrative paths")
    admin_paths = _run(["git", "rev-parse", "--path-format=absolute",
                       "--git-dir", "--git-common-dir"], root).decode("utf-8").splitlines()
    if len(admin_paths) != 2 or any(not path for path in admin_paths):
        raise ValueError("Could not identify Git administrative paths")
    if any(output.is_relative_to(Path(path).resolve()) for path in admin_paths):
        raise ValueError("Census output must not overwrite Git administrative paths")
    if output.is_relative_to(root):
        tracked = _run(["git", "ls-files", "--", output.relative_to(root).as_posix()], root)
        if tracked.strip():
            raise ValueError("Census output must not overwrite a tracked file")
    output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--github", action="store_true")
    group.add_argument("--snapshot", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    snapshot = capture_provider() if args.github else json.loads(args.snapshot.read_text(encoding="utf-8-sig")) if args.snapshot else None
    report = build_census(args.root, snapshot)
    write_report(args.root, args.output, report)
    print(json.dumps(report["summary"], sort_keys=True))


if __name__ == "__main__":
    main()
