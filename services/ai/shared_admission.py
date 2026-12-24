"""Injected contract for cross-process provider admission.

This module intentionally contains no database, Redis, or network client. The
integration owner supplies an authority backed by the existing workspace
database; process-local operation remains the default until that wiring exists.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal, Protocol


class SharedAdmissionUnavailableError(RuntimeError):
    """The shared authority cannot safely make an admission decision."""

    def __init__(self) -> None:
        super().__init__("AI_SHARED_ADMISSION_UNAVAILABLE")


class SharedAdmissionRejected(RuntimeError):
    """A shared concurrency or rate limit rejected an admission attempt."""

    def __init__(self, kind: str, limit: int, current: int = 0) -> None:
        if kind not in {"concurrency", "rate"} or type(limit) is not int or limit < 1:
            raise ValueError("Invalid shared admission rejection")
        self.kind = kind
        self.limit = limit
        self.current = max(0, int(current))
        super().__init__("AI_SHARED_ADMISSION_LIMIT")


MAX_BUDGET_MICROS = 2 ** 62


class SharedBudgetRejected(RuntimeError):
    """A shared monetary ceiling cannot admit the full attempt liability."""

    def __init__(self, scope: str, ceiling_micros: int, committed_micros: int = 0) -> None:
        if scope not in {"workspace", "provider", "task"} or type(ceiling_micros) is not int or ceiling_micros < 1:
            raise ValueError("Invalid shared budget rejection")
        self.scope = scope
        self.ceiling_micros = ceiling_micros
        self.committed_micros = max(0, int(committed_micros))
        super().__init__("AI_SHARED_BUDGET_LIMIT")


class SharedBudgetDispositionError(ValueError):
    """An operator disposition cannot be applied without leaving the ledger inconsistent."""

    CODES = frozenset({
        "AI_BUDGET_DISPOSITION_INVALID",
        "AI_BUDGET_HOLD_NOT_FOUND",
        "AI_BUDGET_HOLD_NOT_ACTIONABLE",
    })

    def __init__(self, code: str) -> None:
        if code not in self.CODES:
            raise ValueError("Invalid shared budget disposition error code")
        self.code = code
        super().__init__(code)


_TASK_SCOPE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z")


@dataclass(frozen=True)
class AdmissionBudget:
    """Integer USD-micro liability and optional workspace/provider/task ceilings.

    A ceiling of None leaves that dimension unbounded. Committed spend counts
    settled cost plus every liability still held or uncertain in the scope.
    """

    liability_micros: int
    workspace_ceiling_micros: int | None = None
    provider_ceiling_micros: int | None = None
    task: str | None = None
    task_ceiling_micros: int | None = None

    def __post_init__(self) -> None:
        def bounded(value: object) -> bool:
            return type(value) is int and 1 <= value <= MAX_BUDGET_MICROS

        if not bounded(self.liability_micros):
            raise ValueError("Invalid shared budget liability")
        for ceiling in (
            self.workspace_ceiling_micros, self.provider_ceiling_micros,
            self.task_ceiling_micros,
        ):
            if ceiling is not None and not bounded(ceiling):
                raise ValueError("Invalid shared budget ceiling")
        if self.task_ceiling_micros is None:
            if self.task is not None:
                raise ValueError("Invalid shared budget task scope")
        elif (not isinstance(self.task, str) or not _TASK_SCOPE.fullmatch(self.task)):
            raise ValueError("Invalid shared budget task scope")
        if (self.workspace_ceiling_micros is None and self.provider_ceiling_micros is None
                and self.task_ceiling_micros is None):
            raise ValueError("Shared budget requires at least one ceiling")


@dataclass(frozen=True)
class AdmissionLimitScope:
    """One independently bounded dimension of a shared admission transaction."""

    name: Literal["workspace", "provider"]
    concurrency_limit: int
    request_rate_limit: int | None

    def __post_init__(self) -> None:
        if (self.name not in {"workspace", "provider"}
                or type(self.concurrency_limit) is not int or self.concurrency_limit < 1
                or (self.request_rate_limit is not None
                    and (type(self.request_rate_limit) is not int or self.request_rate_limit < 1))):
            raise ValueError("Invalid shared admission scope")


class SharedAdmissionLease(Protocol):
    """Owner-fenced reservation spanning one provider transport attempt."""

    def mark_dispatched(self) -> None:
        """Commit the rate token immediately before sending the request."""
        ...

    def release(self) -> None:
        """Release concurrency and any uncommitted rate token for this owner.

        Budget liability is refunded only when the attempt was never dispatched.
        A dispatched attempt released without settlement keeps its liability held.
        """
        ...

    def settle(self, cost_micros: int) -> None:
        """Settle a dispatched attempt with verified integer USD-micro cost.

        A cost above the reserved liability is recorded in full, marks the
        hold as over_liability, and blocks further budgeted admission on every
        scope it covered until an explicit disposition.
        """
        ...


class SharedAdmissionAuthority(Protocol):
    """Atomic shared limiter authority supplied by runtime wiring."""

    def acquire(
        self,
        *,
        workspace_id: str,
        provider: str,
        owner_token: str,
        timeout_seconds: float,
        lease_seconds: float,
        limits: tuple[AdmissionLimitScope, ...],
        rate_window_seconds: float,
        cancellation_event: object | None,
        budget: AdmissionBudget | None = None,
    ) -> SharedAdmissionLease:
        """Atomically reserve one slot, rate token and optional budget, or raise on refusal.

        The authority must atomically reserve both workspace-global and
        provider-specific scopes, use its own clock (monotonic clocks are not
        shared between processes), enforce timeout/cancellation, expire
        dead-owner leases, and reject stale owner-token release/dispatch.
        Budget ceilings are checked before any concurrency or rate token is held.
        """
        ...


class SharedBudgetLedger(Protocol):
    """Optional authority capability for reading committed shared budget spend."""

    def read_budget_totals(
        self,
        *,
        workspace_id: str,
        provider: str,
        task: str | None = None,
    ) -> dict[str, dict[str, object]]:
        """Return committed, settled and held micros for each requested scope."""
        ...
