"""Process-local, single-use owner-screen approval for one held answer.

The answer is carried only by the confirmation request and this in-memory
object. Challenges contain scope fingerprints only and are never persisted.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import hmac
import secrets
import threading
import time


def answer_fingerprint(answer: str) -> str:
    if not isinstance(answer, str):
        return ""
    return sha256(answer.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class OwnerAnswerScope:
    profile_id: str
    application_id: str
    route_id: str
    profile_version: str
    form_fingerprint: str
    question_id: str
    question: str


@dataclass(frozen=True)
class OneUseOwnerAnswerApproval:
    challenge_id: str
    scope: OwnerAnswerScope
    answer: str
    answer_sha256: str

    def matches(self, *, profile_id, application_id, route_id, profile_version,
                form_fingerprint, question_id, question, answer=None) -> bool:
        current = OwnerAnswerScope(
            profile_id, application_id, route_id, profile_version,
            form_fingerprint, question_id, question,
        )
        if current != self.scope or not hmac.compare_digest(
                self.answer_sha256, answer_fingerprint(self.answer)):
            return False
        return answer is None or hmac.compare_digest(
            self.answer_sha256, answer_fingerprint(answer))


class OwnerAnswerApprovalRegistry:
    """Consume screen challenges atomically; state is lost safely on restart."""

    def __init__(self, *, ttl_seconds: float = 120.0):
        self._ttl_seconds = ttl_seconds
        self._pending: dict[str, tuple[OwnerAnswerScope, str, float]] = {}
        self._lock = threading.Lock()

    def issue(self, scope: OwnerAnswerScope, answer: str) -> str:
        if not isinstance(answer, str) or not answer.strip() or len(answer) > 10_000:
            raise ValueError("A one-use approval challenge needs the exact nonempty answer.")
        challenge_id = secrets.token_urlsafe(32)
        with self._lock:
            self._pending[challenge_id] = (
                scope, answer_fingerprint(answer), time.monotonic() + self._ttl_seconds,
            )
        return challenge_id

    def scope(self, challenge_id: str) -> OwnerAnswerScope | None:
        with self._lock:
            pending = self._pending.get(challenge_id)
        if pending is None or pending[2] < time.monotonic():
            return None
        return pending[0]

    def consume(self, challenge_id: str, current_scope: OwnerAnswerScope,
                answer: str) -> OneUseOwnerAnswerApproval | None:
        with self._lock:
            pending = self._pending.pop(challenge_id, None)
        if pending is None:
            return None
        scope, expected_answer_sha256, expires_at = pending
        if expires_at < time.monotonic() or scope != current_scope:
            return None
        if not isinstance(answer, str) or not answer.strip() or len(answer) > 10_000:
            return None
        digest = answer_fingerprint(answer)
        if not hmac.compare_digest(expected_answer_sha256, digest):
            return None
        return OneUseOwnerAnswerApproval(challenge_id, scope, answer, digest)
