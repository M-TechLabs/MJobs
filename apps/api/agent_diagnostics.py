"""Bounded, preemptible local agent diagnostics for read-only tool slices."""
from __future__ import annotations

import multiprocessing
import threading
import time
from typing import Any, Callable

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.engine import make_url

from services.agents.acceptance import CollectionContract
from services.agents.registry import AgentToolError, ToolClass
from services.agents.runtime import AgentRuntime, MAX_RUN_DURATION_MS, MAX_RUN_PAGES
from services.agents.traces import append_agent_event, read_agent_trace
from services.career_profile.profile_access import TASK_PATHS


MAX_DIAGNOSTIC_WORKER_CALLS = 5
MAX_CONCURRENT_DIAGNOSTIC_WORKERS = 2
# Worker spawn/import/store setup is bounded separately from diagnostic execution.
MAX_DIAGNOSTIC_STARTUP_MS = 10_000
_DIAGNOSTIC_WORKER_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_DIAGNOSTIC_WORKERS)


class _StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class DiagnosticCall(_StrictModel):
    name: str = Field(min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9_]{1,63}$")
    arguments: dict[str, Any]


class CollectionContractRequest(_StrictModel):
    items_key: str = Field(min_length=1, max_length=80)
    count_key: str | None = Field(default=None, min_length=1, max_length=80)
    expected_count: int | None = Field(default=None, ge=0)
    tail_key: str | None = Field(default=None, min_length=1, max_length=80)
    expected_tail: str | int | None = None
    required_item_fields: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def validate_contract(self):
        if self.expected_count is not None and type(self.expected_count) is not int:
            raise ValueError("Expected collection count must be an integer")
        if self.expected_tail is not None and type(self.expected_tail) not in (str, int):
            raise ValueError("Expected collection tail must be a string or integer")
        if self.expected_tail is not None and self.tail_key is None:
            raise ValueError("An expected tail requires a tail key")
        if any(not key or len(key) > 80 for key in self.required_item_fields):
            raise ValueError("Required collection fields must be non-empty bounded names")
        return self

    def to_contract(self) -> CollectionContract:
        return CollectionContract(
            items_key=self.items_key,
            count_key=self.count_key,
            expected_count=self.expected_count,
            tail_key=self.tail_key,
            expected_tail=self.expected_tail,
            required_item_fields=tuple(self.required_item_fields),
        )


class DiagnosticRequest(_StrictModel):
    profile_id: str = Field(min_length=1, max_length=128)
    task: str = Field(min_length=1, max_length=64)
    calls: list[DiagnosticCall] = Field(min_length=1, max_length=MAX_DIAGNOSTIC_WORKER_CALLS)
    max_attempts: int = Field(ge=2, le=3)
    max_duration_ms: int = Field(ge=1, le=MAX_RUN_DURATION_MS)
    max_pages: int | None = Field(default=None, ge=1, le=MAX_RUN_PAGES)
    collection_contract: CollectionContractRequest | None = None

    @model_validator(mode="after")
    def validate_integer_bounds(self):
        if (type(self.max_attempts) is not int or type(self.max_duration_ms) is not int
                or (self.max_pages is not None and type(self.max_pages) is not int)):
            raise ValueError("Diagnostic attempt and duration budgets must be integers")
        if self.task not in TASK_PATHS:
            raise ValueError("Agent runtime task is not approved")
        return self


def _default_registry_factory(store):
    from services.agents.defaults import build_default_registry
    return build_default_registry(store)


def _now(clock: Callable[[], float] | None) -> float:
    return time.monotonic() if clock is None else clock()


def _diagnostic_worker(connection, store_url: str, registry_factory,
                       request_data: dict[str, Any],
                       clock: Callable[[], float] | None = None) -> None:
    """Run a diagnostic in a killable child process; only metadata crosses IPC."""
    from packages.persistence.store import Store

    store = Store(store_url)

    def report_started(run_id, event):
        connection.send({
            "type": "run_started",
            "run_id": run_id,
            "diagnostic_id": event.get("diagnostic_id"),
            "attempt": event.get("diagnostic_attempt"),
        })

    def report_page_consumed(run_id, consumed):
        connection.send({
            "type": "page_consumed", "run_id": run_id, "consumed": consumed,
        })

    try:
        request = DiagnosticRequest.model_validate(request_data, strict=True)
        registry = registry_factory(store)
        runtime = AgentRuntime(
            store, registry, profile_id=request.profile_id, task=request.task,
            _on_run_started=report_started, _on_page_consumed=report_page_consumed,
            _monotonic=clock,
        )
        contract = (request.collection_contract.to_contract()
                    if request.collection_contract is not None else None)
        connection.send({"type": "worker_ready"})
        result = runtime.diagnose_slice(
            [call.model_dump(mode="python") for call in request.calls],
            max_attempts=request.max_attempts,
            max_duration_ms=request.max_duration_ms,
            max_pages=request.max_pages,
            collection_contract=contract,
        )
        connection.send({"type": "result", "result": result})
    except BaseException:
        # Exception text and input data can contain private facts; report only a
        # stable failure category across this local process boundary.
        try:
            connection.send({"type": "failed"})
        except (BrokenPipeError, EOFError, OSError):
            pass
    finally:
        store.engine.dispose()
        connection.close()


