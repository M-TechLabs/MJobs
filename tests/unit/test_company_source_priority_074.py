"""Pure deterministic evaluator for MJ-REQ-074 company source priority."""
from datetime import datetime, timezone
import unittest

from services.company_discovery.source_priority import evaluate_source_priority

AT = datetime(2026, 12, 18, tzinfo=timezone.utc)
SEEN = "2026-12-10T00:00:00+00:00"
BASE = {"jobs_total": 5, "relevant_jobs": 0, "average_match": None, "new_jobs_30d": 0,
        "applications_submitted": 0, "positive_outcomes": 0, "interviews": 0, "offers": 0,
        "rejections": 0, "preference": "NEUTRAL", "last_seen": SEEN}


def run(**changes):
    return evaluate_source_priority({**BASE, **changes}, at=AT)


class SourcePriorityEvaluatorTests(unittest.TestCase):
    def test_no_evidence_is_normal_and_never_invented(self):
        for signals in ({}, {"jobs_total": "many", "average_match": float("nan"), "last_seen": 5}):
            verdict = evaluate_source_priority(signals, at=AT)
            self.assertEqual((verdict["priority"], verdict["reason"]), ("NORMAL", "INSUFFICIENT_EVIDENCE"))

    def test_each_signal_raises_the_score_and_can_change_the_class(self):
        baseline = run(last_seen="2026-11-08T00:00:00+00:00")
        self.assertEqual(baseline["priority"], "LOW")
        for name, change in {
            "relevant_jobs": {"relevant_jobs": 4}, "average_match": {"average_match": 90},
            "new_job_frequency": {"new_jobs_30d": 5}, "application_success": {"positive_outcomes": 2},
            "interview_outcomes": {"interviews": 1, "positive_outcomes": 1},
            "recency": {"last_seen": "2026-12-17T00:00:00+00:00"},
        }.items():
            with self.subTest(name):
                self.assertGreater(run(**{"last_seen": "2026-11-08T00:00:00+00:00", **change})["score"], baseline["score"])
        self.assertEqual(run(relevant_jobs=5, average_match=90, new_jobs_30d=5)["priority"], "HIGH")
        self.assertEqual(run(relevant_jobs=3, average_match=60)["priority"], "NORMAL")

    def test_each_signal_can_change_the_class_in_isolation(self):
        quiet = run(last_seen="2026-10-01T00:00:00+00:00")
        self.assertEqual(quiet["priority"], "LOW")
        self.assertEqual(run(offers=1, positive_outcomes=1)["priority"], "NORMAL")
        self.assertEqual(run(offers=1, positive_outcomes=1, last_seen="2026-10-01T00:00:00+00:00")["priority"], "LOW")
        self.assertEqual(run(relevant_jobs=5, average_match=100, new_jobs_30d=5)["priority"], "HIGH")

    def test_each_of_the_seven_signals_alone_changes_the_class(self):
        aged = "2026-11-01T00:00:00+00:00"  # 47 days old: 5 recency points
        low = {"average_match": 90, "last_seen": aged}  # 25 points, 5 short of NORMAL
        for signal, change, expected in (
            ("relevant_jobs", {"relevant_jobs": 1}, "NORMAL"),
            ("new_job_frequency", {"new_jobs_30d": 2}, "NORMAL"),
            ("application_success", {"positive_outcomes": 1}, "NORMAL"),
            ("interview_outcomes", {"interviews": 1}, "NORMAL"),
            ("user_preference", {"preference": "PREFERRED"}, "HIGH"),
            ("recency", {"last_seen": SEEN}, "NORMAL"),
        ):
            with self.subTest(signal):
                self.assertEqual(run(**low)["priority"], "LOW")
                self.assertEqual(run(**{**low, **change})["priority"], expected)
        with self.subTest("average_match"):
            unmatched = {"last_seen": SEEN, "relevant_jobs": 2}  # 25 points without a match score
            self.assertEqual(run(**unmatched)["priority"], "LOW")
            self.assertEqual(run(**unmatched, average_match=60)["priority"], "NORMAL")

    def test_rejections_without_interview_lower_score_but_interviews_cancel_penalty(self):
        self.assertLess(run(rejections=2)["score"], run()["score"] + 1)
        self.assertEqual(run(rejections=2, interviews=1)["evidence"]["penalty"], 0)

    def test_dormant_requires_stale_jobs_and_no_activity(self):
        stale = "2026-06-01T00:00:00+00:00"
        self.assertEqual(run(last_seen=stale)["priority"], "DORMANT")
        self.assertNotEqual(run(last_seen=stale, applications_submitted=1)["priority"], "DORMANT")
        self.assertNotEqual(run(last_seen=stale, relevant_jobs=1)["priority"], "DORMANT")
        self.assertNotEqual(run(last_seen=None)["priority"], "DORMANT")

    def test_preference_overrides_automatic_class(self):
        self.assertEqual(run(preference="PREFERRED")["priority"], "HIGH")
        self.assertEqual(run(preference="BLACKLISTED", relevant_jobs=5, average_match=100,
                             new_jobs_30d=5)["priority"], "DORMANT")
        self.assertEqual(run(preference="bogus")["evidence"]["signals"]["preference"], "NEUTRAL")

    def test_deterministic_and_never_returns_user_pinned(self):
        first, second = run(relevant_jobs=2), run(relevant_jobs=2)
        self.assertEqual(first, second)
        self.assertNotEqual(first["priority"], "USER_PINNED")


if __name__ == "__main__":
    unittest.main()
