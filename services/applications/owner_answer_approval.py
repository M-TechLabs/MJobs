"""Process-local owner approval. Confirm each field, then drain one attempt.

Only the immediate adapter sees all answers. Neither the values nor their
digests enter storage, saved profiles, operation parameters or audit records.
"""
from __future__ import annotations

from dataclasses import dataclass, field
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
    answer: str = field(repr=False)
    answer_sha256: str = field(repr=False)
    expires_at: float = field(repr=False)
    submit: bool = False
    _claim: threading.Lock = field(default_factory=threading.Lock, init=False,
                                   compare=False, repr=False)

    def claim_for_attempt(self, submit: bool) -> bool:
        """Even an in-process retry cannot replay an already drained object."""
        return (self.submit is submit and time.monotonic() < self.expires_at
                and self._claim.acquire(blocking=False))

    def matches(self, *, profile_id, application_id, route_id, profile_version,
                form_fingerprint, question_id, question, answer=None) -> bool:
        current = OwnerAnswerScope(
            profile_id, application_id, route_id, profile_version,
            form_fingerprint, question_id, question,
        )
        if time.monotonic() >= self.expires_at or current != self.scope or not hmac.compare_digest(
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
        self._confirmed: dict[OwnerAnswerScope, tuple[OneUseOwnerAnswerApproval, bool]] = {}

    def _expire(self):
        now = time.monotonic()
        self._pending = {key: row for key, row in self._pending.items() if row[2] > now}
        self._confirmed = {key: row for key, row in self._confirmed.items()
                           if row[0].expires_at > now}

    def issue(self, scope: OwnerAnswerScope, answer: str) -> str:
        if not isinstance(answer, str) or not answer.strip() or len(answer) > 10_000:
            raise ValueError("A one-use approval challenge needs the exact nonempty answer.")
        challenge_id = secrets.token_urlsafe(32)
        with self._lock:
            self._expire()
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
                answer: str, *, submit: bool = False) -> OneUseOwnerAnswerApproval | None:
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
        return OneUseOwnerAnswerApproval(challenge_id, scope, answer, digest, expires_at, submit)

    def confirm_for_attempt(self, challenge_id, current_scope, answer, *, required, submit):
        """Consume one challenge and drain the complete form exactly once.

        Partial confirmations never leave this process. A changed form, profile,
        application, question, or submission choice cannot inherit them.
        """
        approval = self.consume(challenge_id, current_scope, answer, submit=submit)
        if (approval is None or current_scope not in required or type(submit) is not bool
                or len({key.question_id for key in required}) != len(required)):
            return None
        with self._lock:
            self._expire()
            if approval.expires_at <= time.monotonic():
                return None
            for key, (_, choice) in list(self._confirmed.items()):
                if (key.application_id == current_scope.application_id
                        and (key not in required or choice != submit)):
                    self._confirmed.pop(key)
            self._confirmed[current_scope] = (approval, submit)
            remaining = [key.question_id for key in required if key not in self._confirmed]
            if remaining:
                return (), remaining
            return tuple(self._confirmed.pop(key)[0] for key in required), []
