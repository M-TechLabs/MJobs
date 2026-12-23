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
from tools.local_runner import activation_receipts as core
from tools.local_runner.activation_receipts import ReceiptRefused


# Intentionally unconfigured until an owner provisions either an ACL-verified
# admin store with atomic consumption or a signature verifier plus protected
# replay ledger. No receipt hash supplied by the caller can fill this slot.
_TRUSTED_APPROVAL_LOADER: supervisor.WindowApprovalLoader | None = None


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


def run_approved_window(*, documents: supervisor.Documents, run_id: int,
                        consumed_directory: Path,
                        auth_config: Path, journal_path: Path,
                        adapter_factory: Callable | None = None,
                        head_provider: Callable[[], str] | None = None,
                        clock=None) -> dict:
    """Load trusted single-use authorization before constructing any caller.

    The trusted loader is unconfigured in this pilot until the owner supplies a
    protected store/signature trust root. Test injection is private module state,
    not a supported caller argument or a production authorization route.
    """
    active_clock = clock or adapters.Clock()
    head = (head_provider or _current_head)()
    loader = _TRUSTED_APPROVAL_LOADER
    core._refuse(loader is None or not callable(getattr(loader, "consume", None)),
                 "trusted owner approval store is not configured")
    try:
        loaded = loader.consume(current_head=head, run_id=run_id,
                                documents_sha256=supervisor.documents_sha256(documents),
                                now=active_clock.now())
    except Exception:
        raise ReceiptRefused("trusted owner approval unavailable") from None
    core._refuse(not isinstance(loaded, tuple) or len(loaded) != 2,
                 "trusted owner approval unavailable")
    approval_receipt, owner_approval = loaded
    supervisor.verify_window_approval(
        approval_receipt, owner_approval, documents, current_head=head,
        run_id=run_id, now=active_clock.now())
    authorization = supervisor._WindowAuthorization(supervisor._WINDOW_AUTH_SEAL, run_id)
    docker, writer, github, journal, active_clock = (adapter_factory or _make_adapters)(
        auth_config, journal_path)
    return supervisor.run_window(
        documents, run_id=run_id, docker=docker, writer=writer, github=github,
        journal=journal, clock=active_clock, consumed_directory=consumed_directory,
        window_authorization=authorization)
