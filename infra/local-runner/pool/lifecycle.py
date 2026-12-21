"""Fail-closed pool lifecycle core; live Docker/GitHub adapters are not enabled.

Adapters must bind every resource to the supplied lease and immutable contract,
verify cleanup by exact ID, and transport JIT only through the container stdin.
The core records intent BEFORE resource creation and IDs BEFORE subsequent work.
An ambiguous create/start/cleanup leaves the lease quarantined; never retry it
by name or guess which resource to delete. Recovery requires external review.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Protocol


class Held(RuntimeError):
    """Sanitized fail-closed result; never embeds adapter error text or secrets."""


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


@dataclass(frozen=True)
class Contract:
    image_id: str
    main_sha: str
    proxy_id: str
    receipt_sha256: str
    expires_at: float
    writable_qualified: bool = False
    network_qualified: bool = False
    network_scope: str = "unqualified"
    runtime_kind: str = "unqualified"

    def validate(self, now: float, main_sha: str):
        if (self.runtime_kind != "ephemeral-jit-readonly" or self.image_id ==
                "sha256:20700fe77dabb072a0cb49c723e54b9a26c2057c20416843063a72995445aaf2"):
            raise Held("qualified read-only ephemeral JIT runtime required")
        if not finite(now) or not finite(self.expires_at):
            raise Held("finite timestamps required")
        if not all(isinstance(value, str) and re.fullmatch(pattern, value)
                   for pattern, value in ((r"sha256:[0-9a-f]{64}", self.image_id),
                                          (r"sha256:[0-9a-f]{64}", self.proxy_id),
                                          (r"[0-9a-f]{40}", self.main_sha),
                                          (r"[0-9a-f]{64}", self.receipt_sha256))):
            raise Held("immutable contract pins required")
        if self.main_sha != main_sha or not now < self.expires_at <= now + 600:
            raise Held("stale source or admission receipt")
        if self.writable_qualified is not True or self.network_qualified is not True:
            raise Held("writable and network contracts are not qualified")
        if self.network_scope != "per-job":
            raise Held("per-job lifecycle cannot own or clean up shared proxy resources")


@dataclass
class Lease:
    key: str
    deadline: float
    phase: str = "intent"
    network_id: str | None = None
    container_id: str | None = None
    runner_id: str | None = None
    result: int | None = None


@dataclass
class Jit:
    runner_id: str
    config: str = field(repr=False)


class Adapter(Protocol):
    def recover(self) -> list[Lease]:
        """Acquire exclusive pool ownership and load all durable lease records.

        Refuse concurrent owners/corrupt journals. Hold ownership for this Pool's
        lifetime. Unfinished leases require external recovery, never blind replay.
        """
    def save(self, lease: Lease) -> None:
        """Durably/atomically journal a copy; never save JIT or credentials."""
    def admit(self, contract: Contract, active: int) -> bool:
        """Recheck VM capacity, ownership and contract under an admission lock."""
    def network(self, lease: Lease, contract: Contract) -> str:
        """Create a fresh per-job network/proxy using the qualified contract."""
    def container(self, lease: Lease, contract: Contract) -> str:
        """Create stopped non-root container with bounded resources and no host mounts."""
    def jit(self, lease: Lease, contract: Contract) -> Jit:
        """Mint single-use JIT only in the exact restricted runner group."""
    def start_stdin(self, lease: Lease, jit: str) -> None:
        """Attach stdin only; no JIT argv, env, disk, diagnostics or logs."""
    def poll(self, lease: Lease) -> int | None:
        """Return container exit status, or None while the single job runs."""
    def remove(self, kind: str, resource_id: str, lease: Lease) -> bool:
        """Verify ID/lease ownership, remove, then verify absence; false on ambiguity."""


class Pool:
    def __init__(self, adapter: Adapter, contract: Contract, *, slots: int = 2,
                 ttl: int = 3600, stop_at: float):
        if type(slots) is not int or not 2 <= slots <= 4:
            raise Held("slot ceiling must be 2 through 4")
        if type(ttl) is not int or not 60 <= ttl <= 3600:
            raise Held("job TTL must be 60 through 3600 seconds")
        if not finite(stop_at):
            raise Held("finite session stop required")
        self.adapter, self.contract = adapter, contract
        self.slots, self.ttl, self.stop_at = slots, ttl, stop_at
        try:
            recovered = adapter.recover()
            self.leases = {lease.key: lease for lease in recovered}
            if len(self.leases) != len(recovered):
                raise Held("duplicate lease journal")
            self.blocked = any(lease.phase != "removed" for lease in recovered)
        except Exception:
            raise Held("pool ownership or recovery unavailable") from None

    def _save(self, lease: Lease, phase: str):
        lease.phase = phase
        self.adapter.save(lease)

    def launch(self, key: str, *, now: float, main_sha: str) -> Lease:
        if (not finite(now) or not isinstance(key, str) or self.blocked or now >= self.stop_at or key in self.leases
                or not re.fullmatch(r"[0-9a-f]{32}", key)):
            raise Held("launch is held, duplicate, expired or has invalid lease identity")
        self.contract.validate(now, main_sha)
        active = sum(lease.phase != "removed" for lease in self.leases.values())
        if active >= self.slots:
            raise Held("pool slot ceiling reached")
        try:
            admitted = self.adapter.admit(self.contract, active)
        except Exception:
            raise Held("resource or isolation admission unavailable") from None
        if admitted is not True:
            raise Held("resource or isolation admission refused")
        lease = Lease(key, min(now + self.ttl, self.stop_at))
        self.leases[key] = lease
        jit = None
        try:
            self._save(lease, "creating-network")
            lease.network_id = self.adapter.network(lease, self.contract)
            self._id(lease.network_id)
            self._save(lease, "creating-container")
            lease.container_id = self.adapter.container(lease, self.contract)
            self._id(lease.container_id)
            self._save(lease, "registering")
            jit = self.adapter.jit(lease, self.contract)
            lease.runner_id = jit.runner_id
            self._id(lease.runner_id)
            if not isinstance(jit.config, str) or not jit.config or len(jit.config) > 1024 * 1024:
                raise Held("invalid JIT envelope")
            self._save(lease, "starting")
            self.adapter.start_stdin(lease, jit.config)
            self._save(lease, "running")
        except Exception:
            self.blocked = True
            # A failed mutation may have succeeded remotely; leave durable intent
            # and known IDs for review. No automatic retry or prefix-based cleanup.
            try:
                self._save(lease, "quarantined")
            except Exception:
                pass
            raise Held("ambiguous lifecycle operation; external recovery required") from None
        finally:
            if jit is not None:
                jit.config = ""
        return lease

    @staticmethod
    def _id(value):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
            raise Held("invalid resource ID")

    def tick(self, *, now: float):
        """Poll active slots once; fresh admission always requires explicit launch."""
        if not finite(now) or self.blocked:
            raise Held("pool quarantined; external recovery required")
        for lease in self.leases.values():
            if lease.phase != "running":
                continue
            try:
                result = self.adapter.poll(lease)
                if result is None and now < lease.deadline:
                    continue
                if result is not None and type(result) is not int:
                    raise Held("invalid exit status")
                lease.result = 124 if result is None else result
                self._save(lease, "removing")
                # Kill/remove a timed-out container before unregistering its runner
                # or removing its egress resources. Never release a dirty slot.
                for kind in ("container", "runner", "network"):
                    resource = getattr(lease, kind + "_id")
                    if self.adapter.remove(kind, resource, lease) is not True:
                        raise Held("cleanup could not be verified")
                self._save(lease, "removed")
            except Exception:
                self.blocked = True
                try:
                    self._save(lease, "quarantined")
                except Exception:
                    pass
                raise Held("poll or cleanup ambiguous; external recovery required") from None