def _read_started_runs(connection, started_runs, *, wait_seconds: float,
                       worker_ready: dict[str, float] | None = None,
                       clock: Callable[[], float] | None = None) -> dict[str, Any] | None:
    result = None
    deadline = _now(clock) + max(0.0, wait_seconds)
    while connection.poll(max(0.0, deadline - _now(clock))):
        try:
            message = connection.recv()
        except EOFError:
            break
        if message.get("type") == "run_started":
            started_runs.append({
                "run_id": message["run_id"],
                "diagnostic_id": message.get("diagnostic_id"),
                "attempt": message.get("attempt"),
                "observed_at": _now(clock),
                "pages_consumed": 0,
            })
        elif message.get("type") == "worker_ready":
            if worker_ready is not None:
                worker_ready.setdefault("at", _now(clock))
        elif message.get("type") == "page_consumed":
            started = next((item for item in reversed(started_runs)
                            if item["run_id"] == message.get("run_id")), None)
            if started is not None and type(message.get("consumed")) is int:
                started["pages_consumed"] = message["consumed"]
        elif message.get("type") == "result":
            result = message["result"]
        elif message.get("type") == "failed":
            result = {"worker_failed": True}
    return result


def _append_preempted_terminal(store, run_id: str, *, diagnostic_id: str,
                               attempt: int, started_at: float,
                               max_pages: int | None, pages_consumed: int,
                               clock: Callable[[], float] | None = None) -> dict[str, Any]:
    trace = read_agent_trace(store, run_id)
    terminal = trace.get("terminal")
    if terminal is None:
        append_agent_event(store, run_id, "AGENT_RUN_TERMINAL", {
            "state": "LIMIT_REACHED",
            "step_count": len(trace["steps"]),
            "cost_usd": None,
            "input_tokens": None,
            "output_tokens": None,
            "stop_reason": "TIME_BUDGET_EXHAUSTED",
            "budget_consumed_ms": max(0, int(round((_now(clock) - started_at) * 1000))),
            "max_pages": max_pages,
            "pages_consumed": pages_consumed,
            "collection_result": None,
            "diagnostic_id": diagnostic_id,
            "diagnostic_attempt": attempt,
            "hard_preempted": True,
        })
        trace = read_agent_trace(store, run_id)
    return trace


def _preempted_result(store, started_runs, request: DiagnosticRequest,
                      clock: Callable[[], float] | None = None) -> dict[str, Any] | None:
    if not started_runs:
        return None
    attempts = []
    diagnostic_id = started_runs[0]["diagnostic_id"]
    for started in started_runs:
        trace = read_agent_trace(store, started["run_id"])
        if trace.get("terminal") is None:
            trace = _append_preempted_terminal(
                store, started["run_id"], diagnostic_id=started["diagnostic_id"],
                attempt=started["attempt"], started_at=started["observed_at"],
                max_pages=request.max_pages,
                pages_consumed=started["pages_consumed"],
                clock=clock,
            )
        terminal = trace["terminal"]
        attempts.append({
            "run_id": started["run_id"],
            "state": terminal["state"],
            "stop_reason": terminal["stop_reason"],
            "step_count": terminal["step_count"],
            "budget_consumed_ms": terminal["budget_consumed_ms"],
            "pages_consumed": terminal["pages_consumed"],
        })
    return {
        "diagnostic_id": diagnostic_id,
        "attempt_count": len(attempts),
        "max_attempts": request.max_attempts,
        "max_tool_calls_per_attempt": len(request.calls),
        "duration_budget_per_attempt_ms": request.max_duration_ms,
        "total_declared_duration_budget_ms": request.max_attempts * request.max_duration_ms,
        "max_pages_per_attempt": request.max_pages,
        "agreement": False,
        "correctness": "NOT_ESTABLISHED",
        "interpretation": "AGREEMENT_IS_NOT_CORRECTNESS",
        "attempts": attempts,
    }


def _is_memory_database(store_url: str) -> bool:
    parsed = make_url(store_url)
    return parsed.get_backend_name() == "sqlite" and parsed.database in (None, "", ":memory:")


