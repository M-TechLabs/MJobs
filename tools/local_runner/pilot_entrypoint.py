"""Single fail-closed orchestration entry point for an approved B1 pilot window.

No Docker or GitHub adapter, journal, or pinned-auth handle is created until the
owner receipt has been checked against the local HEAD, exact documents, and time.
The owner Approval argument must come from the separately controlled store.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Callable

from tools.local_runner import pilot_adapters as adapters
from tools.local_runner import pilot_supervisor as supervisor
from tools.local_runner.activation_receipts import ReceiptRefused


def _current_head() -> str:
    """Read only the local checkout's HEAD with a small explicit environment."""
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR")
           if key in os.environ}
    try:
        result = adapters._invoke(None, ["git", "rev-parse", "--verify", "HEAD"],
                                  env=env, timeout=5, limit=128)
    except (OSError, subprocess.SubprocessError, ReceiptRefused):
        raise ReceiptRefused("local source head unavailable") from None
    head = result.stdout.decode("ascii", errors="ignore").strip()
    if result.returncode != 0 or len(head) != 40 or any(c not in "0123456789abcdef" for c in head):
        raise ReceiptRefused("local source head unavailable")
    return head


def _make_adapters(auth_config: Path, journal_path: Path):
    return (adapters.Docker(), adapters.RootWriter(),
            adapters.GitHub(auth_config=auth_config), adapters.Journal(journal_path),
            adapters.Clock())


def run_approved_window(*, documents: supervisor.Documents, approval_receipt: bytes,
                        owner_approval, run_id: int, consumed_directory: Path,
                        auth_config: Path, journal_path: Path,
                        adapter_factory: Callable | None = None,
                        head_provider: Callable[[], str] | None = None,
                        clock=None) -> dict:
    """Verify owner authorization, then construct the real callers and run once.

    ``owner_approval`` is a digest approval loaded independently from the
    owner-controlled store. Factories and head providers are overrideable only
    for deterministic tests; production defaults are the reviewed local adapters.
    """
    active_clock = clock or adapters.Clock()
    head = (head_provider or _current_head)()
    supervisor.verify_window_approval(
        approval_receipt, owner_approval, documents, current_head=head,
        run_id=run_id, now=active_clock.now())
    docker, writer, github, journal, active_clock = (adapter_factory or _make_adapters)(
        auth_config, journal_path)
    return supervisor.run_window(
        documents, run_id=run_id, docker=docker, writer=writer, github=github,
        journal=journal, clock=active_clock, consumed_directory=consumed_directory)
