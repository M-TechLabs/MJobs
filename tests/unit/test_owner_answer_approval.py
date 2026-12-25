from concurrent.futures import ThreadPoolExecutor
import unittest

from services.applications.owner_answer_approval import (
    OwnerAnswerApprovalRegistry,
    OwnerAnswerScope,
)


def scope(*, application_id="application-a", question="Country",
          form_fingerprint="a" * 64, profile_version="profile-v1"):
    return OwnerAnswerScope(
        profile_id="profile-a", application_id=application_id,
        route_id="route-a", profile_version=profile_version,
        form_fingerprint=form_fingerprint, question_id="country", question=question,
    )


class OwnerAnswerApprovalTests(unittest.TestCase):
    def test_application_question_and_answer_changes_void_one_use_approval(self):
        for changed in (
            scope(application_id="application-b"),
            scope(question="Country of residence"),
            scope(form_fingerprint="b" * 64),
            scope(profile_version="profile-v2"),
        ):
            registry = OwnerAnswerApprovalRegistry()
            token = registry.issue(scope(), "United States")
            self.assertIsNone(registry.consume(token, changed, "United States"))
            self.assertIsNone(registry.consume(token, scope(), "United States"))

        registry = OwnerAnswerApprovalRegistry()
        token = registry.issue(scope(), "United States")
        approval = registry.consume(token, scope(), "United States")
        self.assertIsNotNone(approval)
        self.assertFalse(approval.matches(
            profile_id="profile-a", application_id="application-a",
            route_id="route-a", profile_version="profile-v1",
            form_fingerprint="a" * 64, question_id="country",
            question="Country", answer="Canada",
        ))
        token = registry.issue(scope(), "United States")
        self.assertIsNone(registry.consume(token, scope(), "Canada"))

    def test_replay_and_retry_are_refused(self):
        registry = OwnerAnswerApprovalRegistry()
        token = registry.issue(scope(), "United States")
        self.assertIsNotNone(registry.consume(token, scope(), "United States"))
        self.assertIsNone(registry.consume(token, scope(), "United States"))

    def test_concurrent_consumption_has_exactly_one_winner(self):
        registry = OwnerAnswerApprovalRegistry()
        token = registry.issue(scope(), "United States")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda _index: registry.consume(token, scope(), "United States"),
                range(8),
            ))
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_pending_question_does_not_block_a_different_application(self):
        registry = OwnerAnswerApprovalRegistry()
        first = registry.issue(scope(), "United States")
        other_scope = scope(application_id="application-b")
        second = registry.issue(other_scope, "United States")
        approved_other = registry.consume(second, other_scope, "United States")
        self.assertIsNotNone(approved_other)
        self.assertIsNotNone(registry.scope(first))


if __name__ == "__main__":
    unittest.main()
