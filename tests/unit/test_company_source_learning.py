import unittest

from services.company_discovery.source_learning import derive_schedule


class CompanySourceLearningTests(unittest.TestCase):
    def test_recent_strong_matches_shorten_the_baseline_interval(self):
        result = derive_schedule(
            baseline_seconds=3600,
            sampled_jobs_90d=8,
            strong_matches_90d=3,
            strong_matches_180d=3,
            successful_refreshes_180d=13,
            history_span_days=88,
        )
        self.assertEqual(result["mode"], "PRODUCTIVE")
        self.assertEqual(result["effective_seconds"], 1800)
        self.assertEqual(result["baseline_seconds"], 3600)
        self.assertIn("3 strong matches", result["reason"])

    def test_six_month_unproductive_history_lengthens_the_baseline(self):
        result = derive_schedule(
            baseline_seconds=3600,
            sampled_jobs_90d=0,
            strong_matches_90d=0,
            strong_matches_180d=0,
            successful_refreshes_180d=24,
            history_span_days=179,
        )
        self.assertEqual(result["mode"], "UNPRODUCTIVE")
        self.assertEqual(result["effective_seconds"], 7200)
        self.assertIn("six months", result["reason"])

    def test_unknown_scores_do_not_count_as_negative_six_month_evidence(self):
        result = derive_schedule(
            baseline_seconds=3600, sampled_jobs_90d=5, strong_matches_90d=0,
            strong_matches_180d=0, successful_refreshes_180d=24,
            history_span_days=179, unscored_jobs_180d=1,
        )
        self.assertEqual(result["mode"], "BASELINE")
        self.assertEqual(result["effective_seconds"], 3600)
        self.assertEqual(result["unscored_jobs_180d"], 1)

    def test_measured_zero_scores_can_still_support_six_month_slowdown(self):
        result = derive_schedule(
            baseline_seconds=3600, sampled_jobs_90d=5, strong_matches_90d=0,
            strong_matches_180d=0, successful_refreshes_180d=24,
            history_span_days=179, unscored_jobs_180d=0,
        )
        self.assertEqual(result["mode"], "UNPRODUCTIVE")
        self.assertEqual(result["effective_seconds"], 7200)

    def test_insufficient_history_keeps_user_configured_baseline(self):
        result = derive_schedule(
            baseline_seconds=3600,
            sampled_jobs_90d=20,
            strong_matches_90d=0,
            strong_matches_180d=0,
            successful_refreshes_180d=2,
            history_span_days=14,
        )
        self.assertEqual(result["mode"], "BASELINE")
        self.assertEqual(result["effective_seconds"], 3600)

    def test_learned_interval_respects_existing_global_minimum_and_maximum(self):
        fast = derive_schedule(
            baseline_seconds=300,
            sampled_jobs_90d=12,
            strong_matches_90d=8,
            strong_matches_180d=8,
            successful_refreshes_180d=12,
            history_span_days=89,
        )
        slow = derive_schedule(
            baseline_seconds=604800,
            sampled_jobs_90d=0,
            strong_matches_90d=0,
            strong_matches_180d=0,
            successful_refreshes_180d=32,
            history_span_days=179,
        )
        self.assertEqual(fast["effective_seconds"], 300)
        self.assertEqual(slow["effective_seconds"], 604800)
        for result in (slow, fast):
            self.assertIn("scheduling limit", result["reason"])

    def test_recent_history_with_a_prior_strong_match_does_not_slow_polling(self):
        result = derive_schedule(
            baseline_seconds=3600, sampled_jobs_90d=0, strong_matches_90d=0,
            strong_matches_180d=1, successful_refreshes_180d=3, history_span_days=179,
        )
        self.assertEqual(result["mode"], "BASELINE")
        self.assertEqual(result["effective_seconds"], 3600)

    def test_inconsistent_history_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "SOURCE_LEARNING_COUNTS_INCONSISTENT"):
            derive_schedule(
                baseline_seconds=3600, sampled_jobs_90d=2, strong_matches_90d=3,
                strong_matches_180d=3, successful_refreshes_180d=3, history_span_days=90,
            )


if __name__ == "__main__":
    unittest.main()
