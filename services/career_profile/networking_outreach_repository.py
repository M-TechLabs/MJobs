"""Narrow persistence contract for immutable, versioned outreach drafts.

The sole integrator supplies this adapter on the existing MJobs Store. This
module deliberately does not create a second database or schema.
"""
from __future__ import annotations

from typing import Protocol


class NetworkingOutreachRepository(Protocol):
    """Adapter methods must use the app's existing transactional Store.

    create_version allocates a monotonically increasing immutable version under
    a transaction and enforces unique profile/job/version identity; reads are
    always scoped by profile and job. Implementations never dispatch messages.
    """

    def create_version(self, content: dict, *, request_id: str) -> dict: ...

    def list_versions(self, profile_id: str, job_id: str) -> list[dict]: ...

    def get_version(self, profile_id: str, job_id: str, draft_id: str) -> dict | None: ...
