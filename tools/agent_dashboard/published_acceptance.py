"""Refresh the Mission Control acceptance view without checking out or merging Git files."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from .campaign_progress import campaign_progress
from .mission_control import MissionControl, git, utc_now
from .progress_history import ProgressHistory, current_capture

REFRESH_SECONDS = 60
OBSERVED_REF = "refs/mjobs/mission-control/observed-main"
VERIFIED_REF = "refs/mjobs/mission-control/verified-main"
REQUIRED_PATHS = (
    "planning/CAPABILITY_MATRIX.json",
    "planning/REFERENCE_GAP_MATRIX.json",
    "planning/IMPLEMENTATION_STATE.json",
    "planning/ISSUE_SEED.jsonl",
)
EVIDENCE_PATHS = (
    *REQUIRED_PATHS,
    "planning/acceptance/MJ-REQ-292.json", "planning/agent_handoffs/MJ-REQ-292.json",
    "docs/PROGRESS_DASHBOARD.md", "docs/PROGRESS_CARD.json", "docs/PROGRESS_CARD.svg",
)
CANONICAL_ORIGIN = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)m-techlabs/mjobs(?:\.git)?/?",
    re.IGNORECASE,
)


def published_origin(root: Path) -> str | None:
    try:
        origin = git(root, "remote", "get-url", "origin", timeout=2)
        url = origin.stdout.strip()
        return url if origin.returncode == 0 and CANONICAL_ORIGIN.fullmatch(url) else None
    except (OSError, subprocess.TimeoutExpired):
        return None


@dataclass(frozen=True)
class PublishedEvidence:
    revision: str
    progress: dict
    campaigns: dict
    capture: dict


@dataclass(frozen=True)
class Publication:
    status: str = "checking"
    checked_at: str | None = None
    confirmed_at: str | None = None
    evidence: PublishedEvidence | None = None
    history_capture: dict | None = None

    def payload(self) -> dict:
        return {
            "status": self.status,
            "checked_at": self.checked_at,
            "confirmed_at": self.confirmed_at,
            "revision": self.evidence.revision if self.evidence else None,
            "refresh_seconds": REFRESH_SECONDS,
        }


class PublishedAcceptance:
    def __init__(self, mission: MissionControl, history: ProgressHistory, origin: str):
        self.mission = mission
        self.history = history
        self.origin = origin
        self.view = Publication()

    def _git(self, *args: str, timeout: int = 4) -> bytes:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(self.mission.root), *args],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=True,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.stdout

    def _revision(self, ref: str) -> str:
        return self._git("rev-parse", "--verify", f"{ref}^{{commit}}").decode("ascii").strip()

    @contextmanager
    def _inputs(self, revision: str):
        with TemporaryDirectory(prefix="mjobs-mission-evidence-") as directory:
            evidence = Path(directory)
            entries = self._git("ls-tree", "-rlz", revision, "--", *EVIDENCE_PATHS)
            for entry in entries.split(b"\0"):
                if not entry:
                    continue
                header, name = entry.split(b"\t", 1)
                mode, kind, oid, size = header.split()
                relative = name.decode("utf-8")
                if relative not in EVIDENCE_PATHS or mode not in {b"100644", b"100755"} or kind != b"blob":
                    raise ValueError("Unexpected Git entry in acceptance evidence")
                if int(size) > 8_000_000:
                    raise ValueError("Acceptance evidence exceeds read limit")
                path = evidence / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(self._git("cat-file", "blob", oid.decode("ascii")))
            if any(not (evidence / path).is_file() for path in REQUIRED_PATHS):
                raise ValueError("Published acceptance inputs are incomplete")
            yield evidence

    def _read(self, revision: str) -> PublishedEvidence:
        with self._inputs(revision) as evidence:
            progress = self.mission.progress(evidence_root=evidence, published_revision=revision)
            if not progress.get("available"):
                raise ValueError("Published acceptance matrices did not validate")
            campaigns = campaign_progress(evidence, published_revision=revision)
            capture = current_capture(evidence)
            capture.update(source="PUBLISHED_CANONICAL_MATRICES", source_revision=revision)
            return PublishedEvidence(revision, progress, campaigns, capture)

    def _capture(self, revision: str, *, force: bool = False) -> dict:
        with self._inputs(revision) as evidence:
            return self.history.observe(force=force, reason="manual" if force else "changed",
                                        evidence_root=evidence, published_revision=revision)

    def capture(self, *, force: bool = False) -> dict:
        view = self.view
        if view.status != "current" or view.evidence is None:
            raise ValueError("No current published acceptance evidence to capture")
        return self._capture(view.evidence.revision, force=force)

    def refresh(self) -> None:
        previous = self.view
        try:
            self._git("fetch", "--no-tags", "--no-recurse-submodules", "--no-auto-maintenance",
                      "--no-write-fetch-head", self.origin, f"+refs/heads/main:{OBSERVED_REF}", timeout=15)
            revision = self._revision(OBSERVED_REF)
            evidence = previous.evidence
            if evidence is None or evidence.revision != revision:
                evidence = self._read(revision)
            if evidence is not previous.evidence or previous.status != "current":
                self._git("update-ref", VERIFIED_REF, revision)
            history = previous.history_capture
            if history is None or history.get("error") or evidence is not previous.evidence:
                try:
                    history = self._capture(revision)
                except (ValueError, OSError, KeyError, sqlite3.Error):
                    history = {"created": False, "error": "history capture unavailable"}
            checked = utc_now()
            self.view = Publication("current", checked, checked, evidence, history)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            evidence = previous.evidence
            if evidence is None:
                for ref in (VERIFIED_REF, "refs/remotes/origin/main"):
                    try:
                        evidence = self._read(self._revision(ref))
                        break
                    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                        continue
            self.view = Publication("stale" if evidence else "unavailable", utc_now(),
                                    previous.confirmed_at, evidence, previous.history_capture)