def create_agent_diagnostics_router(store, *, registry_factory=None, clock=None) -> APIRouter:
    """Expose bounded read-only diagnostic slices behind an external process deadline.

    ``clock`` is an optional monotonic-seconds callable used for startup and
    execution deadlines; it defaults to ``time.monotonic`` and exists so tests
    can control elapsed time deterministically across the worker process.
    """
    if clock is not None and not callable(clock):
        raise TypeError("Diagnostic clock must be callable")
    router = APIRouter(tags=["agent-diagnostics"])
    registry_factory = registry_factory or _default_registry_factory

    @router.post("/agents/diagnostics")
    def diagnose_agent_slice(request: DiagnosticRequest):
        try:
            store.profile(request.profile_id)
        except Exception:
            raise HTTPException(status_code=404, detail="PROFILE_UNAVAILABLE") from None

        try:
            registry = registry_factory(store)
            for call in request.calls:
                tool = registry.get(call.name)
                if tool.classification != ToolClass.READ:
                    raise HTTPException(status_code=422,
                                        detail="DIAGNOSTIC_READ_TOOLS_ONLY")
                registry.parse(tool, call.arguments)
        except HTTPException:
            raise
        except AgentToolError:
            raise HTTPException(status_code=422,
                                detail="INVALID_DIAGNOSTIC_TOOL_CALL") from None

        store_url = store.engine.url.render_as_string(hide_password=False)
        if _is_memory_database(store_url):
            raise HTTPException(status_code=503, detail="DIAGNOSTIC_WORKER_UNAVAILABLE")
        request_data = request.model_dump(mode="python")
        context = multiprocessing.get_context("spawn")
        parent_connection, child_connection = context.Pipe(duplex=False)
        worker = context.Process(
            target=_diagnostic_worker,
            args=(child_connection, store_url, registry_factory, request_data, clock),
            name="mjobs-agent-diagnostic",
            daemon=True,
        )
        started_runs: list[dict[str, Any]] = []
        worker_ready: dict[str, float] = {}
        startup_deadline = _now(clock) + MAX_DIAGNOSTIC_STARTUP_MS / 1000
        total_deadline = None
        attempt_deadline = None
        if not _DIAGNOSTIC_WORKER_SLOTS.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="DIAGNOSTIC_CAPACITY_EXHAUSTED")
        try:
            worker.start()
            child_connection.close()
            result = None
            while worker.is_alive() and result is None:
                deadline = startup_deadline if total_deadline is None else total_deadline
                if attempt_deadline is not None:
                    deadline = min(deadline, attempt_deadline)
                remaining = deadline - _now(clock)
                if remaining <= 0:
                    break
                previous_run_count = len(started_runs)
                result = _read_started_runs(
                    parent_connection, started_runs, wait_seconds=min(.05, remaining),
                    worker_ready=worker_ready, clock=clock,
                )
                if "at" in worker_ready and total_deadline is None:
                    total_deadline = worker_ready["at"] + (
                        request.max_attempts * request.max_duration_ms / 1000
                    )
                if len(started_runs) > previous_run_count:
                    attempt_deadline = (started_runs[-1]["observed_at"]
                                        + request.max_duration_ms / 1000)
            if result is None:
                result = _read_started_runs(
                    parent_connection, started_runs, wait_seconds=0,
                    worker_ready=worker_ready, clock=clock,
                )
            if result is not None:
                worker.join(timeout=.25)
                if worker.is_alive():
                    worker.terminate()
                    worker.join(timeout=1)
                if not isinstance(result, dict) or result.get("worker_failed"):
                    raise HTTPException(status_code=503,
                                        detail="DIAGNOSTIC_WORKER_UNAVAILABLE")
                return result
            worker.join(timeout=0)
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=1)
                if worker.is_alive():
                    worker.kill()
                    worker.join(timeout=1)
                result = _preempted_result(store, started_runs, request, clock=clock)
                if result is None:
                    raise HTTPException(status_code=504, detail="TIME_BUDGET_EXHAUSTED")
                return result
            if result is None:
                result = _read_started_runs(
                    parent_connection, started_runs, wait_seconds=.1, clock=clock,
                )
            if not isinstance(result, dict) or result.get("worker_failed"):
                raise HTTPException(status_code=503, detail="DIAGNOSTIC_WORKER_UNAVAILABLE")
            return result
        except HTTPException:
            raise
        except Exception:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=1)
            raise HTTPException(status_code=503, detail="DIAGNOSTIC_WORKER_UNAVAILABLE") from None
        finally:
            if worker.pid is not None and worker.is_alive():
                worker.kill()
                worker.join(timeout=1)
            parent_connection.close()
            child_connection.close()
            _DIAGNOSTIC_WORKER_SLOTS.release()

    return router


__all__ = [
    "CollectionContractRequest", "DiagnosticCall", "DiagnosticRequest",
    "create_agent_diagnostics_router",
]
